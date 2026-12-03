"""Runtime settings, read from environment variables or a local .env file."""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    data_dir: Path = Path(__file__).resolve().parent.parent / "data"

    # Embeddings run locally (ONNX via fastembed), so indexing costs nothing per call.
    embed_model: str = "BAAI/bge-small-en-v1.5"
    # Where downloaded model files and tree-sitter parsers live. Empty = data/models and the parser library's own
    # cache. The Docker image bakes both into /opt/amc, outside the data volume, so a volume never hides them.
    models_dir: str = ""
    parsers_dir: str = ""

    # Answers come from any OpenAI-compatible chat endpoint (Groq by default).
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_api_key: str = ""
    llm_model: str = "openai/gpt-oss-120b"
    # Tried in order when the main model is rate-limited (each model has its own daily/minute budget on Groq's
    # free tier; the main model alone allows ~200k tokens/day, about 30 answers). Empty = no fallback.
    llm_fallback_models: str = "qwen/qwen3.8-27b,openai/gpt-oss-20b"
    # Opt-in pacing for batch scripts (eval): keep estimated tokens per rolling minute under this. 0 = off.
    # Groq's free tier allows 8,000 tokens/minute; firing faster only buys rate-limit errors and back-offs.
    llm_tokens_per_minute: int = 0

    # Database: SQLite file by default (zero setup); docker-compose.yml runs Postgres:
    # DATABASE_URL=postgresql+psycopg://amc:amc@127.0.0.1:5434/amc
    database_url: str = ""

    # Sign in with GitHub (an OAuth app: github.com/settings/developers). Login is optional; without these the site
    # works as before and just has no saved history.
    github_client_id: str = ""
    github_client_secret: str = ""
    # Where browsers reach the web app; the OAuth callback is PUBLIC_URL + /api/auth/github/callback.
    public_url: str = "http://localhost:3010"
    # Signs session cookies. Set it in production; locally a random one is created in data/secret.key.
    secret_key: str = ""
    session_days: int = 30
    cookie_secure: bool = False  # True when served over HTTPS
    auto_migrate: bool = True  # run database migrations when the API starts
    preload_model: bool = True  # load the embedding model at startup (background) instead of on the first question

    # GitHub App for the PR bot (comments the impact of every pull request). Create it at
    # github.com/settings/apps/new; webhook URL: PUBLIC_URL + /api/github/webhook. See docs/BOT.md.
    github_app_id: str = ""
    github_app_private_key: str = ""  # PEM text (\n escapes allowed), or use the path below
    github_app_private_key_path: str = ""
    github_webhook_secret: str = ""
    bot_review_drafts: bool = False  # also analyse draft PRs
    bot_ai_review: bool = True  # add the AI-written review section (the lists never depend on it)
    bot_allowed_owners: str = ""  # comma-separated GitHub users/orgs the bot works for; empty = anyone who installs it
    bot_daily_runs_per_owner: int = 30  # analyses per repo owner per UTC day (protects the LLM quota); 0 = no limit
    bot_index_wait_seconds: int = 1200  # how long a bot job waits if the same commit is being indexed elsewhere

    # Optional: raises GitHub's API limit from 60 to 5000 requests/hour.
    github_token: str = ""

    # Limits that keep a public demo safe and cheap.
    max_download_mb: int = 40
    max_file_kb: int = 200
    max_files: int = 4000
    max_chunks: int = 20000
    # Retrieval options (measured in eval/README.md; off until they prove worth their cost).
    rewrite_queries: bool = False  # AI turns the question into likely code words before searching
    rewrite_cache: str = ""  # JSON file for cached rewrites; default data/rewrites.json
    rerank_model: str = ""  # e.g. "Xenova/ms-marco-MiniLM-L-6-v2"; empty = no reranking
    rerank_top: int = 15  # how many first-stage results the reranker re-scores
    rerank_fuse: bool = False  # blend the reranker's order with the first-stage order instead of replacing it
    # Graph-RAG (measured in eval/README.md): callers/callees of the top N hits compete for the k slots; 0 = off.
    graph_expand: int = 0
    graph_decay: float = 0.8  # an expanded piece scores this fraction of the hit that brought it in
    graph_slots: int = 0  # >0: keep the top k - N first-stage hits and give expansions the last N places
    max_repos: int = 40  # oldest indexed repos are deleted beyond this (keeps a public server's disk bounded)
    max_loaded_indexes: int = 4  # indexes kept in RAM at once; the rest reload from disk on demand
    max_parallel_jobs: int = 1  # per process: indexing is CPU/RAM heavy; others wait in a queue
    # Optional: a Redis queue + separate `amc-worker` processes for indexing, and rate limits shared by several
    # API processes. Unset = everything in the API process (fine for one machine). e.g. redis://127.0.0.1:6379/0
    redis_url: str = ""

    # Prometheus metrics: GET /metrics on the API; each worker serves its own on this port (0 = off).
    metrics_enabled: bool = True
    worker_metrics_port: int = 9100
    # Number of reverse proxies in front of the app (Railway/Render/nginx = 1). The client IP for rate
    # limiting is taken that many entries from the RIGHT of X-Forwarded-For, which a visitor can't fake.
    trusted_proxies: int = 0


settings = Settings()
