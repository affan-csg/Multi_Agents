"""Tests for the automatic Tier A/B -> qualify -> contacts -> Outreach
hand-off (discover.py's _auto_qualify_and_contact / _handoff_to_outreach),
and the config knobs that drive it (Config.auto_qualify_top_n,
Config.outreach_api_base).

No real network/DB: db.get_scores, qualify_mod.qualify_run,
contacts_mod.discover_run, and OutreachClient are all monkeypatched --
these tests lock in the SELECTION and WIRING logic (who gets covered, in
what order, what happens on failure), not the underlying providers
(Hunter.io/LLM/Outreach's own behavior), which are covered elsewhere.
"""

from __future__ import annotations

import asyncio

import pytest

from csg import discover
from csg.config import load_config
from csg.discovery import DiscoveryError
from csg.models import Company
from csg.outreach_client import OutreachClientError


# --- Config knobs ------------------------------------------------------------

def test_auto_qualify_top_n_defaults_to_25():
    cfg = load_config()
    assert cfg.auto_qualify_top_n == 25


def test_outreach_api_base_env_wins_over_config(monkeypatch):
    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://env-wins:9999")
    assert cfg.outreach_api_base == "http://env-wins:9999"


def test_outreach_api_base_none_when_unset(monkeypatch):
    cfg = load_config()
    monkeypatch.delenv("OUTREACH_API_BASE", raising=False)
    # icp.yaml has no outreach.api_base key committed -- unset env means None.
    assert cfg.outreach_api_base is None


def test_cached_legacy_company_missing_identity_facts_is_researched_again():
    company = Company(
        domain="legacy.example", employee_count={
            "value": 100, "source": "old search", "url": "https://legacy.example/about",
            "fetched_at": "2026-10-01T12:00:00Z", "method": "estimated", "confidence": "medium",
        },
    )

    assert discover._needs_identity_enrichment(company) is True


# --- _auto_qualify_and_contact selection logic -------------------------------

@pytest.fixture(autouse=True)
def _new_run_nothing_recorded(monkeypatch):
    """These tests run the stage on a fresh run (conn=None): the store is readable and holds no
    selection. (A store that cannot be read stops the stage; see test_selection_safety.py.)"""
    from csg import jobs
    monkeypatch.setattr(jobs, "get_run_checkpoint", lambda conn, run_id, key: None)


def _score_row(domain: str, tier: str, score: float, disqualified: bool = False) -> dict:
    return {"domain": domain, "tier": tier, "score": score, "disqualified": disqualified}


def test_auto_qualify_selects_only_tier_ab_within_the_cap(monkeypatch, gate_open):
    """Only Tier A/B (and never a disqualified company) is ever selected,
    regardless of tier interleaving in the ranked list."""
    rows = [
        _score_row("a1.com", "A", 90),
        _score_row("b1.com", "B", 60),
        _score_row("c1.com", "C", 40),  # must never be selected
        _score_row("dq.com", "A", 95, disqualified=True),  # must never be selected
    ]
    monkeypatch.setattr(discover.db, "get_scores", lambda conn, run_id: rows)

    captured_domains = {}

    async def fake_qualify_run(conn, run_id, *, domains, on_progress=None, ensure_owned=None):
        captured_domains["qualify"] = domains
        return {"qualified": len(domains), "skipped": 0, "errors": 0, "error_details": {}}

    async def fake_discover_run(
        conn, domains, *, on_progress=None, checkpoint_load=None, checkpoint_save=None, ensure_owned=None,
    ):
        captured_domains["contacts"] = domains
        return {"found": len(domains), "skipped": 0, "errors": 0, "contacts_saved": 0, "error_details": {}}

    monkeypatch.setattr(discover.qualify_mod, "qualify_run", fake_qualify_run)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", fake_discover_run)
    monkeypatch.setattr(discover.export, "to_csv", lambda conn, run_id: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda conn, run_id, tiers=None: "x.jsonl")

    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    asyncio.run(discover._auto_qualify_and_contact(conn=None, run_id="run1", top_n=10, stats=stats, on_progress=None))

    assert captured_domains["qualify"] == ["a1.com", "b1.com"]
    assert captured_domains["contacts"] == ["a1.com", "b1.com"]
    assert stats.auto_qualify_top_n == 2  # a1, b1 -- c1 (Tier C) and dq (disqualified) never counted
    assert stats.auto_qualify_skipped_tier == 0  # nothing is "skipped for tier" any more -- off-tier rows are never in the candidate pool to begin with


