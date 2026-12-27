"""Read-only tools, and the permission table that decides which agent may call which tool.

Every agent gets a ToolBox bound to its own name. A call outside the agent's grant raises
PermissionError and is recorded, so least privilege is enforced in code, not described in a prompt.
No tool here writes anything; the only way an outcome leaves the desk is the review queue.
"""

from __future__ import annotations

from .data import Erp

GRANTS: dict[str, set[str]] = {
    "document": {"get_invoice", "get_extraction"},
    "intake": {"get_invoice"},
    "matching": {"get_invoice", "get_po_lines", "get_receipts"},
    "duplicates": {"get_invoice", "list_supplier_invoices"},
    "vendor_risk": {"get_invoice", "get_supplier", "get_bank_changes"},
    "policy": {"get_invoice", "get_approval_limits"},
}


class ToolBox:
    def __init__(self, erp: Erp, agent: str, trace: list[dict]):
        self.erp, self.agent, self.trace = erp, agent, trace

    def _use(self, tool: str, **args):
        allowed = tool in GRANTS.get(self.agent, set())
        self.trace.append({"agent": self.agent, "tool": tool, "args": args, "allowed": allowed})
        if not allowed:
            raise PermissionError(f"agent {self.agent!r} may not call {tool!r}")

    def get_invoice(self, invoice_id: str) -> dict:
        self._use("get_invoice", invoice_id=invoice_id)
        inv = self.erp.invoices.get(invoice_id)
        if inv is None:
            raise KeyError(f"no invoice {invoice_id}")
        return dict(inv)

    def get_extraction(self, invoice_id: str):
        self._use("get_extraction", invoice_id=invoice_id)
        return self.erp.extractions.get(invoice_id)

    def get_po_lines(self, po_number: str) -> list[dict]:
        self._use("get_po_lines", po_number=po_number)
        return [dict(r) for r in self.erp.po_lines if r["PO_NUMBER"] == po_number]

    def get_receipts(self, po_number: str) -> list[dict]:
        self._use("get_receipts", po_number=po_number)
        return [dict(r) for r in self.erp.receipts if r["PO_NUMBER"] == po_number]

    def list_supplier_invoices(self, vendor_id: str) -> list[dict]:
        self._use("list_supplier_invoices", vendor_id=vendor_id)
        return [dict(r) for r in self.erp.invoices.values() if r["VENDOR_ID"] == vendor_id]

    def get_supplier(self, vendor_id: str) -> dict:
        self._use("get_supplier", vendor_id=vendor_id)
        return dict(self.erp.suppliers.get(vendor_id, {}))

    def get_bank_changes(self, vendor_id: str) -> list[dict]:
        self._use("get_bank_changes", vendor_id=vendor_id)
        return [dict(r) for r in self.erp.bank_changes if r["VENDOR_ID"] == vendor_id]

    def get_approval_limits(self) -> list[dict]:
        self._use("get_approval_limits")
        return list(self.erp.policy["approval_limits"])
