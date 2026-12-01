"""Runtime settings, read from environment variables or a local .env file."""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    data_dir: Path = Path(__file__).resolve().parent.parent / "data"

    # Embeddings run locally (ONNX via fastembed), so indexing costs nothing per call.
    embed_model: str = "BAAI/bge-small-en-v1.5"

    # Answers come from any OpenAI-compatible chat endpoint (Groq by default).
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_api_key: str = ""
    llm_model: str = "openai/gpt-oss-120b"

    # Optional: raises GitHub's API limit from 60 to 5000 requests/hour.
    github_token: str = ""

    # Limits that keep a public demo safe and cheap.
    max_download_mb: int = 40
    max_file_kb: int = 200
    max_files: int = 4000
    max_chunks: int = 20000


settings = Settings()
