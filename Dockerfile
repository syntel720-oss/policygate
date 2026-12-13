# =============================================================================
# Multi-stage production Dockerfile for PolicyGate (Python 3.12 slim, non-root)
# =============================================================================

# --- Stage 1: Build wheels ---
FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY app ./app

RUN pip install --upgrade pip \
    && pip wheel --wheel-dir /wheels .

# --- Stage 2: Minimal non-root runtime ---
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /app

# Create unprivileged application user & writable local data dir
RUN groupadd --gid 10001 policygate \
    && useradd --uid 10001 --gid policygate --shell /usr/sbin/nologin --create-home policygate \
    && mkdir -p /app/data/audit \
    && chown -R policygate:policygate /app

COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels

COPY --chown=policygate:policygate app ./app

USER policygate

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2", "--no-access-log"]
