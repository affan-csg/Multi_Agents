"""Thin HTTP client for the Outreach Agent's FastAPI -- the automatic
hand-off counterpart to Outreach's own research_client.py.

This is the ONLY connection Research makes to Outreach. Research never reads
Outreach's Supabase project or database directly -- only these HTTP routes,
the same ones the Outreach frontend itself calls:
  1. POST /import   -- pull a run's qualified Tier A/B prospects into
                        Outreach's local cache (a background job there;
                        polled here to completion via GET /jobs/{job_id}).
                        Flows Research -> Outreach after a run's companies
                        have been qualified + had contacts looked up (see
                        discover.py's _auto_qualify_and_contact).
  2. POST /campaigns -- draft a personalized campaign from the prospects
                        just imported (synchronous on Outreach's side).
  3. DELETE /research/runs/{run_id} -- cascade-delete whatever Outreach
                        imported from a run, called when Research deletes
                        that run (see db.delete_run) so Outreach never holds
                        prospects/campaigns for a run that no longer exists.

If OUTREACH_API_BASE is unset, or Outreach is unreachable, or any call
fails, the hand-off/cleanup is skipped -- this must never fail or block the
research operation itself, which already succeeded before this runs (see
discover.py and db.delete_run).

POST /campaigns is synchronous on Outreach's side and drafts one email per
prospect with an LLM (about ten seconds each), so it gets its own, longer read
timeout (OUTREACH_CAMPAIGN_TIMEOUT_SECONDS, default 300 -- the Cloud Run
request ceiling) instead of the 30 s every other call uses. Even so a timeout
there does not mean nothing happened: Outreach keeps drafting after the caller
stops waiting, and the campaign id is deterministic, so asking again is safe.
"""

from __future__ import annotations

import os
import time
from urllib.parse import quote
from typing import Any, Optional

import httpx


class OutreachClientError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False, status: Optional[int] = None,
                 detail: Optional[str] = None) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.status = status      # the HTTP status Outreach answered with, when it answered
        self.detail = detail      # Outreach's own explanation (its `detail` field), when it gave one


def _detail(response: Any) -> Optional[str]:
    """The `detail` string of a FastAPI error body, if it has one."""
    try:
        detail = response.json().get("detail")
    except Exception:
        return None
    return detail if isinstance(detail, str) else None


DEFAULT_CAMPAIGN_TIMEOUT_SECONDS = 300.0
# How long to poll an Outreach import job to completion. The old hard-coded 120s
# was too short for a job that fetches every selected company's detail back from
# Research one at a time and then drafts a card per company (an LLM call each):
# a dozen companies could easily outrun it, so the poll raised a (retryable)
# timeout while the job kept running, and the hand-off reported failure for work
# that in fact finished moments later. Default now matches the campaign ceiling
# (the Cloud Run request limit), and is overridable for ops.
DEFAULT_IMPORT_TIMEOUT_SECONDS = 300.0
# The limit above is how long a job may go without PROGRESS. This is the most one wait may last however busy the
# job stays (a large selection drafts one email at a time, so a total limit alone reports working jobs as failed).
DEFAULT_IMPORT_MAX_SECONDS = 3600.0
# Status reads that may fail in a row (a busy or restarting server) before the wait gives up.
MAX_POLL_FAILURES = 5


