"""Ingest qualified prospects from the Research Agent into Outreach's local
`prospects` cache, and select the top-N of them into a new campaign.

Two-step, matching the ICP brief's "select the configured top prospects":
1. `import_prospects()` -- pull + cache research data (no campaign yet).
2. `create_campaign_from_prospects()` -- pick the configured top-N *already
   cached* prospects and create pending outreach_items for them.

Kept separate so re-importing (refreshing stale research data) never
implicitly creates a new campaign, and a campaign can be built from prospects
imported in an earlier step without re-hitting the Research API.
"""

from __future__ import annotations

import uuid
from typing import Any, Optional

from . import db
from .config import Config
from .db import SupabaseConn
from .models import Campaign, ImportedProspect, OutreachItem
from .personalize import _sender_signature, draft_message
from .research_client import ResearchClient


_VERIFICATION_RANK = {"valid": 2, "accept_all": 1}
_SENIORITY_RANK = {"executive": 2, "senior": 1}


def _contact_rank_key(c: dict[str, Any]) -> tuple[int, int, float]:
    """Rank contacts so the single most authoritative, highest-confidence
    person sorts first: verified email status beats seniority beats Hunter's
    raw numeric confidence. We only ever email one person per company (see
    _to_imported_prospect), so this ordering IS the send decision.
    """
    verification = _VERIFICATION_RANK.get(c.get("verification"), 0)
    seniority = _SENIORITY_RANK.get(c.get("seniority"), 0)
    confidence = c.get("confidence") if isinstance(c.get("confidence"), (int, float)) else 0
    return (verification, seniority, confidence)


def _best_contact(contacts: list[dict[str, Any]]) -> dict[str, Any]:
    """Pick the one contact to send to: most authoritative + most likely to
    be a valid, deliverable email. Never send to more than one person at the
    same company (see docstring on _contact_rank_key)."""
    if not contacts:
        return {}
    return max(contacts, key=_contact_rank_key)


def _to_imported_prospect(detail: dict[str, Any], run_id: str) -> ImportedProspect:
    """Map a Research Agent /companies/{domain} response onto our local
    snapshot shape. `detail` has the shape produced by
    Research_Agent/src/csg/api.py company_detail()."""
    company = detail.get("company") or {}
    score = detail.get("score") or {}
    qualification = detail.get("qualification") or {}
    qualification_attempt = detail.get("qualification_attempt") or {}
    contacts = detail.get("contacts") or []
    best_contact = _best_contact(contacts)

    return ImportedProspect(
        research_domain=company["domain"],
        research_run_id=run_id,
        name=company.get("name"),
        tier=score.get("tier"),
        score=score.get("score"),
        industry=company.get("industry"),
        region=company.get("region"),
        description=company.get("description"),
        pain_summary=qualification.get("pain_summary"),
        recommended_angle=qualification.get("recommended_angle"),
        open_reqs=(detail.get("postings") or [])[:10],
        hiring_signal=company.get("hiring_signal"),
        # A qualification row (above) always wins if one exists -- this only
        # reflects "failed and nothing has succeeded since" (see
        # ImportedProspect.qualification_failed).
        qualification_failed=not qualification and qualification_attempt.get("status") == "failed",
        contact_email=best_contact.get("email"),
        contact_name=" ".join(
            x for x in (best_contact.get("first_name"), best_contact.get("last_name")) if x
        ) or None,
        contact_position=best_contact.get("position"),
        contact_linkedin_url=best_contact.get("linkedin_url"),
        raw_prospect=detail,
    )


def import_prospects(
    conn: SupabaseConn, cfg: Config, run_id: str, *,
    tiers: Optional[list[str]] = None, min_score: Optional[float] = None,
    limit: Optional[int] = None, domains: Optional[list[str]] = None,
) -> tuple[list[ImportedProspect], list[dict[str, Any]]]:
    """`import_prospects_detailed` without the list of companies blocked by the
    Top-N selection. Returns `(imported, excluded)`."""
    imported, excluded, _ = import_prospects_detailed(
        conn, cfg, run_id, tiers=tiers, min_score=min_score, limit=limit, domains=domains)
    return imported, excluded


