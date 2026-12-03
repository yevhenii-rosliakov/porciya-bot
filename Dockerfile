# syntax=docker/dockerfile:1.7

FROM ghcr.io/astral-sh/uv:0.13 AS uv

# ---- build: resolve and install dependencies into /app/.venv -----------------------------
FROM python:3.12-slim AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# ---- runtime ----------------------------------------------------------------------------
FROM python:3.12-slim AS runtime
ARG VERSION=dev
LABEL org.opencontainers.image.title="porciya-bot" \
      org.opencontainers.image.description="Humorous Telegram meal-review bot powered by Claude" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}"

RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid 10001 --home-dir /app --shell /usr/sbin/nologin app \
 && mkdir -p /data && chown 10001:10001 /data

WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY locales ./locales
COPY prompts ./prompts
COPY migrations ./migrations
COPY changelog.yaml ./
COPY alembic.ini ./

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RESOURCES_DIR=/app \
    DB_PATH=/data/porciya.db \
    HEALTH_PORT=8080

USER 10001:10001
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-c", "import os,urllib.request;urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"HEALTH_PORT\",\"8080\")}/healthz',timeout=3)"]
ENTRYPOINT ["porciya-bot"]
