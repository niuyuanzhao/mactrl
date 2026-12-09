FROM python:3.12-slim AS builder
# Cache anchor: the host passes the resolved-requirements digest so new upstream releases rebuild this layer.
ARG PIP_RESOLUTION_FINGERPRINT=""

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /src
RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY packages/core/pyproject.toml packages/core/pyproject.toml
COPY packages/core/src packages/core/src
COPY packages/integrations/search-rag/pyproject.toml packages/integrations/search-rag/requirements.txt packages/integrations/search-rag/
COPY packages/integrations/search-rag/src packages/integrations/search-rag/src
RUN echo "pip_resolution_fingerprint=${PIP_RESOLUTION_FINGERPRINT}" >/dev/null \
    && pip install --no-cache-dir -r packages/integrations/search-rag/requirements.txt ./packages/core ./packages/integrations/search-rag

FROM python:3.12-slim

# lxml and pymupdf need only the runtime XML libraries. Tesseract with English and Chinese language
# data is the OCR fallback for scanned PDFs and PDFs whose CID fonts lack a ToUnicode map.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libxml2 libxslt1.1 \
        tesseract-ocr tesseract-ocr-eng \
        tesseract-ocr-chi-sim tesseract-ocr-chi-tra \
    && rm -rf /var/lib/apt/lists/*

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata

COPY --from=builder /opt/venv /opt/venv

WORKDIR /tmp
USER 65532:65532
EXPOSE 8000

CMD ["python3", "-m", "uvicorn", "mpsearchrag.server:app", "--host", "0.0.0.0", "--port", "8000"]