def import_prospects_detailed(
    conn: SupabaseConn, cfg: Config, run_id: str, *,
    tiers: Optional[list[str]] = None, min_score: Optional[float] = None,
    limit: Optional[int] = None, domains: Optional[list[str]] = None,
) -> tuple[list[ImportedProspect], list[dict[str, Any]], list[dict[str, Any]]]:
    """Pull qualified prospects from the Research Agent's API and cache them
    locally. Returns `(imported, excluded, blocked)` -- does not create a campaign.

    Only companies in the Research run's recorded Top-N selection can be
    imported, whether or not `domains` is passed: the selection is read from
    Research (`ResearchClient.advancement`), never computed here, and a run
    without one is refused with a ResearchClientError. `domains`, when given,
    can only narrow it. They are imported with or without a contact email yet;
    Outreach applies no cap or selection of its own. `blocked` lists the run's
    tier-matching companies outside the selection (not read, not imported);
    `excluded` is every selected company Research did not hand over (see
    ResearchClient.qualified_prospects). A selected company without a contact
    is handled by `create_campaign_from_prospects`.
    """
    tiers = tiers or cfg.qualified_tiers
    sel = cfg.selection
    min_score = min_score if min_score is not None else sel.get("min_score")
    require_email = bool(sel.get("require_contact_email", True))

    client = ResearchClient(cfg)
    try:
        details, excluded = client.qualified_prospects(
            run_id, tiers=tiers, min_score=min_score,
            require_contact_email=require_email, limit=limit, domains=domains,
        )
        blocked = list(getattr(client, "blocked_outside_top_n", []) or [])
    finally:
        client.close()

    imported = []
    for detail in details:
        p = _to_imported_prospect(detail, run_id)
        db.upsert_prospect(conn, p)
        imported.append(p)
    return imported, excluded, blocked


