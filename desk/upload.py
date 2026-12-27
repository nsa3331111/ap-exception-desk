"""Upload a PDF or a photo of a supplier invoice and review it like any other.

    file ─► documents.read (text layer or OCR) ─► extract (fields + checks) ─► invoice row ─► supervisor.review

The uploaded invoice joins the ERP extract in memory only, so the duplicate check compares it with the
supplier's other invoices. The amount it is matched on is the net amount (before VAT), as PO prices are.
A person can correct any field (`corrections`); a corrected field counts as confirmed and the checks run
again on the corrected values.
"""

from __future__ import annotations

import dataclasses
import hashlib
from dataclasses import dataclass

from . import documents
from .data import Erp, load
from .extract import Extraction, Field, check, extract
from .supervisor import CaseFile, review

EDITABLE = ("vendor_id", "supplier_trn", "invoice_num", "invoice_date", "po_number", "currency", "net_amount", "vat_amount", "total_amount")


@dataclass
class UploadResult:
    invoice_id: str
    extraction: Extraction
    case: CaseFile
    erp: Erp

    def to_dict(self) -> dict:
        return {"invoice_id": self.invoice_id, "extraction": self.extraction.to_dict(), "case": self.case.to_dict()}


def invoice_id_for(data: bytes) -> str:
    """Same file, same id, so uploading it twice is visibly the same document."""
    return "U" + hashlib.sha256(data).hexdigest()[:8].upper()


def apply_corrections(ex: Extraction, corrections: dict[str, str], erp: Erp, confirmed_by: str) -> Extraction:
    fields = {k: dataclasses.replace(v) for k, v in ex.fields.items()}
    vendor_id = ex.vendor_id
    for name, value in corrections.items():
        if name not in EDITABLE:
            raise ValueError(f"{name} can't be corrected here; editable fields: {', '.join(EDITABLE)}")
        if name == "vendor_id":
            if value not in erp.suppliers:
                raise ValueError(f"supplier {value} is not in the supplier master")
            vendor_id = value
            fields["supplier"] = Field(erp.suppliers[value]["VENDOR_NAME"], "high", f"confirmed by {confirmed_by}")
            continue
        fields[name] = Field(str(value).strip() or None, "high", f"confirmed by {confirmed_by}")
    fields["_vendor_id"] = Field(vendor_id, "high" if vendor_id else "missing", "supplier master")
    checks = check(fields, erp)
    fields.pop("_vendor_id")
    review_left = [n for n in ex.needs_review if fields[n].confidence != "high"]
    return dataclasses.replace(ex, fields=fields, checks=checks, needs_review=review_left, vendor_id=vendor_id)


def to_row(invoice_id: str, ex: Extraction, erp: Erp) -> dict:
    def v(name, default=""):
        return ex.value(name) or default

    return {
        "INVOICE_ID": invoice_id,
        "INVOICE_NUM": v("invoice_num", f"(unread) {invoice_id}"),
        "VENDOR_ID": ex.vendor_id or "",
        # a date is needed to compare with other invoices; an unread one is a FIELDS_TO_CONFIRM block anyway
        "INVOICE_DATE": v("invoice_date", erp.policy["as_of"]),
        "INVOICE_AMOUNT": v("net_amount") or v("total_amount") or "0.00",
        "INVOICE_CURRENCY_CODE": v("currency", "AED"),
        "PO_NUMBER": v("po_number"),
        "DESCRIPTION": f"Uploaded file {ex.filename}",
        "VAT_AMOUNT": v("vat_amount"),
        "TOTAL_AMOUNT": v("total_amount"),
        "SOURCE_FILE": ex.filename,
    }


def review_upload(data: bytes, filename: str, erp: Erp | None = None, corrections: dict[str, str] | None = None,
                  confirmed_by: str = "") -> UploadResult:
    erp = erp or load()
    doc = documents.read(data, filename)
    ex = extract(doc.text, erp, filename, doc.kind)
    if corrections:
        if not confirmed_by.strip():
            raise PermissionError("corrections need the name of the person confirming them")
        ex = apply_corrections(ex, corrections, erp, confirmed_by.strip())
    iid = invoice_id_for(data)
    row = to_row(iid, ex, erp)
    erp2 = dataclasses.replace(erp, invoices={**erp.invoices, iid: row}, extractions={**erp.extractions, iid: ex})
    return UploadResult(iid, ex, review(iid, erp2), erp2)
