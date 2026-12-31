"""Unit costs, filter choices and unusual-usage alerts, worked out from api_usage rows.

Read-only and pure: it looks at rows the Usage page already read. Nothing here
runs during research or drafting, so an alert can never stop or slow a request.
Identical in both agents (Server/tests/test_cost_parity.py).

Four services are counted: Gemini (tokens), the Google searches made inside
Gemini requests, and Exa and Serper (one row per search attempt, whose
``est_cost_usd`` is the search's own price, not a token cost).

Unit costs include every search query at list price (the monthly free allowance
is not deducted: it belongs to the account, not to a company).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from . import cost, model_guard

# What counts as unusual.
REQUEST_USD = 1.00            # one request
REQUEST_QUERIES = 40          # search queries in one request
REQUEST_THINKING = 60_000     # thinking tokens in one request
COMPANY_USD = 2.00            # one company, inside the window
FAILURE_SHARE = 0.20          # of at least FAILURE_MIN requests
FAILURE_MIN = 20
MAX_EACH = 5                  # most alerts of one kind

FILTER_COLUMNS = ("agent", "stage", "model", "domain", "run_id", "campaign_id")

GEMINI, GOOGLE_SEARCH = "gemini", "google_search"
SEARCH_PROVIDERS = ("exa", "serper")
SERVICES = (GEMINI, GOOGLE_SEARCH, *SEARCH_PROVIDERS)
SERVICE_NAMES = {GEMINI: "Gemini", GOOGLE_SEARCH: "Google Search", "exa": "Exa", "serper": "Serper"}
# The ``provider`` filter that means every service above (Hunter and retired providers are not among them).
ALL_SERVICES = "all_services"


def _gemini(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if r.get("provider") == GEMINI]


def metered(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows of the services this module counts."""
    return [r for r in rows if r.get("provider") == GEMINI or r.get("provider") in SEARCH_PROVIDERS]


def row_usd(row: dict[str, Any], per_query: float) -> float:
    return float(row.get("est_cost_usd") or 0.0) + (row.get("grounding_requests") or 0) * per_query


def row_searches(row: dict[str, Any]) -> int:
    """Google queries of a Gemini request; one for an Exa or Serper search that was answered."""
    if row.get("provider") in SEARCH_PROVIDERS:
        return 1 if row.get("success") else 0
    return int(row.get("grounding_requests") or 0)


def provider_filters(provider: Optional[str]) -> dict[str, str]:
    """The ``provider`` filter as database filters. Google Search has no rows of its own: it is the Gemini
    requests that searched."""
    if not provider:
        return {}
    if provider == ALL_SERVICES:
        return {"provider": f"in.({','.join((GEMINI, *SEARCH_PROVIDERS))})"}
    if provider == GOOGLE_SEARCH:
        return {"provider": f"eq.{GEMINI}", "grounding_requests": "gt.0"}
    return {"provider": f"eq.{provider}"}


def _of_provider(row: dict[str, Any], provider: Optional[str]) -> bool:
    """``provider_filters`` for a row already read."""
    if not provider:
        return True
    if provider == ALL_SERVICES:
        return bool(metered([row]))
    if provider == GOOGLE_SEARCH:
        return row.get("provider") == GEMINI and (row.get("grounding_requests") or 0) > 0
    return row.get("provider") == provider


def to_local(rows: Iterable[dict[str, Any]], tz_offset: Optional[int]) -> list[dict[str, Any]]:
    """The rows with ``created_at`` written in the viewer's time (``tz_offset`` minutes east of UTC), so
    that days, months and exported times are the ones the date filter used. Stored rows stay UTC."""
    rows = list(rows)
    if not tz_offset:
        return rows
    zone = timezone(timedelta(minutes=max(-840, min(840, int(tz_offset)))))
    out = []
    for r in rows:
        try:
            moment = datetime.fromisoformat(str(r.get("created_at") or "").replace("Z", "+00:00"))
        except ValueError:
            out.append(r)
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        out.append({**r, "created_at": moment.astimezone(zone).isoformat()})
    return out


