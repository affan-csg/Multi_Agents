"""Tests for POST /companies/{domain}/rescore -- locks in the HTTP contract
(status codes, request/response shape, run_id passthrough) without a real
Supabase project or Gemini call. rescore.rescore_domain's own behavior is
covered by test_rescore.py; here we only check api.py wires the route to it
correctly and maps outcomes to HTTP status the way company_detail-adjacent
routes already do.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from csg import api, db, rescore as rescore_mod


class _FakeConn:
    def close(self):
        pass


@pytest.fixture
def client():
    with TestClient(api.app) as c:
        yield c


@pytest.fixture(autouse=True)
def _stub_db(monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: _FakeConn())
    monkeypatch.setattr(api, "load_config", lambda: object())


def test_rescore_route_returns_scored_result(monkeypatch, client):
    captured = {}

    async def fake_rescore_domain(conn, cfg, domain, *, run_id=None, qualify=False, now=None):
        captured["domain"] = domain
        captured["run_id"] = run_id
        captured["qualify"] = qualify
        return {"outcome": "scored", "domain": domain, "run_id": "rescore-abc", "score": 72.0, "tier": "B"}

    monkeypatch.setattr(rescore_mod, "rescore_domain", fake_rescore_domain)

    r = client.post("/companies/acme.com/rescore", json={})
    assert r.status_code == 200
    body = r.json()
    assert body["outcome"] == "scored"
    assert body["run_id"] == "rescore-abc"
    assert captured["domain"] == "acme.com"
    assert captured["run_id"] is None
    assert captured["qualify"] is False


def test_rescore_route_passes_run_id_and_qualify_through(monkeypatch, client):
    captured = {}

    async def fake_rescore_domain(conn, cfg, domain, *, run_id=None, qualify=False, now=None):
        captured["run_id"] = run_id
        captured["qualify"] = qualify
        return {"outcome": "scored", "domain": domain, "run_id": run_id, "score": 90.0, "tier": "A",
                "qualification": {"outcome": "qualified"}}

    monkeypatch.setattr(rescore_mod, "rescore_domain", fake_rescore_domain)

    r = client.post("/companies/acme.com/rescore", json={"run_id": "rescore-existing", "qualify": True})
    assert r.status_code == 200
    assert captured["run_id"] == "rescore-existing"
    assert captured["qualify"] is True
    assert r.json()["qualification"]["outcome"] == "qualified"


def test_rescore_route_404s_for_missing_company(monkeypatch, client):
    async def fake_rescore_domain(conn, cfg, domain, *, run_id=None, qualify=False, now=None):
        return {"outcome": "missing_company", "domain": domain, "run_id": None}

    monkeypatch.setattr(rescore_mod, "rescore_domain", fake_rescore_domain)

    r = client.post("/companies/ghost.com/rescore", json={})
    assert r.status_code == 404


def test_rescore_route_reports_never_scored_without_error(monkeypatch, client):
    async def fake_rescore_domain(conn, cfg, domain, *, run_id=None, qualify=False, now=None):
        return {"outcome": "never_scored", "domain": domain, "run_id": None}

    monkeypatch.setattr(rescore_mod, "rescore_domain", fake_rescore_domain)

    r = client.post("/companies/never-scored.com/rescore", json={})
    assert r.status_code == 200
    assert r.json()["outcome"] == "never_scored"
