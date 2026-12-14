"""Readable job-discovery status: labels, notes, hand-off reasons, exports, counts (2026-12-12).

The stored note keeps its machine slug (``outcome=...``): history and the API are unchanged. What a
person reads (a hand-off reason, a PDF, the command line, the Dashboard) shows the label.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from io import BytesIO
from pathlib import Path

import pytest

from csg import db, discover, export_pdf, handoff, jobs_discovery, pipeline
from csg.config import load_config
from csg.job_outcomes import OUTCOME_LABELS, outcome_label, readable_notes
from csg.jobs_discovery import discover_jobs
from csg.models import Company
from jobweb import WORKDAY_BOARD, WORKDAY_LIST, Conn, Web, company, job_page, with_open_roles, workday_response

RAW_SLUG = re.compile(r"outcome=")


def run(coro):
    return asyncio.run(coro)


# --------------------------------------------------------------------------
# labels
# --------------------------------------------------------------------------

def test_every_outcome_job_discovery_can_record_has_one_label():
    assert set(OUTCOME_LABELS) == set(jobs_discovery.OUTCOMES)
    assert all(label and "_" not in label for label in OUTCOME_LABELS.values())


def test_the_dashboard_says_the_same_things_as_the_backend():
    source = (Path(__file__).resolve().parents[2] / "Dashboard" / "src" / "jobDiscovery.ts").read_text(encoding="utf-8")
    for slug, label in OUTCOME_LABELS.items():
        assert label in source, f"Dashboard/src/jobDiscovery.ts does not carry the label of {slug}"
        assert f"{slug}:" in source


def test_the_labels_keep_apart_what_must_stay_apart():
    assert outcome_label("no_open_jobs_found") == "No open roles found"
    assert outcome_label("incomplete_sources_inaccessible").startswith("Incomplete")
    assert outcome_label("failed_technical_error").startswith("Technical failure")
    assert all(outcome_label(s).startswith("Verified") for s in ("verified_ats", "verified_careers_page", "verified_grounded_search"))
    assert outcome_label("nonsense") is None and outcome_label(None) is None


# --------------------------------------------------------------------------
# notes
# --------------------------------------------------------------------------

def test_notes_show_the_label_not_the_slug():
    text = readable_notes("outcome=incomplete_sources_inaccessible; ATS not detected; no careers page reachable")
    assert text == f"{OUTCOME_LABELS['incomplete_sources_inaccessible']}. ATS not detected; no careers page reachable"
    assert not RAW_SLUG.search(text)
    assert readable_notes("outcome=no_open_jobs_found") == "No open roles found."


def test_an_unknown_slug_is_spelled_out_and_older_notes_are_untouched():
    assert readable_notes("outcome=a_new_state; x") == "A new state. x"
    assert readable_notes("ATS not detected; careers page reachable") == "ATS not detected; careers page reachable"
    assert readable_notes(None) is None and readable_notes("") == ""


def test_a_real_run_note_reads_without_the_slug():
    web = Web(default=(403, ""))
    result = run(discover_jobs(web, company(), None))
    assert result.notes.startswith("outcome=incomplete_sources_inaccessible")          # stored as before
    assert not RAW_SLUG.search(readable_notes(result.notes))


# --------------------------------------------------------------------------
# hand-off reason, PDF, command line
# --------------------------------------------------------------------------

def test_a_job_data_conflict_reason_names_the_outcome_in_words():
    co = Company(domain="acme.com", name="Acme", hiring_signal="unknown", job_discovery_notes=(
        "outcome=incomplete_sources_inaccessible; linked bamboohr board 'acme' lists no open postings; "
        "conflict: the board is empty but the careers pages list 2 jobs"))
    (reason,) = handoff.job_data_reasons(co, [])
    assert reason["code"] == "job_data_conflict"
    assert not RAW_SLUG.search(reason["detail"])
    assert reason["detail"].startswith("Incomplete: no open role was confirmed (a source may have been unreadable")
    assert "conflict: the board is empty but the careers pages list 2 jobs" in reason["detail"]


def test_the_pdf_shows_the_label_not_the_slug(monkeypatch):
    pypdf = pytest.importorskip("pypdf")
    co = Company(domain="acme.com", name="Acme Data", hiring_signal="unknown", job_discovery_method="unknown",
                 job_discovery_notes="outcome=failed_technical_error; careers page scrape crashed")
    monkeypatch.setattr(db, "get_company", lambda c, d: co)
    monkeypatch.setattr(db, "get_scores", lambda c, r: [])
    monkeypatch.setattr(db, "latest_scores_per_domain", lambda c: [])
    monkeypatch.setattr(db, "get_postings", lambda c, d: [])
    monkeypatch.setattr(db, "get_qualification", lambda c, d, r: None)
    monkeypatch.setattr(db, "get_contacts", lambda c, d: [])

    class Stub:
        def close(self): ...

    pdf = export_pdf.render_company_pdf(Stub(), "t1", "acme.com")
    text = " ".join(" ".join((page.extract_text() or "").split()) for page in pypdf.PdfReader(BytesIO(pdf)).pages)
    assert "Technical failure: job discovery hit an error before it could finish" in text
    assert "failed_technical_error" not in text and "outcome=" not in text


def test_the_command_line_shows_the_label_not_the_slug():
    source = (Path(__file__).resolve().parents[1] / "src" / "csg" / "cli.py").read_text(encoding="utf-8")
    assert "readable_notes(company.job_discovery_notes)" in source
    assert "{company.job_discovery_notes}" not in source


# --------------------------------------------------------------------------
# counts: verified postings and unverified stored leads are different numbers
# --------------------------------------------------------------------------

RUN = "outcomes-0001"


def _pipeline(monkeypatch, web, companies):
    cfg = load_config()
    cfg.raw["page_confirmation"] = {"enabled": False}
    conn = Conn()
    monkeypatch.setattr(pipeline, "Fetcher", lambda **_kwargs: web)
    monkeypatch.setattr(pipeline, "refresh_company_assessment_safely", lambda *_a, **_k: True)
    return run(pipeline.run(cfg, companies, conn, RUN)), conn


def test_a_run_counts_verified_openings_apart_from_unverified_leads(monkeypatch):
    titles = ["Software Engineer II", "Director, Translational Science", "Clinical Account Executive"]
    verified = with_open_roles(company("tempus.com", "Tempus AI"), titles, WORKDAY_BOARD)
    leads = with_open_roles(company("netspi.com", "NetSPI"), ["Payroll Specialist", "DevOps Engineer"],
                            "https://www.indeed.com/cmp/Netspi/jobs")
    web = Web(default=(403, ""), posts={WORKDAY_LIST: workday_response(titles)})
    stats, _ = _pipeline(monkeypatch, web, [verified, leads])
    assert (stats.reqs_fetched, stats.reqs_verified, stats.reqs_unverified) == (5, 3, 2)
    assert stats.reqs_fetched == stats.reqs_verified + stats.reqs_unverified


def test_the_run_summary_carries_both_counts_and_the_outcomes(monkeypatch):
    stats, _ = _pipeline(monkeypatch, Web(default=(403, "")), [with_open_roles(company(), ["Backend Engineer"], None)])
    payload = discover.DiscoveryStats(region="GA", run_id=RUN, pipeline=stats).as_dict()
    assert payload["reqs_fetched"] == 1 and payload["reqs_verified"] == 0 and payload["reqs_unverified"] == 1
    assert payload["job_discovery_outcomes"] == {"incomplete_sources_inaccessible": 1}
    assert discover.DiscoveryStats().as_dict()["reqs_verified"] == 0


def test_the_ledger_records_how_many_sources_could_not_be_read():
    result = run(discover_jobs(Web(default=(403, "")), company(), None))
    assert result.ledger["inaccessible"] >= 1
    clear = run(discover_jobs(Web(pages={"https://acme.com/careers": (200, '<a href="/careers/backend-engineer">Backend Engineer</a>'),
                                         "https://acme.com/careers/backend-engineer": job_page("Backend Engineer")}), company(), None))
    assert clear.ledger["inaccessible"] == 0          # a page that is simply absent (404) is not "could not be read"
