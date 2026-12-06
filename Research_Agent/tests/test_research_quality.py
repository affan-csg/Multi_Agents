"""Phase 0 research-quality measurement: offline tests.

Committed tests run on synthetic data (research_quality_synthetic.py) and on a
snapshot of public job boards. The tests that pin the production *baseline*
against the hand-checked labels need the local, uncommitted production export
(see docs/research_quality/phase0_notes.md) and are skipped without it.
"""

from __future__ import annotations

import ast
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from csg import posting_validation, research_quality
from csg import usage_tracker
from csg.config import load_config
from csg.research_quality import (
    GRADE_THRESHOLDS, ISSUE_DEFINITIONS, evidence_strength, grade, independence_group,
    independent_support, is_navigation_label, navigation_values, render_markdown,
    render_metric_definitions, run_quality_report, split_boilerplate,
)
from research_quality_synthetic import EXPECTED_ISSUES, RUN_ID, synthetic_bundle

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "research_quality"
LABELS = FIXTURES / "reference_labels_2026-12-05.json"
BOARDS = FIXTURES / "public_boards_2026-12-05.json"
LOCAL_SNAPSHOT = Path(os.environ.get(
    "CSG_QUALITY_SNAPSHOT", ROOT / "data" / "quality_fixtures" / "production_snapshot_2026-12-05.json"))
LATEST_TEST = "disc-78ff173b370e4ec092f7b85f41454b94"
QUEUING_TEST = "disc-a38ef76ea9da452c8649ef6bcbca3252"
needs_local_snapshot = pytest.mark.skipif(
    not LOCAL_SNAPSHOT.exists(), reason="local production snapshot not present (never committed)")

_SCRIPTS_DIR = ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))


@pytest.fixture(scope="module")
def cfg():
    return load_config()


@pytest.fixture(scope="module")
def synthetic(cfg):
    report = run_quality_report(cfg, synthetic_bundle(), RUN_ID)
    return {r["domain"]: r for r in report["company_reports"]}, report


def _codes(company_report):
    return {issue["code"] for issue in company_report["issues"]}


# --- synthetic defect patterns -------------------------------------------------

@pytest.mark.parametrize("domain", sorted(EXPECTED_ISSUES))
def test_synthetic_defects_are_detected(synthetic, domain):
    codes = _codes(synthetic[0][domain])
    assert EXPECTED_ISSUES[domain] <= codes, codes


def test_synthetic_grades(synthetic):
    by_domain = synthetic[0]
    assert by_domain["meadowfield.example"]["grade"]["grade"] == "strong", by_domain["meadowfield.example"]["grade"]
    for domain in ("northwind.example", "cobalt-ledger.example", "harbor-secure.example"):
        assert by_domain[domain]["grade"]["grade"] == "unreliable"


def test_synthetic_urgency_and_claims(synthetic):
    cobalt = synthetic[0]["cobalt-ledger.example"]
    assert cobalt["hiring"]["signals"]["urgency_hits_full_text"] == 6
    assert cobalt["hiring"]["signals"]["urgency_hits_role_text"] == 0
    assert all(not check["supported"] for check in cobalt["qualification"]["claim_checks"])


def test_call_breakdown_separates_call_types(synthetic):
    calls = synthetic[1]["gemini_calls"]
    assert calls["by_call_kind"] == {"discovery_search": 1, "enrich_firmographics": 13, "qualify": 1}
    assert calls["total"] == 15 and calls["research_calls"] == 13 and calls["failed"] == 1


def test_later_research_is_not_attributed_to_the_run(synthetic):
    by_domain, report = synthetic
    assert by_domain["quartz.example"]["state_attribution"] == "overwritten_after_run"
    assert by_domain["quartz.example"]["gemini"]["accepted_fields_per_research_call"] is None
    assert report["not_attributable"] == {"quartz.example": "overwritten_after_run"}
    assert sum(report["grades"].values()) == report["attributable_companies"] == 5
    assert "overwritten_after_run" in render_markdown(report)


# --- grounding vs confirmation, independence ------------------------------------

