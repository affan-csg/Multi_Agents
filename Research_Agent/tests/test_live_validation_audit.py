"""Offline safety audit of ``scripts/live_validation_final_test.py``.

Nothing here runs live mode, reads a real key, or reaches any host. Argument tests call ``main()`` with
arguments that must be refused while parsing; ``_environment`` is replaced by a tripwire so that, were a
refusal ever lost, the call would stop before any side effect instead of running a rehearsal in-process.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from csg import db, diagnostics, gemini_queue, usage_tracker

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _ROOT / "scripts" / "live_validation_final_test.py"
_INPUTS = _ROOT / "data" / "live_validation" / "inputs.json"


class Tripwire(AssertionError):
    pass


@pytest.fixture
def lv(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("live_validation_audit_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "OUT", tmp_path / "out")      # nothing is ever written into the repo

    def tripwire(*_a, **_k):
        raise Tripwire("argument validation let the run continue")

    monkeypatch.setattr(module, "_environment", tripwire)
    return module


def _main(lv, monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["live_validation_final_test.py", *argv])
    with pytest.raises(SystemExit) as stopped:
        asyncio.run(lv.main())
    return stopped.value


# -- 1. live mode needs --live AND --approved, and nothing short of those spellings counts ---------------

@pytest.mark.parametrize("argv", [
    ("--liv",), ("--li",), ("--l",), ("--ap",), ("--appr",), ("--ca", "5"), ("--ta", "x"), ("--dom", "a.com"),
    ("--per", "3"), ("--LIVE",), ("-live",), ("--live=1",), ("--approved=yes",),
])
def test_abbreviated_or_malformed_flags_are_rejected_by_the_parser(lv, monkeypatch, argv):
    assert _main(lv, monkeypatch, *argv).code == 2            # argparse's own usage error, before any work
    assert not (lv.OUT).exists()


def test_neither_or_both_modes_is_refused_and_nothing_is_created(lv, monkeypatch):
    for argv in ((), ("--approved",), ("--cap", "3")):
        assert "choose exactly one" in str(_main(lv, monkeypatch, *argv).code)
    assert not lv.OUT.exists()


def test_the_gates_run_before_any_folder_key_or_ledger_work():
    source = _SCRIPT.read_text(encoding="utf-8").replace("\r\n", "\n")
    body = source[source.index("async def main()"):]
    order = [body.index(marker) for marker in (
        "parser.parse_args()", "choose exactly one of --live and --rehearse", "--live needs --approved",
        "--cap must be between", "--tag may contain only", "folder.mkdir(", "_environment(args.live)",
        "Ledger(folder", "call_budget.enforced(ledger)")]
    assert order == sorted(order)
    assert "allow_abbrev=False" in body


# -- 3. budgets cannot be talked past ---------------------------------------------------------------------

@pytest.mark.parametrize("cap", ["0", "-1", "-42", "65", "99999", "abc", "1.5", ""])
def test_an_invalid_cap_is_refused_before_anything_is_created(lv, monkeypatch, cap):
    refusal = _main(lv, monkeypatch, "--rehearse", "--cap", cap)
    assert refusal.code == 2 or "--cap must be between 1 and 64" in str(refusal.code)
    assert not lv.OUT.exists()


def test_only_main_lifts_the_shared_ceiling_and_only_in_its_own_process(lv):
    import call_budget
    assert lv.APPROVED_CAP == 64 and call_budget.HARD_CEILING == 35         # importing the script lifts nothing
    assert _SCRIPT.read_text(encoding="utf-8").count("call_budget.HARD_CEILING = APPROVED_CAP") == 1


def test_a_ledger_can_never_be_recreated_raised_or_given_a_nonpositive_company_allowance(tmp_path):
    import call_budget
    path = tmp_path / "run" / "ledger.sqlite"
    ledger = call_budget.Ledger(path, create=True, cap=3, per_company=2)
    with pytest.raises(call_budget.LedgerError):
        call_budget.Ledger(path, create=True, cap=35)                       # a repeated call is not a fresh budget
    path.unlink()
    with pytest.raises(call_budget.LedgerError):
        call_budget.Ledger(path, create=True, cap=35)                       # nor is deleting the database
    with pytest.raises(call_budget.LedgerError):
        call_budget.Ledger(tmp_path / "other" / "ledger.sqlite", create=True, cap=36)   # nothing passes the ceiling
    with pytest.raises(call_budget.LedgerError):
        call_budget.Ledger(tmp_path / "zero" / "ledger.sqlite", create=True, cap=0)
    assert ledger.cap == 3
    for allowance in (0, -5):
        bad = call_budget.Ledger(tmp_path / f"pc{allowance}" / "ledger.sqlite", create=True, cap=5, per_company=allowance)
        with pytest.raises(call_budget.BudgetExhausted):
            bad.reserve("a.example", "generativelanguage.googleapis.com")     # unusable allowance fails closed
        assert bad.used() == 0
    wide = call_budget.Ledger(tmp_path / "wide" / "ledger.sqlite", create=True, cap=2, per_company=999)
    assert wide.per_company == 2                                               # clamped to the cap


# -- 4. modes and tags never share an output folder -------------------------------------------------------

@pytest.mark.parametrize("tag", ["../live", "/../live", "..", ".", "a/b", "a\\b", "x y", "x:y", "x\n", "..\\live", "é"])
def test_a_tag_cannot_steer_output_out_of_its_own_folder(lv, monkeypatch, tag):
    refusal = _main(lv, monkeypatch, "--rehearse", "--tag", tag)
    assert "--tag may contain only" in str(refusal.code)
    assert not lv.OUT.exists()


def test_a_plain_tag_passes_validation_and_modes_use_different_folders(lv, monkeypatch):
    monkeypatch.setenv("CSG_RUNTIME_DIR", "unchanged")                       # main() sets it: restored afterwards
    monkeypatch.setattr(sys, "argv", ["x", "--rehearse", "--tag", "_v2-b"])
    with pytest.raises(Tripwire):                 # stopped at _environment: past every gate, before any work
        asyncio.run(lv.main())
    assert (lv.OUT / "rehearsal_v2-b").is_dir() and not (lv.OUT / "live_v2-b").exists()
    source = _SCRIPT.read_text(encoding="utf-8")
    assert '("live" if args.live else "rehearsal") + args.tag' in source


# -- 5. what a rehearsal can reach ------------------------------------------------------------------------

def test_the_harness_calls_no_database_hunter_qualification_server_or_outreach_entry_point():
    source = _SCRIPT.read_text(encoding="utf-8")
    for name in ("find_contacts", "discover_run", "qualify_run", "run_discovery", "_handoff_to_outreach",
                 "OutreachClient", "import_prospects", "create_campaign", "save_contacts", "save_company",
                 "insert_api_usage", "upsert", "subprocess", "uvicorn", "Server/", "from outreach"):
        assert name not in source, name
    csg_calls = set(re.findall(r"\b(?:research|discover|contacts|qualify)\.([A-Za-z_]+)\(", source))
    assert csg_calls == {"enrich_company_firmographics", "_profile_official_site"}


def test_every_sink_is_local_and_a_database_connection_is_refused(lv, tmp_path, monkeypatch):
    for owner, name in [(db, "connect"), (db.SupabaseConn, "__init__"), (diagnostics, "_write_event"),
                        (diagnostics, "_persist_event"), (usage_tracker, "_write_row"),
                        (usage_tracker, "_persist_row"), (gemini_queue, "_reserve"), (gemini_queue, "_record")]:
        monkeypatch.setattr(owner, name, getattr(owner, name))
    folder = tmp_path / "f"
    folder.mkdir()
    lv._install_local_sinks(folder)
    with pytest.raises(RuntimeError, match="never opens a database connection"):
        db.connect()
    with pytest.raises(RuntimeError, match="never opens a database connection"):
        db.SupabaseConn("https://x.supabase.co", "k")
    usage_tracker._write_row({"provider": "gemini", "call_kind": "enrich_firmographics", "domain": "a.example"})
    assert json.loads((folder / "events.jsonl").read_text(encoding="utf-8").splitlines()[0])["event"] == "api_usage"
    assert gemini_queue._reserve() == {"wait_seconds": 0.0, "current_rpm": 0.0}      # no shared scheduler row


# -- 6. secrets --------------------------------------------------------------------------------------------

_FAKE = "AIza-test-only-0123456789abcdef"


def test_the_key_is_read_only_for_live_set_nowhere_else_and_never_printed(monkeypatch, capsys):
    names = ("RESEARCH_SUPABASE_URL", "RESEARCH_SUPABASE_SERVICE_KEY", "HUNTER_API_KEY", "OUTREACH_API_BASE",
             "TAVILY_API_KEY", "GROQ_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3",
             "GEMINI_API_KEY")
    for name in names:
        monkeypatch.setenv(name, "real-looking-secret-value")
    # the real _environment, from a fresh copy; the key it is given here is fake
    spec = importlib.util.spec_from_file_location("lv_env", _SCRIPT)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    monkeypatch.setattr(fresh, "dotenv_values", lambda *_a, **_k: {"GEMINI_API_KEY": _FAKE, "HUNTER_API_KEY": "h-secret"})
    fresh._environment(False)
    assert os.environ["GEMINI_API_KEY"] == "offline-fake"                     # a rehearsal never loads the real key
    assert all(os.environ[n] == "" for n in names[:-1])
    fresh._environment(True)
    assert os.environ["GEMINI_API_KEY"] == _FAKE                              # live gets only the Gemini key ...
    assert all(os.environ[n] == "" for n in names[:-1])                       # ... every other provider stays blank
    captured = capsys.readouterr()
    assert _FAKE not in captured.out + captured.err and "h-secret" not in captured.out + captured.err


@pytest.mark.skipif(not _INPUTS.exists(), reason="data/live_validation/inputs.json (gitignored) is not present")
def test_a_rehearsal_writes_no_secret_into_its_output_or_console():
    tag = f"_audit_{uuid.uuid4().hex[:8]}"
    folder = _ROOT / "data" / "live_validation" / f"rehearsal{tag}"
    canaries = {"GEMINI_API_KEY": "AIzaCANARY-gemini-0123456789", "HUNTER_API_KEY": "CANARY-hunter-0123456789",
                "RESEARCH_SUPABASE_SERVICE_KEY": "CANARY-supabase-0123456789", "GROQ_API_KEY": "CANARY-groq-0123456789",
                "TAVILY_API_KEY": "CANARY-tavily-0123456789", "ANTHROPIC_API_KEY": "CANARY-anthropic-0123456789",
                "DASHBOARD_PASSWORD": "CANARY-password-0123456789"}
    try:
        done = subprocess.run(
            [sys.executable, str(_SCRIPT), "--rehearse", "--cap", "3", "--domains", "pindrop.com", "--tag", tag],
            cwd=_ROOT, capture_output=True, text=True, timeout=180, encoding="utf-8", errors="replace",
            env={**os.environ, **canaries})
        assert done.returncode == 0, done.stdout[-1500:] + done.stderr[-1500:]
        produced = [p for p in folder.rglob("*") if p.is_file()]
        assert produced
        haystacks = [done.stdout, done.stderr] + [p.read_bytes().decode("utf-8", "replace") for p in produced]
        for name, value in canaries.items():
            assert not any(value in text for text in haystacks), name
        report = json.loads((folder / "results.json").read_text(encoding="utf-8"))
        assert report["ledger"]["requests"] == 3 and report["live"] is False
    finally:
        shutil.rmtree(folder, ignore_errors=True)
