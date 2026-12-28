"""Unit costs, filter choices and unusual-usage alerts, worked out from api_usage rows.

Read-only and pure: it looks at rows the Usage page already read. Nothing here
runs during research or drafting, so an alert can never stop or slow a request.
Identical in both agents (Server/tests/test_cost_parity.py).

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


def _gemini(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if r.get("provider") == "gemini"]


def row_usd(row: dict[str, Any], per_query: float) -> float:
    return float(row.get("est_cost_usd") or 0.0) + (row.get("grounding_requests") or 0) * per_query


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
    if provider:
        chosen["provider"] = provider
    return [r for r in rows
            if all(r.get(k) == v for k, v in chosen.items())
            and (success is None or bool(r.get("success")) == success)]


def filter_options(rows: Iterable[dict[str, Any]]) -> dict[str, list[str]]:
    seen = _gemini(rows)
    return {name: sorted({str(r[key]) for r in seen if r.get(key)})
            for name, key in (("stages", "stage"), ("models", "model"), ("companies", "domain"),
                              ("runs", "run_id"))}


def units(rows: Iterable[dict[str, Any]], per_query: float) -> dict[str, Any]:
    """Spend, and what it bought: companies researched, prospects qualified, drafts written.

    A company counts once however many requests it took. A draft is one company in one
    campaign with a successful drafting request; repairs and revisions add cost, not drafts."""
    researched: set[str] = set()
    qualified: set[str] = set()
    drafts: set[tuple[str, str]] = set()
    total = drafting = measured = measured_drafting = 0.0
    seen = _gemini(rows)
    # Averages use fully recorded requests only: an older one lacks its searches, so a company with any
    # would look cheaper than it was.
    partial = {r.get("domain") for r in seen if r.get("cost_basis") == FROM_TOTALS and r.get("domain")}
    for r in seen:
        usd = row_usd(r, per_query)
        total += usd
        stage, kind, domain = r.get("stage") or "", r.get("call_kind") or "", r.get("domain")
        if stage in ("drafting", "revision"):
            drafting += usd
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
            "drafts": len(drafts)}


def alerts(rows: Iterable[dict[str, Any]], per_query: float) -> list[dict[str, Any]]:
    """Requests, companies and failure rates far outside the usual. Information only."""
    seen = _gemini(rows)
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

    top("request_cost", costly)
    top("request_searches", searching)
    top("request_thinking", thinking)
    top("company_cost", [(usd, f"{domain} has cost about ${usd:.2f} in this period.")
                         for domain, usd in by_company.items() if usd > COMPANY_USD])
    if len(seen) >= FAILURE_MIN and failed / len(seen) > FAILURE_SHARE:
        found.append({"kind": "failures",
                      "message": f"{failed} of {len(seen)} requests failed ({failed / len(seen):.0%})."})
    return found
