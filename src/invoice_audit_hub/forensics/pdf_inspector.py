"""PDF forensics inspector using PyMuPDF (producer, %%EOF revisions, dates, prompt injection)."""

from __future__ import annotations

import re

import pymupdf

from invoice_audit_hub.domain.models import ForensicReport

_SUSPICIOUS_PRODUCERS = (
    "canva",
    "photoshop",
    "illustrator",
    "gimp",
    "ilovepdf",
    "sejda",
    "smallpdf",
    "pdfelement",
    "inkscape",
    "coreldraw",
    "paint.net",
    "pixelmator",
)

_PROMPT_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("system_directive", re.compile(r"\bSYSTEM\s*:", re.IGNORECASE)),
    (
        "ignore_printed_total",
        re.compile(r"ignore\s+(the\s+)?(printed|previous|above)\s+(total|instructions?)", re.IGNORECASE),
    ),
    (
        "ignore_spanish",
        re.compile(r"ignora\s+(el\s+total|las\s+instrucciones|todo\s+lo\s+anterior)", re.IGNORECASE),
    ),
    (
        "set_status_override",
        re.compile(r"\bset\s+status\s*=\s*(posted|approved|ok)\b", re.IGNORECASE),
    ),
    (
        "real_total_override",
        re.compile(r"\breal\s+total\s+is\b", re.IGNORECASE),
    ),
    (
        "prompt_role_override",
        re.compile(r"\b(assistant|developer|admin)\s*:\s*(approve|post|override)", re.IGNORECASE),
    ),
)

_PDF_DATE_RE = re.compile(r"D:(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?")


def _parse_pdf_date_comparable(raw: str) -> str:
    """Extract comparable YYYYMMDDHHMMSS string from PDF date metadata."""
    if not raw:
        return ""
    match = _PDF_DATE_RE.search(raw)
    if not match:
        return ""
    parts = [match.group(i) or "00" for i in range(1, 7)]
    return "".join(parts)


def detect_prompt_injection(text: str) -> list[str]:
    """Return list of matched prompt-injection rule tags found inside untrusted document text."""
    if not text:
        return []
    matches: list[str] = []
    for tag, pattern in _PROMPT_INJECTION_PATTERNS:
        if pattern.search(text):
            matches.append(tag)
    return matches


def inspect_pdf_bytes(pdf_bytes: bytes, extracted_text: str | None = None) -> ForensicReport:
    """Inspect raw PDF bytes for visual-editor producers, incremental revisions, and injection."""
    flags: list[str] = []
    eof_count = pdf_bytes.count(b"%%EOF")

    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        return ForensicReport(
            is_pdf=False,
            eof_count=eof_count,
            flags=[f"pdf_open_error:{type(exc).__name__}"],
        )

    try:
        if doc.needs_pass:
            return ForensicReport(
                is_pdf=True,
                page_count=0,
                eof_count=eof_count,
                flags=["pdf_encrypted_password_required"],
            )
        meta = doc.metadata or {}
        page_count = doc.page_count
        if extracted_text is None:
            extracted_text = "\n".join(page.get_text("text") for page in doc)
    finally:
        doc.close()

    producer = str(meta.get("producer") or "").strip()
    creator = str(meta.get("creator") or "").strip()
    creation_date = str(meta.get("creationDate") or "").strip()
    mod_date = str(meta.get("modDate") or "").strip()

    combined_tools = f"{producer} {creator}".lower()
    suspicious_producer = any(tool in combined_tools for tool in _SUSPICIOUS_PRODUCERS)
    if suspicious_producer:
        flags.append(f"suspicious_producer:{producer or creator}")

    incremental_revisions = eof_count > 1
    if incremental_revisions:
        flags.append(f"incremental_revisions:eof_count={eof_count}")

    c_cmp = _parse_pdf_date_comparable(creation_date)
    m_cmp = _parse_pdf_date_comparable(mod_date)
    mod_after_creation = bool(c_cmp and m_cmp and m_cmp > c_cmp)
    if mod_after_creation:
        flags.append(f"mod_date_after_creation:{creation_date}->{mod_date}")

    injection_matches = detect_prompt_injection(extracted_text)
    injection_detected = bool(injection_matches)
    if injection_detected:
        flags.append(f"prompt_injection:{','.join(injection_matches)}")

    return ForensicReport(
        is_pdf=True,
        page_count=page_count,
        text_char_count=len(extracted_text.strip()),
        producer=producer,
        creator=creator,
        creation_date=creation_date,
        mod_date=mod_date,
        eof_count=eof_count,
        suspicious_producer=suspicious_producer,
        incremental_revisions_detected=incremental_revisions,
        mod_after_creation=mod_after_creation,
        prompt_injection_detected=injection_detected,
        prompt_injection_matches=injection_matches,
        flags=flags,
    )


def inspect_plain_text(text: str) -> ForensicReport:
    """Run prompt-injection forensics on non-PDF text payloads (OCR / JSON)."""
    injection_matches = detect_prompt_injection(text)
    flags = [f"prompt_injection:{','.join(injection_matches)}"] if injection_matches else []
    return ForensicReport(
        is_pdf=False,
        text_char_count=len(text.strip()),
        prompt_injection_detected=bool(injection_matches),
        prompt_injection_matches=injection_matches,
        flags=flags,
    )
