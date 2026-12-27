"""Loads the synthetic ERP extract. Column names follow Oracle Fusion Payables / Purchasing exports
(AP_INVOICES_ALL, PO_LINES_ALL, RCV_TRANSACTIONS, POZ_SUPPLIERS) so the shapes are familiar; the data is made up."""

from __future__ import annotations

import csv
import json
import os
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

DATA = Path(os.getenv("DESK_DATA", Path(__file__).resolve().parents[1] / "data"))


def _rows(base: Path, name: str) -> list[dict]:
    with open(base / name, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


@dataclass(frozen=True)
class Erp:
    invoices: dict[str, dict]
    po_lines: list[dict]
    receipts: list[dict]
    suppliers: dict[str, dict]
    bank_changes: list[dict]
    policy: dict
    extractions: dict = field(default_factory=dict)  # invoice id -> Extraction, for uploaded invoices only


@lru_cache(maxsize=4)
def load(data_dir: str | None = None) -> Erp:
    # A data_dir applies to this call only; it used to replace the default for every later load().
    base = Path(data_dir) if data_dir else DATA
    return Erp(
        invoices={r["INVOICE_ID"]: r for r in _rows(base, "ap_invoices.csv")},
        po_lines=_rows(base, "po_lines.csv"),
        receipts=_rows(base, "receipts.csv"),
        suppliers={r["VENDOR_ID"]: r for r in _rows(base, "suppliers.csv")},
        bank_changes=_rows(base, "supplier_bank_changes.csv"),
        policy=json.loads((base / "policy.json").read_text()),
    )


def money(x: str | Decimal | float) -> Decimal:
    return Decimal(str(x)).quantize(Decimal("0.01"))


def aed(x: Decimal) -> str:
    return f"AED {x:,.2f}"
