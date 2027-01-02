# Official 1Password CLI v2 binary for headless OP_SERVICE_ACCOUNT_TOKEN access.
FROM 1password/op:2 AS op-bin

# Official uv binary for reproducible Python dependency installs.
FROM ghcr.io/astral-sh/uv:latest AS uv-bin

FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:/usr/local/bin:${PATH}"

WORKDIR /app

# Create non-root runtime user (uid/gid 1000) for safe bind-mounted data/.
RUN groupadd --gid 1000 atrium \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin atrium

COPY --from=op-bin /usr/local/bin/op /usr/local/bin/op
COPY --from=uv-bin /uv /uvx /usr/local/bin/

# Install locked runtime dependencies first to maximize Docker layer caching.
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

# Copy application package and install the project into /opt/venv.
COPY atrium ./atrium
RUN uv sync --frozen --no-dev \
    && mkdir -p /app/data \
    && chown -R atrium:atrium /app /opt/venv

USER atrium

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).read()" || exit 1

# Container binds 0.0.0.0 so host loopback forward and shared Docker network (Slate) can reach it.
# Publish only 127.0.0.1:8000:8000 on the VPS host and expose privately via Tailscale Serve.
CMD ["atrium", "serve", "--host", "0.0.0.0", "--port", "8000"]