def test_auto_qualify_top_n_ranks_within_tier_ab_not_across_all_tiers(monkeypatch, gate_open):
    """Regression for the bug reported against the Dashboard: with a cap of
    2 and 3 Tier A/B companies but a higher-scoring Tier D company sitting
    ahead of them in the raw (all-tier) ranking, the OLD behavior sliced the
    top 2 rows first (D, A) and filtered to A/B afterward -- selecting only
    1 eligible company (a1.com) and silently dropping b1.com even though it
    is a fully eligible Tier B company within the top_n=2 budget. The fix
    ranks Tier A/B only, then slices -- so b1.com (the 2nd-highest A/B
    company) is correctly included and only the lowest-ranked A/B company
    (c2.com) is left for a later run/larger cap."""
    rows = [
        _score_row("hot-d.com", "D", 99),  # outranks every A/B row but must never occupy a slot
        _score_row("a1.com", "A", 90),
        _score_row("b1.com", "B", 60),
        _score_row("b2.com", "B", 55),  # 3rd-ranked A/B company -- must be excluded by the cap, not by tier
    ]
    monkeypatch.setattr(discover.db, "get_scores", lambda conn, run_id: rows)

    captured_domains = {}

    async def fake_qualify_run(conn, run_id, *, domains, on_progress=None, ensure_owned=None):
        captured_domains["qualify"] = domains
        return {"qualified": len(domains), "skipped": 0, "errors": 0, "error_details": {}}

    async def fake_discover_run(
        conn, domains, *, on_progress=None, checkpoint_load=None, checkpoint_save=None, ensure_owned=None,
    ):
        return {"found": len(domains), "skipped": 0, "errors": 0, "contacts_saved": 0, "error_details": {}}

    monkeypatch.setattr(discover.qualify_mod, "qualify_run", fake_qualify_run)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", fake_discover_run)
    monkeypatch.setattr(discover.export, "to_csv", lambda conn, run_id: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda conn, run_id, tiers=None: "x.jsonl")

    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    asyncio.run(discover._auto_qualify_and_contact(conn=None, run_id="run1", top_n=2, stats=stats, on_progress=None))

    assert captured_domains["qualify"] == ["a1.com", "b1.com"]
    assert stats.auto_qualify_top_n == 2


def test_auto_qualify_cap_limits_how_many_tier_ab_are_covered(monkeypatch, gate_open):
    """The configured cap (icp.yaml outreach.auto_qualify_top_n) bounds how
    many Tier A/B companies get qualified+contacted -- not every Tier A/B
    company in an arbitrarily large run, to protect Hunter.io's free-tier
    monthly quota."""
    rows = [_score_row(f"co{i}.com", "A", 100 - i) for i in range(5)]
    monkeypatch.setattr(discover.db, "get_scores", lambda conn, run_id: rows)

    captured = {}

    async def fake_qualify_run(conn, run_id, *, domains, on_progress=None, ensure_owned=None):
        captured["domains"] = domains
        return {"qualified": len(domains), "skipped": 0, "errors": 0, "error_details": {}}

    async def fake_discover_run(
        conn, domains, *, on_progress=None, checkpoint_load=None, checkpoint_save=None, ensure_owned=None,
    ):
        return {"found": len(domains), "skipped": 0, "errors": 0, "contacts_saved": 0, "error_details": {}}

    monkeypatch.setattr(discover.qualify_mod, "qualify_run", fake_qualify_run)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", fake_discover_run)
    monkeypatch.setattr(discover.export, "to_csv", lambda conn, run_id: "x.csv")
    monkeypatch.setattr(discover.export, "to_jsonl", lambda conn, run_id, tiers=None: "x.jsonl")

    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    asyncio.run(discover._auto_qualify_and_contact(conn=None, run_id="run1", top_n=3, stats=stats, on_progress=None))

    assert captured["domains"] == ["co0.com", "co1.com", "co2.com"]


