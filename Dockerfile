# syntax=docker/dockerfile:1
FROM ghcr.io/astral-sh/uv:0.10.4 AS uv

FROM python:3.12.12-slim-bookworm AS base
ENV VIRTUAL_ENV=/opt/venv \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN useradd --system --uid 10001 --user-group --no-create-home mengano \
    && mkdir /app/data \
    && chown mengano:mengano /app/data

FROM base AS evals
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-install-project
COPY src ./src
COPY evals ./evals
COPY tests ./tests
USER mengano
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "evals"]

FROM base AS app
RUN --mount=type=cache,target=/root/.cache/uv uv sync --locked --no-dev --no-install-project
COPY src ./src
USER mengano
