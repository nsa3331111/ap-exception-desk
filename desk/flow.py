"""A checkpointed multi-agent workflow with two human approval gates.

    reader ─► [gate 1: a person confirms unsure fields] ─► supervisor + specialists ─► resolver
           ─► [gate 2: a person approves each follow-up draft] ─► dispatcher ─► outbox

Each step is an agent with its own grant, and it hands the next one a message that is kept in the run's
log. The run is saved to disk after every step, so it can stop at a gate, wait hours for a person, and
resume in another process (the same idea as LangGraph's interrupt and checkpointer, written out so each
rule is visible and tested).

What the agents may do:
- reader: reads the uploaded file and the supplier master. Nothing else.
- supervisor and specialists: as in supervisor.py, each with its own tool grant.
- resolver: sees only the case file. It drafts one follow-up per person or team who must act, by template
  or by a local model whose draft must pass checks (no amount outside the case file, every finding it
  answers named by code). It cannot send anything.
- dispatcher: may only write drafts to the outbox, and only those a named person approved. An approval is
  bound to the SHA-256 of the draft's text, so a draft changed after approval is not sent.

The outbox is a JSONL file: what a mail or ticketing connector would pick up. Nothing here sends email,
pays, or posts to the ERP.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .agents import BLOCK
from .data import Erp, load
from .narrator import AMOUNT, PRIVATE, _norm, allowed_amounts, note
from .queue import MACHINE_NAMES
from .supervisor import CaseFile, review

GENESIS = "0" * 64
RUNS = Path(os.getenv("DESK_RUNS", "runs"))

WAITING_FIELDS = "waiting_for_field_confirmation"
WAITING_APPROVAL = "waiting_for_approval"
DONE = "done"

# What each owner is asked to do, by finding code. The resolver fills in the facts from the case file.
ASKS = {
    "NO_RECEIPT": ("Receiving", "Please confirm whether the goods on {po} were delivered and post the goods receipt, or tell us they were not."),
    "QTY_NOT_RECEIVED": ("Receiving", "Please confirm the quantity received on {po}: {detail}"),
    "PRICE_VARIANCE": ("Procurement", "Please confirm whether the price on invoice {num} was agreed: {detail}"),
    "PO_NOT_FOUND": ("Procurement", "Please confirm the purchase order for invoice {num}: {detail}"),
    "BANK_CHANGE_UNVERIFIED": ("Treasury", "Please call the supplier on the number in the supplier master (not one on the invoice or the request) to verify the bank change: {detail}"),
    "POSSIBLE_DUPLICATE": ("Accounts payable", "Please compare invoice {num} with the earlier invoice before anything is paid: {detail}"),
    "VAT_RATE_MISMATCH": ("Accounts payable", "Please ask the supplier for a corrected tax invoice: {detail}"),
    "TOTAL_MISMATCH": ("Accounts payable", "Please ask the supplier for a corrected invoice: {detail}"),
    "TRN_MISMATCH": ("Supplier master data", "Please check the supplier's tax registration number before this invoice goes further: {detail}"),
    "UNKNOWN_SUPPLIER": ("Supplier master data", "Invoice {num} names a supplier that is not in the supplier master. Please check it."),
    "FOREIGN_CURRENCY": ("Accounts payable", "Invoice {num} is not in AED: {detail} Please route it to the foreign-currency process."),
    "FUTURE_DATE": ("Accounts payable", "Invoice {num} is dated in the future: {detail}"),
    "AGENT_FAILED": ("Accounts payable", "A check could not run on invoice {num}, so it is held: {detail}"),
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _digest(rec: dict) -> str:
    body = {k: v for k, v in rec.items() if k != "hash"}
    return _sha(json.dumps(body, sort_keys=True, separators=(",", ":")))


# ----------------------------------------------------------------- the run on disk


class Run:
    def __init__(self, state: dict, root: Path):
        self.state, self.root = state, root

    @property
    def id(self) -> str:
        return self.state["run_id"]

    @property
    def path(self) -> Path:
        return self.root / f"{self.id}.json"

    def event(self, agent: str, kind: str, to: str | None = None, **data) -> dict:
        log = self.state["events"]
        rec = {"seq": len(log) + 1, "ts": _now(), "agent": agent, "kind": kind, "to": to, **data,
               "prev": log[-1]["hash"] if log else GENESIS}
        rec["hash"] = _digest(rec)
        log.append(rec)
        return rec

    def save(self) -> "Run":
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)  # a crash mid-write leaves the last checkpoint, never half a file
        return self

    def verify(self) -> tuple[bool, str]:
        prev = GENESIS
        for n, rec in enumerate(self.state["events"], start=1):
            if rec.get("seq") != n:
                return False, f"event {n} is out of sequence"
            if rec.get("prev") != prev:
                return False, f"event {n} does not follow event {n - 1}"
            if rec.get("hash") != _digest(rec):
                return False, f"event {n} was changed after it was written"
            prev = rec["hash"]
        return True, f"{len(self.state['events'])} event(s) intact"

    def to_dict(self) -> dict:
        return self.state


def load_run(run_id: str, root: Path | None = None) -> Run:
    root = root or RUNS
    if not re.fullmatch(r"[a-f0-9]{12}", run_id):
        raise KeyError(f"no run {run_id}")
    p = root / f"{run_id}.json"
    if not p.exists():
        raise KeyError(f"no run {run_id}")
    run = Run(json.loads(p.read_text(encoding="utf-8")), root)
    ok, msg = run.verify()
    if not ok:
        raise ValueError(f"run {run_id} has been tampered with: {msg}")
    return run


def list_runs(root: Path | None = None) -> list[dict]:
    root = root or RUNS
    out = []
    for p in sorted(root.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        s = json.loads(p.read_text(encoding="utf-8"))
        out.append({"run_id": s["run_id"], "invoice_id": s["invoice_id"], "status": s["status"], "updated": s["events"][-1]["ts"]})
    return out


# ----------------------------------------------------------------- the agents


def _erp_for(run: Run) -> tuple[Erp, CaseFile | None]:
    """Rebuild the ERP view this run reviews: the base extract plus the uploaded invoice, if any."""
    erp = load()
    up = run.state.get("upload")
    if not up:
        return erp, None
    from .upload import review_upload

    data = (run.root / up["blob"]).read_bytes()
    res = review_upload(data, up["filename"], erp, corrections=run.state.get("confirmed") or None,
                        confirmed_by=(run.state.get("confirmed_by") or ""))
    return res.erp, res.case


def _step_reader(run: Run) -> None:
    """Reader agent: the upload's fields and checks. Stops at gate 1 if any field needs a person."""
    from .upload import review_upload

    up = run.state["upload"]
    data = (run.root / up["blob"]).read_bytes()
    res = review_upload(data, up["filename"], load(), corrections=run.state.get("confirmed") or None,
                        confirmed_by=run.state.get("confirmed_by") or "")
    run.state["invoice_id"] = res.invoice_id
    run.state["extraction"] = res.extraction.to_dict()
    if res.extraction.needs_review:
        run.state["status"] = WAITING_FIELDS
        run.state["waiting_for"] = {"gate": "confirm_fields", "fields": res.extraction.needs_review}
        run.event("reader", "interrupt", to="person", summary="These fields need a person: " + ", ".join(res.extraction.needs_review),
                  fields=res.extraction.needs_review)
    else:
        run.event("reader", "handoff", to="supervisor", summary=f"Read {up['filename']} as invoice {res.extraction.value('invoice_num')}; all required fields read.",
                  document_kind=res.extraction.document_kind)