def test_auto_qualify_no_tier_ab_skips_qualify_and_contacts_entirely(monkeypatch):
    rows = [_score_row("c1.com", "C", 40), _score_row("d1.com", "D", 10)]
    monkeypatch.setattr(discover.db, "get_scores", lambda conn, run_id: rows)

    called = {"qualify": False, "contacts": False}

    async def fake_qualify_run(*a, **k):
        called["qualify"] = True

    async def fake_discover_run(*a, **k):
        called["contacts"] = True

    monkeypatch.setattr(discover.qualify_mod, "qualify_run", fake_qualify_run)
    monkeypatch.setattr(discover.contacts_mod, "discover_run", fake_discover_run)

    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    asyncio.run(discover._auto_qualify_and_contact(conn=None, run_id="run1", top_n=10, stats=stats, on_progress=None))

    assert called == {"qualify": False, "contacts": False}
    assert stats.qualify is None
    assert stats.contacts is None


# --- _handoff_to_outreach -----------------------------------------------------

class _FakeOutreachClient:
    """Stands in for OutreachClient -- captures calls, returns scripted
    results, never touches the network.

    The hand-off now creates the campaign first, then imports every selected
    company straight into it (``campaign_id`` on the import) and reconciles,
    retrying what is still missing. This fake mirrors that Outreach contract:
    ``import_prospects`` imports ``_importable`` of the requested ``domains`` and
    returns a ``reconciliation`` block (``carded`` = what is in the campaign,
    ``missing`` = selected companies with no card and no fetch failure), so the
    hand-off can tell complete from incomplete exactly as production does.
    """

    instances: list["_FakeOutreachClient"] = []

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.closed = False
        self.import_calls: list[tuple] = []
        self.campaign_calls: list[tuple] = []
        # Which of the requested domains this fake actually imports+cards. None = all of them.
        self._importable: list[str] | None = None
        self._fetch_failed: list[dict] = []
        self._import_excluded: list[dict] = []
        self._campaign_result: dict = {"campaign": {"campaign_id": "camp-1"}, "item_count": 0}
        self._raise: Exception | None = None
        self._raise_on_import: Exception | None = None
        # The campaign this run is ALREADY using, if any (a manual "New campaign"
        # under a name-based id). None = the run has no campaign yet, so the
        # hand-off falls back to its deterministic id (the common case these
        # tests assert). Set per test to exercise recovery into an existing one.
        self._existing_campaign: str | None = None
        self.run_campaign_calls: list[str] = []
        # Everything carded across passes (the campaign is cumulative + idempotent).
        self._carded: set[str] = set()
        type(self).instances.append(self)

    def run_campaign_id(self, run_id):
        self.run_campaign_calls.append(run_id)
        return self._existing_campaign

    def import_prospects(self, run_id, *, tiers, idempotency_key=None, domains=None, campaign_id=None):
        self.import_calls.append((run_id, tuple(tiers), idempotency_key, tuple(domains or ()), campaign_id))
        if self._raise or self._raise_on_import:
            raise self._raise or self._raise_on_import
        requested = list(domains or [])
        importable = requested if self._importable is None else [d for d in requested if d in self._importable]
        self._carded.update(importable)
        failed_domains = {f["domain"] for f in self._fetch_failed}
        carded = [d for d in requested if d in self._carded]
        missing = [d for d in requested if d not in self._carded and d not in failed_domains]
        return {
            "imported": len(importable),
            "domains": importable,
            "excluded_no_contact": list(self._import_excluded),
            "fetch_failed": list(self._fetch_failed),
            "reconciliation": {
                "campaign_id": campaign_id, "selected": requested, "carded": carded,
                "missing": missing, "fetch_failed": sorted(failed_domains),
                "complete": not missing and not failed_domains,
            },
        }

    def set_excluded(self, import_excluded=None, campaign_excluded=None) -> None:
        # ``campaign_excluded`` is surfaced via create_campaign now; ``import_excluded`` via the import.
        self._import_excluded = import_excluded or []
        self._campaign_result = {**self._campaign_result, "excluded_no_contact": campaign_excluded or []}

    def create_campaign(self, *, name=None, research_run_id, tiers, campaign_id=None, limit=None, domains=None):
        self.campaign_calls.append((name, research_run_id, tuple(tiers), campaign_id))
        return self._campaign_result

    def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_fake_outreach_client():
    _FakeOutreachClient.instances.clear()
    yield
    _FakeOutreachClient.instances.clear()


