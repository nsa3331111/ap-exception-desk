"""The supervisor plans which specialists run, merges their findings and proposes an outcome.

It never pays, approves or changes anything. Every invoice ends as a proposal in the review queue:
"hold" with the people who have to act, or "ready for approval" with the approver's role.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .agents import ALL, BLOCK, Finding
from .data import Erp, load
from .tools import ToolBox


@dataclass
class CaseFile:
    invoice_id: str
    invoice: dict
    plan: list[str]
    findings: list[Finding]
    disposition: str  # "hold" | "ready_for_approval"
    approver_role: str | None
    owners: list[str]
    trace: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "invoice_id": self.invoice_id,
            "invoice_num": self.invoice["INVOICE_NUM"],
            "supplier_id": self.invoice["VENDOR_ID"],
            "amount": self.invoice["INVOICE_AMOUNT"],
            "plan": self.plan,
            "disposition": self.disposition,
            "approver_role": self.approver_role,
            "owners": self.owners,
            "findings": [f.to_dict() for f in self.findings],
            "errors": self.errors,
            "tool_calls": [f"{t['agent']}.{t['tool']}" for t in self.trace],
        }


def plan_for(invoice: dict) -> list[str]:
    steps = ["document", "intake"] if invoice.get("SOURCE_FILE") else ["intake"]
    if invoice["PO_NUMBER"]:
        steps.append("matching")
    return steps + ["duplicates", "vendor_risk", "policy"]


def review(invoice_id: str, erp: Erp | None = None, agents: dict | None = None) -> CaseFile:
    erp = erp or load()
    agents = agents or ALL
    trace: list[dict] = []
    invoice = ToolBox(erp, "intake", trace).get_invoice(invoice_id)
    plan = plan_for(invoice)
    findings: list[Finding] = []
    errors: list[str] = []
    for name in plan:
        try:
            findings += agents[name].review(ToolBox(erp, name, trace), invoice_id, erp.policy)
        except Exception as e:  # an agent that fails never lets the invoice through
            errors.append(f"{name}: {type(e).__name__}: {e}")
            findings.append(Finding("AGENT_FAILED", BLOCK, name, f"The {name} check could not run, so the invoice is held.", owner="Accounts payable"))
    blocks = [f for f in findings if f.severity == BLOCK]
    approver = next((f.evidence.get("role") for f in findings if f.code == "APPROVER"), None)
    owners = sorted({f.owner for f in blocks if f.owner})
    return CaseFile(invoice_id, invoice, plan, findings, "hold" if blocks else "ready_for_approval", approver, owners, trace, errors)


def review_all(erp: Erp | None = None) -> list[CaseFile]:
    erp = erp or load()
    return [review(i, erp) for i in erp.invoices]
