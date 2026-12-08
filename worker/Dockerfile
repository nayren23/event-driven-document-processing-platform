# syntax=docker/dockerfile:1

# Étape 1 : installation des dépendances
FROM python:3.12.16-slim-trixie AS builder

WORKDIR /app

COPY requirements.txt .
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# Étape 2 : image finale minimale
FROM python:3.12.16-slim-trixie AS runtime

ENV PATH="/opt/venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY worker.py .

# Utilisateur non-root avec UID fixe 10001
RUN groupadd --system --gid 10001 worker \
    && useradd --system --uid 10001 --gid worker \
       --no-create-home worker \
    && chown -R worker:worker /app

USER 10001:10001

EXPOSE 9100

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9100/metrics', timeout=3)" || exit 1

CMD ["python", "worker.py"]