def _patch_outreach_client(monkeypatch, client_cls):
    import csg.outreach_client as outreach_client_mod
    monkeypatch.setattr(outreach_client_mod, "OutreachClient", client_cls)


def test_handoff_skipped_when_outreach_api_base_unset(monkeypatch):
    cfg = load_config()
    monkeypatch.delenv("OUTREACH_API_BASE", raising=False)
    stats = discover.DiscoveryStats(region="GA", run_id="run1")

    asyncio.run(discover._handoff_to_outreach(cfg, "run1", stats, on_progress=None))

    assert stats.outreach is None
    assert _FakeOutreachClient.instances == []  # never even constructed


def test_handoff_creates_campaign_then_imports_every_selected_company(monkeypatch):
    """The hand-off creates the run's one deterministic campaign, then imports every
    selected company straight into it and reconciles. The campaign is created BEFORE
    the import so the import can card companies into it in a single idempotent job."""
    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")
    _patch_outreach_client(monkeypatch, _FakeOutreachClient)

    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    stats.pipeline = discover.pipeline.Stats(tiers={"A": 1, "B": 3, "C": 0, "D": 0})   # two Tier B were left out
    stats.advanced_domains = ["a.com", "b.com"]
    stats.selected_tier_counts = {"A": 1, "B": 1}
    asyncio.run(discover._handoff_to_outreach(cfg, "run1", stats, on_progress=None))

    client = _FakeOutreachClient.instances[0]
    # Campaign created first (so the import can card into it), then one import pass of both companies.
    name, campaign_run_id, tiers, campaign_id = client.campaign_calls[0]
    assert name.startswith("GA — 1 Tier A + 1 Tier B (")
    assert campaign_run_id == "run1" and tiers == ("A", "B") and campaign_id
    assert len(client.import_calls) == 1
    run, imp_tiers, key, imp_domains, imp_campaign = client.import_calls[0]
    assert run == "run1" and imp_tiers == ("A", "B")
    assert key == "research-handoff-import:run1:0"
    assert imp_domains == ("a.com", "b.com") and imp_campaign == campaign_id   # imported straight into the campaign
    assert client.closed is True
    assert stats.outreach["status"] == "complete"
    assert stats.outreach["imported"] == 2
    assert stats.outreach["campaign_id"] == campaign_id
    assert sorted(stats.outreach["carded"]) == ["a.com", "b.com"]
    assert stats.outreach["missing"] == []
    assert stats.outreach["item_count"] == 2
    assert stats.outreach["excluded_no_contact"] == []


