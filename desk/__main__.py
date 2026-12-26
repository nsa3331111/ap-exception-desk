"""python -m desk run [--json] [--log queue.jsonl]   review every invoice and print the queue
python -m desk show <invoice_id>                    one case file in full
python -m desk decide <invoice_id> <reviewer> <approve|reject|keep_on_hold> [reason] --log queue.jsonl
python -m desk verify --log queue.jsonl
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
    p.add_argument("cmd", choices=["run", "show", "decide", "verify"])
    p.add_argument("args", nargs="*")
    p.add_argument("--json", action="store_true")
    p.add_argument("--log", default="queue.jsonl")
    a = p.parse_args(argv)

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
