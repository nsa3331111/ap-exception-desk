"""python -m desk run [--json] [--log queue.jsonl]   review every invoice and print the queue
python -m desk show <invoice_id>                    one case file in full
python -m desk decide <invoice_id> <reviewer> <approve|reject|keep_on_hold> [reason] --log queue.jsonl
python -m desk verify --log queue.jsonl
python -m desk upload <file.pdf|.jpg|.png> [--set field=value ...] [--by "Name"] [--log queue.jsonl] [--json]
"""

from __future__ import annotations

import argparse
import json
import sys

from .narrator import note
from .queue import ReviewQueue
from .supervisor import review, review_all


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="desk")
    p.add_argument("cmd", choices=["run", "show", "decide", "verify", "upload"])
    p.add_argument("args", nargs="*")
    p.add_argument("--json", action="store_true")
    p.add_argument("--log", default="queue.jsonl")
    p.add_argument("--set", action="append", default=[], metavar="FIELD=VALUE", help="correct or confirm an extracted field")
    p.add_argument("--by", default="", help="who is confirming the corrections")
    a = p.parse_args(argv)

    if a.cmd == "upload":
        from pathlib import Path

        from .documents import DocumentError
        from .upload import review_upload

        path = Path(a.args[0])
        corrections = dict(kv.split("=", 1) for kv in a.set)
        try:
            r = review_upload(path.read_bytes(), path.name, corrections=corrections or None, confirmed_by=a.by)
        except (DocumentError, PermissionError, ValueError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        n = note(r.case)
        item = ReviewQueue(a.log).propose(r.case, n)
        if a.json:
            print(json.dumps(r.to_dict() | {"note": n, "queued": item}, indent=2))
            return 0
        ex = r.extraction
        print(f"{ex.filename} ({ex.document_kind.replace('_', ' ')}) -> invoice {r.invoice_id}\n")
        for k, f in ex.fields.items():
            mark = "  " if f.confidence == "high" else "? "
            print(f"  {mark}{k:<14} {str(f.value):<34} {f.method}")
        for c in ex.checks:
            print(f"  {'ok ' if c['passed'] else 'NO '} {c['name']}: {c['detail']}")
        print(f"\n{r.case.disposition.upper()}  {n['text']}")
        if ex.needs_review:
            print("\nConfirm with: --by \"Your Name\" " + " ".join(f"--set {k}=..." for k in ex.needs_review))
        return 0

    if a.cmd == "run":
        q = ReviewQueue(a.log)
        rows = []
        for case in review_all():
            n = note(case)
            item = q.propose(case, n) if case.invoice_id not in q.items else q.items[case.invoice_id]
            rows.append(item)
        if a.json:
            print(json.dumps(rows, indent=2))
        else:
            for r in rows:
                flag = "HOLD " if r["proposal"] == "hold" else "READY"
                who = ", ".join(r["owners"]) if r["proposal"] == "hold" else r["approver_role"]
                print(f"{flag}  {r['invoice_num']:<16} AED {float(r['amount']):>11,.2f}  {who:<34} {','.join(c for c in r['finding_codes'] if c not in ('APPROVER', 'MATCHED'))}")
            held = sum(r["proposal"] == "hold" for r in rows)
            print(f"\n{len(rows)} invoices: {held} held, {len(rows) - held} ready for approval. Nothing is paid or posted; each waits for a named reviewer.")
        return 0
    if a.cmd == "show":
        c = review(a.args[0])
        print(json.dumps(c.to_dict() | {"note": note(c)}, indent=2))
        return 0
    if a.cmd == "decide":
        inv, reviewer, decision, *reason = a.args
        print(json.dumps(ReviewQueue(a.log).decide(inv, reviewer, decision, " ".join(reason)), indent=2))
        return 0
    ok, msg = ReviewQueue(a.log).verify()
    print(("OK: " if ok else "BROKEN: ") + msg)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