def create_campaign_from_prospects(
    conn: SupabaseConn, cfg: Config, *, name: Optional[str] = None,
    research_run_id: Optional[str] = None, limit: Optional[int] = None,
    tiers: Optional[list[str]] = None, campaign_id: Optional[str] = None,
    domains: Optional[list[str]] = None,
) -> tuple[Campaign, list[dict[str, Any]]]:
    """Select the configured top-N contactable, already-cached prospects and
    create outreach_items for them. Returns `(campaign, excluded)`.

    The Research run's Top-N selection decides who is prepared, not whether
    Hunter has found an email yet: `domains`, when given, restricts the campaign
    to exactly those cached prospects, and `limit` (a send-budget ceiling) is not
    applied on top of that selection unless it is passed explicitly. A prospect
    Research advanced (`p.advanced`) with a contact is selected as
    always, unless Research flagged its research as weak (`needs_evidence_review`),
    in which case its draft is held in `needs_review` for a person even though
    it has a contact. One without a contact still gets an item, held in `needs_review`
    with no `to_email`: the draft is ready for when a contact arrives, and the
    item cannot be sent until then -- sending only touches `pending` items,
    skips any without a contact, redraft promotes an item only once it has
    one, and approval is refused for one without. Those items are not counted
    against `limit`: it is a send-budget ceiling on the contactable pool.

    Any other prospect keeps the old rule: a cached prospect with no contact email
    is never selected into a campaign. `excluded` lists every such tier-matching
    prospect, as `{"domain", "name", "tier"}`, so the caller can report it
    plainly (e.g. "No contacts found for Acme Co, so it was not added to
    prospects/campaign") instead of the company just silently not appearing. If
    only 2 of 3 qualifying prospects have a contact, the campaign gets exactly
    those 2, even though `limit` allows more.

    Ranking within the contactable pool is the *cached* score descending
    (Research's ranking is reused verbatim; this agent never re-scores).
    """
    sel = cfg.selection
    limit_given = limit
    limit = limit if limit is not None else int(sel.get("limit", 25))
    tiers = tiers or cfg.qualified_tiers

    prospects = db.list_prospects(conn, run_id=research_run_id)
    prospects = [p for p in prospects if p.tier in tiers]
    # A normal campaign, with or without a research run, takes only prospects
    # Research advanced from a run's recorded Top-N selection (stamped at
    # import). A company cached any other way -- before the selection existed, or
    # outside it -- is never inferred to be authorized by its tier. (The synthetic
    # test campaign is built by `create_test_campaign`, not through here.)
    tier_matching = prospects
    prospects = [p for p in prospects if p.advanced]
    if domains is not None:
        wanted = set(domains)
        prospects = [p for p in prospects if p.research_domain in wanted]
        if limit_given is None:
            limit = max(len(wanted), 1)

    # Already has a (non-failed) item in some campaign: never queue it twice.
    already = db.domains_with_existing_items(conn, [p.research_domain for p in prospects])
    contactable = [p for p in prospects if p.has_contact and p.research_domain not in already]
    awaiting_contact = [
        p for p in prospects
        if not p.has_contact and p.advanced and p.research_domain not in already
    ]
    # Reported to the caller: tier-matching prospects with no contact that Research
    # did not advance (they are not prepared; the caller says so plainly).
    excluded = [
        {"domain": p.research_domain, "name": p.name or p.research_domain, "tier": p.tier}
        for p in tier_matching
        if not p.has_contact and not p.advanced and (domains is None or p.research_domain in set(domains))
    ]

    contactable.sort(key=lambda p: p.score or 0, reverse=True)
    awaiting_contact.sort(key=lambda p: p.score or 0, reverse=True)
    top = contactable[:limit]

    if not top and not awaiting_contact:
        # Nothing cached for this run/tier selection yet -- the Dashboard
        # should already keep Create Campaign disabled until prospects exist
        # (see Prospects.tsx), so reaching here means either a stale UI or a
        # direct API call; either way, a zero-item campaign is never useful
        # and would just have to be deleted and redone.
        raise ValueError(
            f"no contactable cached prospects for research_run_id={research_run_id!r} tiers={tiers!r} -- "
            "every matching prospect is missing a contact email (see contacts.discover_run on the "
            "Research Agent), none have been imported yet, or none were advanced by a run's recorded "
            "Top-N selection (a prospect cached before that selection existed must be re-imported)"
        )

    campaign = db.get_campaign(conn, campaign_id) if campaign_id else None
    if campaign is not None and campaign.research_run_id != research_run_id:
        raise ValueError("campaign_id is already assigned to another research run")
    if campaign is None:
        campaign = Campaign(
            campaign_id=campaign_id or str(uuid.uuid4()),
            name=name or f"Campaign {db.utcnow().isoformat(timespec='seconds')}",
            research_run_id=research_run_id,
            channel=cfg.sending.get("channel", "email"),
            selection={"limit": limit, "tiers": tiers, "min_score": sel.get("min_score")},
        )
        db.create_campaign(conn, campaign)

    # Fetch guidance from the Feedback Learning Agent and the Campaign-Level
    # Optimization layer before drafting -- both optional, both wrapped in
    # try/except so a failure in either can never block campaign creation.
    # Neither was previously wired into this specific call site (the very
    # first draft at campaign-creation time); see learning/__init__.py and
    # optimization/__init__.py invariant 2.
    learning_ctx = None
    try:
        from .learning.context import get_learning_context_summary
        learning_ctx = get_learning_context_summary(conn)
    except Exception:
        pass  # learning unavailable -- drafting proceeds unmodified

    from .optimization.context import fetch_optimization_context_safely
    optimization_ctx = fetch_optimization_context_safely(conn)

    combined_context = "\n\n".join(c for c in (learning_ctx, optimization_ctx) if c) or None

    for p in [*top, *awaiting_contact]:
        draft = draft_message(cfg, p, learning_context=combined_context)
        # Everything in `top` has a contact; the only "not enough to trust a
        # send" gate left for them is personalization.
        # draft_message already tries an LLM against pain_summary/
        # recommended_angle first, then against whatever other research data
        # is on file (industry/description/open_reqs/score explanation) --
        # see personalize.py's module docstring -- so a 'template_only' draft
        # here means there was truly nothing to personalize from (or every
        # LLM call failed), not merely that the optional qualify step hasn't
        # run yet. Only that draft holds the item in Needs Review until a
        # person approves it or a later re-import/redraft earns it a real one.
        # Sendable (`pending`) only with a recipient, a personalized draft and
        # research Research stands behind. No contact, or weak/insufficient
        # research (p.needs_evidence_review), always waits in needs_review for
        # a person -- who alone can approve it.
        stage = ("pending" if p.has_contact and not p.needs_evidence_review
                 and draft.personalized_from != "template_only" else "needs_review")
        item = OutreachItem(
            item_id=str(uuid.uuid4()),
            campaign_id=campaign.campaign_id,
            research_domain=p.research_domain,
            stage=stage,
            channel=campaign.channel,
            subject=draft.subject,
            body=draft.body,
            personalized_from=draft.personalized_from,
            to_email=p.contact_email,
        )
        db.create_item(conn, item)

    return campaign, excluded