def _step_review(run: Run) -> CaseFile:
    erp, case = _erp_for(run)
    case = case if case is not None else review(run.state["invoice_id"], erp)
    run.state["case"] = case.to_dict()
    blocks = [f.code for f in case.findings if f.severity == BLOCK]
    summary = (f"Hold: {', '.join(blocks)}; needs {', '.join(case.owners)}." if case.disposition == "hold"
               else f"Ready for approval by the {case.approver_role}.")
    run.event("supervisor", "handoff", to="resolver", summary=summary, plan=case.plan,
              tool_calls=[f"{t['agent']}.{t['tool']}" for t in case.trace], disposition=case.disposition)
    return case


def template_drafts(case: CaseFile) -> list[dict]:
    inv = case.invoice
    by_owner: dict[str, list[tuple[str, str]]] = {}
    for f in case.findings:
        if f.severity != BLOCK:
            continue
        owner, ask = ASKS.get(f.code, (f.owner or "Accounts payable", "Please look at this finding on invoice {num}: {detail}"))
        text = ask.format(po=inv.get("PO_NUMBER") or "the purchase order", num=inv["INVOICE_NUM"], detail=f.message)
        by_owner.setdefault(f.owner or owner, []).append((f.code, text))
    drafts = []
    for owner, items in sorted(by_owner.items()):
        body = "\n".join(f"- {t} [{code}]" for code, t in items)
        drafts.append({"to_role": owner, "subject": f"Invoice {inv['INVOICE_NUM']} is on hold: action needed",
                       "body": f"Hello,\n\nInvoice {inv['INVOICE_NUM']} (AED {float(inv['INVOICE_AMOUNT']):,.2f}) is on hold.\n{body}\n\n"
                               "Reply on this thread; the invoice stays on hold until each point is cleared.\n\nAP exception desk",
                       "finding_codes": [c for c, _ in items]})
    if case.disposition == "ready_for_approval":
        drafts.append({"to_role": case.approver_role, "subject": f"Invoice {inv['INVOICE_NUM']} is ready for your approval",
                       "body": f"Hello,\n\nInvoice {inv['INVOICE_NUM']} (AED {float(inv['INVOICE_AMOUNT']):,.2f}) passed every check and needs "
                               f"approval by the {case.approver_role}. The case file is attached in the desk.\n\nAP exception desk",
                       "finding_codes": []})
    return drafts


