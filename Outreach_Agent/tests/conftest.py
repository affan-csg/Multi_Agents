"""Shared fixtures: a fake in-memory PostgREST, same pattern as the Research
Agent's tests/test_db_roundtrip.py -- runs offline, still exercises the real
db.py code paths."""

from __future__ import annotations

from typing import Any

import pytest

_KEYS = {
    "prospects": ("research_domain",),
    "campaigns": ("campaign_id",),
    "outreach_items": ("item_id",),
    "outreach_events": ("event_id",),
    "conversation_settings": ("campaign_id",),
    "conversation_messages": ("message_id",),
    "draft_versions": ("version_id",),
    "draft_snapshots": ("snapshot_id",),
    "learning_prompt_uses": ("use_id",),
    "learning_insights": ("pattern_key",),
    "learning_events": ("event_id",),
    "campaign_optimization_insights": ("pattern_key",),
    "optimization_recommendation_adoptions": ("adoption_id",),
    "calendly_events": ("event_uri",),
    "calendly_deleted_events": ("event_uri",),
    "followup_attempts": ("item_id", "followup_number"),
    "automation_state": ("job",),
}

_UNIQUE = {
    # (campaign_id, research_domain) uniqueness on outreach_items, enforced by
    # create_item's on_conflict -- mirrored here so upsert-by-alt-key works.
    "outreach_items": ("campaign_id", "research_domain"),
}


# Tables whose primary key the real database enforces on plain INSERT.
_STRICT_INSERT = {"followup_attempts"}