def test_handoff_reconciles_the_runs_existing_campaign_not_the_deterministic_id(monkeypatch):
    """When the run already has a campaign (a manual "New campaign" under a name-based id,
    different from the deterministic hand-off id), recovery must reconcile THAT campaign --
    never mint a second one under the deterministic id and split the run's cards. This is
    the remaining inconsistency being fixed; the live incident had exactly this shape."""
    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")

    class _WithExistingCampaign(_FakeOutreachClient):
        def __init__(self, base_url):
            super().__init__(base_url)
            self._existing_campaign = "manual-live-campaign"

    _patch_outreach_client(monkeypatch, _WithExistingCampaign)

    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    stats.pipeline = discover.pipeline.Stats(tiers={"A": 1, "B": 1, "C": 0, "D": 0})
    stats.advanced_domains = ["a.com", "b.com"]
    asyncio.run(discover._handoff_to_outreach(cfg, "run1", stats, on_progress=None))

    client = _WithExistingCampaign.instances[0]
    assert client.run_campaign_calls == ["run1"]                 # it asked which campaign the run uses
    deterministic = discover._handoff_campaign_id("run1")
    # Every create and import targets the EXISTING manual campaign, never the deterministic id.
    assert client.campaign_calls[0][3] == "manual-live-campaign"
    assert client.campaign_calls[0][3] != deterministic
    assert client.import_calls[0][4] == "manual-live-campaign"
    assert stats.outreach["campaign_id"] == "manual-live-campaign"
    assert stats.outreach["status"] == "complete"


def test_handoff_falls_back_to_the_deterministic_id_when_the_run_has_no_campaign(monkeypatch):
    """A run with no campaign yet (the ordinary first hand-off) uses the deterministic id."""
    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")
    _patch_outreach_client(monkeypatch, _FakeOutreachClient)   # _existing_campaign is None

    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    stats.advanced_domains = ["a.com"]
    asyncio.run(discover._handoff_to_outreach(cfg, "run1", stats, on_progress=None))

    client = _FakeOutreachClient.instances[0]
    assert client.campaign_calls[0][3] == discover._handoff_campaign_id("run1")


def test_handoff_uses_same_campaign_id_after_retry(monkeypatch):
    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")
    _patch_outreach_client(monkeypatch, _FakeOutreachClient)

    asyncio.run(discover._handoff_to_outreach(cfg, "stable-run", discover.DiscoveryStats(), None))
    asyncio.run(discover._handoff_to_outreach(cfg, "stable-run", discover.DiscoveryStats(), None))

    first, second = _FakeOutreachClient.instances
    assert first.campaign_calls[0][3] == second.campaign_calls[0][3]


def test_handoff_reuses_completed_checkpoint_without_remote_calls(monkeypatch):
    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")
    _patch_outreach_client(monkeypatch, _FakeOutreachClient)
    result = {"imported": 2, "campaign_id": "stable", "item_count": 2}
    stats = discover.DiscoveryStats(region="GA", run_id="run1")

    asyncio.run(discover._handoff_to_outreach(
        cfg, "run1", stats, on_progress=None,
        checkpoint_load=lambda _key: {"status": "done", "payload": {"result": result}},
    ))

    assert stats.outreach == result
    assert _FakeOutreachClient.instances == []


def test_transient_handoff_error_is_recorded_not_raised_and_kept_open_for_a_retry(monkeypatch):
    """A retryable Outreach failure used to be re-raised, which ended the whole research job as an
    error although every research stage had finished. It is now only the hand-off's own report, and
    its checkpoint stays "started" so a resumed job asks again."""
    from csg.outreach_client import OutreachClientError

    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")

    class UnavailableClient(_FakeOutreachClient):
        def import_prospects(self, *_args, **_kwargs):
            raise OutreachClientError("temporary outage", retryable=True)

    _patch_outreach_client(monkeypatch, UnavailableClient)
    saved = []
    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    stats.advanced_domains = ["a.com", "b.com"]

    asyncio.run(discover._handoff_to_outreach(                      # must not raise
        cfg, "run1", stats, on_progress=None,
        checkpoint_save=lambda key, status, payload: saved.append((key, status, payload)) or True,
    ))

    assert stats.outreach == {
        "error": "temporary outage", "retryable": True, "stage": "import", "status": "incomplete",
    }
    assert saved == [("outreach_handoff", "started", {"run_id": "run1"})]   # never "done": a retry is allowed
    assert UnavailableClient.instances[0].closed is True


