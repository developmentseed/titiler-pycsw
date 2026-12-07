ARG PYTHON_VERSION=3.12

# uv as a named stage so its version is pinned in one FROM line
FROM ghcr.io/astral-sh/uv:0.9 AS uv

FROM python:${PYTHON_VERSION}-slim AS builder

COPY --from=uv /uv /usr/local/bin/uv

# Install from uv.lock into /opt/venv, against the base image's interpreter
# (same base in both stages, so the venv's python symlink stays valid).
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /src

# dependencies first, so editing the source does not invalidate this layer
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --extra uvicorn --no-install-project

COPY titiler ./titiler
RUN uv sync --frozen --no-dev --extra uvicorn --no-editable


FROM python:${PYTHON_VERSION}-slim

LABEL org.opencontainers.image.source="https://github.com/developmentseed/titiler-pycsw" \
      org.opencontainers.image.description="TiTiler backed by a pycsw STAC API" \
      org.opencontainers.image.licenses="MIT"

# libexpat1: rasterio's manylinux wheels link against it, python:*-slim omits it
# curl: container HEALTHCHECK and in-pod debugging
RUN apt-get update && apt-get install -y --no-install-recommends curl libexpat1 \
    && rm -rf /var/lib/apt/lists/*

# Fixed numeric uid/gid so Kubernetes `runAsNonRoot` can verify it
RUN groupadd --gid 65532 titiler \
    && useradd --uid 65532 --gid titiler --no-create-home \
       --home-dir /nonexistent --shell /usr/sbin/nologin titiler

COPY --from=builder /opt/venv /opt/venv

# uvicorn reads UVICORN_HOST / UVICORN_PORT and WEB_CONCURRENCY (worker count)
# from the environment, so all three can be overridden at run time without
# replacing the command.
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UVICORN_HOST=0.0.0.0 \
    UVICORN_PORT=8081 \
    WEB_CONCURRENCY=1 \
    CPL_TMPDIR=/tmp

# Nothing under /app is written to: the image runs with a read-only root
# filesystem as long as /tmp is writable.
WORKDIR /app
USER 65532:65532

EXPOSE 8081

# /healthz answers 200 even when pycsw is down (see `pycsw_online` in the body);
# a failure here means the server itself is not answering.
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD curl -fsS -o /dev/null --max-time 8 "http://127.0.0.1:${UVICORN_PORT}/healthz" || exit 1

CMD ["uvicorn", "titiler.pycsw.main:app"]
