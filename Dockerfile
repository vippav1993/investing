# Pinned by immutable digest (verified 2026-12-24: Python 3.12.16, Debian 12 bookworm)
FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_SYSTEM_CERTS=1 \
    UV_TLS_CA_STORE=system \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    PIP_CERT=/etc/ssl/certs/ca-certificates.crt

# Public corporate root CA (present in host Windows Root store; non-secret). TLS verification stays ON.
COPY infra/certs/corporate-root-EFD954F9AF9B0F22.crt /usr/local/share/ca-certificates/corporate-root-EFD954F9AF9B0F22.crt
RUN update-ca-certificates && pip install --no-cache-dir "uv==0.14.0"

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    HOME=/tmp

COPY infra/certs/corporate-root-EFD954F9AF9B0F22.crt /usr/local/share/ca-certificates/corporate-root-EFD954F9AF9B0F22.crt
RUN update-ca-certificates && groupadd --gid 10001 moex && useradd --uid 10001 --gid moex --no-create-home moex

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/src /app/src
COPY pyproject.toml alembic.ini README.md ./
COPY migrations ./migrations
COPY config ./config
COPY third_party ./third_party

USER 10001
EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=6 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).read()"]

CMD ["uvicorn", "moex_agent.api.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
