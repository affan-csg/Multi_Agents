"""Delete company reaches Outreach too (DELETE /companies/{domain}, GET /companies/{domain}/delete-plan).

Offline: Research's database is the in-memory fake of test_delete_company.py and Outreach is a recording
stand-in for the client. The order is the contract: Research checks, then Outreach removes its records, then
Research removes the company; a failure before the last step deletes nothing anywhere.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from csg import api, db
from csg.outreach_client import OutreachClientError
from test_delete_company import CascadingConn, job, rows_for, seed


class FakeOutreach:
    def __init__(self, conn: CascadingConn, *, fail: OutreachClientError | None = None, engaged: int = 0) -> None:
        self.conn, self.fail, self.engaged = conn, fail, engaged
        self.calls: list[tuple] = []
        self.company_was_present_at_call: list[bool] = []

    def prospect_delete_plan(self, domain):
        self.calls.append(("plan", domain))
        if self.fail:
            raise self.fail
        return {"domain": domain, "found": True, "items": 2, "engaged_items": self.engaged, "drafts": 2,
                "messages": 0, "events": 5, "campaigns": [], "items_by_stage": {}, "bookings_kept": 0}

    def delete_prospect(self, domain, *, acknowledge_engaged=False):
        self.calls.append(("delete", domain, acknowledge_engaged))
        self.company_was_present_at_call.append("companies" in rows_for(self.conn, domain))
        if self.fail:
            raise self.fail
        if self.engaged and not acknowledge_engaged:
            raise OutreachClientError("DELETE ... -> 409", status=409,
                                      detail="1 of this company's 2 campaign item(s) were already sent or answered")
        return {"domain": domain, "found": True, "prospects_removed": 1, "items_removed": 2,
                "engaged_items_removed": self.engaged, "drafts_removed": 2, "messages_removed": 0,
                "events_removed": 5, "campaigns_touched": ["c1"], "followups_removed": 0}

    def close(self):
        pass


@pytest.fixture
def conn():
    return CascadingConn()


def wire(monkeypatch, conn, outreach):
    monkeypatch.setattr(api.db, "connect", lambda *a, **k: conn)
    monkeypatch.setattr(api, "_outreach_client", lambda: outreach)
    return TestClient(api.app)


def test_outreach_forgets_the_company_before_research_deletes_it(conn, monkeypatch):
    seed(conn, "a.com")
    outreach = FakeOutreach(conn)
    client = wire(monkeypatch, conn, outreach)

    response = client.delete("/companies/a.com")

    assert response.status_code == 200
    body = response.json()
    assert body["domain"] == "a.com" and body["outreach"]["prospects_removed"] == 1
    assert body["outreach"]["items_removed"] == 2 and body["outreach"]["status"] == "ok"
    assert outreach.calls == [("delete", "a.com", False)]
    assert outreach.company_was_present_at_call == [True]      # Outreach first, Research last
    assert rows_for(conn, "a.com") == []


def test_only_the_named_company_is_sent_to_outreach(conn, monkeypatch):
    seed(conn, "a.com")
    seed(conn, "a.com.au")
    outreach = FakeOutreach(conn)
    client = wire(monkeypatch, conn, outreach)
    client.delete("/companies/a.com")
    assert [c[1] for c in outreach.calls] == ["a.com"]
    assert "companies" in rows_for(conn, "a.com.au")


def test_unreachable_outreach_deletes_nothing_anywhere(conn, monkeypatch):
    seed(conn, "a.com")
    outreach = FakeOutreach(conn, fail=OutreachClientError("unreachable", retryable=True))
    client = wire(monkeypatch, conn, outreach)

    response = client.delete("/companies/a.com")

    assert response.status_code == 502
    assert "Nothing was deleted" in response.json()["detail"]
    assert "companies" in rows_for(conn, "a.com") and "scores" in rows_for(conn, "a.com")


def test_items_already_sent_need_a_confirmation_and_nothing_is_deleted_without_it(conn, monkeypatch):
    seed(conn, "a.com")
    outreach = FakeOutreach(conn, engaged=1)
    client = wire(monkeypatch, conn, outreach)

    refused = client.delete("/companies/a.com")
    assert refused.status_code == 409 and "already sent or answered" in refused.json()["detail"]
    assert "companies" in rows_for(conn, "a.com")

    confirmed = client.delete("/companies/a.com?confirm_engaged=true")
    assert confirmed.status_code == 200
    assert outreach.calls[-1] == ("delete", "a.com", True)
    assert rows_for(conn, "a.com") == []


def test_a_research_refusal_never_reaches_outreach(conn, monkeypatch):
    seed(conn, "a.com")
    conn.add("suppression", {"domain": "a.com"})
    outreach = FakeOutreach(conn)
    client = wire(monkeypatch, conn, outreach)

    response = client.delete("/companies/a.com")

    assert response.status_code == 409 and "suppression" in response.json()["detail"]
    assert outreach.calls == []


def test_unfinished_research_work_never_reaches_outreach(conn, monkeypatch):
    seed(conn, "a.com")
    job(conn, "j1", "A", status="pending", kind="qualify")
    outreach = FakeOutreach(conn)
    assert wire(monkeypatch, conn, outreach).delete("/companies/a.com").status_code == 409
    assert outreach.calls == []


def test_an_unknown_company_never_reaches_outreach(conn, monkeypatch):
    seed(conn, "a.com")
    outreach = FakeOutreach(conn)
    assert wire(monkeypatch, conn, outreach).delete("/companies/nope.com").status_code == 404
    assert outreach.calls == []


def test_a_research_failure_after_outreach_says_so_and_a_retry_finishes(conn, monkeypatch):
    seed(conn, "a.com")
    outreach = FakeOutreach(conn)
    client = wire(monkeypatch, conn, outreach)
    real = conn.delete

    def fail_on_company(table, **filters):
        if table == "companies":
            raise db.SupabaseError("boom")
        real(table, **filters)

    monkeypatch.setattr(conn, "delete", fail_on_company)
    failed = client.delete("/companies/a.com")
    assert failed.status_code == 500
    detail = failed.json()["detail"]
    assert "Outreach records for a.com were already removed" in detail and "delete it again" in detail
    assert "companies" in rows_for(conn, "a.com")

    monkeypatch.setattr(conn, "delete", real)
    assert client.delete("/companies/a.com").status_code == 200
    assert rows_for(conn, "a.com") == []
    assert [c[0] for c in outreach.calls] == ["delete", "delete"]     # idempotent on the second call


def test_without_an_outreach_configured_research_still_deletes(conn, monkeypatch):
    seed(conn, "a.com")
    client = wire(monkeypatch, conn, None)
    response = client.delete("/companies/a.com")
    assert response.status_code == 200 and response.json()["outreach"] == {"status": "not_configured"}


# --- the plan the confirmation shows -----------------------------------------------

def test_plan_counts_both_sides_and_changes_nothing(conn, monkeypatch):
    seed(conn, "a.com")
    conn.add("contacts", {"domain": "a.com", "email": "x@a.com"})
    outreach = FakeOutreach(conn, engaged=1)
    client = wire(monkeypatch, conn, outreach)

    response = client.get("/companies/a.com/delete-plan")

    assert response.status_code == 200
    plan = response.json()
    assert plan["domain"] == "a.com" and plan["refusal"] is None
    assert plan["research"]["scores"] == 1 and plan["research"]["contacts"] == 2
    assert plan["outreach"]["status"] == "ok" and plan["outreach"]["items"] == 2
    assert plan["outreach"]["engaged_items"] == 1
    assert outreach.calls == [("plan", "a.com")]
    assert set(rows_for(conn, "a.com")) >= {"companies", "scores"}      # nothing deleted


def test_plan_says_when_a_delete_would_be_refused(conn, monkeypatch):
    seed(conn, "a.com")
    conn.add("suppression", {"domain": "a.com"})
    plan = wire(monkeypatch, conn, FakeOutreach(conn)).get("/companies/a.com/delete-plan").json()
    assert "suppression" in plan["refusal"]


def test_plan_reports_an_unreachable_outreach_without_failing(conn, monkeypatch):
    seed(conn, "a.com")
    outreach = FakeOutreach(conn, fail=OutreachClientError("down", retryable=True))
    plan = wire(monkeypatch, conn, outreach).get("/companies/a.com/delete-plan").json()
    assert plan["outreach"]["status"] == "unreachable"


def test_plan_for_an_unknown_company_is_404(conn, monkeypatch):
    seed(conn, "a.com")
    assert wire(monkeypatch, conn, FakeOutreach(conn)).get("/companies/nope.com/delete-plan").status_code == 404
