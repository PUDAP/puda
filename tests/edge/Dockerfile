# Build from the repository root (compose.yml sets the context) so uv can
# resolve the workspace `puda` source in libs/python-sdk.
FROM python:3.14-slim-bookworm

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_NO_SYNC=1

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

COPY pyproject.toml uv.lock ./
COPY libs/python-sdk ./libs/python-sdk
COPY tests/edge ./tests/edge

RUN uv sync --frozen --no-dev --package test-edge

WORKDIR /app/tests/edge
RUN chmod +x docker-entrypoint.sh

ENTRYPOINT ["./docker-entrypoint.sh"]
