"""Spatial PDF text extractor built on PyMuPDF.

Designed to disambiguate real Spanish & international invoice layout traps:
- Albaran / Pedido vs Numero de Factura
- Importe pendiente / Subtotal vs Total Factura
- Multi-page product lines vs summary tax table (IVA, Recargo de Equivalencia, IRPF)
- Footer discounts ('DESCUENTO COMERCIAL') separated from product lines
- Prompt-injection lines ignored as untrusted text (while flagged by forensics)
"""

from __future__ import annotations

import hashlib
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pymupdf

from invoice_audit_hub.domain.models import ExtractedInvoice, LineItem, TaxLine
from invoice_audit_hub.domain.money import ZERO, parse_money_str, quantize_cents
from invoice_audit_hub.forensics.pdf_inspector import inspect_pdf_bytes

_MONEY_TOKEN = r"[-+]?(?:\d{1,3}(?:[.,]\d{3})*|\d+)[.,]\d{2}"
_RATE_TOKEN = r"\d{1,2}(?:[.,]\d{1,2})?"

_INVOICE_NO_PATTERNS = (
    re.compile(
        r"\b(?:N[º°o\.]?\s*Factura(?:\s+Rectificativa)?|Factura\s+N[º°o\.]?|Invoice\s*(?:No|Number|#))\s*[:#]\s*([A-Z0-9][A-Z0-9\-/]{2,30})",
        re.IGNORECASE,
    ),
)
_DELIVERY_NOTE_RE = re.compile(
    r"\b(?:N[º°o\.]?\s*Albar[aá]n|Albar[aá]n\s*N[º°o\.]?)\s*[:#]\s*([A-Z0-9][A-Z0-9\-/]{2,30})",
    re.IGNORECASE,
)
_PO_NUMBER_RE = re.compile(
    r"\b(?:N[º°o\.]?\s*Pedido|Pedido\s*N[º°o\.]?|PO\s*(?:Number|No|#))\s*[:#]\s*([A-Z0-9][A-Z0-9\-/]{2,30})",
    re.IGNORECASE,
)
_PO_TOTAL_RE = re.compile(
    rf"(?:Importe\s+Pedido|Total\s+Pedido|PO\s+Amount)\s*[:#]?\s*(?:EUR|USD|GBP|€|\$|£)?\s*({_MONEY_TOKEN})",
    re.IGNORECASE,
)
_RECTIFICATIVA_HEADER_RE = re.compile(
    r"FACTURA\s+RECTIFICATIVA(?:\s*\(?(R[1-5])\)?)?",
    re.IGNORECASE,
)
_ORIGINAL_REF_RE = re.compile(
    r"(?:Rectifica\s+factura|Factura\s+original|Ref\.?\s*original)\s*[:#]?\s*([A-Z0-9][A-Z0-9\-/]{2,30})",
    re.IGNORECASE,
)
_DATE_LABEL_RE = re.compile(
    r"(?:Fecha(?:\s+de)?\s*(?:Factura|Emisi[oó]n)?|Invoice\s*Date)\s*[:#]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4})",
    re.IGNORECASE,
)
_TAX_ID_LABELED_RE = re.compile(
    r"\b(?:NIF|CIF|NIE|VAT\s*No|Tax\s*ID)\s*(?:(Emisor|Proveedor|Cliente|Receptor)\s*)?[:#]\s*([A-Z0-9][A-Z0-9\-]{6,15})",
    re.IGNORECASE,
)
_TAX_ID_FALLBACK_RE = re.compile(
    r"\b(?:NIF|CIF|NIE|VAT\s*No|Tax\s*ID)\s+([A-Z0-9\-]*\d[A-Z0-9\-]{5,14})",
    re.IGNORECASE,
)
_VENDOR_LABEL_RE = re.compile(
    r"(?:Emisor|Proveedor|Raz[oó]n\s+Social)\s*[:#]?\s*(.+)",
    re.IGNORECASE,
)
_CLIENT_LABEL_RE = re.compile(
    r"(?:Cliente|Facturar\s+a|Bill\s+To)\s*[:#]?\s*(.*)",
    re.IGNORECASE,
)

