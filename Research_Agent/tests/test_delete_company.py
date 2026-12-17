"""Permanently deleting one company (db.delete_company, DELETE /companies/{domain}).

Offline. The database's own cascades are proven on a real PostgreSQL in
test_delete_company_postgres.py; the fake here spells them out.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from csg import api, db
from pg_fake import FakeConn
from test_dedupe import _Env

CASCADED = (
    "discovery_sources", "job_postings", "scores", "suppression", "qualifications",
    "qualification_attempts", "saved_companies", "contacts", "company_research_assessments",
    "company_evidence", "run_company_matches",
)


class CascadingConn(FakeConn):
    """pg_fake plus ON DELETE CASCADE from companies and the one `like` filter delete uses."""

    def _filter(self, table, filters):
        likes = {f: e[5:] for f, e in filters.items() if e.startswith("like.")}
        rows = super()._filter(table, {f: e for f, e in filters.items() if f not in likes})
        for field, pattern in likes.items():
            assert pattern.endswith("*"), pattern
            prefix = pattern[:-1].replace("\\_", "_")
            rows = [r for r in rows if str(r.get(field)).startswith(prefix)]
        return rows

    def delete(self, table, **filters):
        gone = [r.get("domain") for r in self._filter(table, filters)] if table == "companies" else []
        super().delete(table, **filters)
        for child in CASCADED:
            self.tables[child] = [r for r in self.tables.get(child, []) if r.get("domain") not in gone]


def seed(conn: CascadingConn, domain: str, run_id: str = "A", **company) -> None:
    conn.add("companies", {"domain": domain, "name": domain, "status": "scored", **company})
    conn.add("scores", {"domain": domain, "run_id": run_id})
    for table in CASCADED:
        if table not in ("scores", "suppression"):
            conn.add(table, {"domain": domain, "run_id": run_id})


def job(conn: CascadingConn, job_id: str, run_id: str, status: str = "done", kind: str = "discover",
        keys: tuple[str, ...] = ()) -> None:
    conn.add("agent_jobs", {"job_id": job_id, "run_id": run_id, "status": status, "kind": kind})
    conn.add("agent_job_checkpoints", *[{"job_id": job_id, "checkpoint_key": k} for k in keys])


def rows_for(conn: CascadingConn, domain: str) -> list[str]:
    return [t for t in (*CASCADED, "companies") if any(r.get("domain") == domain for r in conn.tables.get(t, []))]


def keys(conn: CascadingConn) -> set[str]:
    return {r["checkpoint_key"] for r in conn.tables.get("agent_job_checkpoints", [])}


def company_keys(domain: str) -> tuple[str, ...]:
    return (f"enrich:{domain}", f"site:{domain}", f"contacts:{domain}", f"auto:contacts:{domain}",
            f"reply:{domain}:identity", f"reply:{domain}:market")


@pytest.fixture
def conn():
    return CascadingConn()


def test_everything_about_the_company_goes_and_nothing_else_does(conn):
    seed(conn, "a.com")
    seed(conn, "b.com")
    conn.add("runs", {"run_id": "A"})
    shared = ("discovery", "advancement")
    job(conn, "j1", "A", keys=(*shared, *company_keys("a.com"), *company_keys("b.com")))

    assert db.delete_company(conn, "a.com") == {"domain": "a.com", "also_claimed_by": []}

    assert rows_for(conn, "a.com") == []
    assert set(rows_for(conn, "b.com")) == {*CASCADED, "companies"} - {"suppression"}
    assert keys(conn) == {*shared, *company_keys("b.com")}
    assert [r["run_id"] for r in conn.tables["runs"]] == ["A"]
    assert [j["job_id"] for j in conn.tables["agent_jobs"]] == ["j1"]


def test_a_similar_domain_keeps_its_checkpoints(conn):
    seed(conn, "a_b.com")
    seed(conn, "axb.com")
    job(conn, "j1", "A", keys=("reply:a_b.com:identity", "reply:axb.com:identity", "enrich:a_b.com.au"))
    db.delete_company(conn, "a_b.com")
    assert keys(conn) == {"reply:axb.com:identity", "enrich:a_b.com.au"}


def test_an_unknown_company_deletes_nothing(conn):
    seed(conn, "a.com")
    job(conn, "j1", "A", keys=("enrich:nope.com",))
    assert db.delete_company(conn, "nope.com") is None
    assert "companies" in rows_for(conn, "a.com") and keys(conn) == {"enrich:nope.com"}


def test_a_url_spelling_of_the_domain_finds_the_company(conn):
    seed(conn, "a.com")
    assert db.delete_company(conn, "WWW.A.com")["domain"] == "a.com"
    assert rows_for(conn, "a.com") == []


def test_a_suppressed_company_is_refused_and_untouched(conn):
    seed(conn, "a.com")
    conn.add("suppression", {"domain": "a.com"})
    job(conn, "j1", "A", keys=("enrich:a.com",))
    with pytest.raises(db.CompanyDeleteRefused, match="suppression"):
        db.delete_company(conn, "a.com")
    assert set(rows_for(conn, "a.com")) == {*CASCADED, "companies"}
    assert keys(conn) == {"enrich:a.com"}


@pytest.mark.parametrize("run_id, status, kind, held", [
    ("A", "pending", "qualify", ()),                  # its own run, any kind
    ("A", "quota_blocked", "discover", ()),
    ("Z", "running", "discover", ()),                 # any search in progress
    ("Z", "quota_blocked", "discover", ("enrich:a.com",)),
    ("Z", "reserving", "discover", ("enrich:a.com",)),
])
def test_unfinished_work_that_could_use_the_company_refuses(conn, run_id, status, kind, held):
    seed(conn, "a.com")
    job(conn, "j1", run_id, status=status, kind=kind, keys=held)
    with pytest.raises(db.CompanyDeleteRefused, match="in progress"):
        db.delete_company(conn, "a.com")
    assert "companies" in rows_for(conn, "a.com") and keys(conn) == set(held)


def test_a_matching_runs_active_job_refuses(conn):
    seed(conn, "a.com")
    conn.add("run_company_matches", {"run_id": "B", "domain": "a.com"})
    job(conn, "j1", "B", status="pending", kind="contacts")
    with pytest.raises(db.CompanyDeleteRefused):
        db.delete_company(conn, "a.com")


@pytest.mark.parametrize("run_id, status, kind", [
    ("Z", "quota_blocked", "discover"),     # would otherwise block deletion until someone resumed it
    ("Z", "pending", "discover"),           # reads the stored companies only once it starts
    ("Z", "running", "qualify"),
    ("A", "done", "discover"),
    ("A", "error", "discover"),
    ("A", "cancelled", "discover"),
])
def test_finished_or_unrelated_work_does_not_block(conn, run_id, status, kind):
    seed(conn, "a.com")
    job(conn, "j1", run_id, status=status, kind=kind)
    assert db.delete_company(conn, "a.com")


def test_another_company_claiming_the_domain_is_reported_not_changed(conn):
    seed(conn, "a.com")
    identity = {"_identity": {"aliases": ["a.com"]}}
    seed(conn, "parent.com", research_outcomes=identity)
    assert db.delete_company(conn, "a.com")["also_claimed_by"] == ["parent.com"]
    assert next(r for r in conn.tables["companies"])["research_outcomes"] == identity


def test_a_failure_part_way_leaves_the_company_deletable(conn, monkeypatch):
    seed(conn, "a.com")
    real = conn.delete

    def fail_on_company(table, **filters):
        if table == "companies":
            raise db.SupabaseError("boom")
        real(table, **filters)

    monkeypatch.setattr(conn, "delete", fail_on_company)
    with pytest.raises(db.SupabaseError):
        db.delete_company(conn, "a.com")
    monkeypatch.setattr(conn, "delete", real)
    assert db.delete_company(conn, "a.com") and rows_for(conn, "a.com") == []


def test_stored_classification_evidence_is_not_remembered_for_a_new_record(conn):
    seed(conn, "a.com")
    db._PENDING_CLASSIFICATION_EVIDENCE["a.com"] = [{"field": "old"}]
    db.delete_company(conn, "a.com")
    assert "a.com" not in db._PENDING_CLASSIFICATION_EVIDENCE


# --- a later run can discover and research it again ----------------------------

def test_a_deleted_company_is_discovered_and_researched_again(monkeypatch):
    env = _Env(monkeypatch, CascadingConn())
    env.found = [("acme.com", "Acme Staffing"), ("keep.com", "Keep Company")]
    env.run("disc-A")
    env.mark_qualified("acme.com", "disc-A")
    env.mark_qualified("keep.com", "disc-A")
    before = env.run("disc-B")
    assert before.excluded_before_discovery["settled"] == 2      # both are tracked

    assert db.delete_company(env.conn, "acme.com")
    again = env.run("disc-C")

    assert again.excluded_before_discovery["settled"] == 1       # only the one still stored
    assert again.duplicates_existing == 0 or [m["domain"] for m in again.existing_matches] == ["keep.com"]
    assert env.enriched.count("acme.com") == 2 and env.enriched.count("keep.com") == 1
    assert env.pipeline_domains[-1] == ["acme.com"]
    scored = {(s["domain"], s["run_id"]) for s in env.conn.tables["scores"]}
    assert scored == {("acme.com", "disc-C"), ("keep.com", "disc-A")}


# --- the route -----------------------------------------------------------------

@pytest.fixture
def client(conn, monkeypatch):
    monkeypatch.setattr(api.db, "connect", lambda *a, **k: conn)
    # Standalone Research: no Outreach to clean (test_delete_company_outreach.py covers the cascade).
    monkeypatch.setattr(api, "_outreach_client", lambda: None)
    return TestClient(api.app)


def test_route_deletes_and_clears_every_list(conn, client):
    seed(conn, "a.com")
    response = client.delete("/companies/a.com")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "domain": "a.com", "also_claimed_by": [],
                               "outreach": {"status": "not_configured"}}
    assert db.get_scores(conn, "A") == [] and db.get_saved(conn) == []
    assert client.delete("/companies/a.com").status_code == 404


def test_route_says_why_it_refused(conn, client):
    seed(conn, "a.com")
    conn.add("suppression", {"domain": "a.com"})
    response = client.delete("/companies/a.com")
    assert response.status_code == 409 and "suppression" in response.json()["detail"]
    assert "companies" in rows_for(conn, "a.com")
