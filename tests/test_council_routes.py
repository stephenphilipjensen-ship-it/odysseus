"""Council routes — record/history/delete behavior and owner scoping.

The council itself (models judging each other) runs client-side over the
compare machinery; these routes only persist outcomes. Pin the payload
validation on /api/council/record and the strict-ownership rules on
history/delete: a Council row must never be readable or deletable by a
different user, matching compare's Comparison scoping.
"""
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.database import Base, Council
from routes.council_routes import setup_council_routes
from tests.helpers.sqlite_db import make_temp_sqlite


def _make_client(monkeypatch):
    """Fresh app + file-backed temp DB. Returns (client, current, SessionLocal);
    flip current["user"] to switch the authenticated user between requests."""
    SessionLocal, engine, tmpfile = make_temp_sqlite(Base.metadata)
    monkeypatch.setattr("routes.council_routes.SessionLocal", SessionLocal)

    current = {"user": "alice"}
    monkeypatch.setattr(
        "routes.council_routes.get_current_user", lambda _req: current["user"]
    )

    app = FastAPI()
    app.include_router(setup_council_routes())
    client = TestClient(app)
    # Keep engine/tmpfile alive for the test's duration via the client object.
    client._council_db_refs = (engine, tmpfile)
    return client, current, SessionLocal


def _payload(**overrides):
    body = {
        "prompt": "Which came first?",
        "members": ["model-a", "model-b", "model-c"],
        "votes": [1, 2, 1],
        "winner": "model-b",
        "is_blind": True,
    }
    body.update(overrides)
    return body


# ── /record ──────────────────────────────────────────────────────────


def test_record_persists_owner_stamped_row(monkeypatch):
    client, current, SessionLocal = _make_client(monkeypatch)
    current["user"] = "alice"

    resp = client.post("/api/council/record", json=_payload())
    assert resp.status_code == 200
    council_id = resp.json()["id"]

    db = SessionLocal()
    try:
        row = db.query(Council).filter(Council.id == council_id).first()
        assert row is not None
        assert row.owner == "alice"
        assert row.winner == "model-b"
        assert row.is_blind is True
        assert row.voted_at is not None
    finally:
        db.close()


def test_record_truncates_prompt(monkeypatch):
    client, _current, SessionLocal = _make_client(monkeypatch)

    resp = client.post("/api/council/record", json=_payload(prompt="x" * 2000))
    assert resp.status_code == 200

    db = SessionLocal()
    try:
        row = db.query(Council).first()
        assert len(row.prompt) == 500
    finally:
        db.close()


def test_record_allows_abstentions_and_tie(monkeypatch):
    client, _current, _SessionLocal = _make_client(monkeypatch)
    resp = client.post(
        "/api/council/record",
        json=_payload(votes=[None, None, 0], winner="tie"),
    )
    assert resp.status_code == 200


def test_record_rejects_bad_payloads(monkeypatch):
    client, _current, _SessionLocal = _make_client(monkeypatch)

    # Fewer than 3 members — a 2-model council is a forced tie by design.
    resp = client.post(
        "/api/council/record",
        json=_payload(members=["a", "b"], votes=[1, 0]),
    )
    assert resp.status_code == 422

    # votes length must match members length.
    resp = client.post("/api/council/record", json=_payload(votes=[1, 2]))
    assert resp.status_code == 422

    # Vote index out of range.
    resp = client.post("/api/council/record", json=_payload(votes=[1, 2, 5]))
    assert resp.status_code == 422

    # A judge voting for itself is malformed — the client scores self-votes
    # as abstentions before recording.
    resp = client.post("/api/council/record", json=_payload(votes=[0, 2, 1]))
    assert resp.status_code == 422

    # Winner must be "tie" or one of the members.
    resp = client.post("/api/council/record", json=_payload(winner="model-z"))
    assert resp.status_code == 422


# ── /history + delete owner scoping ──────────────────────────────────


def test_history_is_owner_scoped(monkeypatch):
    client, current, _SessionLocal = _make_client(monkeypatch)

    current["user"] = "alice"
    assert client.post("/api/council/record", json=_payload()).status_code == 200

    current["user"] = "bob"
    assert client.get("/api/council/history").json() == []

    current["user"] = "alice"
    rows = client.get("/api/council/history").json()
    assert len(rows) == 1
    assert rows[0]["winner"] == "model-b"
    assert rows[0]["members"] == ["model-a", "model-b", "model-c"]
    assert rows[0]["votes"] == [1, 2, 1]


def test_delete_is_owner_scoped(monkeypatch):
    client, current, SessionLocal = _make_client(monkeypatch)

    current["user"] = "alice"
    council_id = client.post("/api/council/record", json=_payload()).json()["id"]

    # Another user gets a 404 (not 403 — existence must not be confirmed)
    # and the row survives.
    current["user"] = "bob"
    assert client.delete(f"/api/council/{council_id}").status_code == 404
    db = SessionLocal()
    try:
        assert db.query(Council).filter(Council.id == council_id).count() == 1
    finally:
        db.close()

    # The owner can delete it.
    current["user"] = "alice"
    assert client.delete(f"/api/council/{council_id}").status_code == 200
    db = SessionLocal()
    try:
        assert db.query(Council).filter(Council.id == council_id).count() == 0
    finally:
        db.close()


def test_delete_unknown_id_404(monkeypatch):
    client, _current, _SessionLocal = _make_client(monkeypatch)
    assert client.delete("/api/council/nope").status_code == 404


def test_setup_twice_registers_no_duplicate_routes(monkeypatch):
    """The compare router is module-global and duplicates routes when its
    setup runs twice; the council setup creates the router inside the setup
    function specifically to avoid that. Pin it."""
    r1 = setup_council_routes()
    r2 = setup_council_routes()
    assert len(r1.routes) == len(r2.routes) == 3