_COMPANY = {"domain": "acme.example", "name": "Acme", "website": "https://acme.example"}


def _item(url, claim, *, tier=3, confidence="low", kind="inferred"):
    return {"source_url": url, "claim": claim, "source_tier": tier, "confidence": confidence,
            "evidence_type": kind}


def _strength(outcome, evidence, field="headquarters", company=_COMPANY, conflicted=False):
    return evidence_strength(outcome, evidence, field_name=field, company=company, conflicted=conflicted)


def test_grounded_authoritative_is_not_confirmation():
    evidence = [_item("https://acme.example/about", {"headquarters": "Austin"}, tier=1,
                      confidence="high", kind="direct")]
    assert _strength({}, evidence) == "grounded_authoritative"
    assert _strength({"verification": "official_site_fetch"}, evidence) == "page_confirmed"


def test_two_independent_publishers_with_the_same_value_corroborate():
    evidence = [_item("https://www.reuters.com/a", {"headquarters": "Austin, Texas"}),
                _item("https://www.crunchbase.com/a", {"headquarters": "Austin Texas"})]
    assert _strength({}, evidence) == "corroborated"
    assert _strength({"verification": "official_site_fetch"}, evidence) == "page_confirmed_corroborated"


def test_two_company_databases_are_one_voice_and_do_not_corroborate_each_other():
    # Databases copy and aggregate one another (2026-12-06 review): any number of them is one voice.
    evidence = [_item("https://en.wikipedia.org/wiki/A", {"headquarters": "Austin, Texas"}),
                _item("https://www.crunchbase.com/a", {"headquarters": "Austin Texas"}),
                _item("https://www.zoominfo.com/c/a", {"headquarters": "Austin, Texas"})]
    assert not independent_support(_COMPANY, "headquarters", {}, evidence)["corroborated"]
    assert _strength({}, evidence) == "weak"


@pytest.mark.parametrize("urls", [
    ("https://acme.example/news", "https://www.prnewswire.com/r/1"),        # own release
    ("https://acme.example/a", "https://docs.acme.example/b"),               # same site
    ("https://acme.ai/about", "https://www.linkedin.com/company/acme"),      # rebrand TLD + own page
    ("https://en.wikipedia.org/a", "https://de.wikipedia.org/b"),            # one publisher
    ("https://en.wikipedia.org/a", "https://vertexaisearch.cloud.google.com/x"),  # unknown publisher
])
def test_non_independent_sources_do_not_corroborate(urls):
    evidence = [_item(url, {"headquarters": "Austin"}) for url in urls]
    assert not independent_support(_COMPANY, "headquarters", {}, evidence)["corroborated"]


def test_disagreeing_or_low_tier_sources_do_not_corroborate():
    disagree = [_item("https://en.wikipedia.org/a", {"headquarters": "Austin"}),
                _item("https://www.crunchbase.com/a", {"headquarters": "Denver"})]
    low_tier = [_item("https://a-directory.io/a", {"headquarters": "Austin"}, tier=4),
                _item("https://www.crunchbase.com/a", {"headquarters": "Austin"})]
    for evidence in (disagree, low_tier):
        assert not independent_support(_COMPANY, "headquarters", {}, evidence)["corroborated"]
        assert _strength({}, evidence) == "weak"


def test_every_value_in_a_list_must_be_corroborated():
    evidence = [_item("https://www.reuters.com/a", {"investors": ["Fund A", "Fund B"]}),
                _item("https://www.crunchbase.com/a", {"investors": ["Fund A"]})]
    support = independent_support(_COMPANY, "investors", {"value": ["Fund A", "Fund B"]}, evidence)
    assert (support["values"], support["values_corroborated"], support["corroborated"]) == (2, 1, False)


def test_parent_domain_counts_as_company_controlled():
    company = {**_COMPANY, "research_outcomes": {
        "parent_company": {"status": "accepted_and_mapped", "value": "Granite Holdings, Inc."}}}
    assert independence_group("https://graniteholdings.com/news", company) == "company_controlled"


