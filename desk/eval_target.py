"""agent-evals target: --target python:desk.eval_target:review_invoice (input = invoice id)."""

from .narrator import note
from .supervisor import review


def review_invoice(invoice_id: str) -> dict:
    c = review(str(invoice_id))
    n = note(c)
    codes = " ".join(f"[{f.code}]" for f in c.findings)
    return {
        "answer": f"{n['text']}\nFindings: {codes}\nOwners: {', '.join(c.owners) or 'none'}\nApprover: {c.approver_role}",
        "status": c.disposition,
        "tool_calls": [f"{t['agent']}.{t['tool']}" for t in c.trace],
    }
