# routes/council_routes.py
"""Council routes — persistence for compare-mode council verdicts.

The council itself runs client-side on top of compare: the existing [CMP]
sessions answer the prompt, then each model judges the anonymized answers
and votes (static/js/compare/council.js). Endpoint resolution, credential
scoping, and streaming all reuse the compare/session machinery, so these
routes only record, list, and delete the outcomes.
"""
import json
import uuid
from datetime import datetime
from typing import List, Optional
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
import logging

from core.database import Council, SessionLocal
from src.auth_helpers import get_current_user

logger = logging.getLogger(__name__)

# Mirrors the compare grid's maximum pane count (compare-grid data-cols).
MAX_COUNCIL_MEMBERS = 8
# A 2-member council is degenerate: each judge may not vote for itself, so
# every round is a forced 1-1 tie. Three is the smallest meaningful council.
MIN_COUNCIL_MEMBERS = 3


class CouncilRecordRequest(BaseModel):
    prompt: str
    members: List[str]            # model display names, pane order
    votes: List[Optional[int]]    # votes[i] = member index judge i voted for; null = abstained
    winner: str                   # member display name, or "tie"
    is_blind: bool = True


def setup_council_routes():
    """Setup council routes. The router is created here (not module-global)
    so calling setup twice can't register duplicate routes."""
    router = APIRouter(prefix="/api/council", tags=["council"])

    @router.post("/record")
    def record_council(request: Request, body: CouncilRecordRequest):
        """Record a finished council verdict from the frontend."""
        user = get_current_user(request)

        n = len(body.members)
        if not (MIN_COUNCIL_MEMBERS <= n <= MAX_COUNCIL_MEMBERS):
            raise HTTPException(
                422, f"members must have {MIN_COUNCIL_MEMBERS}-{MAX_COUNCIL_MEMBERS} entries"
            )
        if len(body.votes) != n:
            raise HTTPException(422, "votes must have one entry per member")
        for judge, vote in enumerate(body.votes):
            if vote is None:
                continue
            if not (0 <= vote < n):
                raise HTTPException(422, "vote index out of range")
            if vote == judge:
                # The client already discards self-votes as abstentions; a
                # payload that still carries one is malformed.
                raise HTTPException(422, "a judge cannot vote for itself")
        if body.winner != "tie" and body.winner not in body.members:
            raise HTTPException(422, "winner must be 'tie' or one of members")

        council_id = str(uuid.uuid4())
        db = SessionLocal()
        try:
            row = Council(
                id=council_id,
                prompt=body.prompt[:500],
                members=json.dumps(body.members),
                votes=json.dumps(body.votes),
                winner=body.winner,
                is_blind=body.is_blind,
                voted_at=datetime.utcnow(),
                owner=user,
            )
            db.add(row)
            db.commit()
        finally:
            db.close()

        return {"status": "ok", "id": council_id}

    @router.get("/history")
    def list_councils(request: Request):
        """List past council verdicts."""
        user = get_current_user(request)
        db = SessionLocal()
        try:
            q = db.query(Council)
            # SECURITY: strict ownership, matching compare history — shared
            # null-owner rows would leak verdicts across users.
            if user:
                q = q.filter(Council.owner == user)
            rows = q.order_by(Council.created_at.desc()).limit(50).all()
            return [
                {
                    "id": c.id,
                    "prompt": c.prompt[:100],
                    "members": json.loads(c.members) if c.members else [],
                    "votes": json.loads(c.votes) if c.votes else [],
                    "winner": c.winner,
                    "is_blind": c.is_blind,
                    "voted_at": c.voted_at.isoformat() if c.voted_at else None,
                    "created_at": c.created_at.isoformat() if c.created_at else None,
                }
                for c in rows
            ]
        finally:
            db.close()

    @router.delete("/{council_id}")
    def delete_council(request: Request, council_id: str):
        """Delete a council verdict."""
        user = get_current_user(request)
        db = SessionLocal()
        try:
            row = db.query(Council).filter(Council.id == council_id).first()
            if not row:
                raise HTTPException(404, "Council not found")
            # SECURITY: strict ownership — 404 (not 403) so another user's
            # ids aren't confirmed to exist.
            if user and row.owner != user:
                raise HTTPException(404, "Council not found")
            db.delete(row)
            db.commit()
            return {"status": "deleted"}
        finally:
            db.close()

    return router
