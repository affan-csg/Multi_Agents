"""The contact routes (add a contact and write the email, the company's contact manager, its default contact) are
mounted behind the Dashboard login, and the Research worker's scoped service token cannot reach any of them (it may
only hand off; it can never add a recipient, choose one or write an email)."""

from __future__ import annotations

from fastapi.testclient import TestClient

import app as server_app


ROUTES = (
    ("POST", "/outreach/items/some-item/contact", {"name": "A B", "position": "Head of Talent", "email": "a@acme.example"}),
    ("GET", "/outreach/prospects/acme.example/contacts", None),
    ("POST", "/outreach/prospects/acme.example/contacts", {"name": "A B", "position": "VP", "email": "a@acme.example"}),
    ("POST", "/outreach/prospects/acme.example/default-contact", {"email": "a@acme.example"}),
    ("GET", "/outreach/items/some-item/contacts", None),
    ("POST", "/outreach/items/some-item/recipient", {"email": "a@acme.example"}),
)


def test_every_contact_route_needs_the_dashboard_login(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "dashboard-test")
    client = TestClient(server_app.app)
    for method, path, body in ROUTES:
        assert client.request(method, path, json=body).status_code == 401, (method, path)


def test_the_worker_service_token_cannot_reach_any_contact_route_or_approve(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "dashboard-test")
    monkeypatch.setenv("RESEARCH_OUTREACH_SERVICE_TOKEN", "worker-test-token")
    headers = {"X-Research-Service-Token": "worker-test-token"}
    client = TestClient(server_app.app)
    for method, path, body in ROUTES:
        assert not server_app._is_research_service_request(method, path), (method, path)
        assert client.request(method, path, json=body, headers=headers).status_code == 401, (method, path)
    assert not server_app._is_research_service_request("POST", "/outreach/items/some-item/approve")


def test_the_routes_are_mounted(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "dashboard-test")
    from outreach import api as outreach_api

    paths = {(m, r.path) for r in outreach_api.app.routes for m in getattr(r, "methods", ())}
    for expected in (("POST", "/items/{item_id}/contact"), ("GET", "/prospects/{domain}/contacts"),
                     ("POST", "/prospects/{domain}/contacts"), ("POST", "/prospects/{domain}/default-contact")):
        assert expected in paths
