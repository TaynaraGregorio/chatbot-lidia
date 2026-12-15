# API Python: Flask + Selenium/Chromium + Tesseract
#
# Build:  docker build -t chatbot-lidia-api .
# Uso normal: docker compose up -d   (ver docker-compose.yml)
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive \
    TZ=America/Sao_Paulo \
    API_HOST=0.0.0.0 \
    API_PORT=5000 \
    HEADLESS=true \
    CHROME_BIN=/usr/bin/chromium \
    CHROMEDRIVER_PATH=/usr/bin/chromedriver \
    PERFIS_DIR=/data/perfis \
    PAGAMENTOS_DB=/data/pagamentos/pagamentos.db

# Chromium (não Chrome: é o que existe para ARM64 no Debian bookworm) +
# driver compatível + Tesseract (OCR do captcha) + fontes para o navegador.
RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium \
        chromium-driver \
        tesseract-ocr \
        tesseract-ocr-por \
        fonts-liberation \
        ca-certificates \
        tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY api.py config.py ./
COPY panels ./panels
COPY payments ./payments
COPY utils ./utils

# Volumes persistentes: perfil do Chrome (login do painel) e banco SQLite.
RUN mkdir -p /data/perfis /data/pagamentos

# A porta não é publicada pelo docker-compose; o bot fala com a API pela
# rede interna em http://api:5000.
EXPOSE 5000

CMD ["python", "api.py"]
