FROM python:3.12-slim

WORKDIR /app

# Instalar dependencias del sistema necesarias para OpenCV / Tesseract OCR y PostgreSQL
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

ENV HOME=/app/models
RUN mkdir -p /app/models/.cache && python -c "from open_image_models import create_detector; from fast_plate_ocr import LicensePlateRecognizer; create_detector('yolo-v9-t-384-license-plate-end2end'); LicensePlateRecognizer('cct-s-v2-global-model')"

COPY app ./app
COPY static/images/gorila-logo.png static/images/open-motor-logo.png ./static/images/

RUN useradd --system --uid 10001 --home-dir /app/models app && mkdir -p /data /app/static/uploads /app/static/images /app/metrics-reports/incremental /app/backups && chmod -R a+rX /app/app /app/static/images && chown -R app /data /app/static /app/metrics-reports /app/backups /app/models
USER app

EXPOSE 8080

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
