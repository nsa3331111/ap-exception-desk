"""Turns an uploaded invoice file into text: a PDF's own text layer, or OCR for photos and scanned PDFs.

- PDF with a text layer: read with pypdf. Exact, fast, no OCR errors.
- PDF without one (a scan): each page is rendered with pypdfium2 and read by Tesseract.
- Photo (PNG, JPEG, TIFF, WebP): cleaned up with Pillow (greyscale, upscaled, contrast stretched,
  straightened by Tesseract's own orientation pass) and read by Tesseract.

Tesseract runs as a separate program (`tesseract`, apt install tesseract-ocr / brew install tesseract),
so nothing here sends a document anywhere. Install the Python side with requirements-extract.txt.
"""

from __future__ import annotations

import io
import shutil
import subprocess
from dataclasses import dataclass

MAX_BYTES = 10 * 1024 * 1024
IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp"}


class DocumentError(ValueError):
    """The file can't be read as an invoice (wrong type, too large, empty, or OCR not installed)."""


@dataclass
class Document:
    filename: str
    kind: str  # "pdf_text" | "pdf_scan" | "image"
    text: str
    pages: int
    ocr: bool


def _suffix(name: str) -> str:
    dot = name.rfind(".")
    return name[dot:].lower() if dot >= 0 else ""


def _sniff(data: bytes, filename: str) -> str:
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:8] == b"\x89PNG\r\n\x1a\n" or data[:3] == b"\xff\xd8\xff" or data[:4] in (b"II*\x00", b"MM\x00*") or (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
        return "image"
    raise DocumentError(f"{filename}: not a PDF or an image (PNG, JPEG, TIFF, WebP)")


def ocr_available() -> bool:
    return shutil.which("tesseract") is not None


def _prepare(img):
    from PIL import ImageOps

    img = ImageOps.exif_transpose(img).convert("L")
    if img.width < 1800:  # Tesseract reads small text much better at roughly 300 dpi
        scale = 1800 / img.width
        img = img.resize((int(img.width * scale), int(img.height * scale)))
    return ImageOps.autocontrast(img, cutoff=1)


def _tesseract(img) -> str:
    if not ocr_available():
        raise DocumentError("this file needs OCR, and Tesseract is not installed (apt install tesseract-ocr)")
    buf = io.BytesIO()
    _prepare(img).save(buf, format="PNG")
    # --psm 6: one uniform block of text keeps label and value on the same line, which the field parser needs.
    run = subprocess.run(["tesseract", "stdin", "stdout", "--psm", "6", "-l", "eng"], input=buf.getvalue(),
                         capture_output=True, timeout=120)
    if run.returncode != 0:
        raise DocumentError(f"OCR failed: {run.stderr.decode(errors='replace')[:200]}")
    return run.stdout.decode("utf-8", errors="replace")


def read(data: bytes, filename: str = "upload") -> Document:
    if not data:
        raise DocumentError(f"{filename}: the file is empty")
    if len(data) > MAX_BYTES:
        raise DocumentError(f"{filename}: larger than {MAX_BYTES // (1024 * 1024)} MB")
    kind = _sniff(data, filename)
    if kind == "pdf":
        from pypdf import PdfReader

        try:
            reader = PdfReader(io.BytesIO(data))
            pages = len(reader.pages)
            text = "\n".join((p.extract_text() or "") for p in reader.pages)
        except Exception as e:  # a damaged or encrypted PDF
            raise DocumentError(f"{filename}: the PDF could not be read ({type(e).__name__})") from e
        if len(text.strip()) >= 40:
            return Document(filename, "pdf_text", text, pages, False)
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(data)
        texts = [_tesseract(pdf[i].render(scale=300 / 72).to_pil()) for i in range(min(len(pdf), 5))]
        return Document(filename, "pdf_scan", "\n".join(texts), len(pdf), True)
    from PIL import Image

    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception as e:
        raise DocumentError(f"{filename}: the image could not be opened ({type(e).__name__})") from e
    return Document(filename, "image", _tesseract(img), 1, True)
