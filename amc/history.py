"""Saved conversations and PR reviews, plus read-only share links.

Every owner route filters by the signed-in user, so another user's id gives 404 (not 403: don't reveal that
it exists). A share link is a random 128-bit token; revoking it makes the old link stop working.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from . import db as dbm
from .auth import require_user
from .db import Conversation, Message, Review, User, get_db, new_share_token, now

router = APIRouter(prefix="/api")
MAX_LIST = 100


@contextmanager
def session_scope() -> Iterator[Session]:
    """A session outside a request's dependency scope (e.g. inside a streaming response)."""
    with dbm._sessions()() as s:
        yield s


# ---------------------------------------------------------------- used by api.py while answering
def own_conversation_id(s: Session, user_id: int, conversation_id: str | None, repo_id: str) -> str | None:
    """The given conversation's id if it belongs to this user and repo, else None (a new one will be started)."""
    if not conversation_id:
        return None
    conv = s.scalar(select(Conversation).where(Conversation.id == conversation_id, Conversation.user_id == user_id))
    return conv.id if conv is not None and conv.repo_id == repo_id else None


def create_conversation(s: Session, user_id: int, repo_id: str, slug: str, question: str) -> str:
    conv = Conversation(user_id=user_id, repo_id=repo_id, repo_slug=slug, title=question.strip()[:120] or "Untitled")
    s.add(conv)
    s.commit()
    return conv.id
    conv = Conversation(user_id=user_id, repo_id=repo_id, repo_slug=slug, title=question.strip()[:120] or "Untitled")
    s.add(conv)
    s.commit()
    return conv.id


def save_turn(
    s: Session, conversation_id: str, question: str, answer: str, sources: list, graph: list, **timing
) -> None:
    conv = s.get(Conversation, conversation_id)
    if conv is None:
        return
    s.add(
        Message(
            conversation_id=conversation_id, question=question, answer=answer, sources=sources, graph=graph, **timing
        )
    )
    conv.updated_at = now()
    s.commit()


def save_review(s: Session, user_id: int, pr_url: str, repo_id: str, title: str, result: dict) -> str:
    review = Review(user_id=user_id, pr_url=pr_url, repo_id=repo_id, title=title[:300], result=result)
    s.add(review)
    s.commit()
    return review.id


# ---------------------------------------------------------------- conversations
def _own_conversation(db: Session, user: User, cid: str) -> Conversation:
    conv = db.scalar(
        select(Conversation)
        .where(Conversation.id == cid, Conversation.user_id == user.id)
        .options(selectinload(Conversation.messages))
    )
    if conv is None:
        raise HTTPException(404, "Conversation not found.")
    return conv


@router.get("/conversations")
def list_conversations(repo_id: str | None = None, user: User = Depends(require_user), db: Session = Depends(get_db)):
    q = select(Conversation).where(Conversation.user_id == user.id)
    if repo_id:
        q = q.where(Conversation.repo_id == repo_id)
    return [c.summary() for c in db.scalars(q.order_by(Conversation.updated_at.desc()).limit(MAX_LIST))]


@router.get("/conversations/{cid}")
def get_conversation(cid: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    conv = _own_conversation(db, user, cid)
    return {**conv.summary(), "share_token": conv.share_token, "messages": [m.view() for m in conv.messages]}


@router.delete("/conversations/{cid}")
def delete_conversation(cid: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    db.delete(_own_conversation(db, user, cid))
    db.commit()
    return {"ok": True}


@router.post("/conversations/{cid}/share")
def share_conversation(cid: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    conv = _own_conversation(db, user, cid)
    conv.share_token = conv.share_token or new_share_token()
    db.commit()
    return {"token": conv.share_token}


@router.delete("/conversations/{cid}/share")
def unshare_conversation(cid: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    conv = _own_conversation(db, user, cid)
    conv.share_token = None
    db.commit()
    return {"ok": True}


@router.get("/shared/c/{token}")
def shared_conversation(token: str, db: Session = Depends(get_db)):
    conv = db.scalar(
        select(Conversation).where(Conversation.share_token == token).options(selectinload(Conversation.messages))
    )
    if conv is None:
        raise HTTPException(404, "This link doesn't exist or was turned off.")
    owner = db.get(User, conv.user_id)
    summary = {k: v for k, v in conv.summary().items() if k != "shared"}
    return {**summary, "owner": owner.login if owner else None, "messages": [m.view() for m in conv.messages]}


# ---------------------------------------------------------------- reviews
def _own_review(db: Session, user: User, rid: str) -> Review:
    review = db.scalar(select(Review).where(Review.id == rid, Review.user_id == user.id))
    if review is None:
        raise HTTPException(404, "Review not found.")
    return review


@router.get("/reviews")
def list_reviews(user: User = Depends(require_user), db: Session = Depends(get_db)):
    q = select(Review).where(Review.user_id == user.id).order_by(Review.created_at.desc()).limit(MAX_LIST)
    return [r.summary() for r in db.scalars(q)]


@router.get("/reviews/{rid}")
def get_review(rid: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    review = _own_review(db, user, rid)
    return {**review.summary(), "share_token": review.share_token, "result": review.result}


@router.delete("/reviews/{rid}")
def delete_review(rid: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    db.delete(_own_review(db, user, rid))
    db.commit()
    return {"ok": True}


@router.post("/reviews/{rid}/share")
def share_review(rid: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    review = _own_review(db, user, rid)
    review.share_token = review.share_token or new_share_token()
    db.commit()
    return {"token": review.share_token}


@router.delete("/reviews/{rid}/share")
def unshare_review(rid: str, user: User = Depends(require_user), db: Session = Depends(get_db)):
    review = _own_review(db, user, rid)
    review.share_token = None
    db.commit()
    return {"ok": True}


@router.get("/shared/r/{token}")
def shared_review(token: str, db: Session = Depends(get_db)):
    review = db.scalar(select(Review).where(Review.share_token == token))
    if review is None:
        raise HTTPException(404, "This link doesn't exist or was turned off.")
    owner = db.get(User, review.user_id)
    summary = {k: v for k, v in review.summary().items() if k != "shared"}
    return {**summary, "owner": owner.login if owner else None, "result": review.result}