def _timeout_env(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def _campaign_timeout() -> float:
    return _timeout_env("OUTREACH_CAMPAIGN_TIMEOUT_SECONDS", DEFAULT_CAMPAIGN_TIMEOUT_SECONDS)


def _import_timeout() -> float:
    return _timeout_env("OUTREACH_IMPORT_TIMEOUT_SECONDS", DEFAULT_IMPORT_TIMEOUT_SECONDS)


def _body(r: httpx.Response, method: str, base: str, path: str) -> dict[str, Any]:
    """The JSON of a successful answer. A proxy's HTML page or a cut-off body is a client
    error, not a stray ValueError that would escape the hand-off's error handling."""
    try:
        return r.json()
    except ValueError as exc:
        raise OutreachClientError(
            f"{method} {base}{path} -> {r.status_code}: the answer was not JSON ({exc})", retryable=True,
        ) from exc


class OutreachClient:
    def __init__(self, base_url: str, timeout: float = 30.0, campaign_timeout: Optional[float] = None) -> None:
        self.base = base_url.rstrip("/")
        self.campaign_timeout = campaign_timeout if campaign_timeout is not None else _campaign_timeout()
        headers = {}
        service_token = os.environ.get("RESEARCH_OUTREACH_SERVICE_TOKEN")
        if service_token:
            headers["X-Research-Service-Token"] = service_token
        self._client = httpx.Client(base_url=self.base, timeout=timeout, headers=headers)

    def close(self) -> None:
        self._client.close()

    def _post(
        self, path: str, json_body: dict[str, Any], *, headers: Optional[dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> dict[str, Any]:
        try:
            request_options: dict[str, Any] = {"headers": headers} if headers is not None else {}
            if timeout is not None:
                request_options["timeout"] = timeout
            r = self._client.post(path, json=json_body, **request_options)
        except httpx.RequestError as exc:
            raise OutreachClientError(
                f"Outreach Agent API unreachable at {self.base}{path}: {exc}", retryable=True,
            ) from exc
        if r.status_code >= 400:
            raise OutreachClientError(
                f"POST {self.base}{path} -> {r.status_code}: {r.text}",
                retryable=r.status_code == 408 or r.status_code == 429 or r.status_code >= 500,
            )
        return _body(r, "POST", self.base, path)

    def _get(self, path: str) -> dict[str, Any]:
        try:
            r = self._client.get(path)
        except httpx.RequestError as exc:
            raise OutreachClientError(
                f"Outreach Agent API unreachable at {self.base}{path}: {exc}", retryable=True,
            ) from exc
        if r.status_code >= 400:
            raise OutreachClientError(
                f"GET {self.base}{path} -> {r.status_code}: {r.text}",
                retryable=r.status_code == 408 or r.status_code == 429 or r.status_code >= 500,
                status=r.status_code, detail=_detail(r),
            )
        return _body(r, "GET", self.base, path)

    def _delete(self, path: str) -> dict[str, Any]:
        try:
            r = self._client.delete(path)
        except httpx.RequestError as exc:
            raise OutreachClientError(
                f"Outreach Agent API unreachable at {self.base}{path}: {exc}", retryable=True,
            ) from exc
        if r.status_code >= 400:
            raise OutreachClientError(
                f"DELETE {self.base}{path} -> {r.status_code}: {r.text}",
                retryable=r.status_code == 408 or r.status_code == 429 or r.status_code >= 500,
                status=r.status_code, detail=_detail(r),
            )
        return _body(r, "DELETE", self.base, path)

    def import_prospects(
        self, run_id: str, *, tiers: list[str], idempotency_key: Optional[str] = None,
        poll_interval: float = 1.0, timeout: Optional[float] = None, domains: Optional[list[str]] = None,
        campaign_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Start an import job on Outreach and block until it finishes.
        Returns the job's result dict (e.g. {"imported": N, "domains": [...],
        "fetch_failed": [...]}; with a `campaign_id`, also a `campaign` block and
        a `reconciliation` block -- see `_run_import_job`).
        `domains`, when given, is the run's Top-N selection: Outreach imports
        exactly those companies and no others. `campaign_id`, when given, also
        puts every imported eligible company into that campaign as a Manual
        Review card (idempotent -- a company that already has one is left alone),
        so a single call both caches the prospects and reconciles the campaign.
        `timeout` is how long the job may show no progress (OUTREACH_IMPORT_TIMEOUT_SECONDS, 300s); a job that
        keeps advancing is waited for, up to OUTREACH_IMPORT_MAX_SECONDS. Giving up does not stop the job:
        asking for the same import again reaches the one still running (Outreach's ``POST /import``)."""
        timeout = timeout if timeout is not None else _import_timeout()
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        body: dict[str, Any] = {"run_id": run_id, "tiers": tiers}
        if domains is not None:
            body["domains"] = domains
        if campaign_id is not None:
            body["campaign_id"] = campaign_id
        started = self._post("/import", body, headers=headers)
        job_id = started.get("job_id")
        if not job_id:
            raise OutreachClientError(f"POST /import did not return a job_id: {started}", retryable=True)

        deadline = time.monotonic() + timeout
        ceiling = time.monotonic() + max(timeout, _timeout_env("OUTREACH_IMPORT_MAX_SECONDS", DEFAULT_IMPORT_MAX_SECONDS))
        seen: Optional[tuple[Any, ...]] = None
        failures = 0
        while True:
            try:
                snap = self._get(f"/jobs/{job_id}")
            except OutreachClientError as exc:
                failures += 1
                if not exc.retryable or failures >= MAX_POLL_FAILURES or time.monotonic() > deadline:
                    raise
                time.sleep(poll_interval)
                continue
            failures = 0
            status = snap.get("status")
            if status == "done":
                return snap.get("result") or {}
            if status == "error":
                raise OutreachClientError(
                    f"Outreach import job failed: {snap.get('error')}", retryable=True,
                )
            progress = (status, snap.get("done"), snap.get("total"), snap.get("current_domain"))
            if seen is not None and progress != seen:
                deadline = time.monotonic() + timeout
            seen = progress
            if time.monotonic() > min(deadline, ceiling):
                raise OutreachClientError(
                    f"Outreach import job {job_id} did not finish within {timeout}s without progress; it may still "
                    "be running", retryable=True,
                )
            time.sleep(poll_interval)

    def create_campaign(
        self, *, name: Optional[str] = None, research_run_id: str, tiers: list[str],
        campaign_id: Optional[str] = None, limit: Optional[int] = None,
        domains: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Synchronous on Outreach's side -- drafts a personalized campaign
        from whatever prospects import_prospects() just cached. Returns
        {"campaign": {...}, "item_count": N}."""
        body: dict[str, Any] = {"research_run_id": research_run_id, "tiers": tiers}
        if name:
            body["name"] = name
        if campaign_id:
            body["campaign_id"] = campaign_id
        if limit is not None:
            body["limit"] = limit
        if domains is not None:
            body["domains"] = domains
        return self._post("/campaigns", body, timeout=self.campaign_timeout)

    def add_prospects(
        self, campaign_id: str, *, domains: list[str], tiers: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Put cached companies into an EXISTING campaign (``POST /campaigns/{id}/prospects``): each eligible company
        with no card there gets a Manual Review card; a company that already has one is left exactly as it is. A company
        another campaign already contacted is held back and reported, never added. Synchronous on Outreach's side
        (it drafts one email per new card), so it gets the campaign timeout."""
        body: dict[str, Any] = {"domains": domains}
        if tiers:
            body["tiers"] = tiers
        return self._post(f"/campaigns/{quote(campaign_id, safe='')}/prospects", body, timeout=self.campaign_timeout)

    def run_campaign_id(self, run_id: str) -> Optional[str]:
        """The campaign this run is ALREADY handing off to, or ``None``.

        Lets the hand-off reconcile the campaign a run is actually using -- a
        manual "New campaign" made for the run uses a name-based id, different
        from the deterministic hand-off id, and recovery must target the one in
        use rather than mint a second one and split the run's cards. Degrades to
        ``None`` (fall back to the deterministic id) when Outreach has no such
        route yet (404) or returns no campaign: never raises for that, because a
        lookup failure must not stop a hand-off that can still proceed on the
        deterministic id. A genuine transport/5xx error is still raised so the
        caller's retry/record logic sees it."""
        try:
            body = self._get(f"/runs/{quote(run_id, safe='')}/campaign")
        except OutreachClientError as exc:
            if exc.status == 404:
                return None  # older Outreach without this route: use the deterministic id
            raise
        campaign_id = body.get("campaign_id")
        return campaign_id if isinstance(campaign_id, str) and campaign_id else None

    def prospect_delete_plan(self, domain: str) -> dict[str, Any]:
        """What Outreach would remove for this company (items, drafts, conversation, audit rows), counted."""
        return self._get(f"/prospects/{quote(domain, safe='')}/delete-plan")

    def delete_prospect(self, domain: str, *, acknowledge_engaged: bool = False) -> dict[str, Any]:
        """Delete the company's prospect, campaign items, drafts and their history in Outreach. Idempotent
        (a company Outreach never imported answers `found: false`); refused with 409 for items already sent
        or answered unless `acknowledge_engaged`."""
        flag = "?acknowledge_engaged=true" if acknowledge_engaged else ""
        return self._delete(f"/prospects/{quote(domain, safe='')}{flag}")

    def delete_research_run(self, run_id: str) -> dict[str, Any]:
        """Cascade-delete whatever Outreach imported for this run (campaigns,
        items, events, cached prospects). Safe to call even if this run was
        never handed off -- Outreach's endpoint is idempotent and just
        returns zero counts. Returns the counts dict Outreach reports."""
        return self._delete(f"/research/runs/{run_id}")