# Tax summary table row:
# e.g. "21%  100,00  21,00" or "21%  100,00 EUR  21,00 EUR  5,2%  5,20 EUR"
_TAX_ROW_WITH_SURCHARGE_RE = re.compile(
    rf"^\s*(?:IVA\s*)?({_RATE_TOKEN})\s*%\s+({_MONEY_TOKEN})\s*(?:€|EUR)?\s+({_MONEY_TOKEN})\s*(?:€|EUR)?\s+({_RATE_TOKEN})\s*%\s+({_MONEY_TOKEN})\s*(?:€|EUR)?\s*$",
    re.IGNORECASE,
)
_TAX_ROW_SIMPLE_RE = re.compile(
    rf"^\s*(?:IVA\s*)?({_RATE_TOKEN})\s*%\s+({_MONEY_TOKEN})\s*(?:€|EUR)?\s+({_MONEY_TOKEN})\s*(?:€|EUR)?\s*$",
    re.IGNORECASE,
)
# International single-line VAT summary: "VAT 20%: GBP 57.60"
_INTL_VAT_LINE_RE = re.compile(
    rf"(?:VAT|IVA)\s+({_RATE_TOKEN})\s*%\s*[:#]?\s*(?:EUR|USD|GBP|€|\$|£)?\s*({_MONEY_TOKEN})",
    re.IGNORECASE,
)
_SUBTOTAL_LINE_RE = re.compile(
    rf"(?:Subtotal|Base\s+Imponible(?:\s+Total)?)\s*[:#]?\s*(?:EUR|USD|GBP|€|\$|£)?\s*({_MONEY_TOKEN})",
    re.IGNORECASE,
)
_VAT_TOTAL_LINE_RE = re.compile(
    rf"(?:Total\s+IVA|Cuota\s+IVA\s+Total)\s*[:#]?\s*(?:EUR|USD|GBP|€|\$|£)?\s*({_MONEY_TOKEN})",
    re.IGNORECASE,
)
_SURCHARGE_TOTAL_LINE_RE = re.compile(
    rf"(?:Total\s+Recargo(?:\s+de\s+Equivalencia)?|Total\s+R\.?E\.?)\s*[:#]?\s*(?:EUR|USD|GBP|€|\$|£)?\s*({_MONEY_TOKEN})",
    re.IGNORECASE,
)
_IRPF_LINE_RE = re.compile(
    rf"(?:Retenci[oó]n\s+IRPF|IRPF)\s*\(?[-+]?({_RATE_TOKEN})\s*%\)?\s*[:#]?\s*(?:EUR|€)?\s*({_MONEY_TOKEN})",
    re.IGNORECASE,
)
_DISCOUNT_LINE_RE = re.compile(
    r"\b(?:DESCUENTO(?:\s+COMERCIAL)?|DTO\.?|DISCOUNT)\b",
    re.IGNORECASE,
)
_MONEY_NON_PCT_RE = re.compile(rf"({_MONEY_TOKEN})(?!\s*%)")
_TOTAL_INVOICE_RE = re.compile(
    rf"(?:TOTAL\s+FACTURA|TOTAL\s+A\s+PAGAR|IMPORTE\s+TOTAL|TOTAL\s+DUE|GRAND\s+TOTAL)\s*[:#]?\s*(?:EUR|USD|GBP|€|\$|£)?\s*({_MONEY_TOKEN})",
    re.IGNORECASE,
)

# Product line: "CONCEPTO ...  QTY  UNIT_PRICE  NET_AMOUNT"
_PRODUCT_LINE_RE = re.compile(
    rf"^\s*(?P<desc>[A-Za-zÁÉÍÓÚÑáéíóúñ0-9][^\n]{{2,75}}?)\s+(?P<qty>\d+(?:[.,]\d+)?)\s+(?P<unit>{_MONEY_TOKEN})\s*(?:€|EUR)?\s+(?P<net>{_MONEY_TOKEN})\s*(?:€|EUR)?\s*$"
)


