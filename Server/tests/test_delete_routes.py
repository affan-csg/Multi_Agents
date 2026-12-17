"""The delete routes are mounted behind the Dashboard login, and the Research worker's scoped service token
cannot reach them (it may only hand off, never delete a company or a prospect)."""

from __future__ import annotations

from fastapi.testclient import TestClient

import app as server_app


def test_company_and_prospect_deletes_need_the_dashboard_login(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "dashboard-test")
    client = TestClient(server_app.app)
    for method, path in (
        ("DELETE", "/research/companies/acme.com"),
        ("GET", "/research/companies/acme.com/delete-plan"),
        ("DELETE", "/outreach/prospects/acme.com"),
        ("GET", "/outreach/prospects/acme.com/delete-plan"),
    ):
        assert client.request(method, path).status_code == 401, (method, path)


def test_the_worker_service_token_cannot_delete_a_company_or_a_prospect(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "dashboard-test")
    monkeypatch.setenv("RESEARCH_OUTREACH_SERVICE_TOKEN", "worker-test-token")
    headers = {"X-Research-Service-Token": "worker-test-token"}
    assert not server_app._is_research_service_request("DELETE", "/outreach/prospects/acme.com")
    assert not server_app._is_research_service_request("GET", "/outreach/prospects/acme.com/delete-plan")
    client = TestClient(server_app.app)
    assert client.delete("/outreach/prospects/acme.com", headers=headers).status_code == 401
    assert client.delete("/research/companies/acme.com", headers=headers).status_code == 401


def test_both_routes_are_mounted(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "dashboard-test")
    from csg import api as research_api
    from outreach import api as outreach_api

    research_paths = {(m, r.path) for r in research_api.app.routes for m in getattr(r, "methods", ())}
    outreach_paths = {(m, r.path) for r in outreach_api.app.routes for m in getattr(r, "methods", ())}
    assert ("DELETE", "/companies/{domain}") in research_paths
    assert ("GET", "/companies/{domain}/delete-plan") in research_paths
    assert ("DELETE", "/prospects/{domain}") in outreach_paths
    assert ("GET", "/prospects/{domain}/delete-plan") in outreach_paths
