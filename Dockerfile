FROM python:3.11-slim-trixie

COPY --from=ghcr.io/astral-sh/uv:0.13.1 \
    /uv /uvx /usr/local/bin/

ENV UV_PYTHON_DOWNLOADS=0 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ripgrep \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml uv.lock ./

RUN uv sync --locked --no-dev --no-install-project

# Only what runs in the container: the tools, the access rules and the stdio server.
COPY src/project_explorer/__init__.py project_explorer/__init__.py
COPY src/project_explorer/core project_explorer/core

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH=/app \
    PROJECT_ROOT=/workspace

USER 65534:65534

CMD ["python", "-P", "-m", "project_explorer.core.server"]