def test_defect_classes_take_precedence():
    page = [_item("https://acme.example", {"headquarters": "Austin"}, tier=1)]
    assert _strength({"conflict": True}, page) == "contradicted"
    assert _strength({"previous_rejection": "x", "verification": "official_site_fetch"}, page) == "contested"
    assert _strength({}, []) == "weak"


# --- grade thresholds -------------------------------------------------------------

def _grade(core=0.90, supported=0.60, beyond=0.30, roles=2, issues=(), credible=1, signal="confirmed"):
    return grade({"core": {"coverage": core}},
                 {"supported_share": supported, "beyond_grounding_share": beyond},
                 {"credible_current": credible, "hiring_signal": signal},
                 {"target_roles_found": ["r"] * roles},
                 [{"code": c, "severity": ISSUE_DEFINITIONS[c][0]} for c in issues])["grade"]


def test_grade_boundaries():
    assert GRADE_THRESHOLDS["strong"] == {"core_coverage": 0.90, "supported_share": 0.60,
                                          "beyond_grounding_share": 0.30, "target_roles": 2}
    assert _grade() == "strong"
    for weaker in ({"core": 0.899}, {"supported": 0.599}, {"beyond": 0.299}, {"roles": 1},
                   {"credible": 0}, {"issues": ("irrelevant_contacts",)}):
        assert _grade(**weaker) == "usable_with_review", weaker
    assert _grade(credible=0, signal="none") == "strong"
    assert _grade(issues=("contradicted_field",)) == "strong"
    assert _grade(core=0.75, supported=0.40) == "usable_with_review"
    assert _grade(core=0.749) == "weak"
    assert _grade(supported=0.399) == "weak"
    assert _grade(issues=("navigation_text_accepted",)) == "unreliable"


def test_every_issue_has_a_severity_and_trigger():
    assert {severity for severity, _ in ISSUE_DEFINITIONS.values()} == {"critical", "major", "minor"}
    assert all(trigger for _, trigger in ISSUE_DEFINITIONS.values())


def test_definitions_document_matches_the_code():
    document = (ROOT / "docs" / "research_quality" / "metric_definitions.md").read_text(encoding="utf-8")
    assert document == render_metric_definitions()


def test_quality_metrics_are_diagnostic_only():
    """No production module may import the quality metrics."""
    offenders = [
        str(path) for path in (ROOT / "src" / "csg").rglob("*.py")
        if path.name != "research_quality.py" and "research_quality" in path.read_text(encoding="utf-8")
    ]
    assert not offenders


# --- text heuristics ----------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "Open Roles", "Stories", "Log in", "Manage your cookie preferences", "Solutions",
    "Galaxy Docs", "Agents by Industry", "Life at Abnormal", "Security & Trust",
])
def test_navigation_labels(text):
    assert is_navigation_label(text)


@pytest.mark.parametrize("text", [
    "Professional Services", "AI labs, governments, and the Fortune 500", "Ray",
    "Senior Software Engineer", "Enterprise AI Suite", "Kubernetes",
])
def test_not_navigation_labels(text):
    assert not is_navigation_label(text)


def test_navigation_values_split_joined_strings():
    assert navigation_values(["Research; Resources; Log in", "Data labeling"]) == ["Research", "Resources", "Log in"]


def test_split_boilerplate_separates_benefits_and_eeo():
    role, boiler = split_boilerplate(
        "We need someone to start immediately on our platform team. "
        "Matching 401(k) contribution with immediate vesting. "
        "We are an equal opportunity employer."
    )
    assert "start immediately" in role
    assert "401(k)" in boiler and "equal opportunity" in boiler
    assert "401(k)" not in role


# --- public job board snapshot (public listing metadata, no personal data) ---------

def _boards():
    return {b["token"]: b for b in json.loads(BOARDS.read_text(encoding="utf-8"))["boards"]}


