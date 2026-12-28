"""Reproducible downloader for verified public invoice/receipt datasets (zero API keys).

Downloads lightweight JSON/PDF caches into data/cache/:
1. katanaml-org/invoices-donut-data-v1 (MIT, test split, 26 invoices)
2. jsdnrs/ICDAR2019-SROIE (CC-BY-4.0, test split, 50 real OCR receipts: words + bboxes + entities)
3. Ethos6/free-ocr-api (MIT, examples/samples/invoice.pdf)

Also supports --refresh-fixtures to write a compact offline micro-sample into tests/fixtures/.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

import requests

ROOT_DIR = Path(__file__).resolve().parents[1]
CACHE_DIR = ROOT_DIR / "data" / "cache"
FIXTURES_DIR = ROOT_DIR / "tests" / "fixtures"

KATANAML_URL = (
    "https://datasets-server.huggingface.co/rows"
    "?dataset=katanaml-org/invoices-donut-data-v1&config=default&split=test&offset=0&length=26"
)
SROIE_URL = (
    "https://datasets-server.huggingface.co/rows"
    "?dataset=jsdnrs/ICDAR2019-SROIE&config=default&split=test&offset=0&length=50"
)
FREE_OCR_PDF_URL = (
    "https://raw.githubusercontent.com/Ethos6/free-ocr-api/main/examples/samples/invoice.pdf"
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fetch_katanaml_test(dest: Path, *, force: bool = False) -> list[dict[str, Any]]:
    if dest.exists() and not force:
        return json.loads(dest.read_text(encoding="utf-8"))

    resp = requests.get(KATANAML_URL, timeout=45)
    resp.raise_for_status()
    raw = resp.json()

    records: list[dict[str, Any]] = []
    for row_obj in raw.get("rows", []):
        row_idx = row_obj.get("row_idx")
        gt_raw = row_obj.get("row", {}).get("ground_truth", "{}")
        gt_parsed = json.loads(gt_raw) if isinstance(gt_raw, str) else gt_raw
        records.append(
            {
                "id": f"katanaml_test_{row_idx:03d}",
                "row_idx": row_idx,
                "gt_parse": gt_parsed.get("gt_parse", gt_parsed),
            }
        )

    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
    return records


def fetch_sroie_test(dest: Path, *, force: bool = False) -> list[dict[str, Any]]:
    if dest.exists() and not force:
        return json.loads(dest.read_text(encoding="utf-8"))

    resp = requests.get(SROIE_URL, timeout=60)
    resp.raise_for_status()
    raw = resp.json()

    records: list[dict[str, Any]] = []
    for row_obj in raw.get("rows", []):
        row_idx = row_obj.get("row_idx")
        row = row_obj.get("row", {})
        records.append(
            {
                "id": f"sroie_test_{row_idx:03d}",
                "key": row.get("key") or f"sroie_test_{row_idx:03d}",
                "row_idx": row_idx,
                "entities": row.get("entities") or {},
                "words": row.get("words") or [],
                "bboxes": row.get("bboxes") or [],
            }
        )

    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
    return records


def fetch_free_ocr_pdf(dest: Path, *, force: bool = False) -> bytes:
    if dest.exists() and not force:
        return dest.read_bytes()

    resp = requests.get(FREE_OCR_PDF_URL, timeout=30)
    resp.raise_for_status()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(resp.content)
    return resp.content


def write_offline_fixtures(
    katanaml_records: list[dict[str, Any]],
    sroie_records: list[dict[str, Any]],
    free_ocr_pdf: bytes,
) -> None:
    """Save compact real micro-sample (5 katanaml + 5 SROIE + invoice.pdf) for offline pytest."""
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    (FIXTURES_DIR / "katanaml_sample_5.json").write_text(
        json.dumps(katanaml_records[:5], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (FIXTURES_DIR / "sroie_sample_5.json").write_text(
        json.dumps(sroie_records[:5], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (FIXTURES_DIR / "free_ocr_invoice.pdf").write_bytes(free_ocr_pdf)


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch verified public invoice datasets.")
    parser.add_argument("--force", action="store_true", help="Re-download even if cached.")
    parser.add_argument(
        "--refresh-fixtures",
        action="store_true",
        help="Update offline micro-sample inside tests/fixtures/.",
    )
    args = parser.parse_args()

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    katanaml_path = CACHE_DIR / "katanaml_test_26.json"
    sroie_path = CACHE_DIR / "sroie_test_50.json"
    pdf_path = CACHE_DIR / "free_ocr_invoice.pdf"

    print("[1/3] Descargando katanaml-org/invoices-donut-data-v1 (MIT, test=26)...")
    katanaml = fetch_katanaml_test(katanaml_path, force=args.force)

    print("[2/3] Descargando jsdnrs/ICDAR2019-SROIE (CC-BY-4.0, test=50 words+bboxes)...")
    sroie = fetch_sroie_test(sroie_path, force=args.force)

    print("[3/3] Descargando Ethos6/free-ocr-api invoice.pdf (MIT)...")
    pdf_bytes = fetch_free_ocr_pdf(pdf_path, force=args.force)

    manifest = {
        "datasets": [
            {
                "name": "katanaml-org/invoices-donut-data-v1",
                "license": "MIT",
                "split": "test",
                "records": len(katanaml),
                "file": str(katanaml_path.relative_to(ROOT_DIR)),
                "sha256": _sha256_bytes(katanaml_path.read_bytes()),
                "source_url": KATANAML_URL,
            },
            {
                "name": "jsdnrs/ICDAR2019-SROIE",
                "license": "CC-BY-4.0",
                "split": "test[:50]",
                "records": len(sroie),
                "file": str(sroie_path.relative_to(ROOT_DIR)),
                "sha256": _sha256_bytes(sroie_path.read_bytes()),
                "source_url": SROIE_URL,
            },
            {
                "name": "Ethos6/free-ocr-api/examples/samples/invoice.pdf",
                "license": "MIT",
                "records": 1,
                "file": str(pdf_path.relative_to(ROOT_DIR)),
                "sha256": _sha256_bytes(pdf_bytes),
                "source_url": FREE_OCR_PDF_URL,
            },
        ]
    }
    (CACHE_DIR / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    if args.refresh_fixtures or not (FIXTURES_DIR / "sroie_sample_5.json").exists():
        write_offline_fixtures(katanaml, sroie, pdf_bytes)
        print("Micro-muestra offline actualizada en tests/fixtures/ (11 casos reales).")

    print(
        f"Listo: katanaml={len(katanaml)} | sroie={len(sroie)} | "
        f"free_ocr_invoice.pdf={len(pdf_bytes)} bytes."
    )


if __name__ == "__main__":
    main()
