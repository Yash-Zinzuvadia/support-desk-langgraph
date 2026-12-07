# Optional single-host image with English Tesseract OCR.
FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    SUPPORT_DB=/data/support.sqlite CHECKPOINT_DB=/data/checkpoints.sqlite
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 support \
    && mkdir /data && chown support:support /data
COPY requirements-lock.txt .
RUN python -m pip install --no-cache-dir -r requirements-lock.txt
COPY app.py cli.py index.html ./
COPY support/ ./support/
USER support
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=4s --start-period=10s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=3)"
CMD ["python", "app.py", "--host", "0.0.0.0"]