def test_public_board_snapshot_reference_counts():
    boards = _boards()
    assert boards["scale"]["job_count"] == 0
    assert boards["scaleai"]["job_count"] == 160
    job_links = [l for l in boards["abnormal.ai/careers/open-roles"]["same_site_links"]
                 if "/careers/jobs/" in l["url"]]
    assert len(job_links) == 84
    landing = boards["abnormalsecurity.com/careers"]
    assert landing["final_url"].startswith("https://abnormal.ai/")
    assert not [l for l in landing["same_site_links"] if "/careers/jobs/" in l["url"]]


# --- local production baseline (skipped when the export is absent) ------------------

@pytest.fixture(scope="module")
def bundle():
    return json.loads(LOCAL_SNAPSHOT.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def latest(cfg, bundle):
    # The Phase 0 baseline was measured when currency meant a verified live
    # source and the 45-day limit, with no reading time required.
    def phase_zero_rule(posting, now=None):
        validation = posting.raw.get("_csg_validation") or {}
        stamp = posting.posted_at or posting.first_seen
        when = now.replace(tzinfo=None) if now else datetime.utcnow()
        return (validation.get("ownership") == validation.get("current") == "verified"
                and validation.get("active_source") in ("live_ats_board", "live_careers_listing")
                and (stamp is None or -1 <= (when - stamp.replace(tzinfo=None)).total_seconds() / 86400
                     <= posting_validation.MAX_CURRENT_POSTING_AGE_DAYS))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(research_quality, "is_current_validated_posting", phase_zero_rule)
        report = run_quality_report(cfg, bundle, LATEST_TEST)
    return {r["domain"]: r for r in report["company_reports"]}, report


@needs_local_snapshot
@pytest.mark.parametrize("domain", ["scale.com", "anyscale.com", "vanta.com", "abnormalsecurity.com", "wandb.ai"])
def test_baseline_detects_every_hand_verified_defect(latest, domain):
    labels = json.loads(LABELS.read_text(encoding="utf-8"))["companies"][domain]
    missing = set(labels["expected_issues"]) - _codes(latest[0][domain])
    assert not missing, f"{domain}: report missed {missing}"


@needs_local_snapshot
def test_baseline_latest_test_calls_and_attribution(latest):
    _, report = latest
    assert report["gemini_calls"]["by_call_kind"] == {
        "discovery_search": 1, "enrich_firmographics": 24, "qualify": 1}
    assert report["attributable_companies"] == 5
    assert not {"strong", "usable_with_review"} & set(report["grades"])


@needs_local_snapshot
def test_baseline_queuing_testing_state_was_overwritten(cfg, bundle):
    report = run_quality_report(cfg, bundle, QUEUING_TEST)
    assert report["gemini_calls"]["total"] == 25
    assert report["gemini_calls"]["research_calls"] == 23
    assert set(report["not_attributable"]) == {"axonius.com", "dataiku.com", "datarobot.com", "huggingface.co"}
    assert report["attributable_companies"] == 1


@needs_local_snapshot
def test_baseline_age_rule_exclusions_match_public_boards(latest):
    for domain, token, excluded in (("anyscale.com", "anyscale", 16), ("vanta.com", "vanta", 28)):
        hiring = latest[0][domain]["hiring"]
        assert hiring["current_validated"] + hiring["live_but_excluded_by_age"] == _boards()[token]["job_count"]
        assert hiring["live_but_excluded_by_age"] == excluded


@needs_local_snapshot
def test_baseline_vanta_urgency_and_claims(latest):
    vanta = latest[0]["vanta.com"]
    assert vanta["hiring"]["signals"]["urgency_hits_full_text"] == 19
    assert vanta["hiring"]["signals"]["urgency_hits_role_text"] == 2
    checks = {c["claim"]: c for c in vanta["qualification"]["claim_checks"]}
    assert checks["Cybersecurity/GRC (17 reqs)"]["title_department_count"] == 1
    assert checks["AI/ML (16 reqs)"]["title_department_count"] == 0


@needs_local_snapshot
def test_baseline_abnormal_navigation_postings(latest):
    suspects = latest[0]["abnormalsecurity.com"]["hiring"]["suspect_postings"]
    assert {s["title"] for s in suspects} == {"Open Roles", "Stories"}


@needs_local_snapshot
def test_local_snapshot_contains_no_contact_identity(bundle):
    for contact in bundle["contacts"]:
        assert contact["first_name"] == contact["last_name"] == "REDACTED"
        assert contact["email"] is None or contact["email"].startswith("redacted-")
    for assessment in bundle["assessments"]:
        for person in assessment["decision_makers"]:
            assert person["name"] in ("REDACTED", None)


# --- read-only and privacy guarantees ------------------------------------------------

def test_quality_module_has_no_database_or_provider_imports():
    source = (ROOT / "src" / "csg" / "research_quality.py").read_text(encoding="utf-8")
    imported = {
        (node.module or "") for node in ast.walk(ast.parse(source)) if isinstance(node, ast.ImportFrom)
    } | {
        alias.name for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Import) for alias in node.names
    }
    forbidden = {"db", "httpx", "google", "contacts", "qualify", "discover", "outreach_client"}
    assert not {name.split(".")[-1] for name in imported} & forbidden


