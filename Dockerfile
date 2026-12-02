# API image (also used for `amc-worker`). Build: docker build -t ask-my-codebase-api .
FROM python:3.13-slim AS base
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1 \
    MODELS_DIR=/opt/amc/models PARSERS_DIR=/opt/amc/parsers
WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY amc ./amc
COPY migrations ./migrations
COPY alembic.ini ./
RUN uv sync --frozen --no-dev

# Bake the embedding model and every tree-sitter parser into the image (outside /app/data, so a data volume
# can't hide them), then hand them to the unprivileged user that runs the app.
RUN uv run python -c "from amc.index import get_model; get_model(); \
from amc.chunker import LANGS, _parser; [_parser(l) for l in set(LANGS.values())]" \
 && useradd --system --uid 10001 --home /app app \
 && mkdir -p /app/data && chown -R app:app /app/data /opt/amc

USER app
ENV PORT=8000 TRUSTED_PROXIES=1
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import urllib.request,os; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/api/healthz', timeout=4)"
CMD ["sh", "-c", "exec /app/.venv/bin/uvicorn amc.api:app --host 0.0.0.0 --port ${PORT}"]
