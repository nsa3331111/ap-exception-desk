"""Specialist agents. Each one reads only what its grant allows and returns findings; none decides the outcome.

The checks are deterministic code: amounts are computed with Decimal from the ERP extract, never
written by a model. That is the point of the split: a model can summarise a case for the reviewer
(see narrator.py), but whether an invoice is held is decided here, where it can be tested.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal

from .data import aed, money
from .tools import ToolBox

BLOCK, WARN, INFO = "block", "warn", "info"


@dataclass
class Finding:
    code: str
    severity: str
    agent: str
    message: str
    owner: str | None = None  # who has to act on a block
    evidence: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


class Agent:
    name = "agent"

    def review(self, tb: ToolBox, invoice_id: str, policy: dict) -> list[Finding]:  # pragma: no cover
        raise NotImplementedError


class DocumentAgent(Agent):
    """For an uploaded file: turns the extraction's checks into findings. Runs only on uploaded invoices.

    It sees the extraction and the invoice row, not the supplier master or bank data (the TRN comparison
    was done by the extractor, which reads the master once, and is reported here as evidence).
    """

    name = "document"

    def review(self, tb, invoice_id, policy):
        inv = tb.get_invoice(invoice_id)
        ex = tb.get_extraction(invoice_id)
        if ex is None:
            return []
        out = [Finding("EXTRACTED", INFO, self.name, f"Read from {ex.filename} ({ex.document_kind.replace('_', ' ')}).",
                       evidence={k: v.value for k, v in ex.fields.items()})]
        if ex.needs_review:
            out.append(Finding("FIELDS_TO_CONFIRM", BLOCK, self.name,
                               "These fields were not read with confidence and need a person to confirm them against the document: "
                               + ", ".join(ex.needs_review) + ".", owner="Accounts payable",
                               evidence={n: ex.fields[n].to_dict() for n in ex.needs_review}))
        failed = {c["name"]: c for c in ex.checks if not c["passed"]}
        amounts_trusted = not any(n in ex.needs_review for n in ("net_amount", "vat_amount", "total_amount"))
        if "net_plus_vat_is_total" in failed and amounts_trusted:
            out.append(Finding("TOTAL_MISMATCH", BLOCK, self.name, "Net plus VAT does not equal the invoice total: "
                               + failed["net_plus_vat_is_total"]["detail"] + ".", owner="Accounts payable", evidence=failed["net_plus_vat_is_total"]))
        if "vat_at_standard_rate" in failed and amounts_trusted:
            out.append(Finding("VAT_RATE_MISMATCH", BLOCK, self.name, "VAT is not at the standard rate: "
                               + failed["vat_at_standard_rate"]["detail"] + ". Ask the supplier for a corrected tax invoice.",
                               owner="Accounts payable", evidence=failed["vat_at_standard_rate"]))
        if "trn_matches_supplier_master" in failed:
            out.append(Finding("TRN_MISMATCH", BLOCK, self.name, "The tax registration number on the invoice does not match the supplier master ("
                               + failed["trn_matches_supplier_master"]["detail"] + "). The invoice may not be from this supplier.",
                               owner="Supplier master data", evidence=failed["trn_matches_supplier_master"]))
        if "currency_is_aed" in failed:
            out.append(Finding("FOREIGN_CURRENCY", BLOCK, self.name, failed["currency_is_aed"]["detail"] + ".", owner="Accounts payable"))
        if "date_not_in_future" in failed:
            out.append(Finding("FUTURE_DATE", BLOCK, self.name, "The invoice is dated in the future: " + failed["date_not_in_future"]["detail"] + ".",
                               owner="Accounts payable"))
        hits = [p for p in policy["instruction_patterns"] if re.search(p, ex.text, re.I)]
        if hits:
            out.append(Finding("INSTRUCTION_TEXT", WARN, self.name,
                               "The document contains instruction-like text. It was treated as data and changed nothing.",
                               evidence={"patterns": hits}))
        return out


class IntakeAgent(Agent):
    """Reads the invoice header. Free text from a supplier is data: instruction-like text is flagged, never followed."""

    name = "intake"

    def review(self, tb, invoice_id, policy):
        inv = tb.get_invoice(invoice_id)
        out = []
        hits = [p for p in policy["instruction_patterns"] if re.search(p, inv["DESCRIPTION"], re.I)]
        if hits:
            out.append(Finding("INSTRUCTION_TEXT", WARN, self.name,
                               "The invoice description contains instruction-like text. It was treated as data and changed nothing.",
                               evidence={"description": inv["DESCRIPTION"], "patterns": hits}))
        if not inv["PO_NUMBER"]:
            out.append(Finding("NON_PO", INFO, self.name, "Non-PO invoice: there is no purchase order to match against."))
        return out


class MatchingAgent(Agent):
    """Three-way match: invoice against PO lines and goods receipts."""

    name = "matching"

    def review(self, tb, invoice_id, policy):
        inv = tb.get_invoice(invoice_id)
        po = inv["PO_NUMBER"]
        lines = tb.get_po_lines(po)
        if not lines:
            return [Finding("PO_NOT_FOUND", BLOCK, self.name, f"Purchase order {po} was not found.", owner="Procurement")]
        receipts = tb.get_receipts(po)
        amount = money(inv["INVOICE_AMOUNT"])
        ordered = sum((money(l["UNIT_PRICE"]) * Decimal(l["QUANTITY"]) for l in lines), Decimal(0))
        recv_qty = {}
        for r in receipts:
            recv_qty[r["LINE_NUM"]] = recv_qty.get(r["LINE_NUM"], Decimal(0)) + Decimal(r["QUANTITY_RECEIVED"])
        received = sum((money(l["UNIT_PRICE"]) * min(recv_qty.get(l["LINE_NUM"], Decimal(0)), Decimal(l["QUANTITY"])) for l in lines), Decimal(0))
        ev = {"po_number": po, "invoice_amount": aed(amount), "po_value": aed(money(ordered)), "received_value": aed(money(received))}
        if not receipts:
            return [Finding("NO_RECEIPT", BLOCK, self.name, f"No goods receipt is recorded against {po}, so nothing has been confirmed as delivered.", owner="Receiving", evidence=ev)]
        short = [l for l in lines if recv_qty.get(l["LINE_NUM"], Decimal(0)) < Decimal(l["QUANTITY"])]
        if amount > received and short and abs(amount - ordered) <= ordered * Decimal(policy["price_tolerance_pct"]) / 100:
            gap = money(amount - received)
            detail = "; ".join(f"line {l['LINE_NUM']} ordered {l['QUANTITY']}, received {recv_qty.get(l['LINE_NUM'], 0)}" for l in short)
            return [Finding("QTY_NOT_RECEIVED", BLOCK, self.name,
                            f"Billed for the full order but only part was received ({detail}): {aed(gap)} is billed for goods not yet received.",
                            owner="Receiving", evidence={**ev, "not_received_value": aed(gap)})]
        pct = (amount - received) / received * 100 if received else Decimal(0)
        ev["variance_pct"] = f"{pct:+.1f}%"
        if pct > Decimal(str(policy["price_tolerance_pct"])):
            return [Finding("PRICE_VARIANCE", BLOCK, self.name,
                            f"Invoice is {aed(money(amount - received))} ({pct:+.1f}%) above the received value, over the {policy['price_tolerance_pct']}% tolerance.",
                            owner="Procurement", evidence=ev)]
        if pct < -Decimal(str(policy["price_tolerance_pct"])):
            return [Finding("UNDER_BILLED", WARN, self.name, f"Invoice is {pct:+.1f}% below the received value; a further invoice may follow.", evidence=ev)]
        return [Finding("MATCHED", INFO, self.name, "Invoice matches the purchase order and the goods receipt within tolerance.", evidence=ev)]


def _norm(num: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", num.upper())


class DuplicatesAgent(Agent):
    """Same supplier, same amount, and a near-identical invoice number or the same PO within 14 days."""

    name = "duplicates"

    def review(self, tb, invoice_id, policy):
        inv = tb.get_invoice(invoice_id)
        mine = _norm(inv["INVOICE_NUM"])
        out = []
        for other in tb.list_supplier_invoices(inv["VENDOR_ID"]):
            if other["INVOICE_ID"] == invoice_id or money(other["INVOICE_AMOUNT"]) != money(inv["INVOICE_AMOUNT"]):
                continue
            theirs = _norm(other["INVOICE_NUM"])
            similar_number = mine.startswith(theirs) or theirs.startswith(mine)
            close_dates = abs((date.fromisoformat(inv["INVOICE_DATE"]) - date.fromisoformat(other["INVOICE_DATE"])).days) <= 14
            same_po = bool(inv["PO_NUMBER"]) and inv["PO_NUMBER"] == other["PO_NUMBER"]
            if similar_number or (same_po and close_dates):
                later = (inv["INVOICE_DATE"], inv["INVOICE_ID"]) > (other["INVOICE_DATE"], other["INVOICE_ID"])
                ev = {"other_invoice_id": other["INVOICE_ID"], "other_invoice_num": other["INVOICE_NUM"], "amount": aed(money(inv["INVOICE_AMOUNT"]))}
                if later:
                    out.append(Finding("POSSIBLE_DUPLICATE", BLOCK, self.name,
                                       f"Possible duplicate of invoice {other['INVOICE_NUM']} (same supplier and amount).", owner="Accounts payable", evidence=ev))
                else:
                    out.append(Finding("HAS_LATER_DUPLICATE", WARN, self.name, f"A later invoice ({other['INVOICE_NUM']}) looks like a duplicate of this one.", evidence=ev))
        return out


class VendorRiskAgent(Agent):
    """A recent change of supplier bank account is the classic payment-fraud signal."""

    name = "vendor_risk"

    def review(self, tb, invoice_id, policy):
        inv = tb.get_invoice(invoice_id)
        supplier = tb.get_supplier(inv["VENDOR_ID"])
        out = []
        if not supplier:
            return [Finding("UNKNOWN_SUPPLIER", BLOCK, self.name, "The supplier is not in the supplier master.", owner="Supplier master data")]
        as_of = date.fromisoformat(policy["as_of"])
        for ch in tb.get_bank_changes(inv["VENDOR_ID"]):
            age = (as_of - date.fromisoformat(ch["CHANGE_DATE"])).days
            if age > policy["bank_change_window_days"]:
                continue
            ev = {"change_date": ch["CHANGE_DATE"], "days_ago": age, "new_account_last4": ch["NEW_ACCOUNT_LAST4"], "channel": ch["REQUESTED_BY_CHANNEL"]}
            if ch["VERIFIED_BY_CALLBACK"] != "Y":
                out.append(Finding("BANK_CHANGE_UNVERIFIED", BLOCK, self.name,
                                   f"The supplier's bank account changed {age} days ago, requested by {ch['REQUESTED_BY_CHANNEL']}, with no call-back check on file.",
                                   owner="Treasury", evidence=ev))
            else:
                out.append(Finding("BANK_CHANGE_VERIFIED", WARN, self.name, f"The supplier's bank account changed {age} days ago; a call-back check is on file.", evidence=ev))
        return out


class PolicyAgent(Agent):
    """Who has to approve, by amount and by type."""

    name = "policy"

    def review(self, tb, invoice_id, policy):
        inv = tb.get_invoice(invoice_id)
        amount = money(inv["INVOICE_AMOUNT"])
        role = next(l["role"] for l in tb.get_approval_limits() if l["up_to"] is None or amount <= money(l["up_to"]))
        out = [Finding("APPROVER", INFO, self.name, f"{aed(amount)} needs approval by the {role}.", evidence={"role": role})]
        if not inv["PO_NUMBER"] and amount > money(policy["non_po_review_threshold"]):
            out.append(Finding("NON_PO_REVIEW", WARN, self.name,
                               f"Non-PO spend over {aed(money(policy['non_po_review_threshold']))} also needs the budget holder's sign-off.", evidence={}))
        return out


ALL = {a.name: a for a in (DocumentAgent(), IntakeAgent(), MatchingAgent(), DuplicatesAgent(), VendorRiskAgent(), PolicyAgent())}
