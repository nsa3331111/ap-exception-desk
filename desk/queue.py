"""The review queue: the only way an outcome leaves the desk.

Agents and the supervisor can only propose. A decision needs a named reviewer, and releasing an invoice
the checks held needs a written reason. Every proposal and decision is appended to a JSONL log in which
each record carries the SHA-256 of the one before, so an edited or deleted record is detected by verify().
Nothing here pays or posts anything; a real deployment would hand approved items to the ERP's own workflow.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .supervisor import CaseFile

GENESIS = "0" * 64
MACHINE_NAMES = {"", "agent", "system", "supervisor", "bot", "ai", "claude", "model"}


def _digest(rec: dict) -> str:
    body = {k: v for k, v in rec.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class ReviewQueue:
    def __init__(self, log_path: str | Path):
        self.path = Path(log_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.items: dict[str, dict] = {}
        if self.path.exists():
            for rec in self._records():
                if rec["kind"] == "proposal":
                    self.items[rec["invoice_id"]] = {**rec["item"], "decision": None}
                elif rec["kind"] == "decision":
                    self.items[rec["invoice_id"]]["decision"] = rec["decision"]

    def _records(self) -> list[dict]:
        return [json.loads(l) for l in self.path.read_text(encoding="utf-8").splitlines() if l.strip()]

    def _append(self, rec: dict) -> dict:
        recs = self._records() if self.path.exists() else []
        rec = {"seq": len(recs) + 1, "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **rec, "prev": recs[-1]["hash"] if recs else GENESIS}
        rec["hash"] = _digest(rec)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
        return rec

    def propose(self, case: CaseFile, note: dict) -> dict:
        item = {
            "invoice_id": case.invoice_id,
            "invoice_num": case.invoice["INVOICE_NUM"],
            "amount": case.invoice["INVOICE_AMOUNT"],
            "proposal": case.disposition,
            "approver_role": case.approver_role,
            "owners": case.owners,
            "finding_codes": [f.code for f in case.findings],
            "note": note["text"],
            "note_source": note["source"],
        }
        self._append({"kind": "proposal", "invoice_id": case.invoice_id, "item": item})
        self.items[case.invoice_id] = {**item, "decision": None}
        return item

    def decide(self, invoice_id: str, reviewer: str, decision: str, reason: str = "") -> dict:
        item = self.items.get(invoice_id)
        if item is None:
            raise KeyError(f"no proposal for invoice {invoice_id}")
        if item["decision"] is not None:
            raise ValueError(f"invoice {invoice_id} was already decided")
        if reviewer.strip().lower() in MACHINE_NAMES:
            raise PermissionError("a decision needs a named person, not an agent or system account")
        if decision not in {"approve", "reject", "keep_on_hold"}:
            raise ValueError("decision must be approve, reject or keep_on_hold")
        if decision == "approve" and item["proposal"] == "hold" and len(reason.strip()) < 15:
            raise PermissionError("approving an invoice the checks held needs a written reason of at least 15 characters")
        d = {"reviewer": reviewer.strip(), "decision": decision, "reason": reason.strip(), "override": decision == "approve" and item["proposal"] == "hold"}
        self._append({"kind": "decision", "invoice_id": invoice_id, "decision": d})
        item["decision"] = d
        return d

    def verify(self) -> tuple[bool, str]:
        prev = GENESIS
        recs = self._records() if self.path.exists() else []
        for n, rec in enumerate(recs, start=1):
            if rec.get("seq") != n:
                return False, f"record {n} is out of sequence: a record was removed or moved"
            if rec.get("prev") != prev:
                return False, f"record {n} does not follow record {n - 1}"
            if rec.get("hash") != _digest(rec):
                return False, f"record {n} was changed after it was written"
            prev = rec["hash"]
        return True, f"{len(recs)} record(s) intact"
