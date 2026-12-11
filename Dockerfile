# syntax=docker/dockerfile:1

ARG PYTHON_IMAGE=python:3.14-slim

FROM ${PYTHON_IMAGE} AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev --no-editable


FROM ${PYTHON_IMAGE} AS runtime

ARG VERSION=0.1.2
LABEL org.opencontainers.image.title="twitty" \
      org.opencontainers.image.description="Twitter/X tracking and multi-channel notification platform." \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later" \
      org.opencontainers.image.source="https://github.com/0xuwin/twitty"

ENV PATH="/app/.venv/bin:${PATH}" \
    TWITTY_DATA_DIR="/data" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd --gid 10001 twitty \
    && useradd --uid 10001 --gid 10001 --home-dir /data --no-create-home --shell /usr/sbin/nologin twitty \
    && mkdir -p /data \
    && chown 10001:10001 /data \
    && chmod 0700 /data

COPY --from=builder --chown=10001:10001 /app/.venv /app/.venv

USER 10001:10001
WORKDIR /data
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD ["python", "-c", "import sys; from pathlib import Path; from twitty.runtime import send_control_sync; r = send_control_sync(Path('/data/ctl.sock'), 'status', {}, timeout=3.0); h = (r or {}).get('health') or {}; bad = any((v.get('error_streak') or 0) >= 10 for g in ('polls', 'channels') for v in (h.get(g) or {}).values()); sys.exit(0 if r and r.get('ok') and not bad else 1)"]

ENTRYPOINT ["twitty"]
CMD ["serve", "--poll-interval", "30"]