# Fixed test fixtures for `create_test_campaign` -- fake domains that will
# never collide with a real Research Agent domain, so these prospects can
# never be mistaken for (or mixed into) real campaign selection, which only
# ever queries by real `research_domain` values coming from Research's API.
#
# Bodies end with `{{signature}}`, filled in at creation time from the same
# `personalize._sender_signature(cfg)` every real drafted email uses -- so a
# test send always carries the same sign-off (name, company, location,
# website link) as a real one instead of a hand-rolled, easy-to-drift copy.
_TEST_PROSPECTS: list[dict[str, Any]] = [
    {
        "research_domain": "test-pending.csg-internal.invalid",
        "name": "CSG Test Co (Pending)",
        "contact_name": "Affan (Test Pending)",
        "contact_email": "affanjan007@gmail.com",
        "contact_position": "Test Contact",
        "subject": "Quick question about your hiring pipeline",
        "body": (
            "Hi Affan,\n\n"
            "This is a test email from the CSG Outreach Agent's test pipeline -- "
            "verifying that campaign creation, personalization, and sending all "
            "work end-to-end before we run real outreach.\n\n"
            "No action needed beyond confirming this arrived correctly.\n\n"
            "Best,\n{{signature}}"
        ),
        "stage": "pending",
    },
    {
        "research_domain": "test-review.csg-internal.invalid",
        "name": "CSG Test Co (Manual Review)",
        "contact_name": "Affan (Test Review)",
        "contact_email": "affanjan008@gmail.com",
        "contact_position": "Test Contact",
        "subject": "Following up -- test draft pending review",
        "body": (
            "Hi Affan,\n\n"
            "This is a test email from the CSG Outreach Agent's test pipeline, "
            "seeded directly into Manual Review to verify the review/approve "
            "step of the 7-stage pipeline.\n\n"
            "This draft should stay in Manual Review until manually approved.\n\n"
            "Best,\n{{signature}}"
        ),
        "stage": "needs_review",
    },
]


def create_test_campaign(conn: SupabaseConn, cfg: Config) -> Campaign:
    """Create (or reuse) a fixed, safe-to-resend Test Campaign with two
    synthetic prospects for exercising the full pipeline UI without touching
    real Research Agent data or real contacts:

    - affanjan007@gmail.com lands in Pending (ready to send manually).
    - affanjan008@gmail.com lands in Manual Review (needs_review stage) and
      is NOT auto-approved -- exercises the approve/redraft review step.

    Both prospects use `.invalid` fake domains reserved for this fixture, so
    they can never collide with or be confused for a real imported prospect.
    Safe to call repeatedly: prospects upsert by domain and items upsert by
    (campaign_id, research_domain), so re-creating just resets the same rows
    rather than piling up duplicates -- except the campaign_id itself, which
    is randomly generated each call, so a *new* Test Campaign row appears
    each time this is invoked (mirroring "New campaign" always making a new
    campaign row for a real selection).
    """
    channel = cfg.sending.get("channel", "email")
    signature = _sender_signature(cfg)
    campaign = Campaign(
        campaign_id=str(uuid.uuid4()),
        name="Test Campaign",
        research_run_id=None,
        channel=channel,
        selection={"test": True},
        notes="Synthetic test campaign for pipeline QA -- not real prospects.",
    )
    db.create_campaign(conn, campaign)

    for fixture in _TEST_PROSPECTS:
        prospect = ImportedProspect(
            research_domain=fixture["research_domain"],
            research_run_id=None,
            name=fixture["name"],
            tier=None,
            score=None,
            industry="Internal QA",
            region=None,
            description="Synthetic test prospect used to exercise the outreach pipeline UI.",
            contact_name=fixture["contact_name"],
            contact_email=fixture["contact_email"],
            contact_position=fixture["contact_position"],
        )
        db.upsert_prospect(conn, prospect)

        item = OutreachItem(
            item_id=str(uuid.uuid4()),
            campaign_id=campaign.campaign_id,
            research_domain=fixture["research_domain"],
            stage=fixture["stage"],
            channel=channel,
            subject=fixture["subject"],
            body=fixture["body"].replace("{{signature}}", signature),
            personalized_from="test_fixture",
            to_email=fixture["contact_email"],
        )
        db.create_item(conn, item)

    return campaign
