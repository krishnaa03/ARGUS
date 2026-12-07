FROM scratch AS certs

FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.5.14 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends build-essential && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY agents/ ./agents/
RUN uv sync --frozen --no-dev

FROM python:3.12-slim
COPY --from=certs / /usr/local/share/ca-certificates/
RUN update-ca-certificates
RUN groupadd --system --gid 10001 argus && useradd --system --uid 10001 --gid argus --create-home argus
WORKDIR /app
COPY --from=builder --chown=argus:argus /app/.venv /app/.venv
COPY --chown=argus:argus agents/ ./agents/
COPY --chown=argus:argus infra/topology.yaml ./infra/topology.yaml
RUN mkdir -p /data/chroma /data/fastembed /app/docs/postmortems /home/argus/.cache && chown -R argus:argus /data /app/docs /home/argus
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/home/argus \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    FASTEMBED_CACHE_PATH=/data/fastembed
USER argus
CMD ["argus-dashboard"]
