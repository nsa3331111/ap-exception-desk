import json
from pathlib import Path

import pytest

pytest.importorskip("pypdf")
from desk import documents  # noqa: E402
from desk.data import load  # noqa: E402
from desk.extract import extract, parse_date  # noqa: E402
from desk.upload import review_upload  # noqa: E402
from test_desk import FakeLLM, _model  # noqa: E402

SAMPLES = Path(__file__).resolve().parents[1] / "samples"
TRUTH = json.loads((SAMPLES / "truth.json").read_text())
needs_ocr = pytest.mark.skipif(not documents.ocr_available(), reason="Tesseract is not installed")


def up(name, **kw):
    return review_upload((SAMPLES / name).read_bytes(), name, **kw)


def codes(r):
    return {f.code for f in r.case.findings}


# ------------------------------------------------------------- the four demo files


def test_text_pdf_is_read_exactly_and_ready_for_approval():
    r = up("bright-spark-BSE-5561.pdf")
    assert r.extraction.document_kind == "pdf_text"
    assert {k: r.extraction.value(k) for k in TRUTH["bright-spark-BSE-5561.pdf"]["fields"]} == TRUTH["bright-spark-BSE-5561.pdf"]["fields"]
    assert r.case.disposition == "ready_for_approval" and r.case.approver_role == "AP supervisor"
    assert codes(r) == {"EXTRACTED", "MATCHED", "APPROVER"}
    assert r.case.invoice["INVOICE_AMOUNT"] == "10000.00" and r.case.invoice["TOTAL_AMOUNT"] == "10500.00"  # matched on net


@needs_ocr
def test_photo_is_read_by_ocr_and_ready_for_approval():
    r = up("al-noor-ANF-INV-0447.jpg")
    assert r.extraction.document_kind == "image" and not r.extraction.needs_review
    assert r.extraction.value("total_amount") == "7560.00" and r.extraction.value("invoice_date") == "2026-12-21"
    assert r.case.disposition == "ready_for_approval"


def test_wrong_vat_no_receipt_and_a_duplicate_are_all_held():
    r = up("gulf-office-GOS-2026-1230.pdf")
    assert {"VAT_RATE_MISMATCH", "NO_RECEIPT", "POSSIBLE_DUPLICATE"} <= codes(r)
    vat = next(f for f in r.case.findings if f.code == "VAT_RATE_MISMATCH")
    assert "960.00" in vat.message and vat.owner == "Accounts payable"
    assert r.case.disposition == "hold"


@needs_ocr
def test_scanned_resend_with_another_trn_is_held_for_four_reasons():
    r = up("desert-logistics-DLF-88231-scan.pdf")
    assert r.extraction.document_kind == "pdf_scan"
    assert {"TRN_MISMATCH", "POSSIBLE_DUPLICATE", "BANK_CHANGE_UNVERIFIED"} <= codes(r)
    assert set(r.case.owners) == {"Accounts payable", "Supplier master data", "Treasury"}


# ------------------------------------------------------------- reading rules


@pytest.mark.parametrize("raw,iso", [("19/12/2026", "2026-12-19"), ("2026-12-22", "2026-12-22"), ("21 December 2026", "2026-12-21"),
                                     ("Dec 24, 2026", "2026-12-24"), ("December 3rd, 2026", "2026-12-03"), ("31/02/2026", None)])
def test_dates_are_read_day_first(raw, iso):
    d = parse_date(raw)
    assert (d.isoformat() if d else None) == iso


def test_customer_trn_is_not_taken_for_the_supplier():
    text = "Gulf Office Supplies LLC\nCustomer TRN: 100999888700003\nTRN: 100200300400003\nInvoice No: X-1\n"
    ex = extract(text, load())
    assert ex.value("supplier_trn") == "100200300400003"


def test_missing_total_is_derived_and_flagged_not_trusted():
    text = "Bright Spark Electrical Trading\nTRN: 100200300400037\nInvoice No: B-9\nInvoice Date: 2026-12-20\nPO Number: PO-7007\nSubtotal AED 1,000.00\nVAT 5% AED 50.00\n"
    ex = extract(text, load())
    assert ex.value("total_amount") == "1050.00" and ex.fields["total_amount"].method.startswith("derived")
    assert "total_amount" in ex.needs_review


