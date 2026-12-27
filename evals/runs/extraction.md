# Upload reader: field accuracy

From `python evals/extraction_eval.py` on the files in `samples/`.

right = read correctly; flagged = not read, or marked for a person to confirm; **WRONG** = read wrongly and not flagged.

| File | Read as | Right | Flagged | Wrong | Time |
|---|---|---|---|---|---|
| `bright-spark-BSE-5561.pdf` | pdf text | 9/9 | 0 | 0 | 108 ms |
| `al-noor-ANF-INV-0447.jpg` | image | 9/9 | 0 | 0 | 526 ms |
| `gulf-office-GOS-2026-1230.pdf` | pdf text | 9/9 | 0 | 0 | 5 ms |
| `desert-logistics-DLF-88231-scan.pdf` | pdf scan | 9/9 | 0 | 0 | 769 ms |
| `eval-blurry-photo.jpg` (eval only) | image | 9/9 | 0 | 0 | 412 ms |
| `eval-other-labels.pdf` (eval only) | pdf text | 7/9 | 2 | 0 | 5 ms |
| `eval-split-layout.pdf` (eval only) | pdf text | 6/9 | 3 | 0 | 5 ms |
| `eval-usd.pdf` (eval only) | pdf text | 9/9 | 0 | 0 | 4 ms |
| **All 8 files** | | **67/72** | 5 | 0 | |

Not read right:

- `eval-other-labels.pdf` invoice_num: flagged
- `eval-other-labels.pdf` po_number: flagged
- `eval-split-layout.pdf` invoice_num: flagged
- `eval-split-layout.pdf` invoice_date: flagged
- `eval-split-layout.pdf` po_number: flagged

Same author for the reader and the samples; the photos are synthetic. Times include OCR on a 4-core CPU.
