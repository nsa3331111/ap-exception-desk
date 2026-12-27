# The desk's web page, with Tesseract for photos and scanned PDFs.
# Build: docker build -t ap-exception-desk .   Run: docker run -p 8080:8080 ap-exception-desk
FROM python:3.12-slim
RUN apt-get update -q && apt-get install -y -q --no-install-recommends tesseract-ocr && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements-extract.txt requirements-web.txt ./
RUN pip install --no-cache-dir -r requirements-web.txt
COPY desk/ ./desk/
COPY data/ ./data/
COPY samples/ ./samples/
RUN useradd --create-home appuser && mkdir -p /runs && chown appuser /runs
USER appuser
# Workflow runs and their uploads go to /runs, which is lost when the container restarts: right for a demo.
ENV DESK_RUNS=/runs PYTHONUNBUFFERED=1 DESK_UPLOADS_PER_MIN=20
EXPOSE 8080
# Render, Cloud Run and Container Apps pass the port in $PORT.
CMD ["sh", "-c", "exec uvicorn desk.web:app --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers --forwarded-allow-ips=*"]
