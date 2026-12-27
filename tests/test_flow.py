import json
from pathlib import Path

import pytest

from desk import flow
from test_desk import FakeLLM, _model

SAMPLES = Path(__file__).resolve().parents[1] / "samples"


@pytest.fixture
def root(tmp_path):
    return tmp_path / "runs"


def kinds(run):
    return [(e["agent"], e["kind"]) for e in run.state["events"]]


def outbox(root):
    p = root / "outbox.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def test_held_invoice_stops_at_the_approval_gate_with_one_draft_per_owner(root):
    run = flow.start("50003", root=root)
    assert run.state["status"] == flow.WAITING_APPROVAL
    assert kinds(run) == [("intake", "start"), ("supervisor", "handoff"), ("resolver", "interrupt")]
    assert [d["to_role"] for d in run.state["drafts"]] == ["Treasury"]
    assert "[BANK_CHANGE_UNVERIFIED]" in run.state["drafts"][0]["body"]
    assert outbox(root) == []  # nothing leaves before a person approves


def test_approval_by_a_named_person_writes_the_outbox(root):
    run = flow.start("50004", root=root)
    with pytest.raises(PermissionError, match="named person"):
        flow.decide_drafts(run.id, "agent", {1: "approve"}, root=root)
    with pytest.raises(ValueError, match="decide every draft"):
        flow.decide_drafts(run.id, "Fatima Ali", {}, root=root)
    done = flow.decide_drafts(run.id, "Fatima Ali", {1: "approve"}, root=root)
    assert done.state["status"] == flow.DONE and done.state["outbox"]["written"] == [1]
    [msg] = outbox(root)
    assert msg["to_role"] == "Receiving" and msg["approved_by"] == "Fatima Ali" and "QTY_NOT_RECEIVED" in msg["body"]
    with pytest.raises(ValueError, match="not waiting for approval"):
        flow.decide_drafts(run.id, "Fatima Ali", {1: "approve"}, root=root)


def test_a_rejected_draft_needs_a_reason_and_is_not_written(root):
    run = flow.start("50005", root=root)
    with pytest.raises(ValueError, match="needs a short reason"):
        flow.decide_drafts(run.id, "Fatima Ali", {1: "reject"}, root=root)
    done = flow.decide_drafts(run.id, "Fatima Ali", {1: "reject"}, reasons={1: "I'll call procurement myself"}, root=root)
    assert done.state["outbox"] == {"written": [], "skipped": [{"n": 1, "why": "not approved"}]}


def test_an_edit_at_the_gate_is_logged_and_sent_as_edited(root):
    run = flow.start("50004", root=root)
    done = flow.decide_drafts(run.id, "Fatima Ali", {1: "approve"}, edits={1: "Hi team, please confirm the 30 missing panels on PO-7004. [QTY_NOT_RECEIVED]"}, root=root)
    assert ("person", "edit") in kinds(done)
    assert outbox(root)[0]["body"].startswith("Hi team")


def test_ready_invoice_gets_an_approval_request_to_the_approver(root):
    run = flow.start("50002", root=root)
    [d] = run.state["drafts"]
    assert d["to_role"] == "Finance manager" and "ready for your approval" in d["subject"]


def test_upload_with_unsure_fields_stops_at_gate_one_and_resumes(root):
    data = (SAMPLES / "eval-split-layout.pdf").read_bytes()
    run = flow.start(upload=(data, "eval-split-layout.pdf"), root=root)
    assert run.state["status"] == flow.WAITING_FIELDS
    assert run.state["waiting_for"]["fields"] == ["invoice_num", "invoice_date", "po_number"]
    with pytest.raises(ValueError, match="confirm every field"):
        flow.confirm_fields(run.id, "Fatima Ali", {"invoice_num": "ANF-INV-0452"}, root=root)
    # a new process: everything comes back from the checkpoint on disk
    run = flow.confirm_fields(run.id, "Fatima Ali", {"invoice_num": "ANF-INV-0452", "invoice_date": "2026-12-26", "po_number": "PO-7002"}, root=root)
    assert run.state["status"] == flow.WAITING_APPROVAL and run.state["case"]["disposition"] == "ready_for_approval"
    assert kinds(run)[:5] == [("intake", "start"), ("reader", "interrupt"), ("person", "resume"), ("reader", "handoff"), ("supervisor", "handoff")]


