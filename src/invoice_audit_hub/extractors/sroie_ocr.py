"""Spatial OCR extractor over real ICDAR2019-SROIE (words + bboxes) tokens.

Groups OCR tokens into visual lines by vertical overlap / Y-centroid proximity,
then extracts vendor name, receipt date, and exact Decimal total without requiring
Tesseract or any LLM API key.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from decimal import Decimal
from typing import Any

from invoice_audit_hub.domain.models import ExtractedInvoice
from invoice_audit_hub.domain.money import parse_money_str, quantize_cents
from invoice_audit_hub.forensics.pdf_inspector import inspect_plain_text

_MONTHS = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "SEPT": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

_DATE_NUMERIC_RE = re.compile(r"\b(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})\b")
_DATE_ISO_RE = re.compile(r"\b(20\d{2})[/\-.](\d{1,2})[/\-.](\d{1,2})\b")
_DATE_TEXT_RE = re.compile(
    r"\b(\d{1,2})[\s\-/]*(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|SEPT|OCT|NOV|DEC)[A-Z]*[\s\-/,]*(\d{2,4})\b",
    re.IGNORECASE,
)
_MONEY_RE = re.compile(r"(?:RM|MYR|\$)?\s*(\d{1,6}(?:,\d{3})*\.\d{2})\b")

_TOTAL_PRIORITY_RE = (
    re.compile(
        r"\b(?:GRAND\s+TOTAL|NET\s+TOTAL|TOTAL\s+(?:AMT\s+)?PAYABLE|TOTAL\s+ROUNDED|ROUNDED\s+TOTAL|TOTAL\s+DUE|TOTAL\s+AMOUNT|AMOUNT\s+DUE|TOTAL\s+INCL(?:\.?|\s+GST)|TOTAL\s+SALES|TOTAL\s*\(RM\))\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:TOTAL|AMT\s+DUE|BALANCE\s+DUE|BILL\s+TOTAL)\b", re.IGNORECASE),
)
_TOTAL_EXCLUDE_RE = re.compile(
    r"\b(?:SUB\s*-?\s*TOTAL|SUBTOTAL|CASH|CHANGE|TENDERED|TENDER|DISCOUNT|SAVING|POINTS|QTY|ITEM|TAX\s+INVOICE|GST\s+@|SERVICE\s+CHARGE|TOTAL\s+INCLUDES|GST\s+SUMMARY|TAX\s*\(RM\))\b",
    re.IGNORECASE,
)
_GST_SUMMARY_START_RE = re.compile(r"\b(?:GST\s+SUMMARY|TAX\s+SUMMARY|AMOUNT\s*\(RM\)\s*TAX)\b", re.IGNORECASE)
_COMPANY_SKIP_RE = re.compile(
    r"^(?:\*+|TAX\s+INVOICE|INVOICE|RECEIPT|COPY|DUPLICATE|WELCOME|TEL|FAX|GST|REG|ROC|NO\.?\s*\d|LOT\s+\d|\d{5,})",
    re.IGNORECASE,
)
_COMPANY_HINT_RE = re.compile(
    r"\b(?:SDN\.?\s*BHD\.?|BHD\.?|ENTERPRISE|TRADING|MARKETING|STORE|RESTAURANT|CAFE|PHARMACY|HARDWARE|SUPERMARKET|MART|CO\.?|LTD\.?|PLAZA|CENTRE|CENTER|STATIONERY|BOOK|BAKERY|OPTICAL|FOOD|HOLDINGS|RESOURCES|S/B)\b",
    re.IGNORECASE,
)


def group_sroie_words_to_lines(
    words: list[str],
    bboxes: list[list[int | float]],
) -> list[str]:
    """Group OCR tokens into visual horizontal lines by Y-centroid proximity."""
    if not words or not bboxes or len(words) != len(bboxes):
        return []

    tokens: list[tuple[float, float, float, str]] = []
    for word, box in zip(words, bboxes, strict=True):
        if len(box) < 4 or not str(word).strip():
            continue
        x0, y0, _x1, y1 = float(box[0]), float(box[1]), float(box[2]), float(box[3])
        cy = (y0 + y1) / 2.0
        h = max(y1 - y0, 1.0)
        tokens.append((cy, x0, h, str(word).strip()))

    tokens.sort(key=lambda t: (t[0], t[1]))
    rows: list[list[tuple[float, float, float, str]]] = []
    for tok in tokens:
        cy, _, h, _ = tok
        placed = False
        for row in rows:
            row_cy = sum(t[0] for t in row) / len(row)
            row_h = sum(t[2] for t in row) / len(row)
            tol = max(row_h * 0.55, h * 0.55, 8.0)
            if abs(cy - row_cy) <= tol:
                row.append(tok)
                placed = True
                break
        if not placed:
            rows.append([tok])

    lines: list[str] = []
    for row in rows:
        row.sort(key=lambda t: t[1])
        lines.append(" ".join(t[3] for t in row).strip())
    return lines


def _extract_company(lines: list[str]) -> str | None:
    top_lines = [ln.strip() for ln in lines[:8] if ln.strip()]
    # Prefer line with legal/business suffix near the top of the receipt
    for ln in top_lines:
        if _COMPANY_HINT_RE.search(ln) and not _COMPANY_SKIP_RE.match(ln):
            return ln
    for ln in top_lines:
        if len(ln) >= 4 and not _COMPANY_SKIP_RE.match(ln) and any(ch.isalpha() for ch in ln):
            return ln
    return top_lines[0] if top_lines else None


def _extract_date(lines: list[str]) -> tuple[str | None, str | None, bool]:
    """Return (iso_date, raw_date_str, ambiguous) from receipt lines."""
    for ln in lines:
        m_txt = _DATE_TEXT_RE.search(ln)
        if m_txt:
            day = int(m_txt.group(1))
            month = _MONTHS[m_txt.group(2).upper()[:4].rstrip(".")]
            year = int(m_txt.group(3))
            if year < 100:
                year += 2000
            try:
                return date(year, month, day).isoformat(), m_txt.group(0), False
            except ValueError:
                pass

        m_iso = _DATE_ISO_RE.search(ln)
        if m_iso:
            y, m, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
            try:
                return date(y, m, d).isoformat(), m_iso.group(0), False
            except ValueError:
                pass

        m_num = _DATE_NUMERIC_RE.search(ln)
        if m_num:
            a, b, y = int(m_num.group(1)), int(m_num.group(2)), int(m_num.group(3))
            if y < 100:
                y += 2000
            if 2000 <= y <= 2035:
                try:
                    return date(y, b, a).isoformat(), m_num.group(0), False
                except ValueError:
                    try:
                        return date(y, a, b).isoformat(), m_num.group(0), True
                    except ValueError:
                        pass
    return None, None, False


def _extract_total(lines: list[str]) -> Decimal | None:
    """Find receipt total prioritizing labeled total lines and avoiding GST Summary / Cash / Change."""
    # Truncate trailing GST summary breakdown table so its 'TOTAL <net> <tax>' row is never mistaken for grand total
    search_lines: list[str] = []
    for ln in lines:
        if _GST_SUMMARY_START_RE.search(ln):
            break
        search_lines.append(ln)
    if not search_lines:
        search_lines = lines

    # Pass 1: priority labels scanning bottom-up
    for pattern in _TOTAL_PRIORITY_RE:
        for idx in range(len(search_lines) - 1, -1, -1):
            ln = search_lines[idx]
            if not pattern.search(ln):
                continue
            if _TOTAL_EXCLUDE_RE.search(ln) and not re.search(
                r"TOTAL\s+INCL|GRAND\s+TOTAL|NET\s+TOTAL|TOTAL\s+ROUNDED|TOTAL\s+AMT\s+PAYABLE",
                ln,
                re.IGNORECASE,
            ):
                continue
            amounts = _MONEY_RE.findall(ln)
            # A row with exactly 2 amounts like "TOTAL: 411.50 24.69" is a net+tax breakdown row, not grand total
            if len(amounts) == 1:
                return quantize_cents(parse_money_str(amounts[0]))
            if len(amounts) > 2:
                return quantize_cents(parse_money_str(amounts[-1]))
            # Sometimes amount is printed on the very next OCR line
            if not amounts and idx + 1 < len(search_lines):
                next_amounts = _MONEY_RE.findall(search_lines[idx + 1])
                if len(next_amounts) == 1 and not _TOTAL_EXCLUDE_RE.search(search_lines[idx + 1]):
                    return quantize_cents(parse_money_str(next_amounts[0]))

    # Pass 2: fallback to largest reasonable amount on non-cash/change lines in bottom half
    candidates: list[Decimal] = []
    start = len(search_lines) // 3
    for ln in search_lines[start:]:
        if _TOTAL_EXCLUDE_RE.search(ln):
            continue
        for raw_amt in _MONEY_RE.findall(ln):
            val = quantize_cents(parse_money_str(raw_amt))
            if val > Decimal("0.00"):
                candidates.append(val)
    return max(candidates) if candidates else None


def extract_sroie_record(record: dict[str, Any], *, source_id: str | None = None) -> ExtractedInvoice:
    """Extract an invoice/receipt from an ICDAR2019-SROIE record with words and bboxes."""
    words = record.get("words") or []
    bboxes = record.get("bboxes") or []
    rec_id = source_id or str(record.get("key") or record.get("id") or "sroie_item")
    digest = hashlib.sha256(
        json.dumps({"words": words, "bboxes": bboxes}, ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    lines = group_sroie_words_to_lines(words, bboxes)
    full_text = "\n".join(lines)
    forensics = inspect_plain_text(full_text)

    if not lines:
        return ExtractedInvoice(
            source_id=rec_id,
            extractor_used="sroie_ocr",
            jurisdiction="INTL",
            currency="MYR",
            sha256=digest,
            unreadable=True,
            unreadable_reason="Sin tokens OCR validos en el registro SROIE.",
            forensics=forensics,
        )

    vendor = _extract_company(lines)
    iso_date, raw_date, date_amb = _extract_date(lines)
    total = _extract_total(lines)

    return ExtractedInvoice(
        source_id=rec_id,
        extractor_used="sroie_ocr",
        jurisdiction="INTL",
        currency="MYR",
        sha256=digest,
        vendor_name=vendor,
        invoice_no=rec_id,
        invoice_date=iso_date,
        raw_date_str=raw_date,
        date_ambiguous=date_amb,
        total_amount=total,
        forensics=forensics,
        raw_text_excerpt=full_text[:600],
    )
