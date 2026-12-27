"""Field accuracy of the upload reader on samples/ against samples/truth.json.

    python evals/extraction_eval.py            writes evals/runs/extraction.md

The samples are made by scripts/make_samples.py, by the same person who wrote the reader, so this checks
the reader does what it was built to do and shows where it breaks on the four eval-only files. The
"photos" are rendered pages that are rotated, shaded, blurred and JPEG-compressed, not real phone photos.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from desk import documents  # noqa: E402
from desk.data import load  # noqa: E402
from desk.extract import extract  # noqa: E402

FIELDS = ["supplier", "supplier_trn", "invoice_num", "invoice_date", "po_number", "currency", "net_amount", "vat_amount", "total_amount"]


def run() -> dict:
    truth = json.loads((ROOT / "samples" / "truth.json").read_text())
    erp = load()
    rows = []
    for name, t in truth.items():
        t0 = time.perf_counter()
        doc = documents.read((ROOT / "samples" / name).read_bytes(), name)
        ex = extract(doc.text, erp, name, doc.kind)
        ms = int((time.perf_counter() - t0) * 1000)
        per = {}
        for f in FIELDS:
            got = ex.value(f)
            want = t["fields"][f]
            per[f] = "right" if got == want else ("flagged" if f in ex.needs_review or got is None else "WRONG")
        rows.append({"file": name, "kind": doc.kind, "eval_only": t["eval_only"], "ms": ms, "fields": per,
                     "needs_review": ex.needs_review})
    return {"rows": rows}


def to_markdown(r: dict) -> str:
    out = ["# Upload reader: field accuracy", "", "From `python evals/extraction_eval.py` on the files in `samples/`.", "",
           "right = read correctly; flagged = not read, or marked for a person to confirm; **WRONG** = read wrongly and not flagged.", "",
           "| File | Read as | Right | Flagged | Wrong | Time |", "|---|---|---|---|---|---|"]
    tot = {"right": 0, "flagged": 0, "WRONG": 0}
    for row in r["rows"]:
        counts = {k: sum(v == k for v in row["fields"].values()) for k in tot}
        for k in tot:
            tot[k] += counts[k]
        tag = " (eval only)" if row["eval_only"] else ""
        out.append(f"| `{row['file']}`{tag} | {row['kind'].replace('_', ' ')} | {counts['right']}/9 | {counts['flagged']} | {counts['WRONG']} | {row['ms']} ms |")
    n = 9 * len(r["rows"])
    out += [f"| **All {len(r['rows'])} files** | | **{tot['right']}/{n}** | {tot['flagged']} | {tot['WRONG']} | |", ""]
    misses = [(row["file"], f, v) for row in r["rows"] for f, v in row["fields"].items() if v != "right"]
    if misses:
        out += ["Not read right:", ""] + [f"- `{f}` {fld}: {v}" for f, fld, v in misses] + [""]
    out += ["Same author for the reader and the samples; the photos are synthetic. Times include OCR on a 4-core CPU.", ""]
    return "\n".join(out)


if __name__ == "__main__":
    res = run()
    md = to_markdown(res)
    (ROOT / "evals" / "runs" / "extraction.md").write_text(md)
    (ROOT / "evals" / "runs" / "extraction.json").write_text(json.dumps(res, indent=1) + "\n")
    print(md)