def check_draft(draft: dict, case: CaseFile) -> list[str]:
    """A model-written draft is used only if it states no amount outside the case file and names its findings."""
    problems = []
    allowed = allowed_amounts(case)
    bad = [t for t in AMOUNT.findall(draft["body"]) if _norm(t) not in allowed]
    if bad:
        problems.append(f"amounts not in the case file: {bad}")
    for code in draft["finding_codes"]:
        if code not in draft["body"]:
            problems.append(f"does not name {code}")
    if re.search(r"\b(approved|paid|released|cleared for payment)\b", draft["body"], re.I) and case.disposition == "hold":
        problems.append("says a held invoice is approved or paid")
    if re.search(r"https?://|www\.", draft["body"]):
        problems.append("contains a link")
    return problems


def _model_rewrite(draft: dict, case: CaseFile) -> str:
    from urllib.parse import urlparse

    from openai import OpenAI

    url = os.environ["DESK_LLM_BASE_URL"]
    if not PRIVATE.match((urlparse(url).hostname or "").lower()) and os.getenv("ALLOW_REMOTE_LLM") != "1":
        raise RuntimeError(f"refusing model endpoint {url}: not a local or private address")
    prompt = ("Rewrite this internal email so it is clear and polite. Keep every finding code in square brackets, copy amounts "
              "exactly, add no amounts, links or promises, and don't say the invoice is approved or paid. Return only the email body.\n\n"
              + draft["body"])
    resp = OpenAI(base_url=url, api_key=os.getenv("DESK_LLM_API_KEY", "not-needed"), timeout=float(os.getenv("DESK_LLM_TIMEOUT", "300"))).chat.completions.create(
        model=os.environ["DESK_LLM_MODEL"], messages=[{"role": "user", "content": prompt}], temperature=0, max_tokens=400)
    return (resp.choices[0].message.content or "").strip()