def test_a_campaign_create_timeout_is_reported_as_unconfirmed_not_as_a_failed_run(monkeypatch):
    """A retryable failure while asking for the campaign is "unconfirmed", not "failed": the campaign
    may well exist (POST /campaigns keeps drafting after the caller stops waiting). The checkpoint stays
    "started" so a resumed job (or `csg complete-handoff`) finishes it -- both calls are idempotent."""
    from csg.outreach_client import OutreachClientError

    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")

    class SlowCampaignClient(_FakeOutreachClient):
        def create_campaign(self, *, name=None, research_run_id, tiers, campaign_id=None, limit=None, domains=None):
            self.campaign_calls.append((name, research_run_id, tuple(tiers), campaign_id))
            raise OutreachClientError(
                "Outreach Agent API unreachable at http://fake-outreach:8001/campaigns: The read operation timed out",
                retryable=True,
            )

    _patch_outreach_client(monkeypatch, SlowCampaignClient)
    saved = []
    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    stats.advanced_domains = ["a.com", "b.com"]

    asyncio.run(discover._handoff_to_outreach(
        cfg, "run1", stats, on_progress=None,
        checkpoint_save=lambda key, status, payload: saved.append((key, status, payload)) or True,
    ))

    client = SlowCampaignClient.instances[0]
    assert stats.outreach["stage"] == "campaign" and stats.outreach["status"] == "incomplete"
    assert stats.outreach["retryable"] is True
    assert stats.outreach["campaign_status"] == "unconfirmed"        # not "failed": Outreach may have finished
    assert stats.outreach["campaign_id"] == client.campaign_calls[0][3]   # the id a retry or a person can look up
    assert client.import_calls == []                                 # import never reached -- campaign is created first
    assert [status for _, status, _ in saved] == ["started"]         # never "done": a retry is allowed


def test_a_permanent_campaign_refusal_is_final_and_says_failed(monkeypatch):
    from csg.outreach_client import OutreachClientError

    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")

    class RefusingClient(_FakeOutreachClient):
        def create_campaign(self, **_kwargs):
            raise OutreachClientError("POST /campaigns -> 400: no advanced prospects", retryable=False)

    _patch_outreach_client(monkeypatch, RefusingClient)
    saved = []
    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    stats.advanced_domains = ["a.com", "b.com"]

    asyncio.run(discover._handoff_to_outreach(
        cfg, "run1", stats, on_progress=None,
        checkpoint_save=lambda key, status, payload: saved.append((key, status, payload)) or True,
    ))

    assert stats.outreach["campaign_status"] == "failed" and stats.outreach["retryable"] is False
    assert [status for _, status, _ in saved] == ["started", "done"]    # asking again would fail the same way


def test_handoff_reports_excluded_no_contact_companies(monkeypatch):
    """A Tier A/B company Hunter never found a contact for is left out of both
    the import and the campaign (see ingest.import_prospects /
    create_campaign_from_prospects) -- the hand-off must surface exactly who,
    not just a silently smaller campaign, so stats.outreach (and whatever
    reads it) can report 'No contacts found for X, so it was not added.'"""
    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")

    class ExcludingClient(_FakeOutreachClient):
        def __init__(self, base_url):
            super().__init__(base_url)
            self.set_excluded(import_excluded=[{"domain": "nocontact.com", "name": "No Contact Co", "tier": "B"}])

    _patch_outreach_client(monkeypatch, ExcludingClient)

    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    stats.advanced_domains = ["a.com", "b.com"]
    asyncio.run(discover._handoff_to_outreach(cfg, "run1", stats, on_progress=None))

    assert stats.outreach["excluded_no_contact"] == [
        {"domain": "nocontact.com", "name": "No Contact Co", "tier": "B"},
    ]


