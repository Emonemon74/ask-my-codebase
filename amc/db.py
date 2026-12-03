"""Database: users, saved conversations and PR reviews, share links.

SQLAlchemy 2 models; the schema is created by Alembic migrations (migrations/), the same files for SQLite
(default, tests) and Postgres (docker-compose.yml, production). JSON columns hold API payloads as returned.
"""

import secrets
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from functools import cache
from pathlib import Path

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

from .config import settings


def now() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    return uuid.uuid4().hex


def new_share_token() -> str:
    return secrets.token_urlsafe(16)  # 128 bits: unguessable


def _likely_broken(result: dict) -> int:
    from .impact import likely_broken  # late import: impact pulls in the search stack

    return likely_broken(result)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    github_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    login: Mapped[str] = mapped_column(String(100))
    name: Mapped[str | None] = mapped_column(String(200))
    avatar_url: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_login_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    def public(self) -> dict:
        return {"id": self.id, "login": self.login, "name": self.name, "avatar_url": self.avatar_url}


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    repo_id: Mapped[str] = mapped_column(String(200))
    repo_slug: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(200))
    share_token: Mapped[str | None] = mapped_column(String(40), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)

    messages: Mapped[list["Message"]] = relationship(
        back_populates="conversation", order_by="Message.id", cascade="all, delete-orphan"
    )

    def summary(self) -> dict:
        return {
            "id": self.id,
            "repo_id": self.repo_id,
            "repo_slug": self.repo_slug,
            "title": self.title,
            "shared": self.share_token is not None,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text, default="")
    sources: Mapped[list] = mapped_column(JSON, default=list)
    graph: Mapped[list] = mapped_column(JSON, default=list)
    model: Mapped[str | None] = mapped_column(String(100))
    first_token_ms: Mapped[int | None] = mapped_column(Integer)
    total_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    conversation: Mapped[Conversation] = relationship(back_populates="messages")

    def view(self) -> dict:
        return {
            "question": self.question,
            "answer": self.answer,
            "sources": self.sources,
            "graph": self.graph,
            "model": self.model,
            "first_token_ms": self.first_token_ms,
            "total_ms": self.total_ms,
            "created_at": self.created_at.isoformat(),
        }


class Review(Base):
    __tablename__ = "reviews"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    pr_url: Mapped[str] = mapped_column(String(300))
    repo_id: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(300))
    result: Mapped[dict] = mapped_column(JSON)
    share_token: Mapped[str | None] = mapped_column(String(40), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)

    def summary(self) -> dict:
        s = self.result.get("summary", {})
        return {
            "id": self.id,
            "pr_url": self.pr_url,
            "repo_id": self.repo_id,
            "title": self.title,
            "shared": self.share_token is not None,
            "created_at": self.created_at.isoformat(),
            "changed": s.get("changed_symbols", 0),
            "affected": s.get("affected", 0),
            "tests": s.get("tests", 0),
            "likely_broken": _likely_broken(self.result),
        }


class BotRun(Base):
    """One analysis by the GitHub PR bot: a pull request at one head commit. Unique per (repo, PR, commit), so a
    re-delivered or repeated event never analyses or comments twice; comment_id lets later pushes edit one comment."""

    __tablename__ = "bot_runs"
    __table_args__ = (UniqueConstraint("repo_full", "pr_number", "head_sha", name="uq_bot_run_commit"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    installation_id: Mapped[int] = mapped_column(BigInteger)
    repo_full: Mapped[str] = mapped_column(String(200), index=True)
    pr_number: Mapped[int] = mapped_column(Integer)
    head_sha: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued | running | done | error | skipped
    detail: Mapped[str] = mapped_column(Text, default="")
    comment_id: Mapped[int | None] = mapped_column(BigInteger)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    def view(self) -> dict:
        return {
            "repo": self.repo_full,
            "pr": self.pr_number,
            "head_sha": self.head_sha,
            "status": self.status,
            "detail": self.detail,
            "summary": self.summary,
            "created_at": self.created_at.isoformat(),
        }


# ---------------------------------------------------------------- engine and sessions
def database_url() -> str:
    if settings.database_url:
        return settings.database_url
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{(settings.data_dir / 'app.db').as_posix()}"


@cache
def engine() -> Engine:
    url = database_url()
    eng = create_engine(
        url, pool_pre_ping=True, connect_args={"check_same_thread": False} if url.startswith("sqlite") else {}
    )
    if url.startswith("sqlite"):

        @event.listens_for(eng, "connect")
        def _fk_on(conn, _record):  # SQLite ignores foreign keys (and ON DELETE CASCADE) unless asked
            conn.execute("PRAGMA foreign_keys=ON")

    return eng


@cache
def _sessions() -> sessionmaker[Session]:
    return sessionmaker(bind=engine(), expire_on_commit=False)


def get_db() -> Iterator[Session]:
    """FastAPI dependency: one session per request."""
    with _sessions()() as db:
        yield db


def migrate() -> None:
    """Bring the schema up to date (Alembic `upgrade head`)."""
    from alembic import command
    from alembic.config import Config

    root = Path(__file__).resolve().parent.parent
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", database_url())
    command.upgrade(cfg, "head")