def _step_resolver(run: Run, case: CaseFile) -> None:
    """Resolver agent: one draft per owner. It sees the case file only, and can't send anything."""
    drafts = []
    for i, d in enumerate(template_drafts(case), start=1):
        d = {"n": i, **d, "source": "template", "problems": []}
        if os.getenv("DESK_LLM_BASE_URL"):
            try:
                text = _model_rewrite(d, case)
                problems = check_draft({**d, "body": text}, case)
                if problems:
                    d.update(problems=problems, rejected_model_text=text, source="template (model draft failed checks)")
                else:
                    d.update(body=text, source=f"model {os.getenv('DESK_LLM_MODEL')}")
            except Exception as e:
                d.update(source="template (model call failed)", problems=[f"{type(e).__name__}: {e}"])
        d["sha256"] = _sha(d["subject"] + "\n" + d["body"])
        drafts.append(d)
    run.state["drafts"] = drafts
    run.state["note"] = note(case)["text"]
    run.state["status"] = WAITING_APPROVAL
    run.state["waiting_for"] = {"gate": "approve_drafts", "drafts": [d["n"] for d in drafts]}
    run.event("resolver", "interrupt", to="person", summary=f"{len(drafts)} draft(s) wait for a named person: "
              + ", ".join(d["to_role"] for d in drafts), drafts=[{"n": d["n"], "to_role": d["to_role"], "sha256": d["sha256"]} for d in drafts])


def _step_dispatcher(run: Run, outbox: Path) -> None:
    """Dispatcher agent: writes approved, unchanged drafts to the outbox. The only agent that writes anything."""
    sent, skipped = [], []
    approvals = {a["n"]: a for a in run.state["approvals"]}
    # The text that may go out is the one the hash-chained log says was written (by the resolver, or
    # edited by a person at the gate). A draft changed anywhere else is not sent.
    expected: dict[int, str] = {}
    for e in run.state["events"]:
        if e["agent"] == "resolver" and e["kind"] == "interrupt":
            expected.update({d["n"]: d["sha256"] for d in e["drafts"]})
        if e["agent"] == "person" and e.get("edits"):
            expected.update({int(n): sha for n, sha in e["edits"].items()})
    for d in run.state["drafts"]:
        a = approvals.get(d["n"])
        current = _sha(d["subject"] + "\n" + d["body"])
        if not a or a["decision"] != "approve":
            skipped.append({"n": d["n"], "why": "not approved"})
            continue
        if a["sha256"] != current:
            skipped.append({"n": d["n"], "why": "draft changed after approval"})
            continue
        if expected.get(d["n"]) != current:
            skipped.append({"n": d["n"], "why": "draft differs from the text recorded in the run's log"})
            continue
        if a["by"].strip().lower() in MACHINE_NAMES:
            skipped.append({"n": d["n"], "why": "approved by a machine name"})
            continue
        outbox.parent.mkdir(parents=True, exist_ok=True)
        with outbox.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": _now(), "run_id": run.id, "invoice_id": run.state["invoice_id"], "to_role": d["to_role"],
                                "subject": d["subject"], "body": d["body"], "approved_by": a["by"], "draft_sha256": current}) + "\n")
        sent.append(d["n"])
    run.state["status"] = DONE
    run.state["waiting_for"] = None
    run.state["outbox"] = {"written": sent, "skipped": skipped}
    run.event("dispatcher", "done", summary=f"{len(sent)} draft(s) written to the outbox, {len(skipped)} not.", written=sent, skipped=skipped)


# ----------------------------------------------------------------- driving the run


def _advance(run: Run, outbox: Path) -> Run:
    """Runs steps until the next gate or the end, saving after each step."""
    while True:
        st = run.state["status"]
        if st == "new":
            if run.state.get("upload"):
                _step_reader(run)
                run.save()
                if run.state["status"] == WAITING_FIELDS:
                    return run
            run.state["status"] = "reviewing"
            run.save()
        elif st == "reviewing":
            case = _step_review(run)
            _step_resolver(run, case)
            return run.save()
        elif st == "approved":
            _step_dispatcher(run, outbox)
            return run.save()
        else:
            return run