def _as_text(value: Any) -> str:
    """Render a value the way PostgREST would compare it in a filter --
    booleans as lowercase 'true'/'false', everything else via str()."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _split_top(text: str) -> list[str]:
    """Split on the commas that are not inside parentheses or quotes."""
    parts, depth, quoted, current = [], 0, False, ""
    for ch in text:
        quoted ^= ch == '"'
        depth += 0 if quoted else (ch == "(") - (ch == ")")
        if ch == "," and depth == 0 and not quoted:
            parts.append(current)
            current = ""
        else:
            current += ch
    return [*parts, current]


def _holds(row: dict[str, Any], condition: str) -> bool:
    """One PostgREST logic-tree term: `and(...)`, `or(...)` or `column.operator.value` (eq / lt / gt)."""
    for word, combine in (("and(", all), ("or(", any)):
        if condition.startswith(word):
            return combine(_holds(row, c) for c in _split_top(condition[len(word):-1]))
    column, op, value = condition.split(".", 2)
    have, value = row.get(column), value.strip('"')
    if have is None:
        return False
    return {"eq": _as_text(have) == value, "lt": str(have) < value, "gt": str(have) > value}[op]


def _project(row: dict[str, Any], select: str) -> dict[str, Any]:
    """The columns PostgREST would return for `select`, including `alias:column->key`. A caller that reads a column
    it did not ask for fails here, as it would against the real database."""
    out: dict[str, Any] = {}
    for column in select.split(","):
        alias, _, path = column.strip().rpartition(":")
        head, *keys = path.split("->")
        value = row.get(head)
        for key in keys:
            if isinstance(value, list) and key.isdigit():
                value = value[int(key)] if int(key) < len(value) else None
            else:
                value = value.get(key) if isinstance(value, dict) else None
        out[alias or path] = value
    return out


class FakeConn:
    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {}

    def _pk(self, table: str, row: dict[str, Any]) -> tuple:
        keys = _KEYS.get(table, ("id",))
        return tuple(row.get(k) for k in keys)

    def _alt_key(self, table: str, row: dict[str, Any]) -> tuple | None:
        keys = _UNIQUE.get(table)
        return tuple(row.get(k) for k in keys) if keys else None

    def upsert(self, table: str, rows: list[dict[str, Any]], on_conflict: str = "",
               returning: bool = False) -> list[dict[str, Any]]:
        store = self.tables.setdefault(table, [])
        out = []
        for row in rows:
            pk = self._pk(table, row)
            alt = self._alt_key(table, row)
            for i, existing in enumerate(store):
                if self._pk(table, existing) == pk or (alt and self._alt_key(table, existing) == alt):
                    store[i] = dict(row)
                    out.append(store[i])
                    break
            else:
                store.append(dict(row))
                out.append(row)
        return out if returning else []

    def insert(self, table: str, rows: list[dict[str, Any]], returning: bool = False) -> list[dict[str, Any]]:
        store = self.tables.setdefault(table, [])
        if table in _STRICT_INSERT:
            for r in rows:
                if any(self._pk(table, e) == self._pk(table, r) for e in store):
                    from outreach.db import SupabaseError
                    raise SupabaseError(f"POST {table} -> 409: duplicate key value (23505)")
        store.extend(dict(r) for r in rows)
        return rows if returning else []

    def select(self, table: str, select: str = "*", limit: int | None = None,
               order: str | None = None, offset: int | None = None,
               **filters: str) -> list[dict[str, Any]]:
        rows = self.tables.get(table, [])
        for field, expr in filters.items():
            if field == "or":
                rows = [r for r in rows if _holds(r, f"or{expr}")]
            elif expr.startswith("eq."):
                want = expr[3:]
                # PostgREST compares booleans as 'true'/'false' text; Python
                # stringifies them as 'True'/'False'. Normalize so the
                # conversation agent's enabled=eq.true filters work here.
                rows = [r for r in rows if _as_text(r.get(field)) == want]
            elif expr.startswith("in."):
                wanted = set(expr[3:].strip("()").split(","))
                rows = [r for r in rows if str(r.get(field)) in wanted]
            elif expr == "is.null":
                rows = [r for r in rows if r.get(field) is None]
            elif expr == "not.is.null":
                rows = [r for r in rows if r.get(field) is not None]
            elif expr.startswith("lt."):
                want = expr[3:]
                rows = [r for r in rows if r.get(field) is not None and str(r.get(field)) < want]
            elif expr.startswith("gt."):
                want = expr[3:]
                rows = [r for r in rows if r.get(field) is not None and str(r.get(field)) > want]
            elif expr.startswith("cs."):
                # PostgREST's JSON/array "contains" operator, e.g.
                # `research_run_ids=cs.["disc-A"]` -- matches rows whose
                # `field` (a Python list, since JSONB round-trips as one
                # here) contains every element of the query's array. Only
                # single-element containment checks are needed by this
                # codebase (list_prospects filters on one run_id at a time),
                # so a minimal json.loads + subset check is enough.
                import json as _json
                wanted = set(_json.loads(expr[3:]))
                rows = [r for r in rows if wanted.issubset(set(r.get(field) or []))]
        if order:
            field = order.split(".")[0]
            desc = "desc" in order
            rows = sorted(rows, key=lambda r: (r.get(field) is None, r.get(field)), reverse=desc)
        rows = list(rows)[offset:] if offset else list(rows)
        rows = rows[:limit] if limit else rows
        return rows if select == "*" else [_project(r, select) for r in rows]

    def update(self, table: str, values: dict[str, Any], **filters: str) -> None:
        for row in self.select(table, **filters):
            row.update(values)

    def update_returning(self, table: str, values: dict[str, Any], **filters: str) -> list[dict[str, Any]]:
        """PATCH reporting which rows it matched -- the real SupabaseConn's
        `Prefer: return=representation`. The conversation agent's advisory
        lock is a conditional PATCH whose whole point is distinguishing "I
        won the lock" from "someone else holds it", so the fake has to model
        the matched-row count, not just the write."""
        matched = self.select(table, **filters)
        for row in matched:
            row.update(values)
        return [dict(r) for r in matched]

    def delete(self, table: str, **filters: str) -> None:
        rows = self.select(table, **filters)
        store = self.tables.setdefault(table, [])
        self.tables[table] = [r for r in store if r not in rows]

    def commit(self) -> None: ...
    def close(self) -> None: ...


@pytest.fixture
def conn():
    return FakeConn()


@pytest.fixture(autouse=True)
def _fresh_learning_state():
    """The capture layer remembers "the table is missing" and a failure count for the process; every test starts clean."""
    from outreach.learning import snapshots, usage
    snapshots.reset_state()
    usage.reset_state()
    yield
    snapshots.reset_state()
    usage.reset_state()


@pytest.fixture(autouse=True)
def _block_usage_writes(monkeypatch):
    """The AI-usage tracker writes api_usage rows on a background thread. Offline
    tests must never reach a live DB, so swallow the write by default. A test that
    asserts the persisted row opts back in by restoring `_persist_row`."""
    from outreach import usage_tracker
    monkeypatch.setattr(usage_tracker, "_write_row", lambda row: None)


@pytest.fixture(autouse=True)
def _hermetic_integrations(monkeypatch):
    """Tests must not depend on whatever .env the developer has: a real
    Calendly token would make the engine demand a fresh Calendly sync before
    following up, and real IMAP settings would invite network access."""
    monkeypatch.delenv("CALENDLY_API_TOKEN", raising=False)

# Provider variables the Outreach Agent no longer reads (or never should). A developer's real .env is loaded
# into os.environ when `outreach.config` is imported, so every test starts from a clean slate instead.
_PROVIDER_ENV_PREFIXES = ("GEMINI_API_KEY",)
_PROVIDER_ENV_NAMES = ("ANTHROPIC_API_KEY", "GROQ_API_KEY", "TAVILY_API_KEY", "OPENAI_API_KEY",
                       "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS")

# Set them to EMPTY before any test module imports `outreach.config` (which runs load_dotenv on a developer's real
# .env at import): python-dotenv does not override a variable that is already set, so a real key never enters.
import os as _os

for _name in _PROVIDER_ENV_NAMES + ("GEMINI_API_KEY", "GEMINI_API_KEY_2", "GEMINI_API_KEY_3"):
    _os.environ[_name] = ""


def _live_gemini_blocked(*_args, **_kwargs):
    """Raised through ``pytest.fail`` (a BaseException) on purpose: ``llm.generate`` turns every ordinary
    Exception into a structured failure, which would let a test that reached live Gemini pass quietly."""
    pytest.fail(
        "LIVE GEMINI CALL BLOCKED: a test tried to build a real Gemini client. Patch "
        "outreach.llm.make_gemini_client (or the _call_llm seam) with a fake in the test that needs it.",
        pytrace=False,
    )


@pytest.fixture(autouse=True)
def _hermetic_llm(monkeypatch):
    """No test may reach a real model or spend quota.

    1. Every provider key is removed from the environment (including GEMINI_API_KEY_2/_3 -- Outreach no
       longer reads them -- and the Anthropic/Groq/Tavily keys), so an un-stubbed call is ``no_key``.
    2. If a test sets a key anyway and forgets to stub the client, building one fails loudly: both
       ``outreach.llm.make_gemini_client`` and ``google.genai.Client`` are replaced with a guard. A test that
       needs a client patches ``outreach.llm.make_gemini_client`` (or ``genai.Client``) itself, which wins
       because it is applied later.
    3. The retry pause is a no-op, so retry tests are instant (tests that assert the delay patch ``_sleep``).
    """
    import os

    # Blank, never delete: an absent variable would let a later `load_dotenv` pull a developer's real key back in.
    for name in list(os.environ):
        if name.startswith(_PROVIDER_ENV_PREFIXES) or name in _PROVIDER_ENV_NAMES:
            monkeypatch.setenv(name, "")
    for name in _PROVIDER_ENV_NAMES + ("GEMINI_API_KEY",):
        monkeypatch.setenv(name, "")

    from outreach import llm
    _live_gemini_blocked.real_make_gemini_client = llm.make_gemini_client  # for the one test of the factory itself
    monkeypatch.setattr(llm, "make_gemini_client", _live_gemini_blocked)
    monkeypatch.setattr(llm, "_sleep", lambda seconds: None)
    try:
        from google import genai
        monkeypatch.setattr(genai, "Client", _live_gemini_blocked)
    except ImportError:  # pragma: no cover
        pass


@pytest.fixture(autouse=True)
def _fixtures_are_verified(request, monkeypatch):
    """Most tests are about drafting, review and sending, not about evidence: a fixture that says
    nothing about ``field_support`` is taken as verified. A fixture that sets it, and every test
    marked ``strict_evidence`` (tests/test_verified_facts.py), gets the production rule: no flag,
    nothing verified."""
    if request.node.get_closest_marker("strict_evidence"):
        return
    from outreach import verified

    real = verified.supported

    def supported(prospect):
        if "field_support" in (prospect.raw_prospect or {}):
            return real(prospect)
        return frozenset(verified._PROFILE.values())

    monkeypatch.setattr(verified, "supported", supported)