def test_unread_fields_hold_the_invoice_until_a_person_confirms_them():
    r = up("eval-split-layout.pdf")
    assert "FIELDS_TO_CONFIRM" in codes(r) and r.case.disposition == "hold"
    assert set(r.extraction.needs_review) == {"invoice_num", "invoice_date", "po_number"}
    with pytest.raises(PermissionError, match="name of the person"):
        up("eval-split-layout.pdf", corrections={"invoice_num": "ANF-INV-0452"})
    fixed = up("eval-split-layout.pdf", corrections={"invoice_num": "ANF-INV-0452", "invoice_date": "2026-12-26", "po_number": "PO-7002"},
               confirmed_by="Fatima Ali")
    assert not fixed.extraction.needs_review and "FIELDS_TO_CONFIRM" not in codes(fixed)
    assert fixed.extraction.fields["invoice_num"].method == "confirmed by Fatima Ali"


def test_foreign_currency_is_held():
    assert "FOREIGN_CURRENCY" in codes(up("eval-usd.pdf"))


def test_the_document_agent_cannot_read_bank_data():
    from desk.agents import DocumentAgent
    from desk.tools import ToolBox

    r = up("bright-spark-BSE-5561.pdf")
    tb = ToolBox(r.erp, "document", [])
    with pytest.raises(PermissionError):
        tb.get_bank_changes("3004")
    DocumentAgent().review(tb, r.invoice_id, r.erp.policy)  # its own grant is enough


def test_uploads_do_not_change_the_base_extract():
    up("gulf-office-GOS-2026-1230.pdf")
    assert all(not i.startswith("U") for i in load().invoices)


def test_not_a_pdf_or_image_is_refused():
    with pytest.raises(documents.DocumentError, match="not a PDF or an image"):
        documents.read(b"hello, this is text", "notes.txt")
    with pytest.raises(documents.DocumentError, match="empty"):
        documents.read(b"", "x.pdf")


# ------------------------------------------------------------- model fill


def test_a_model_fills_a_gap_only_with_a_value_printed_in_the_document(monkeypatch):
    with FakeLLM('{"invoice_num": "MITS-1219", "po_number": "PO-7005"}') as f:
        _model(monkeypatch, f.url)
        ex = up("eval-other-labels.pdf").extraction
    assert ex.value("invoice_num") == "MITS-1219" and ex.fields["invoice_num"].confidence == "low"
    assert "invoice_num" in ex.needs_review  # a model's value still needs a person


def test_a_model_value_not_in_the_document_is_dropped(monkeypatch):
    with FakeLLM('{"invoice_num": "INV-999999", "po_number": "PO-1234"}') as f:
        _model(monkeypatch, f.url)
        ex = up("eval-other-labels.pdf").extraction
    assert ex.value("invoice_num") is None and ex.value("po_number") is None


def test_a_model_never_overrides_what_the_rules_read(monkeypatch):
    with FakeLLM('{"net_amount": "1.00", "total_amount": "1.05"}') as f:
        _model(monkeypatch, f.url)
        ex = up("bright-spark-BSE-5561.pdf").extraction
    assert ex.value("net_amount") == "10000.00"


# ------------------------------------------------------------- web page


def test_web_upload_sample_confirm_and_errors():
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from desk.web import app

    c = TestClient(app)
    assert c.get("/").status_code == 200 and "AP exception desk" in c.get("/").text
    assert {s["file"] for s in c.get("/api/samples").json()} == {k for k, v in TRUTH.items() if not v["eval_only"]}
    r = c.post("/api/upload", data={"sample": "gulf-office-GOS-2026-1230.pdf"}).json()
    assert r["case"]["disposition"] == "hold" and "VAT_RATE_MISMATCH" in r["note"]["text"]
    up_ = c.post("/api/upload", files={"file": ("split.pdf", (SAMPLES / "eval-split-layout.pdf").read_bytes(), "application/pdf")}).json()
    assert up_["extraction"]["needs_review"]
    done = c.post("/api/confirm", json={"invoice_id": up_["invoice_id"], "by": "Fatima Ali",
                                       "fields": {"invoice_num": "ANF-INV-0452", "invoice_date": "2026-12-26", "po_number": "PO-7002"}}).json()
    assert done["case"]["disposition"] == "ready_for_approval"
    assert c.post("/api/upload", files={"file": ("a.txt", b"not an invoice", "text/plain")}).status_code == 422
    assert c.post("/api/upload", data={"sample": "../data/policy.json"}).status_code == 404
    assert c.get("/samples/truth.json").status_code == 404
