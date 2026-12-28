"""Strict Decimal monetary primitives.

By construction, raw Python floats are rejected with TypeError inside the
accounting core to prevent IEEE-754 boundary bugs (e.g. 1000.0 * 1.001 ==
1000.9999999999999).
"""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal("0.01")
ZERO = Decimal("0.00")

_CURRENCY_CLEAN_RE = re.compile(r"[€$£\s]|EUR|USD|GBP|RM|MYR", re.IGNORECASE)


def to_decimal(value: Decimal | int | str) -> Decimal:
    """Convert an exact value (Decimal, int, or European/US numeric string) to Decimal.

    Raises:
        TypeError: if ``value`` is a ``float`` or ``bool`` (forbidden in accounting core).
        ValueError: if ``value`` cannot be parsed as a valid finite number.
    """
    if isinstance(value, bool):
        raise TypeError("Booleans are not valid monetary values.")
    if isinstance(value, float):
        raise TypeError(
            f"Raw float ({value!r}) is forbidden in the accounting core; "
            "pass Decimal, int, or str instead."
        )
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"Non-finite Decimal is not allowed: {value!r}")
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        return parse_money_str(value)
    raise TypeError(f"Unsupported monetary input type: {type(value).__name__}")


def parse_money_str(raw: str) -> Decimal:
    """Parse European ('1.234,56 €', '-50,00', '(12,50)') or US ('$ 1,234.56') strings."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Empty monetary string.")

    negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        negative = True
        cleaned = cleaned[1:-1].strip()

    cleaned = _CURRENCY_CLEAN_RE.sub("", cleaned)
    cleaned = cleaned.replace("\u00a0", "").replace("'", "")

    if cleaned.startswith("-"):
        negative = True
        cleaned = cleaned[1:]
    elif cleaned.startswith("+"):
        cleaned = cleaned[1:]

    if not cleaned:
        raise ValueError(f"Invalid monetary string: {raw!r}")

    has_comma = "," in cleaned
    has_dot = "." in cleaned

    if has_comma and has_dot:
        # Whichever separator appears last is the decimal separator.
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif has_comma:
        # European decimal comma (e.g. '112,32', '5,2', '1000,500') vs US thousands ('1,000', '12,000')
        parts = cleaned.split(",")
        if len(parts) == 2 and len(parts[1]) == 3 and 1 <= len(parts[0]) <= 3 and parts[0] != "0":
            # Standard US thousands grouping e.g. '1,200' or '12,500'
            cleaned = "".join(parts)
        elif len(parts) == 2 and len(parts[1]) in (1, 2, 3, 4):
            cleaned = f"{parts[0]}.{parts[1]}"
        else:
            # Multiple commas -> thousands separators
            cleaned = "".join(parts)
    elif has_dot:
        parts = cleaned.split(".")
        if len(parts) > 2:
            # Multiple dots -> European thousands separators e.g. '1.000.000'
            cleaned = "".join(parts)

    try:
        dec = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"Cannot parse monetary string {raw!r} (normalized: {cleaned!r})") from exc

    if not dec.is_finite():
        raise ValueError(f"Non-finite monetary value: {raw!r}")

    return -dec if negative else dec


def quantize_cents(value: Decimal | int | str) -> Decimal:
    """Round strictly using accounting ROUND_HALF_UP to 2 decimal places."""
    return to_decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def pct_of(base: Decimal | int | str, rate_percent: Decimal | int | str) -> Decimal:
    """Compute exact percentage of base rounded to cents (e.g. pct_of('100', '21') == Decimal('21.00'))."""
    b = to_decimal(base)
    r = to_decimal(rate_percent)
    return quantize_cents(b * r / Decimal("100"))


def within_tolerance(
    actual: Decimal | int | str,
    expected: Decimal | int | str,
    tolerance: Decimal | int | str,
) -> bool:
    """Return True iff abs(actual - expected) <= tolerance using exact Decimal math."""
    return abs(to_decimal(actual) - to_decimal(expected)) <= to_decimal(tolerance)