def test_exporter_only_issues_get_requests():
    source = (_SCRIPTS_DIR / "export_quality_fixtures.py").read_text(encoding="utf-8")
    calls = {
        node.func.attr for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name) and node.func.value.id == "httpx"
    }
    assert calls == {"get"}


def test_exporter_refuses_committable_output_paths(tmp_path):
    import export_quality_fixtures as exporter

    assert not exporter.is_safe_output(ROOT / "tests" / "fixtures" / "snapshot.json")
    assert not exporter.is_safe_output(ROOT.parent / "snapshot.json")
    assert exporter.is_safe_output(ROOT / "data" / "quality_fixtures" / "snapshot.json")
    assert exporter.is_safe_output(tmp_path / "snapshot.json")


def test_exporter_scrubs_contacts_and_emails():
    import export_quality_fixtures as exporter

    contact = exporter.scrub_contact({
        "domain": "acme.example", "email": "jane.doe@acme.example", "first_name": "Jane", "last_name": "Doe",
        "linkedin_url": "https://linkedin.com/in/jane", "position": "Director of Talent Acquisition",
    }, 0)
    assert "jane" not in json.dumps(contact).lower()
    assert contact["position"] == "Director of Talent Acquisition"
    assert contact["linkedin_url_present"] is True
    assert "bob@acme.example" not in exporter.scrub_emails('{"x": "contact bob@acme.example"}')
    assert exporter.scan_for_secrets("key=AIza" + "x" * 30)


# --- token breakdown (diagnostic only) -----------------------------------------------

def test_gemini_token_details_reads_optional_counts():
    meta = SimpleNamespace(thoughts_token_count=1200, tool_use_prompt_token_count=800,
                           cached_content_token_count=None)
    assert usage_tracker.gemini_token_details(meta) == {"thoughts": 1200, "tool_use_prompt": 800}
    assert usage_tracker.gemini_token_details(SimpleNamespace()) is None
    assert usage_tracker.gemini_token_details(None) is None


def test_provider_call_event_carries_token_details(monkeypatch):
    events = []
    monkeypatch.setattr(usage_tracker, "log_event", lambda event, **fields: events.append((event, fields)))
    with usage_tracker.track("gemini", "enrich_firmographics", run_id="r", domain="d.example") as usage:
        usage.set_tokens(prompt=10, completion=5, total=2015)
        usage.token_details = {"thoughts": 1500, "tool_use_prompt": 500}
    provider_calls = [fields for event, fields in events if event == "provider_call"]
    assert provider_calls and provider_calls[0]["token_details"] == {"thoughts": 1500, "tool_use_prompt": 500}


def test_provider_call_event_unchanged_without_token_details(monkeypatch):
    events = []
    monkeypatch.setattr(usage_tracker, "log_event", lambda event, **fields: events.append((event, fields)))
    with usage_tracker.track("gemini", "enrich_firmographics") as usage:
        usage.set_tokens(prompt=10, completion=5, total=15)
    assert "token_details" not in [fields for event, fields in events if event == "provider_call"][0]
