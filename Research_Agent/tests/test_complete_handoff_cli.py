"""`csg complete-handoff RUN_ID`: the idempotent recovery that makes sure every
company a run selected is in its Outreach hand-off campaign.

This is the manual counterpart to the automatic hand-off's own reconciliation
loop (discover.run_handoff_import): for a run whose hand-off reached Outreach only
partly (a slow Research let some companies' detail fetches fail), it re-imports and
re-cards whatever is still missing, reports what is carded vs. missing, and exits
non-zero while anything is still missing so a person (or a cron) notices.

The import+card+reconcile loop itself is covered by test_discover_handoff.py and
(Outreach side) test_handoff_reconciliation.py; these tests pin the CLI wiring:
reading the run's full advanced set, choosing the tier mode, and the exit codes.
"""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

from csg import cli, discover, handoff


RUN = "disc-recover"


@pytest.fixture
def _conn(monkeypatch):
    class Conn:
        def close(self):
            pass
    monkeypatch.setattr(cli.db, "connect", lambda *a, **k: Conn())
    return Conn()


def _advancement(domains, tiers=None, tier_c=()):
    return handoff.Advancement(domains, tiers=tiers, tier_c=tier_c)


def _env(monkeypatch):
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")


def test_refuses_a_run_with_no_outreach_configured(monkeypatch, _conn):
    monkeypatch.delenv("OUTREACH_API_BASE", raising=False)
    # icp.yaml commits no api_base, so unset env means no Outreach.
    result = CliRunner().invoke(cli.app, ["complete-handoff", RUN])
    assert result.exit_code == 1
    assert "OUTREACH_API_BASE is not set" in result.output


def test_refuses_a_run_with_no_recorded_selection(monkeypatch, _conn):
    _env(monkeypatch)
    monkeypatch.setattr(cli.handoff, "advancement", lambda conn, run_id, strict=False: None)
    result = CliRunner().invoke(cli.app, ["complete-handoff", RUN])
    assert result.exit_code == 1
    assert "no recorded selection" in result.output


def test_reports_complete_and_exits_zero_when_every_company_is_carded(monkeypatch, _conn):
    _env(monkeypatch)
    monkeypatch.setattr(cli.handoff, "advancement",
                        lambda conn, run_id, strict=False: _advancement(["a.com", "b.com"]))
    captured = {}

    def fake_import(client, *, run_id, selected, tiers, campaign_name, **kw):
        captured["selected"] = sorted(selected)
        captured["tiers"] = tiers
        return {"status": "complete", "imported": 2, "campaign_id": "camp-x",
                "carded": sorted(selected), "missing": [], "fetch_failed": [], "selected": sorted(selected)}

    monkeypatch.setattr(discover, "run_handoff_import", fake_import)
    _patch_client(monkeypatch)

    result = CliRunner().invoke(cli.app, ["complete-handoff", RUN])
    assert result.exit_code == 0, result.output
    assert "complete" in result.output and "2/2" in result.output
    assert captured["selected"] == ["a.com", "b.com"]
    assert captured["tiers"] == ["A", "B"]


def test_reports_missing_and_exits_nonzero_when_a_company_is_still_absent(monkeypatch, _conn):
    _env(monkeypatch)
    monkeypatch.setattr(cli.handoff, "advancement",
                        lambda conn, run_id, strict=False: _advancement(["a.com", "b.com", "c.com"]))

    def fake_import(client, *, run_id, selected, tiers, campaign_name, **kw):
        return {"status": "incomplete", "imported": 2, "campaign_id": "camp-x",
                "carded": ["a.com", "b.com"], "missing": ["c.com"], "fetch_failed": [],
                "selected": sorted(selected)}

    monkeypatch.setattr(discover, "run_handoff_import", fake_import)
    _patch_client(monkeypatch)

    result = CliRunner().invoke(cli.app, ["complete-handoff", RUN])
    assert result.exit_code == 2, result.output                 # non-zero: not everything is in
    assert "incomplete" in result.output
    assert "c.com" in result.output and "still missing" in result.output


def test_a_tier_c_addition_uses_the_abc_tier_mode(monkeypatch, _conn):
    """A run whose selection includes a Tier C company must import with A,B,C --
    otherwise Outreach would refuse the Tier C company's tier."""
    _env(monkeypatch)
    monkeypatch.setattr(cli.handoff, "advancement",
                        lambda conn, run_id, strict=False: _advancement(
                            ["a.com", "c.com"], tiers="AB", tier_c=["c.com"]))
    captured = {}

    def fake_import(client, *, run_id, selected, tiers, campaign_name, **kw):
        captured["tiers"] = tiers
        return {"status": "complete", "imported": 2, "campaign_id": "camp-x",
                "carded": sorted(selected), "missing": [], "fetch_failed": [], "selected": sorted(selected)}

    monkeypatch.setattr(discover, "run_handoff_import", fake_import)
    _patch_client(monkeypatch)

    result = CliRunner().invoke(cli.app, ["complete-handoff", RUN])
    assert result.exit_code == 0, result.output
    assert captured["tiers"] == list(handoff.SELECTABLE_TIERS)   # A, B, C


def _patch_client(monkeypatch):
    """Stub OutreachClient so the CLI constructs one without touching the network."""
    import csg.outreach_client as oc

    class _Client:
        def __init__(self, base):
            pass

        def close(self):
            pass

    monkeypatch.setattr(oc, "OutreachClient", _Client)
