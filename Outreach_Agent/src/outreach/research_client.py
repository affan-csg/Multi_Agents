"""Thin HTTP client for the Research Agent's FastAPI.

This is the ONLY connection between the two agents. Outreach never reads the
Research Agent's Supabase project directly -- everything comes through this
client, hitting the same routes the Research frontend uses
(GET /runs/{run_id}/companies, GET /runs/{run_id}/companies/{domain}), and is
cached locally into Outreach's own `prospects` table via db.upsert_prospect.

If the Research API is down, importing simply fails loudly (RequestError) --
there is no local fallback DB read, by design: Outreach must not guess at
Research's data.
"""

from __future__ import annotations

from typing import Any, Optional

import httpx

from .config import Config, eligible_tiers


class ResearchClientError(RuntimeError):
    pass


def advances(detail: dict[str, Any]) -> bool:
    """Whether Research hands this company over in this run.

    Research decides: a company in the run's Top-N selection advances whether or
    not a contact email has been found yet, anything else needs every readiness
    check to pass (see Research_Agent's handoff.decide, reported as
    ``handoff.ready``). A response
    from a Research Agent that predates that field falls back to
    ``outreach_ready``, which is what this client used before.
    """
    handoff = detail.get("handoff")
    if isinstance(handoff, dict) and "ready" in handoff:
        return bool(handoff["ready"])
    return bool(detail.get("outreach_ready"))


class ResearchClient:
    # Tier-matching companies of the last `qualified_prospects` call that the run's
    # Top-N selection does not include; they are not read and not imported.
    blocked_outside_top_n: list[dict[str, Any]] = []

    def __init__(self, cfg: Config) -> None:
        self.base = cfg.research_api_base.rstrip("/")
        self._client = httpx.Client(base_url=self.base, timeout=30.0)

    def close(self) -> None:
        self._client.close()

    def _get(self, path: str, **params: Any) -> Any:
        try:
            r = self._client.get(path, params={k: v for k, v in params.items() if v is not None})
        except httpx.RequestError as exc:
            raise ResearchClientError(f"Research Agent API unreachable at {self.base}{path}: {exc}") from exc
        if r.status_code >= 400:
            raise ResearchClientError(f"GET {self.base}{path} -> {r.status_code}: {r.text}")
        return r.json()

    def list_runs(self) -> list[dict[str, Any]]:
        return self._get("/runs")

    def companies(
        self, run_id: str, *, tier: Optional[str] = None, min_score: Optional[float] = None,
    ) -> list[dict[str, Any]]:
        """Scored companies for a run (or 'all'). Mirrors the frontend's
        Companies page query -- see Research_Agent/src/csg/api.py run_companies()."""
        return self._get(f"/runs/{run_id}/companies", tier=tier, min_score=min_score)

    def company_detail(self, run_id: str, domain: str) -> dict[str, Any]:
        """Full company detail: firmographics, postings, qualification
        (pain_summary/recommended_angle), contacts, and the outreach_ready /
        has_linkedin_contact flags -- see Research_Agent/src/csg/api.py
        company_detail()."""
        return self._get(f"/runs/{run_id}/companies/{domain}")

    def advancement(self, run_id: str) -> Optional[dict[str, Any]]:
        """The Research run's recorded Top-N selection, exactly as Research
        recorded it -- or None when the run has none (including a Research Agent
        that predates the route). Outreach never ranks or caps a run itself; this
        is the only list of companies a run-associated import may admit."""
        try:
            answer = self._get(f"/runs/{run_id}/advancement")
        except ResearchClientError as exc:
            if "-> 404" in str(exc):
                return None
            raise
        return answer if answer.get("recorded") else None

    def qualified_prospects(
        self, run_id: str, *, tiers: list[str], min_score: Optional[float] = None,
        require_contact_email: bool = True, limit: Optional[int] = None,
        domains: Optional[list[str]] = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Top prospects ready for outreach: scored companies in the wanted
        tiers, enriched with full detail (contacts, pain_summary), filtered to
        those Research hands over when require_contact_email is set (the name is
        historical: a missing contact email never excludes a company): a company
        in the run's Top-N selection always, any other only with every
        readiness check passed (see `advances`). `domains`, when given, is that
        selection: nothing outside it is read or imported. Ranking is Research's own score, descending -- Outreach never
        re-scores.

        The import is always checked against the run's recorded Top-N selection
        (`advancement`), with or without `domains`: only selected companies are
        read and admitted, and every other tier-matching company of the run is
        listed in `self.blocked_outside_top_n`. A run with no recorded selection
        is refused outright (ResearchClientError) -- omitting `domains` is never
        a way past the cap.

        Returns `(prospects, excluded)` -- `excluded` is every tier-matching
        company Research did not hand over (a company that is not ready for a
        reason other than a missing contact, or one the run only matched), as `{"domain", "name",
        "tier"}`, so the caller can tell the user exactly who was left out and
        why, instead of the exclusion happening silently.
        """
        selection = self.advancement(run_id)
        if selection is None:
            raise ResearchClientError(
                f"run {run_id} has no recorded Top-N selection, so none of its companies can be imported: "
                "no company advances to Outreach without one. Record it on the Research Agent "
                "(a run started with a Top N does this itself; `csg select-top` records it for another run).")
        selected = set(selection.get("domains") or [])
        rows = self.companies(run_id, min_score=min_score)
        # Tier D is never admitted, whatever tiers were asked for (and whatever min_score lets through).
        tiers = eligible_tiers(tiers)
        rows = [r for r in rows if r.get("tier") in tiers]
        requested = set(domains) if domains is not None else None
        self.blocked_outside_top_n = [
            {"domain": r["domain"], "tier": r.get("tier"), "reason": "outside_top_n"}
            for r in rows if r["domain"] not in selected]
        known = {r["domain"] for r in rows}
        self.blocked_outside_top_n += [
            {"domain": d, "tier": None, "reason": "outside_top_n"}
            for d in sorted((requested or set()) - selected - known)]
        rows = [r for r in rows if r["domain"] in selected and (requested is None or r["domain"] in requested)]
        rows.sort(key=lambda r: r.get("score", 0), reverse=True)
        if limit:
            rows = rows[: limit * 2]  # over-fetch since some may not be handed over; trimmed below

        out: list[dict[str, Any]] = []
        excluded: list[dict[str, Any]] = []
        # Kept for callers that read it: a company with no contact is imported like any other now, so none
        # is ever left out for that reason (and `excluded` no longer means "needs a contact").
        self.without_contact: list[dict[str, Any]] = []
        for r in rows:
            detail = self.company_detail(run_id, r["domain"])
            # Whether Research hands the company over is Research's decision; a missing contact email is not
            # part of it (the company waits in Manual Review as "Contact needed").
            if require_contact_email and not advances(detail):
                company = detail.get("company") or {}
                excluded.append({
                    "domain": r["domain"],
                    "name": company.get("name") or r["domain"],
                    "tier": r.get("tier"),
                })
                continue
            out.append(detail)
            if limit and len(out) >= limit:
                break
        return out, excluded