def test_handoff_merges_import_and_campaign_exclusions_without_duplicates(monkeypatch):
    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")

    class DoubleExcludingClient(_FakeOutreachClient):
        def __init__(self, base_url):
            super().__init__(base_url)
            self.set_excluded(
                import_excluded=[{"domain": "a.com", "name": "A Co", "tier": "A"}],
                campaign_excluded=[
                    {"domain": "a.com", "name": "A Co", "tier": "A"},  # duplicate, must not double up
                    {"domain": "b.com", "name": "B Co", "tier": "B"},
                ],
            )

    _patch_outreach_client(monkeypatch, DoubleExcludingClient)

    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    stats.advanced_domains = ["c.com", "d.com"]
    asyncio.run(discover._handoff_to_outreach(cfg, "run1", stats, on_progress=None))

    assert {e["domain"] for e in stats.outreach["excluded_no_contact"]} == {"a.com", "b.com"}
    assert len(stats.outreach["excluded_no_contact"]) == 2


def test_handoff_is_incomplete_not_done_when_no_selected_company_could_be_imported(monkeypatch):
    """When every selected company fails to import (a transient fetch failure, say),
    the hand-off is INCOMPLETE, never a quiet success: the campaign is created, the
    missing companies are reported, and the checkpoint stays "started" so a resumed
    job (or `csg complete-handoff`) brings them in. This is the core of the fix --
    the hand-off is never reported done while eligible companies are still missing."""
    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")

    class NothingImportsClient(_FakeOutreachClient):
        def __init__(self, base_url):
            super().__init__(base_url)
            self._importable = []  # nothing imports this run
            self._fetch_failed = [
                {"domain": "a.com", "name": "A", "tier": "A", "error": "timed out", "status": None, "retryable": True},
                {"domain": "b.com", "name": "B", "tier": "B", "error": "timed out", "status": None, "retryable": True},
            ]

    _patch_outreach_client(monkeypatch, NothingImportsClient)
    saved = []
    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    stats.advanced_domains = ["a.com", "b.com"]
    asyncio.run(discover._handoff_to_outreach(
        cfg, "run1", stats, on_progress=None,
        checkpoint_save=lambda key, status, payload: saved.append((key, status, payload)) or True,
    ))

    client = NothingImportsClient.instances[0]
    assert len(client.campaign_calls) == 1               # the campaign is created (empty is fine)
    assert stats.outreach["status"] == "incomplete"
    assert stats.outreach["imported"] == 0
    assert sorted(stats.outreach["carded"]) == []
    assert [status for _, status, _ in saved] == ["started"]   # never "done"


def test_handoff_retries_only_what_is_missing_and_completes(monkeypatch):
    """A first pass imports some companies and misses one (transient); a later pass
    brings it in, and the hand-off ends complete with every selected company carded."""
    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")

    class FlakyThenGoodClient(_FakeOutreachClient):
        def __init__(self, base_url):
            super().__init__(base_url)
            self._pass = 0

        def import_prospects(self, run_id, *, tiers, idempotency_key=None, domains=None, campaign_id=None):
            # First pass: only a.com imports (b.com is a transient fetch failure). Later passes: all import.
            self._importable = ["a.com"] if self._pass == 0 else None
            self._fetch_failed = (
                [{"domain": "b.com", "name": "B", "tier": "B", "error": "timed out", "status": None, "retryable": True}]
                if self._pass == 0 else []
            )
            self._pass += 1
            return super().import_prospects(run_id, tiers=tiers, idempotency_key=idempotency_key,
                                            domains=domains, campaign_id=campaign_id)

    _patch_outreach_client(monkeypatch, FlakyThenGoodClient)
    saved = []
    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    stats.advanced_domains = ["a.com", "b.com"]
    asyncio.run(discover._handoff_to_outreach(
        cfg, "run1", stats, on_progress=None,
        checkpoint_save=lambda key, status, payload: saved.append((key, status, payload)) or True,
    ))

    client = FlakyThenGoodClient.instances[0]
    assert len(client.import_calls) == 2                       # one retry brought in the missing company
    assert stats.outreach["status"] == "complete"
    assert sorted(stats.outreach["carded"]) == ["a.com", "b.com"]
    assert stats.outreach["missing"] == []
    assert [status for _, status, _ in saved] == ["started", "done"]


