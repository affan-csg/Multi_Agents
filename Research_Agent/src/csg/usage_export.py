"""CSV / Excel export of AI usage (api_usage) rows and summaries.

Reads only the usage table (no prompt/response bodies exist to leak), pages the
read so a large export never loads the whole table into memory, and writes an
estimate-disclaimer header row into every file so a spreadsheet shared onward
carries the caveat with it.
"""

from __future__ import annotations

import csv
from io import BytesIO, StringIO
from typing import Any, Optional

from . import cost, db, usage_insights


# Columns exported for the full/filtered log, in a readable order.
LOG_FIELDS = [
    "created_at", "agent", "provider", "stage", "call_kind", "model",
    "response_model", "domain", "run_id", "campaign_id", "request_id",
    "attempt_no", "success", "status_code", "error_kind", "retry_count",
    "latency_ms", "prompt_tokens", "completion_tokens", "thinking_tokens",
    "cached_tokens", "tool_tokens", "total_tokens", "grounding_requests",
    "prompt_chars", "response_chars", "est_input_tokens", "est_cost_usd",
    "pricing_version", "search_cost_usd_list_price", "total_cost_usd", "cost_basis",
    "searches",
]

_DISCLAIMER = ("est_cost_usd is an ESTIMATE from configurable list prices, "
               "not actual Vertex AI billing; token counts are measured. est_cost_usd is the token cost; "
               "total_cost_usd adds every search query at list price (no free allowance deducted): Google searches "
               "(grounding_requests), Exa and Serper. "
               "Actual charges are in Google Cloud Billing and in the Exa and Serper accounts. "
               "cost_basis estimated_from_totals: recorded before cost monitoring, priced from token totals, "
               "searches not recorded.")

SUMMARY_FIELDS = ["requests", "failures", "retry_attempts", "prompt_tokens",
                  "completion_tokens", "thinking_tokens", "cached_tokens", "tool_tokens",
                  "total_tokens", "grounding_requests", "est_cost_usd",
                  "search_cost_usd_list_price", "total_cost_usd", "exa_searches", "exa_cost_usd",
                  "serper_searches", "serper_cost_usd", "searches"]


def _with_costs(row: dict[str, Any]) -> dict[str, Any]:
    """The row (one request, or one group of the summary) with its searches, their cost and the total: the
    figures the panel shows. The stored price of an Exa or Serper request is a search cost, never a token cost."""
    rates = cost.grounding_rates()
    per_query = (rates or {}).get("per_thousand_after", 14.0) / 1000.0
    total = usage_insights.row_usd(row, per_query)
    google = (row.get("grounding_requests") or 0) * per_query
    if row.get("provider") in usage_insights.SEARCH_PROVIDERS:
        return {**row, "est_cost_usd": None, "search_cost_usd_list_price": round(total, 6),
                "total_cost_usd": round(total, 6), "searches": usage_insights.row_searches(row)}
    others = sum(row.get(f"{p}_cost_usd") or 0 for p in usage_insights.SEARCH_PROVIDERS)
    searches = (row.get("grounding_requests") or 0) + sum(
        row.get(f"{p}_searches") or 0 for p in usage_insights.SEARCH_PROVIDERS)
    return {**row, "search_cost_usd_list_price": round(google + others, 6),
            "total_cost_usd": round(total + others, 6), "searches": searches}


MAX_ROWS = 100_000


def _truncated(rows: list[dict[str, Any]]) -> str:
    return (f" Only the newest {MAX_ROWS:,} requests are included: narrow the date range for the rest."
            if len(rows) >= MAX_ROWS else "")


def _read_rows(
    *, since: Optional[str], until: Optional[str],
    provider: Optional[str] = None, agent: Optional[str] = None,
    stage: Optional[str] = None, model: Optional[str] = None,
    domain: Optional[str] = None, run_id: Optional[str] = None,
    campaign_id: Optional[str] = None, success: Optional[bool] = None,
    max_rows: int = MAX_ROWS, tz_offset: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Page the log (keyset, newest first) applying the given filters, capped at
    ``max_rows`` so an export is bounded. Degrades to [] if the table is absent; a read
    that fails part way raises, so a partial file is never handed out as complete."""
    out: list[dict[str, Any]] = []
    before_id: Optional[int] = None
    try:
        conn = db.connect()
        try:
            while len(out) < max_rows:
                page = db.api_usage_log_page(
                    conn, since_iso=since, until_iso=until, before_id=before_id,
                    limit=500, provider=provider, agent=agent, stage=stage,
                    model=model, domain=domain, run_id=run_id, campaign_id=campaign_id, success=success)
                if not page:
                    break
                out.extend(page)
                before_id = page[-1].get("id")
                if before_id is None or len(page) < 500:
                    break
        finally:
            conn.close()
    except db.SupabaseError:
        if out:
            raise
        return []
    return [_with_costs(r) for r in usage_insights.to_local(usage_insights.fill_costs(out[:max_rows]), tz_offset)]


def log_csv(**filters: Any) -> bytes:
    rows = _read_rows(**filters)
    buf = StringIO()
    buf.write(f"# {_DISCLAIMER}{_truncated(rows)}\n")
    writer = csv.DictWriter(buf, fieldnames=LOG_FIELDS, extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        writer.writerow({k: r.get(k) for k in LOG_FIELDS})
    return buf.getvalue().encode("utf-8")


def summary_csv(summary_rows: list[dict[str, Any]], group_by: str) -> bytes:
    """Aggregated summary (one row per group) as CSV. ``summary_rows`` is the
    breakdown the API already computed, so the numbers match the dashboard."""
    buf = StringIO()
    buf.write(f"# {_DISCLAIMER}\n")
    fields = [group_by, *SUMMARY_FIELDS]
    writer = csv.writer(buf)
    writer.writerow(fields)
    for r in map(_with_costs, summary_rows):
        writer.writerow([r.get("group")] + [r.get(f) for f in fields[1:]])
    return buf.getvalue().encode("utf-8")


def log_xlsx(**filters: Any) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    rows = _read_rows(**filters)
    wb = Workbook()
    ws = wb.active
    ws.title = "AI usage log"
    ws.append([_DISCLAIMER + _truncated(rows)])
    ws["A1"].font = Font(italic=True, color="888888")
    ws.append(LOG_FIELDS)
    for c in ws[2]:
        c.font = Font(bold=True)
    for r in rows:
        ws.append([r.get(k) for k in LOG_FIELDS])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def summary_xlsx(summary_rows: list[dict[str, Any]], group_by: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = f"AI usage by {group_by}"
    ws.append([_DISCLAIMER])
    ws["A1"].font = Font(italic=True, color="888888")
    fields = [group_by, *SUMMARY_FIELDS]
    ws.append(fields)
    for c in ws[2]:
        c.font = Font(bold=True)
    for r in map(_with_costs, summary_rows):
        ws.append([r.get("group")] + [r.get(f) for f in fields[1:]])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
