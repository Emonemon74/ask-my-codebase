FROM python:3.13-slim
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY amc ./amc
RUN uv sync --frozen --no-dev
# Download the embedding model and the tree-sitter grammars at build time, so the first visitor doesn't wait.
RUN uv run python -c "from amc.index import get_model; get_model(); \
from amc.chunker import LANGS, _parser; [_parser(l) for l in set(LANGS.values())]"
ENV PORT=8000
EXPOSE 8000
CMD ["sh", "-c", "uv run uvicorn amc.api:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips='*'"]