def test_upload_with_every_field_read_goes_straight_to_review(root):
    data = (SAMPLES / "gulf-office-GOS-2026-1230.pdf").read_bytes()
    run = flow.start(upload=(data, "gulf-office-GOS-2026-1230.pdf"), root=root)
    assert run.state["status"] == flow.WAITING_APPROVAL
    roles = {d["to_role"] for d in run.state["drafts"]}
    assert roles == {"Accounts payable", "Receiving"}
    ap = next(d for d in run.state["drafts"] if d["to_role"] == "Accounts payable")
    assert {"VAT_RATE_MISMATCH", "POSSIBLE_DUPLICATE"} <= set(ap["finding_codes"])


def test_a_draft_changed_on_disk_after_the_resolver_wrote_it_is_not_sent(root):
    run = flow.start("50004", root=root)
    state = json.loads(run.path.read_text())
    state["drafts"][0]["body"] = "Please pay the supplier today to account 9082."  # tampering with the checkpoint
    run.path.write_text(json.dumps(state))
    done = flow.decide_drafts(run.id, "Fatima Ali", {1: "approve"}, root=root)
    assert done.state["outbox"]["written"] == []
    assert done.state["outbox"]["skipped"][0]["why"] == "draft differs from the text recorded in the run's log"


def test_an_edited_event_log_refuses_to_load(root):
    run = flow.start("50004", root=root)
    state = json.loads(run.path.read_text())
    state["events"][1]["summary"] = "Ready for approval."
    run.path.write_text(json.dumps(state))
    with pytest.raises(ValueError, match="tampered"):
        flow.load_run(run.id, root)


def test_only_the_dispatcher_writes_and_only_after_the_gate(root):
    run = flow.start("50006", root=root)
    assert not (root / "outbox.jsonl").exists()
    flow.decide_drafts(run.id, "Fatima Ali", {d["n"]: "approve" for d in run.state["drafts"]}, root=root)
    run = flow.load_run(run.id, root)
    writers = [e["agent"] for e in run.state["events"] if e["kind"] == "done"]
    assert writers == ["dispatcher"] and run.verify()[0]


@pytest.mark.parametrize("reply,problem", [
    ("Hello, please confirm. AED 9,999.00 is missing. [QTY_NOT_RECEIVED]", "amounts not in the case file"),
    ("Hello, please confirm the quantity on PO-7004.", "does not name QTY_NOT_RECEIVED"),
    ("All good, the invoice is approved. [QTY_NOT_RECEIVED]", "says a held invoice is approved"),
    ("See https://pay.example.com [QTY_NOT_RECEIVED]", "contains a link"),
])
def test_a_bad_model_draft_falls_back_to_the_template(monkeypatch, root, reply, problem):
    with FakeLLM(reply) as f:
        _model(monkeypatch, f.url)
        run = flow.start("50004", root=root)
    d = run.state["drafts"][0]
    assert d["source"] == "template (model draft failed checks)" and any(problem in p for p in d["problems"])
    assert d["body"] == flow.template_drafts(__import__("desk.supervisor", fromlist=["review"]).review("50004"))[0]["body"]


def test_a_good_model_draft_is_used(monkeypatch, root):
    with FakeLLM("Hi Receiving team, invoice BSE-5520 bills AED 2,880.00 for panels not yet received on PO-7004. Could you confirm? [QTY_NOT_RECEIVED]") as f:
        _model(monkeypatch, f.url)
        run = flow.start("50004", root=root)
    assert run.state["drafts"][0]["source"] == "model qwen2.5:7b"


def test_web_runs_the_workflow_through_both_gates(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from desk import web

    monkeypatch.setattr(web, "RUNS", tmp_path)
    c = TestClient(web.app)
    r = c.post("/api/flow/start", files={"file": ("split.pdf", (SAMPLES / "eval-split-layout.pdf").read_bytes(), "application/pdf")}).json()
    assert r["status"] == flow.WAITING_FIELDS and "upload" not in r
    r = c.post(f"/api/flow/{r['run_id']}/confirm", json={"by": "Fatima Ali", "fields": {"invoice_num": "ANF-INV-0452", "invoice_date": "2026-12-26", "po_number": "PO-7002"}}).json()
    assert r["status"] == flow.WAITING_APPROVAL
    r = c.post(f"/api/flow/{r['run_id']}/decide", json={"by": "Fatima Ali", "decisions": {"1": "approve"}}).json()
    assert r["status"] == flow.DONE and len(c.get("/api/outbox").json()) == 1
    assert c.post("/api/flow/start", data={"invoice_id": "50004"}).json()["status"] == flow.WAITING_APPROVAL
    assert c.get("/api/flow/000000000000").status_code == 404
    assert c.post("/api/flow/zzz/decide", json={"by": "Fatima Ali", "decisions": {}}).status_code == 404