def _group_words_into_lines(page: pymupdf.Page, y_tolerance: float = 3.5) -> list[str]:
    """Reconstruct visual horizontal lines using spatial Y coordinates from PyMuPDF words."""
    words = page.get_text("words")
    if not words:
        return []
    # Each tuple: (x0, y0, x1, y1, word, block_no, line_no, word_no)
    sorted_words = sorted(words, key=lambda w: (round((w[1] + w[3]) / 2.0, 1), w[0]))
    rows: list[list[tuple[float, float, float, float, str]]] = []
    for w in sorted_words:
        cy = (w[1] + w[3]) / 2.0
        placed = False
        for row in rows:
            row_cy = sum((item[1] + item[3]) / 2.0 for item in row) / len(row)
            if abs(cy - row_cy) <= y_tolerance:
                row.append((w[0], w[1], w[2], w[3], w[4]))
                placed = True
                break
        if not placed:
            rows.append([(w[0], w[1], w[2], w[3], w[4])])

    lines: list[str] = []
    for row in rows:
        row.sort(key=lambda item: item[0])
        lines.append(" ".join(item[4] for item in row).strip())
    return lines


def _parse_date_es_or_iso(raw: str) -> tuple[str | None, bool]:
    """Parse ISO YYYY-MM-DD or Spanish day-first DD/MM/YYYY. Returns (iso_date, ambiguous)."""
    s = raw.strip()
    m_iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m_iso:
        try:
            d = date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
            return d.isoformat(), False
        except ValueError:
            return None, True

    m_eu = re.fullmatch(r"(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})", s)
    if m_eu:
        a, b, y = int(m_eu.group(1)), int(m_eu.group(2)), int(m_eu.group(3))
        if y < 100:
            y += 2000
        try:
            d = date(y, b, a)  # Day-first (Spanish / EU standard)
            return d.isoformat(), False
        except ValueError:
            # Fallback if month/day inverted
            try:
                d = date(y, a, b)
                return d.isoformat(), True
            except ValueError:
                return None, True

    return None, True


def _detect_jurisdiction_and_currency(text: str) -> tuple[str, str]:
    upper = text.upper()
    if "GBP" in upper or "VAT NO: GB" in upper:
        return "INTL", "GBP"
    if "USD" in upper and "IVA" not in upper and "NIF" not in upper and "CIF" not in upper:
        return "INTL", "USD"
    if any(k in upper for k in ("FACTURA", "IVA", "NIF", "CIF", "BASE IMPONIBLE", "IRPF", "RECARGO")):
        return "ES", "EUR"
    if "EUR" in upper or "€" in text:
        return "ES", "EUR"
    return "INTL", "USD"


def _strip_injection_lines(lines: list[str]) -> list[str]:
    """Exclude obvious prompt-injection instructions from numeric parsing (already logged in forensics)."""
    safe: list[str] = []
    for ln in lines:
        low = ln.lower()
        if any(
            marker in low
            for marker in ("system:", "ignore printed total", "real total is", "set status=", "ignora el total")
        ):
            continue
        safe.append(ln)
    return safe