def start(invoice_id: str | None = None, upload: tuple[bytes, str] | None = None, root: Path | None = None,
          outbox: Path | None = None) -> Run:
    root = root or RUNS
    run = Run({"run_id": uuid.uuid4().hex[:12], "invoice_id": invoice_id, "status": "new", "events": [], "approvals": [],
               "drafts": [], "waiting_for": None, "created": _now()}, root)
    if upload:
        data, name = upload
        root.mkdir(parents=True, exist_ok=True)
        blob = f"{run.id}.upload"
        (root / blob).write_bytes(data)
        run.state["upload"] = {"filename": Path(name).name, "blob": blob, "sha256": hashlib.sha256(data).hexdigest()}
        run.event("intake", "start", to="reader", summary=f"Uploaded file {Path(name).name}")
    else:
        if invoice_id not in load().invoices:
            raise KeyError(f"no invoice {invoice_id}")
        run.event("intake", "start", to="supervisor", summary=f"Invoice {invoice_id} from the ERP extract")
    run.save()
    return _advance(run, outbox or root / "outbox.jsonl")


def _person(name: str) -> str:
    name = (name or "").strip()
    if name.lower() in MACHINE_NAMES or len(name) < 2:
        raise PermissionError("this step needs a named person, not an agent or system account")
    return name


def confirm_fields(run_id: str, by: str, fields: dict[str, str], root: Path | None = None, outbox: Path | None = None) -> Run:
    run = load_run(run_id, root)
    if run.state["status"] != WAITING_FIELDS:
        raise ValueError(f"run {run_id} is not waiting for field confirmation (status: {run.state['status']})")
    by = _person(by)
    missing = [f for f in run.state["waiting_for"]["fields"] if not str(fields.get(f, "")).strip()]
    if missing:
        raise ValueError("confirm every field the reader was unsure of: " + ", ".join(missing))
    run.state["confirmed"] = {**(run.state.get("confirmed") or {}), **fields}
    run.state["confirmed_by"] = by
    run.event("person", "resume", to="reader", by=by, summary=f"{by} confirmed " + ", ".join(sorted(fields)), fields=sorted(fields))
    run.state["status"] = "new"
    run.save()
    return _advance(run, outbox or run.root / "outbox.jsonl")


def decide_drafts(run_id: str, by: str, decisions: dict[int, str], root: Path | None = None, outbox: Path | None = None,
                  reasons: dict[int, str] | None = None, edits: dict[int, str] | None = None) -> Run:
    """decisions: draft number -> 'approve' or 'reject'. Every draft needs a decision; a rejection needs a reason.
    edits: draft number -> new body, written by the person before approving; recorded in the log."""
    run = load_run(run_id, root)
    if run.state["status"] != WAITING_APPROVAL:
        raise ValueError(f"run {run_id} is not waiting for approval (status: {run.state['status']})")
    by = _person(by)
    reasons = reasons or {}
    numbers = {d["n"] for d in run.state["drafts"]}
    if set(decisions) != numbers:
        raise ValueError(f"decide every draft: {sorted(numbers)}")
    for n, dec in decisions.items():
        if dec not in ("approve", "reject"):
            raise ValueError("each decision is approve or reject")
        if dec == "reject" and len(reasons.get(n, "").strip()) < 5:
            raise ValueError(f"rejecting draft {n} needs a short reason")
    edits = {int(k): v for k, v in (edits or {}).items() if v and v.strip()}
    if set(edits) - numbers:
        raise ValueError(f"no draft {sorted(set(edits) - numbers)}")
    if edits:
        shas = {}
        for d in run.state["drafts"]:
            if d["n"] in edits:
                d["body"] = edits[d["n"]].strip()
                d["source"] = f"edited by {by}"
                d["sha256"] = shas[d["n"]] = _sha(d["subject"] + "\n" + d["body"])
        run.event("person", "edit", by=by, summary=f"{by} edited draft(s) " + ", ".join(map(str, sorted(edits))),
                  edits={str(n): sha for n, sha in shas.items()})
    for d in run.state["drafts"]:
        n = d["n"]
        run.state["approvals"].append({"n": n, "decision": decisions[n], "by": by, "reason": reasons.get(n, ""),
                                       "sha256": _sha(d["subject"] + "\n" + d["body"]), "ts": _now()})
    run.event("person", "resume", to="dispatcher", by=by,
              summary=f"{by}: " + ", ".join(f"draft {n} {decisions[n]}" for n in sorted(decisions)),
              decisions={str(k): v for k, v in decisions.items()})
    run.state["status"] = "approved"
    run.save()
    return _advance(run, outbox or run.root / "outbox.jsonl")
