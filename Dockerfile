# One image, one process. Tesseract is installed so scanned/garbled PDFs can be OCR'd.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # Tesseract/OpenMP would otherwise spin one thread per core and fight uvicorn on a tiny box
    OMP_THREAD_LIMIT=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /srv
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app

# Never run as root.
RUN useradd --create-home --uid 10001 appuser
USER appuser

# No APP_VERSION here: a baked-in default ("dev") would hide the RENDER_GIT_COMMIT that
# config.py reads, and /health could no longer say which commit is live.
ENV PORT=8000
EXPOSE 8000

# --proxy-headers: trust X-Forwarded-For from the host's proxy so logs and the login
# throttle see the real client IP. One worker: 512 MB RAM, and OCR is memory-bound.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*' --timeout-keep-alive 30"]
