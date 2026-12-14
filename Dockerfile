# ====================================================
# Stage 1: Builder (PyArmor obfuscation)
# ====================================================
FROM python:3.12-slim AS builder

WORKDIR /app

RUN pip install --no-cache-dir pyarmor

COPY . /app

RUN pyarmor gen -r -O dist licensing Servicing

# ====================================================
# Stage 2: Production runtime (non-root)
# ====================================================
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN groupadd --system appuser && \
    useradd --system --gid appuser --create-home --home-dir /home/appuser appuser

COPY requirements.txt .
RUN pip install --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

COPY . /app
COPY --from=builder /app/dist/ /app/

RUN mkdir -p /app/.secure /app/backups /app/staticfiles /app/media && \
    chown -R appuser:appuser /app && \
    chmod 700 /app/.secure /app/backups

USER appuser

EXPOSE 8000

CMD ["gunicorn", "Servicing.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "4", "--worker-class", "gthread", "--threads", "4", "--max-requests", "1000", "--max-requests-jitter", "100", "--timeout", "60", "--keep-alive", "5", "--preload"]