RECORDED, FROM_TOTALS, NO_TOKENS = "recorded", "estimated_from_totals", "no_token_counts"


def fill_costs(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Gemini rows written before cost monitoring hold token totals but no price. Price them as they are read,
    and say so in ``cost_basis``: the prompt as input and every other token (answer and thinking) as output.
    Cache discounts and searches were not recorded for them. Nothing stored is changed."""
    out = []
    for r in rows:
        if r.get("provider") != "gemini":
            out.append(r)
            continue
        basis = RECORDED
        if r.get("est_cost_usd") is None:
            prompt, total = r.get("prompt_tokens"), r.get("total_tokens")
            usd = None
            if prompt is not None and total is not None:
                usd = cost.estimate_cost(cost.TokenCounts(
                    prompt_tokens=prompt, completion_tokens=max(total - prompt, 0), total_tokens=total),
                    r.get("model") or model_guard.GEMINI_MODEL)
            basis = NO_TOKENS if usd is None else FROM_TOTALS
            r = {**r, "est_cost_usd": usd}
        out.append({**r, "cost_basis": basis})
    return out


def history(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """How much of these figures comes from requests recorded before cost monitoring."""
    seen = _gemini(rows)
    old = [r for r in seen if r.get("cost_basis") == FROM_TOTALS]
    return {"estimated_requests": len(old),
            "estimated_usd": round(sum(float(r.get("est_cost_usd") or 0.0) for r in old), 6),
            "unpriced_requests": sum(r.get("cost_basis") == NO_TOKENS for r in seen),
            "until": max((str(r.get("created_at") or "") for r in old), default="")[:10] or None}


def filter_rows(rows: Iterable[dict[str, Any]], *, success: Optional[bool] = None,
                provider: Optional[str] = None, **wanted: Optional[str]) -> list[dict[str, Any]]:
    """The rows matching every filter that was given (the log's filters, applied in memory)."""
    chosen = {k: v for k, v in wanted.items() if v and k in FILTER_COLUMNS}
    return [r for r in rows
            if _of_provider(r, provider) and all(r.get(k) == v for k, v in chosen.items())
            and (success is None or bool(r.get("success")) == success)]


def filter_options(rows: Iterable[dict[str, Any]]) -> dict[str, list[str]]:
    seen = metered(rows)
    found = {name: sorted({str(r[key]) for r in seen if r.get(key)})
             for name, key in (("stages", "stage"), ("models", "model"), ("companies", "domain"),
                               ("runs", "run_id"))}
    return {**found, "providers": [s for s in SERVICES if any(_of_provider(r, s) for r in seen)]}


TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "thinking_tokens", "cached_tokens", "tool_tokens",
                "total_tokens")


def _number(value: Any) -> float:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def services(rows: Iterable[dict[str, Any]], per_query: float) -> dict[str, Any]:
    """Calls, searches, tokens, retries and cost of each service, and of all four together.

    Google's searches run inside Gemini requests, so its ``requests`` are the Gemini requests that searched:
    they are shown beside it and left out of the total, which counts each request once."""
    found = {name: {"requests": 0, "failures": 0, "retry_attempts": 0, "searches": 0, "cost_usd": 0.0,
                    **{f: 0 for f in TOKEN_FIELDS}} for name in SERVICES}
    for r in metered(rows):
        mine = found[r["provider"]]
        mine["requests"] += 1
        mine["failures"] += 0 if r.get("success") else 1
        mine["retry_attempts"] += 1 if (r.get("attempt_no") or 1) > 1 else 0
        mine["cost_usd"] += _number(r.get("est_cost_usd"))
        if r["provider"] in SEARCH_PROVIDERS:
            mine["searches"] += row_searches(r)
            continue
        for f in TOKEN_FIELDS:
            mine[f] += _number(r.get(f))
        if row_searches(r):
            google = found[GOOGLE_SEARCH]
            google["requests"] += 1
            google["searches"] += row_searches(r)
            google["cost_usd"] += row_searches(r) * per_query
    total = {f: sum(s[f] for name, s in found.items() if f != "requests" or name != GOOGLE_SEARCH)
             for f in found[GEMINI]}
    for block in (*found.values(), total):
        block["cost_usd"] = round(block["cost_usd"], 6)
    return {**found, "total": total}


GROUP_KEYS = {"agent": "agent", "stage": "stage", "model": "model", "company": "domain", "run": "run_id",
              "campaign": "campaign_id", "provider": "provider", "day": None}   # day comes from created_at
SUM_FIELDS = (*TOKEN_FIELDS, "grounding_requests", "est_cost_usd")


def breakdown(rows: Iterable[dict[str, Any]], group_by: Optional[str]) -> Optional[list[dict[str, Any]]]:
    """One bucket per value of the chosen dimension, costliest first; None when it is not one.

    ``est_cost_usd`` stays the token cost: Exa and Serper have their own searches and cost beside it. By
    ``provider``, a Gemini request that searched is split into its tokens and its Google searches (no request
    of its own there, so the requests still add up)."""
    if not group_by or group_by not in GROUP_KEYS:
        return None
    buckets: dict[str, dict[str, Any]] = {}

    def bucket(label: Any) -> dict[str, Any]:
        return buckets.setdefault(str(label), {
            "group": str(label), "requests": 0, "failures": 0, "retry_attempts": 0, **{f: 0 for f in SUM_FIELDS},
            **{f"{p}_{what}": 0 for p in SEARCH_PROVIDERS for what in ("searches", "cost_usd")}})

    for r in rows:
        label = ((r.get("created_at") or "")[:10] or "unknown") if group_by == "day" \
            else (r.get(GROUP_KEYS[group_by]) or "(none)")
        b, by = bucket(label), r.get("provider")
        b["requests"] += 1
        b["failures"] += 0 if r.get("success") else 1
        b["retry_attempts"] += 1 if (r.get("attempt_no") or 1) > 1 else 0
        if by in SEARCH_PROVIDERS:
            b[f"{by}_searches"] += row_searches(r)
            b[f"{by}_cost_usd"] += _number(r.get("est_cost_usd"))
            continue
        for f in SUM_FIELDS:
            if f == "grounding_requests" and group_by == "provider" and by == GEMINI:
                if _number(r.get(f)):
                    bucket(GOOGLE_SEARCH)[f] += _number(r.get(f))
                continue
            b[f] += _number(r.get(f))
    costs = ("est_cost_usd", *(f"{p}_cost_usd" for p in SEARCH_PROVIDERS))
    ordered = sorted(buckets.values(), key=lambda b: (sum(b[c] for c in costs), b["requests"]), reverse=True)
    for b in ordered:
        for c in costs:
            b[c] = round(b[c] or 0.0, 6)
    return ordered


def units(rows: Iterable[dict[str, Any]], per_query: float) -> dict[str, Any]:
    """Spend, and what it bought: companies researched, prospects qualified, drafts written, research runs.

    ``run_usd`` is what the runs that researched a company cost, all their stages together; a run with older,
    partly recorded requests is left out of it, as such a company is out of the averages. A company counts once however many requests it took. A draft is one company in one
    campaign with a successful drafting request; repairs and revisions add cost, not drafts."""
    researched: set[str] = set()
    qualified: set[str] = set()
    drafts: set[tuple[str, str]] = set()
    total = drafting = measured = measured_drafting = 0.0
    seen = metered(rows)
    by_run: dict[str, float] = {}
    research_runs: set[str] = set()
    partial_runs = {r.get("run_id") for r in seen if r.get("cost_basis") == FROM_TOTALS and r.get("run_id")}
    # Averages use fully recorded requests only: an older one lacks its searches, so a company with any
    # would look cheaper than it was.
    partial = {r.get("domain") for r in seen if r.get("cost_basis") == FROM_TOTALS and r.get("domain")}
    for r in seen:
        usd = row_usd(r, per_query)
        total += usd
        stage, kind, domain = r.get("stage") or "", r.get("call_kind") or "", r.get("domain")
        if stage in ("drafting", "revision"):
            drafting += usd
        run = r.get("run_id")
        if run and run not in partial_runs:
            by_run[run] = by_run.get(run, 0.0) + usd
            if r.get("success") and (kind == "enrich_firmographics" or stage.startswith("enrich_")):
                research_runs.add(run)
        if r.get("cost_basis") == FROM_TOTALS or domain in partial:
            continue
        measured += usd
        if stage in ("drafting", "revision"):
            measured_drafting += usd
        if not (r.get("success") and domain):
            continue
        if kind == "enrich_firmographics" or stage.startswith("enrich_"):
            researched.add(domain)
        if kind == "qualify" or stage == "qualify":
            qualified.add(domain)
        if stage == "drafting":
            drafts.add((domain, r.get("campaign_id") or ""))
    return {"total_usd": round(total, 6), "drafting_usd": round(drafting, 6),
            "measured_usd": round(measured, 6), "measured_drafting_usd": round(measured_drafting, 6),
            "partly_recorded_companies": len(partial),
            "researched_companies": len(researched), "qualified_prospects": len(qualified),
            "drafts": len(drafts), "research_runs": len(research_runs),
            "run_usd": round(sum(by_run[run] for run in research_runs), 6)}


def alerts(rows: Iterable[dict[str, Any]], per_query: float) -> list[dict[str, Any]]:
    """Requests, companies and failure rates far outside the usual. Information only."""
    seen = _gemini(rows)
    searched = [r for r in metered(rows) if r.get("provider") in SEARCH_PROVIDERS]
    found: list[dict[str, Any]] = []

    def top(kind: str, items: list[tuple[float, str]]) -> None:
        for _size, message in sorted(items, reverse=True)[:MAX_EACH]:
            found.append({"kind": kind, "message": message})

    costly, searching, thinking = [], [], []
    by_company: dict[str, float] = {}
    failed = 0
    for r in seen:
        usd = row_usd(r, per_query)
        where = f"{r.get('stage') or r.get('call_kind') or 'request'}" + (
            f" for {r['domain']}" if r.get("domain") else "") + f" on {str(r.get('created_at') or '')[:10]}"
        if usd > REQUEST_USD:
            costly.append((usd, f"One request cost about ${usd:.2f}: {where}."))
        queries = r.get("grounding_requests") or 0
        if queries > REQUEST_QUERIES:
            searching.append((queries, f"One request ran {queries} searches: {where}."))
        thought = r.get("thinking_tokens") or 0
        if thought > REQUEST_THINKING:
            thinking.append((thought, f"One request used {thought:,} thinking tokens: {where}."))
        if r.get("domain"):
            by_company[r["domain"]] = by_company.get(r["domain"], 0.0) + usd
        failed += 0 if r.get("success") else 1
    for r in searched:
        if r.get("domain"):
            by_company[r["domain"]] = by_company.get(r["domain"], 0.0) + row_usd(r, per_query)

    top("request_cost", costly)
    top("request_searches", searching)
    top("request_thinking", thinking)
    top("company_cost", [(usd, f"{domain} has cost about ${usd:.2f} in this period.")
                         for domain, usd in by_company.items() if usd > COMPANY_USD])
    if len(seen) >= FAILURE_MIN and failed / len(seen) > FAILURE_SHARE:
        found.append({"kind": "failures",
                      "message": f"{failed} of {len(seen)} requests failed ({failed / len(seen):.0%})."})
    for provider in SEARCH_PROVIDERS:
        asked = [r for r in searched if r.get("provider") == provider]
        bad = sum(not r.get("success") for r in asked)
        if len(asked) >= FAILURE_MIN and bad / len(asked) > FAILURE_SHARE:
            found.append({"kind": "failures", "message": f"{bad} of {len(asked)} {SERVICE_NAMES[provider]} "
                                                         f"searches failed ({bad / len(asked):.0%})."})
    return found