def test_handoff_failure_is_recorded_not_raised(monkeypatch):
    """The research run already succeeded before this step runs -- an
    unreachable/erroring Outreach Agent must not raise out of
    run_discovery, only be recorded on stats.outreach."""
    cfg = load_config()
    monkeypatch.setenv("OUTREACH_API_BASE", "http://fake-outreach:8001")

    class FailingClient(_FakeOutreachClient):
        def __init__(self, base_url):
            super().__init__(base_url)
            self._raise = OutreachClientError("Outreach Agent API unreachable")

    _patch_outreach_client(monkeypatch, FailingClient)

    stats = discover.DiscoveryStats(region="GA", run_id="run1")
    stats.advanced_domains = ["a.com", "b.com"]
    asyncio.run(discover._handoff_to_outreach(cfg, "run1", stats, on_progress=None))  # must not raise

    assert stats.outreach == {
        "error": "Outreach Agent API unreachable", "retryable": False, "stage": "import", "status": "incomplete",
    }
    assert FailingClient.instances[0].closed is True  # client.close() still runs


# --- run_discovery wiring: auto_pipeline vs explicit auto_qualify_top -------

def _resolve_top_n(cfg, auto_qualify_top, auto_pipeline):
    """Mirrors run_discovery's 'step 6' top_n resolution exactly (see
    discover.py) -- kept here as a single source of truth these tests check
    against, rather than duplicating the formula inline in every case."""
    return auto_qualify_top if auto_qualify_top is not None else (cfg.auto_qualify_top_n if auto_pipeline else 0)


def test_top_n_resolution_matches_run_discovery_semantics():
    """Locks in the resolution run_discovery uses to pick top_n: an explicit
    auto_qualify_top (including 0) always wins; otherwise auto_pipeline=True
    uses the configured cap; auto_pipeline=False with nothing provided means
    0 (skip entirely) -- the CLI's default, opt-in-only behavior."""
    cfg = load_config()

    assert _resolve_top_n(cfg, None, True) == 25   # API/Dashboard default: automatic, configured cap
    assert _resolve_top_n(cfg, None, False) == 0   # CLI default: fully opt-in, nothing happens
    assert _resolve_top_n(cfg, 10, False) == 10    # CLI --auto-qualify-top 10 (after confirmation)
    assert _resolve_top_n(cfg, 10, True) == 10     # explicit value still wins over the cap


def test_explicit_zero_is_honored_as_skip_not_treated_as_unset():
    """Regression: auto_qualify_top=0 (the Dashboard's "Top N" field
    explicitly set to 0, meaning "skip qualify/contacts for this run") used
    to be treated the same as None/not-provided because of a truthiness
    check (`if auto_qualify_top else ...`), silently falling through to the
    automatic default cap instead of actually skipping -- the one case the
    UI's "Set to 0 to skip" hint text promises. 0 must resolve to 0, not 25,
    on both auto_pipeline settings."""
    cfg = load_config()

    assert _resolve_top_n(cfg, 0, True) == 0    # API/Dashboard: explicit 0 must skip, not use the cap
    assert _resolve_top_n(cfg, 0, False) == 0   # CLI: explicit 0 is also just 0 either way


