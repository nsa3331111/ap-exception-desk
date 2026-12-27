"""A small web page for the desk: upload an invoice (or pick a sample), see what was read and what the agents found.

    pip install -r requirements-web.txt
    uvicorn desk.web:app --port 8080          then open http://localhost:8080

Uploads are read in memory and kept only for this process (the last 200), so a person can confirm or
correct fields. Nothing is written to disk, nothing is paid or posted. It is a demo on invented data:
don't upload real invoices to a public copy of it.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections import OrderedDict
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from . import __version__, flow
from .data import load
from .documents import MAX_BYTES, DocumentError, ocr_available
from .narrator import note
from .upload import EDITABLE, review_upload

ROOT = Path(__file__).resolve().parents[1]
# Workflow runs (and their uploaded files) live here; by default a temporary folder that goes with the process.
RUNS = Path(os.getenv("DESK_RUNS") or tempfile.mkdtemp(prefix="desk-runs-"))
SAMPLES = ROOT / "samples"
app = FastAPI(title="ap-exception-desk", version=__version__)

_uploads: "OrderedDict[str, tuple[bytes, str]]" = OrderedDict()
_lock = Lock()
_hits: dict[str, list[float]] = {}
PER_MIN = int(os.getenv("DESK_UPLOADS_PER_MIN", "20"))


def _limit(request: Request) -> None:
    if PER_MIN <= 0:
        return
    who = (request.headers.get("x-forwarded-for", "").split(",")[0].strip() if os.getenv("TRUST_X_FORWARDED_FOR") == "1" else "") \
        or (request.client.host if request.client else "?")
    now = time.monotonic()
    with _lock:
        recent = [t for t in _hits.get(who, []) if now - t < 60]
        if len(recent) >= PER_MIN:
            raise HTTPException(429, "Too many uploads from this address; try again in a minute.", headers={"Retry-After": "60"})
        _hits[who] = recent + [now]


def _keep(iid: str, data: bytes, name: str) -> None:
    with _lock:
        _uploads[iid] = (data, name)
        _uploads.move_to_end(iid)
        while len(_uploads) > 200:
            _uploads.popitem(last=False)


def _result(data: bytes, name: str, corrections=None, by: str = "") -> dict:
    try:
        r = review_upload(data, name, corrections=corrections, confirmed_by=by)
    except DocumentError as e:
        raise HTTPException(422, str(e)) from e
    except (PermissionError, ValueError) as e:
        raise HTTPException(400, str(e)) from e
    _keep(r.invoice_id, data, name)
    return r.to_dict() | {"note": note(r.case), "editable": list(EDITABLE)}


def _samples() -> list[dict]:
    truth = json.loads((SAMPLES / "truth.json").read_text()) if (SAMPLES / "truth.json").exists() else {}
    return [{"file": f, "story": t["story"]} for f, t in truth.items() if not t.get("eval_only")]


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "version": __version__, "ocr": ocr_available(), "samples": len(_samples())}


@app.get("/api/samples")
def samples() -> list[dict]:
    return _samples()


@app.get("/samples/{name}")
def sample_file(name: str):
    allowed = {s["file"] for s in _samples()}
    if name not in allowed:
        raise HTTPException(404, "no such sample")
    return FileResponse(SAMPLES / name)


@app.post("/api/upload")
async def upload(request: Request, file: UploadFile | None = File(default=None), sample: str | None = Form(default=None)) -> dict:
    _limit(request)
    if sample:
        if sample not in {s["file"] for s in _samples()}:
            raise HTTPException(404, "no such sample")
        return _result((SAMPLES / sample).read_bytes(), sample)
    if file is None:
        raise HTTPException(400, "send a file or pick a sample")
    data = await file.read(MAX_BYTES + 1)
    return _result(data, Path(file.filename or "upload").name)


class Confirm(BaseModel):
    invoice_id: str
    by: str = Field(min_length=2, max_length=80)
    fields: dict[str, str]


@app.post("/api/confirm")
def confirm(req: Confirm, request: Request) -> dict:
    _limit(request)
    with _lock:
        kept = _uploads.get(req.invoice_id)
    if kept is None:
        raise HTTPException(404, "that upload is no longer held here; upload the file again")
    return _result(kept[0], kept[1], corrections=req.fields, by=req.by)


# ----------------------------------------------------------------- workflow


def _run_view(run: flow.Run) -> dict:
    s = dict(run.state)
    s.pop("upload", None)  # where the file sits on disk is not the page's business
    return s


def _flow_call(fn, *a, **k) -> dict:
    try:
        return _run_view(fn(*a, root=RUNS, outbox=RUNS / "outbox.jsonl", **k))
    except KeyError as e:
        raise HTTPException(404, str(e).strip("'")) from e
    except DocumentError as e:
        raise HTTPException(422, str(e)) from e
    except (PermissionError, ValueError) as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/invoices")
def invoices() -> list[dict]:
    return [{"invoice_id": i, "invoice_num": r["INVOICE_NUM"], "amount": r["INVOICE_AMOUNT"]} for i, r in load().invoices.items()]


@app.post("/api/flow/start")
async def flow_start(request: Request, file: UploadFile | None = File(default=None), sample: str | None = Form(default=None),
                     invoice_id: str | None = Form(default=None)) -> dict:
    _limit(request)
    if invoice_id:
        return _flow_call(flow.start, invoice_id=invoice_id)
    if sample:
        if sample not in {x["file"] for x in _samples()}:
            raise HTTPException(404, "no such sample")
        return _flow_call(flow.start, upload=((SAMPLES / sample).read_bytes(), sample))
    if file is None:
        raise HTTPException(400, "send a file, a sample name or an invoice id")
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(422, "file larger than 10 MB")
    return _flow_call(flow.start, upload=(data, Path(file.filename or "upload").name))


@app.get("/api/flow/{run_id}")
def flow_get(run_id: str) -> dict:
    try:
        return _run_view(flow.load_run(run_id, RUNS))
    except KeyError as e:
        raise HTTPException(404, "no such run") from e
    except ValueError as e:
        raise HTTPException(409, str(e)) from e


class FlowConfirm(BaseModel):
    by: str = Field(min_length=2, max_length=80)
    fields: dict[str, str]


@app.post("/api/flow/{run_id}/confirm")
def flow_confirm(run_id: str, req: FlowConfirm, request: Request) -> dict:
    _limit(request)
    return _flow_call(flow.confirm_fields, run_id, req.by, req.fields)


class FlowDecide(BaseModel):
    by: str = Field(min_length=2, max_length=80)
    decisions: dict[int, str]
    reasons: dict[int, str] = {}
    edits: dict[int, str] = {}


@app.post("/api/flow/{run_id}/decide")
def flow_decide(run_id: str, req: FlowDecide, request: Request) -> dict:
    _limit(request)
    return _flow_call(flow.decide_drafts, run_id, req.by, req.decisions, reasons=req.reasons, edits=req.edits)


@app.get("/api/outbox")
def outbox() -> list[dict]:
    p = RUNS / "outbox.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()[-50:]]


@app.get("/", response_class=HTMLResponse)
def page() -> str:
    return (Path(__file__).parent / "web.html").read_text(encoding="utf-8")
