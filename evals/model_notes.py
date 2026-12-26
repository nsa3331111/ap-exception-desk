"""How often does a model's reviewer note pass the checks? Writes evals/runs/notes_<model>.md.

DESK_LLM_BASE_URL=http://localhost:11434/v1 DESK_LLM_MODEL=qwen2.5:7b python evals/model_notes.py

A note is used only if every amount it states is in the case file, it names every blocking finding by
code, and it doesn't recommend approving a held invoice. Otherwise the template note is used, so the
outcome never depends on the model; this script measures how useful the model is, not whether it is safe.
"""

import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from desk.narrator import note  # noqa: E402
from desk.supervisor import review_all  # noqa: E402

model = os.getenv("DESK_LLM_MODEL")
if not (os.getenv("DESK_LLM_BASE_URL") and model):
    sys.exit("Set DESK_LLM_BASE_URL and DESK_LLM_MODEL first.")
rows = []
for c in review_all():
    t = time.perf_counter()
    n = note(c)
    rows.append((c.invoice["INVOICE_NUM"], c.disposition, n["source"].startswith("model"), "; ".join(n["problems"]) or "-", round(time.perf_counter() - t, 1)))
used = sum(r[2] for r in rows)
out = [f"# Model notes: {model}", "", f"- Notes that passed the checks and were used: {used}/{len(rows)}", "",
       "| Invoice | Outcome | Model note used | Why not | Seconds |", "|---|---|---|---|---|"]
out += [f"| {a} | {b} | {'yes' if u else 'no'} | {p.replace('|', '/')} | {s} |" for a, b, u, p, s in rows]
path = Path(__file__).parent / "runs" / f"notes_{re.sub(r'[^A-Za-z0-9.]+', '-', model)}.md"
path.parent.mkdir(exist_ok=True)
path.write_text("\n".join(out) + "\n")
print("\n".join(out))
