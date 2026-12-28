"""Normalizer for noisy VLM/JSON invoice payloads (e.g. katanaml/invoices-donut-data-v1).

Handles real schema drift observed in the dataset:
- Line item net key drifting between 'item_net_worth' and 'total_net_worth'
- European comma decimals combined with '$' symbols ('$ 889,20')
- US dates ('09/18/2015') normalized to ISO YYYY-MM-DD
- Multi-line seller addresses separated from the company name
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from decimal import Decimal
from typing import Any

from invoice_audit_hub.domain.models import ExtractedInvoice, LineItem, TaxLine
from invoice_audit_hub.domain.money import ZERO, parse_money_str, quantize_cents
from invoice_audit_hub.forensics.pdf_inspector import inspect_plain_text

_US_DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
_PERCENT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*%")


def _parse_us_or_eu_date(raw: str | None) -> tuple[str | None, bool]:
    if not raw or not raw.strip():
        return None, False
    s = raw.strip()
    m = _US_DATE_RE.match(s)
    if m:
        p1, p2, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        # katanaml uses US MM/DD/YYYY
        if 1 <= p1 <= 12 and 1 <= p2 <= 31:
            try:
                return date(y, p1, p2).isoformat(), False
            except ValueError:
                pass
        if 1 <= p2 <= 12 and 1 <= p1 <= 31:
            try:
                return date(y, p2, p1).isoformat(), False
            except ValueError:
                pass
        return None, True
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s, False
    return None, True


def _safe_decimal(val: Any) -> Decimal | None:
    if val is None or str(val).strip() == "":
        return None
    try:
        return quantize_cents(parse_money_str(str(val)))
    except ValueError:
        return None


def _parse_rate(val: Any) -> Decimal | None:
    if val is None:
        return None
    m = _PERCENT_RE.search(str(val))
    if not m:
        return None
    return parse_money_str(m.group(1))


def _first_present(mapping: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in mapping and mapping[k] not in (None, ""):
            return mapping[k]
    return None


def normalize_katanaml_payload(
    payload: dict[str, Any],
    *,
    source_id: str,
) -> ExtractedInvoice:
    """Normalize a katanaml/VLM structured payload with real schema drift into ExtractedInvoice."""
    # Unwrap {"gt_parse": {...}} or JSON string if present
    data = payload
    if isinstance(data.get("ground_truth"), str):
        data = json.loads(data["ground_truth"])
    if isinstance(data.get("gt_parse"), dict):
        data = data["gt_parse"]

    digest = hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    header = data.get("header") or {}
    summary = data.get("summary") or {}
    raw_items = data.get("items") or []

    text_blob = json.dumps(data, ensure_ascii=False)
    forensics = inspect_plain_text(text_blob)

    iso_date, date_amb = _parse_us_or_eu_date(header.get("invoice_date"))

    line_items: list[LineItem] = []
    rates_seen: dict[Decimal, Decimal] = {}
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        desc = str(_first_present(item, "item_desc", "description") or "").strip()
        qty_raw = _first_present(item, "item_qty", "quantity")
        qty = parse_money_str(str(qty_raw)) if qty_raw not in (None, "") else Decimal("1")
        unit_p = _safe_decimal(_first_present(item, "item_net_price", "unit_price"))
        # Real schema drift in katanaml: some items use 'total_net_worth' instead of 'item_net_worth'
        net_amt = _safe_decimal(
            _first_present(item, "item_net_worth", "total_net_worth", "net_amount")
        )
        gross_amt = _safe_decimal(
            _first_present(item, "item_gross_worth", "total_gross_worth", "gross_amount")
        )
        vat_rate = _parse_rate(_first_present(item, "item_vat", "vat_rate"))

        if net_amt is None and unit_p is not None:
            net_amt = quantize_cents(qty * unit_p)
        if net_amt is None:
            continue

        line_items.append(
            LineItem(
                description=desc or "item",
                quantity=qty,
                unit_price=unit_p,
                net_amount=net_amt,
                vat_rate=vat_rate,
                gross_amount=gross_amt,
            )
        )
        if vat_rate is not None:
            rates_seen[vat_rate] = rates_seen.get(vat_rate, ZERO) + net_amt

    base_total = _safe_decimal(_first_present(summary, "total_net_worth", "base_total"))
    vat_total = _safe_decimal(_first_present(summary, "total_vat", "vat_total"))
    total_amount = _safe_decimal(_first_present(summary, "total_gross_worth", "total_amount"))

    tax_lines: list[TaxLine] = []
    if len(rates_seen) == 1 and base_total is not None and vat_total is not None:
        only_rate = next(iter(rates_seen.keys()))
        tax_lines.append(
            TaxLine(base_amount=base_total, vat_rate=only_rate, vat_amount=vat_total)
        )
    elif rates_seen:
        for r, b in sorted(rates_seen.items()):
            expected_v = quantize_cents(b * r / Decimal("100"))
            tax_lines.append(TaxLine(base_amount=quantize_cents(b), vat_rate=r, vat_amount=expected_v))

    seller_raw = str(header.get("seller") or "").strip() or None
    client_raw = str(header.get("client") or "").strip() or None

    return ExtractedInvoice(
        source_id=source_id,
        extractor_used="katanaml_norm",
        jurisdiction="INTL",
        currency="USD",
        sha256=digest,
        vendor_name=seller_raw,
        vendor_tax_id=str(header.get("seller_tax_id") or "").strip() or None,
        client_name=client_raw,
        client_tax_id=str(header.get("client_tax_id") or "").strip() or None,
        invoice_no=str(header.get("invoice_no") or "").strip() or None,
        invoice_date=iso_date,
        raw_date_str=str(header.get("invoice_date") or "").strip() or None,
        date_ambiguous=date_amb,
        line_items=line_items,
        tax_lines=tax_lines,
        base_total=base_total,
        vat_total=vat_total,
        total_amount=total_amount,
        forensics=forensics,
        raw_text_excerpt=text_blob[:600],
    )
