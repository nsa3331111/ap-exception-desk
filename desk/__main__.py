"""python -m desk run [--json] [--log queue.jsonl]   review every invoice and print the queue
python -m desk show <invoice_id>                    one case file in full
python -m desk decide <invoice_id> <reviewer> <approve|reject|keep_on_hold> [reason] --log queue.jsonl
python -m desk verify --log queue.jsonl
python -m desk upload <file.pdf|.jpg|.png> [--set field=value ...] [--by "Name"] [--log queue.jsonl] [--json]
python -m desk flow start <invoice_id | file>         run the workflow to its first gate
python -m desk flow show <run_id>                     the run's steps, drafts and what it waits for
python -m desk flow confirm <run_id> --by "Name" --set field=value ...
python -m desk flow approve <run_id> --by "Name" [--reject N:reason ...]   approve the drafts (all but the rejected)
python -m desk flow list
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
    p.add_argument("cmd", choices=["run", "show", "decide", "verify", "upload", "flow"])
    p.add_argument("args", nargs="*")
    p.add_argument("--json", action="store_true")
    p.add_argument("--log", default="queue.jsonl")
    p.add_argument("--set", action="append", default=[], metavar="FIELD=VALUE", help="correct or confirm an extracted field")
    p.add_argument("--by", default="", help="who is confirming the corrections")
    p.add_argument("--reject", action="append", default=[], metavar="N:REASON", help="reject draft N at the approval gate")
    a = p.parse_args(argv)

    if a.cmd == "flow":
        return _flow(a)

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


def _print_run(run) -> None:
    s = run.state
    print(f"run {s['run_id']}  invoice {s['invoice_id']}  status: {s['status']}\n")
    for e in s["events"]:
        to = f" -> {e['to']}" if e.get("to") else ""
        print(f"  {e['seq']:>2}. {e['agent']:<10} {e['kind']:<9}{to:<14} {e['summary']}")
    if s["status"] == "waiting_for_field_confirmation":
        print("\nWaiting for a person to confirm: " + ", ".join(s["waiting_for"]["fields"]))
        print(f"  python -m desk flow confirm {s['run_id']} --by \"Your Name\" " + " ".join(f"--set {f}=..." for f in s["waiting_for"]["fields"]))
    if s["status"] == "waiting_for_approval":
        for d in s["drafts"]:
            print(f"\n--- draft {d['n']} to {d['to_role']} ({d['source']})\nSubject: {d['subject']}\n{d['body']}")
        print(f"\nApprove with: python -m desk flow approve {s['run_id']} --by \"Your Name\" [--reject N:reason]")
    if s["status"] == "done":
        print(f"\nOutbox: drafts {s['outbox']['written']} written; skipped {s['outbox']['skipped']}. Nothing was sent.")


def _flow(a) -> int:
    from pathlib import Path

    from . import flow

    try:
        sub, *rest = a.args
        if sub == "list":
            for r in flow.list_runs():
                print(f"{r['run_id']}  {r['invoice_id'] or '(upload)':<10}  {r['status']:<32} {r['updated']}")
            return 0
        if sub == "start":
            target = rest[0]
            run = flow.start(upload=(Path(target).read_bytes(), Path(target).name)) if Path(target).exists() else flow.start(target)
        elif sub == "show":
            run = flow.load_run(rest[0])
        elif sub == "confirm":
            run = flow.confirm_fields(rest[0], a.by, dict(kv.split("=", 1) for kv in a.set))
        elif sub == "approve":
            run = flow.load_run(rest[0])
            rejected = dict(r.split(":", 1) for r in a.reject)
            decisions = {d["n"]: ("reject" if str(d["n"]) in rejected else "approve") for d in run.state["drafts"]}
            run = flow.decide_drafts(rest[0], a.by, decisions, reasons={int(k): v for k, v in rejected.items()})
        else:
            raise ValueError(f"unknown flow command {sub}")
    except (KeyError, ValueError, PermissionError, IndexError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    _print_run(run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