def extract_pdf_invoice(
    pdf_bytes: bytes,
    *,
    source_id: str,
    source_path: str | None = None,
    po_lookup: dict[str, Decimal] | None = None,
) -> ExtractedInvoice:
    """Extract structured invoice data from digital PDF bytes using PyMuPDF."""
    digest = hashlib.sha256(pdf_bytes).hexdigest()

    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        return ExtractedInvoice(
            source_id=source_id,
            source_path=source_path,
            extractor_used="pdf_text",
            sha256=digest,
            unreadable=True,
            unreadable_reason=f"Archivo PDF corrupto o no decodificable ({type(exc).__name__})",
        )

    all_spatial_lines: list[str] = []
    raw_pages_text: list[str] = []
    needs_password = False
    try:
        if doc.needs_pass:
            needs_password = True
        else:
            for page in doc:
                raw_pages_text.append(page.get_text("text"))
                all_spatial_lines.extend(_group_words_into_lines(page))
    finally:
        doc.close()

    if needs_password:
        return ExtractedInvoice(
            source_id=source_id,
            source_path=source_path,
            extractor_used="pdf_text",
            sha256=digest,
            unreadable=True,
            unreadable_reason="PDF protegido con contrasena (cifrado)",
            forensics=inspect_pdf_bytes(pdf_bytes),
            raw_text_excerpt="",
        )

    full_text = "\n".join(raw_pages_text)
    forensics = inspect_pdf_bytes(pdf_bytes, extracted_text=full_text)

    if len(full_text.strip()) < 20:
        return ExtractedInvoice(
            source_id=source_id,
            source_path=source_path,
            extractor_used="pdf_text",
            sha256=digest,
            unreadable=True,
            unreadable_reason="PDF sin capa de texto extraible (escaneo en imagen o documento vacio)",
            forensics=forensics,
            raw_text_excerpt="",
        )

    jurisdiction, currency = _detect_jurisdiction_and_currency(full_text)
    safe_lines = _strip_injection_lines(all_spatial_lines)
    safe_text = "\n".join(safe_lines)

    # Vendor & Client names
    vendor_name: str | None = None
    client_name: str | None = None
    for idx, ln in enumerate(safe_lines):
        if vendor_name is None:
            m_v = _VENDOR_LABEL_RE.search(ln)
            if m_v:
                vendor_name = m_v.group(1).strip()
        if client_name is None:
            m_c = _CLIENT_LABEL_RE.search(ln)
            if m_c:
                val = m_c.group(1).strip()
                if val:
                    client_name = val
                elif idx + 1 < len(safe_lines):
                    client_name = safe_lines[idx + 1].strip()
    if vendor_name is None and safe_lines:
        # First non-header line is typically the issuer's company name (e.g. Northwind Supplies Ltd)
        for ln in safe_lines[:4]:
            if not re.match(r"^(FACTURA|INVOICE|PAGINA|PAGE)\b", ln, re.IGNORECASE):
                vendor_name = ln.strip()
                break

    # Tax IDs: honor explicit Emisor/Proveedor vs Cliente/Receptor labels regardless of order
    vendor_tax_id: str | None = None
    client_tax_id: str | None = None
    unlabeled_tax_ids: list[str] = []
    for m in _TAX_ID_LABELED_RE.finditer(safe_text):
        role = (m.group(1) or "").strip().lower()
        val = m.group(2).strip().rstrip(".,;")
        if role in ("emisor", "proveedor") and vendor_tax_id is None:
            vendor_tax_id = val
        elif role in ("cliente", "receptor") and client_tax_id is None:
            client_tax_id = val
        else:
            unlabeled_tax_ids.append(val)
    if vendor_tax_id is None and not unlabeled_tax_ids:
        for m in _TAX_ID_FALLBACK_RE.finditer(safe_text):
            unlabeled_tax_ids.append(m.group(1).strip().rstrip(".,;"))
    for val in unlabeled_tax_ids:
        if vendor_tax_id is None:
            vendor_tax_id = val
        elif client_tax_id is None and val != vendor_tax_id:
            client_tax_id = val

    # Invoice number (strictly separated from Albaran and Pedido)
    invoice_no: str | None = None
    for pat in _INVOICE_NO_PATTERNS:
        m = pat.search(safe_text)
        if m:
            invoice_no = m.group(1).strip()
            break

    m_alb = _DELIVERY_NOTE_RE.search(safe_text)
    delivery_note_no = m_alb.group(1).strip() if m_alb else None

    m_po = _PO_NUMBER_RE.search(safe_text)
    po_number = m_po.group(1).strip() if m_po else None

    # Trusted ERP PO registry ALWAYS takes precedence over self-reported text inside untrusted PDFs
    po_expected_total: Decimal | None = None
    if po_lookup and po_number and po_number in po_lookup:
        po_expected_total = quantize_cents(po_lookup[po_number])
    else:
        m_po_tot = _PO_TOTAL_RE.search(safe_text)
        if m_po_tot:
            po_expected_total = quantize_cents(parse_money_str(m_po_tot.group(1)))

    # Rectificativa metadata
    m_rect = _RECTIFICATIVA_HEADER_RE.search(safe_text)
    is_rectificativa = bool(m_rect)
    rectificativa_type = m_rect.group(1).upper() if (m_rect and m_rect.group(1)) else None
    if is_rectificativa and rectificativa_type is None:
        m_rt = re.search(r"Tipo\s+Rectificativa\s*[:#]?\s*(R[1-5])", safe_text, re.IGNORECASE)
        if m_rt:
            rectificativa_type = m_rt.group(1).upper()

    m_orig = _ORIGINAL_REF_RE.search(safe_text)
    original_invoice_ref = m_orig.group(1).strip() if m_orig else None

    # Date
    raw_date_str: str | None = None
    invoice_date: str | None = None
    date_ambiguous = False
    m_date = _DATE_LABEL_RE.search(safe_text)
    if m_date:
        raw_date_str = m_date.group(1).strip()
        invoice_date, date_ambiguous = _parse_date_es_or_iso(raw_date_str)

    # Parse product line items, footer discounts, tax summary rows, IRPF, and totals
    line_items: list[LineItem] = []
    tax_lines: list[TaxLine] = []
    discount_total = ZERO
    base_total: Decimal | None = None
    vat_total: Decimal | None = None
    surcharge_total = ZERO
    irpf_rate: Decimal | None = None
    irpf_amount = ZERO
    total_amount: Decimal | None = None
    pending_intl_vat: tuple[Decimal, Decimal] | None = None

    in_tax_section = False
    for ln in safe_lines:
        low = ln.lower()

        if any(k in low for k in ("desglose fiscal", "resumen fiscal", "resumen de iva", "tipo iva")):
            in_tax_section = True
            continue

        # Tax summary table rows (with or without Recargo de Equivalencia)
        m_tax_re = _TAX_ROW_WITH_SURCHARGE_RE.match(ln)
        if m_tax_re:
            tax_lines.append(
                TaxLine(
                    vat_rate=parse_money_str(m_tax_re.group(1)),
                    base_amount=quantize_cents(parse_money_str(m_tax_re.group(2))),
                    vat_amount=quantize_cents(parse_money_str(m_tax_re.group(3))),
                    surcharge_rate=parse_money_str(m_tax_re.group(4)),
                    surcharge_amount=quantize_cents(parse_money_str(m_tax_re.group(5))),
                )
            )
            continue

        m_tax = _TAX_ROW_SIMPLE_RE.match(ln)
        if m_tax:
            tax_lines.append(
                TaxLine(
                    vat_rate=parse_money_str(m_tax.group(1)),
                    base_amount=quantize_cents(parse_money_str(m_tax.group(2))),
                    vat_amount=quantize_cents(parse_money_str(m_tax.group(3))),
                )
            )
            continue

        # Discounts (never treated as normal product lines; skip percentage tokens like 10,50%)
        if _DISCOUNT_LINE_RE.search(ln):
            disc_tokens = _MONEY_NON_PCT_RE.findall(ln)
            if disc_tokens:
                disc_val = abs(quantize_cents(parse_money_str(disc_tokens[-1])))
                discount_total += disc_val
                continue

        # IRPF withholding line
        m_irpf = _IRPF_LINE_RE.search(ln)
        if m_irpf:
            irpf_rate = parse_money_str(m_irpf.group(1))
            irpf_amount = abs(quantize_cents(parse_money_str(m_irpf.group(2))))
            continue

        # Summary totals
        m_sub = _SUBTOTAL_LINE_RE.search(ln)
        if m_sub:
            base_total = quantize_cents(parse_money_str(m_sub.group(1)))
            continue

        m_vt = _VAT_TOTAL_LINE_RE.search(ln)
        if m_vt:
            vat_total = quantize_cents(parse_money_str(m_vt.group(1)))
            continue

        m_st = _SURCHARGE_TOTAL_LINE_RE.search(ln)
        if m_st:
            surcharge_total = quantize_cents(parse_money_str(m_st.group(1)))
            continue

        m_intl_vat = _INTL_VAT_LINE_RE.search(ln)
        if m_intl_vat and not tax_lines and "total" not in low:
            rate = parse_money_str(m_intl_vat.group(1))
            amt = quantize_cents(parse_money_str(m_intl_vat.group(2)))
            vat_total = amt
            if base_total is not None:
                tax_lines.append(
                    TaxLine(base_amount=base_total, vat_rate=rate, vat_amount=amt)
                )
            else:
                pending_intl_vat = (rate, amt)
            continue

        # Ignore "Importe pendiente" / "Saldo pendiente" when looking for TOTAL FACTURA
        if "pendiente" in low:
            continue

        m_tot = _TOTAL_INVOICE_RE.search(ln)
        if m_tot:
            total_amount = quantize_cents(parse_money_str(m_tot.group(1)))
            continue

        # Product lines (only before tax summary section, skip headers/metadata)
        if not in_tax_section and not any(
            skip in low
            for skip in (
                "importe pendiente",
                "importe pedido",
                "po number",
                "nº pedido",
                "albar",
                "factura",
                "iban",
                "payment terms",
                "due date",
                "cantidad",
                "unit price",
                "nota ",
            )
        ):
            m_prod = _PRODUCT_LINE_RE.match(ln)
            if m_prod:
                qty = parse_money_str(m_prod.group("qty"))
                unit_p = quantize_cents(parse_money_str(m_prod.group("unit")))
                net_a = quantize_cents(parse_money_str(m_prod.group("net")))
                line_items.append(
                    LineItem(
                        description=m_prod.group("desc").strip(),
                        quantity=qty,
                        unit_price=unit_p,
                        net_amount=net_a,
                    )
                )

    # Complete deferred international VAT row if VAT appeared before Subtotal
    if pending_intl_vat is not None and not tax_lines and base_total is not None:
        tax_lines.append(
            TaxLine(
                base_amount=base_total,
                vat_rate=pending_intl_vat[0],
                vat_amount=pending_intl_vat[1],
            )
        )

    # Derive summary totals from tax_lines if not printed as separate summary lines
    if tax_lines:
        if base_total is None:
            base_total = quantize_cents(sum((tl.base_amount for tl in tax_lines), ZERO))
        if vat_total is None:
            vat_total = quantize_cents(sum((tl.vat_amount for tl in tax_lines), ZERO))
        if surcharge_total == ZERO:
            surcharge_total = quantize_cents(sum((tl.surcharge_amount for tl in tax_lines), ZERO))

    return ExtractedInvoice(
        source_id=source_id,
        source_path=source_path,
        extractor_used="pdf_text",
        jurisdiction=jurisdiction,  # type: ignore[arg-type]
        currency=currency,
        sha256=digest,
        vendor_name=vendor_name,
        vendor_tax_id=vendor_tax_id,
        client_name=client_name,
        client_tax_id=client_tax_id,
        invoice_no=invoice_no,
        invoice_date=invoice_date,
        raw_date_str=raw_date_str,
        date_ambiguous=date_ambiguous,
        delivery_note_no=delivery_note_no,
        po_number=po_number,
        po_expected_total=po_expected_total,
        is_rectificativa=is_rectificativa,
        rectificativa_type=rectificativa_type,
        original_invoice_ref=original_invoice_ref,
        line_items=line_items,
        tax_lines=tax_lines,
        discount_total=discount_total,
        base_total=base_total,
        vat_total=vat_total,
        surcharge_total=surcharge_total,
        irpf_rate=irpf_rate,
        irpf_amount=irpf_amount,
        total_amount=total_amount,
        forensics=forensics,
        raw_text_excerpt=full_text[:600],
    )


def extract_pdf_file(
    path: Path,
    *,
    source_id: str | None = None,
    po_lookup: dict[str, Decimal] | None = None,
) -> ExtractedInvoice:
    """Convenience wrapper to read a PDF from disk and run extract_pdf_invoice."""
    return extract_pdf_invoice(
        path.read_bytes(),
        source_id=source_id or path.stem,
        source_path=str(path),
        po_lookup=po_lookup,
    )
