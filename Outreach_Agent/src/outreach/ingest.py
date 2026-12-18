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

from . import db, draft_review
from . import manual_contact
from . import recipients
from .config import Config
from .db import SupabaseConn
from .models import Campaign, ImportedProspect, OutreachItem
from .personalize import _sender_signature, draft_message
from . import draft_quality
from .research_client import ResearchClient


def _to_imported_prospect(
    detail: dict[str, Any], run_id: str, keep: Optional[str] = None,
) -> ImportedProspect:
    """Map a Research Agent /companies/{domain} response onto our local
    snapshot shape. `detail` has the shape produced by
    Research_Agent/src/csg/api.py company_detail()."""
    company = detail.get("company") or {}
    score = detail.get("score") or {}
    qualification = detail.get("qualification") or {}
    qualification_attempt = detail.get("qualification_attempt") or {}
    contacts = detail.get("contacts") or []
    # ``keep`` is the address an unsent item is already drafted to: while it is still usable the
    # recipient stays, so a re-import never swaps the person under a draft or an approval.
    best_contact = next(
        (c for c in recipients.usable_contacts(contacts) if keep and recipients.same_address(c.get("email"), keep)),
        None,
    ) or recipients.best_contact(contacts)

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
    can only narrow it. They are imported with or without a contact email yet:
    a company's research, score and qualification never depend on Hunter
    having found an address. Outreach applies no cap or selection of its own.
    `blocked` lists the run's tier-matching companies outside the selection
    (not read, not imported); `excluded` is every selected company Research
    did not hand over for a reason other than a missing contact (see
    ResearchClient.qualified_prospects). A selected company without a contact
    becomes a campaign item in Manual Review ("Contact needed"), see
    `create_campaign_from_prospects`.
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
        without_contact = list(getattr(client, "without_contact", []) or [])
    finally:
        client.close()

    imported = []
    for detail in details:
        imported.append(_refresh_prospect(conn, detail, run_id))
    # A company Research reports with no usable address is imported like any other (an address that disappeared
    # from a cached one takes its unsent drafts out of ``pending``, see ``_follow_recipient``).
    for detail in without_contact:
        domain = (detail.get("company") or {}).get("domain")
        if domain and db.get_prospect(conn, domain) is not None:
            _refresh_prospect(conn, detail, run_id)
    return imported, excluded, blocked


def _refresh_prospect(conn: SupabaseConn, detail: dict[str, Any], run_id: str) -> ImportedProspect:
    """Cache what Research says now about one company and bring its unsent items in line."""
    domain = detail["company"]["domain"]
    previous = db.get_prospect(conn, domain)
    # Contacts a person typed in (``manual_contact``) are Outreach's own: Research knows nothing of them, so a
    # refresh adds them back to what Research says instead of dropping them.
    detail = manual_contact.merge_into_detail(detail, previous)
    unsent = db.unsent_items_for_domain(conn, domain)
    # A person's choice of recipient (``recipient_change``) outranks both the ranking and the address an item
    # was drafted to: a refresh from Research never swaps the person back.
    override = (previous.raw_prospect or {}).get("recipient_override") if previous else None
    override = override if isinstance(override, dict) and override.get("email") else None
    keep = (override or {}).get("email") or next((i.to_email for i in unsent if i.to_email), None)
    p = manual_contact.keep_in(_to_imported_prospect(detail, run_id, keep=keep), previous)
    if override and recipients.same_address(p.contact_email, override["email"]):
        p.raw_prospect = {**(p.raw_prospect or {}), "recipient_override": override}
    db.upsert_prospect(conn, p)
    for item in unsent:
        _follow_recipient(conn, item, previous, p)
    return p


def _follow_recipient(
    conn: SupabaseConn, item: OutreachItem, previous: Optional[ImportedProspect], now: ImportedProspect,
) -> None:
    """Keep an unsent item's recipient true after a re-import.

    An item keeps the person it is written to while that person is still one of the company's usable contacts:
    the company's default contact and other campaigns' recipients never move it. Only an item with no recipient of
    its own, or whose person is gone (the address disappeared or Hunter now rejects it), follows the company's
    default; that, or an address that Hunter no longer confirms, takes a ``pending`` item back to
    ``needs_review``: what was ready, or approved, was a different recipient."""
    own = item.to_email
    contact = next((c for c in recipients.known_contacts(now) if recipients.same_address(c.get("email"), own)), None) \
        if own else None
    if contact is not None and recipients.usable(contact.get("email"), contact.get("verification")):
        was_valid = previous is not None and recipients.is_confirmed(recipients.verification_of(previous, own))
        if item.stage == "pending" and was_valid and not recipients.is_confirmed(contact.get("verification")):
            db.set_stage(conn, item.item_id, "needs_review", actor="system",
                         detail={"reason": "the recipient is no longer verified", "previous_recipient": own})
        return

    new = recipients.address(now)
    changed = bool(own) != bool(new) or (new is not None and not recipients.same_address(own, new))
    if changed:
        db.update_item_fields(conn, item.item_id, to_email=new)
    if item.stage == "pending" and changed:
        reason = ("the recipient has no usable contact email any more" if new is None else "the recipient changed")
        db.set_stage(conn, item.item_id, "needs_review", actor="system",
                     detail={"reason": reason, "previous_recipient": own})


def create_campaign_from_prospects(
    conn: SupabaseConn, cfg: Config, *, name: Optional[str] = None,
    research_run_id: Optional[str] = None, limit: Optional[int] = None,
    tiers: Optional[list[str]] = None, campaign_id: Optional[str] = None,
    domains: Optional[list[str]] = None,
) -> tuple[Campaign, list[dict[str, Any]]]:
    """Select the configured top-N already-cached prospects and create
    outreach_items for them. Returns `(campaign, excluded)`.

    A company with no usable contact email still gets its item: it is created in
    ``needs_review`` with no recipient ("Contact needed") and can neither be
    approved nor sent until a contact is found or a person adds one
    (``manual_contact``). Whether a company is prepared never depends on Hunter
    having found an address. `excluded` is therefore always empty now; it stays in
    the return value (and the API's ``excluded_no_contact``) for callers that read it.

    The Research run's Top-N selection decides who may be prepared: only a
    prospect Research advanced (`p.advanced`) is considered, and `domains`, when
    given, restricts the campaign to those cached prospects; `limit` (a
    send-budget ceiling) is not applied on top of that selection unless it is
    passed explicitly. **Every new item starts in `needs_review` (Manual
    Review)**, whatever its address, research or draft: a verified (`valid`)
    address, a personalized draft and research Research stands behind only
    mean nothing else holds it, and the card then says "Awaiting approval".
    Only a person's explicit approval (`POST /items/{id}/approve`) moves an
    item to `pending`; nothing in this module ever does.

    Ranking within the pool is the *cached* score descending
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
    prospects = [p for p in prospects if p.advanced]
    if domains is not None:
        wanted = set(domains)
        prospects = [p for p in prospects if p.research_domain in wanted]
        if limit_given is None:
            limit = max(len(wanted), 1)

    # Already has a (non-failed) item in some campaign: never queue it twice.
    already = db.domains_with_existing_items(conn, [p.research_domain for p in prospects])
    eligible = [p for p in prospects if p.research_domain not in already]
    excluded: list[dict[str, Any]] = []      # a missing contact never leaves a company out any more

    eligible.sort(key=lambda p: p.score or 0, reverse=True)
    top = eligible[:limit]

    if not top:
        # Nothing cached for this run/tier selection yet -- the Dashboard
        # should already keep Create Campaign disabled until prospects exist
        # (see Prospects.tsx), so reaching here means either a stale UI or a
        # direct API call; either way, a zero-item campaign is never useful
        # and would just have to be deleted and redone.
        raise ValueError(
            f"no eligible cached prospects for research_run_id={research_run_id!r} tiers={tiers!r} -- "
            "none have been imported yet, every one already has an item in a campaign, or none were advanced by "
            "a run's recorded Top-N selection (a prospect cached before that selection existed must be re-imported)"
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

    # The campaign's other drafts (earlier ones already in the database, and each one made in this loop) are what a
    # new draft is compared with for repeated wording, and what it is told not to copy (draft_quality / drafting).
    try:
        siblings = draft_quality.siblings_for(conn, campaign.campaign_id)
    except Exception:  # pragma: no cover - repetition control must never block campaign creation
        siblings = []

    for p in top:
        draft = draft_message(cfg, p, learning_context=combined_context, siblings=siblings)
        # Every new item waits in Manual Review for a person's approval, whatever it looks like. What else may
        # hold it is shown on the card (``api._recipient_view``): no contact yet ("Contact needed"), an address
        # Hunter has not confirmed, nothing to personalize from (a 'template_only' draft means every tier of
        # draft_message failed, see personalize.py), research Research does not stand behind, or a recipient
        # whose role is unrelated to hiring; with none of those it reads "Awaiting approval".
        stage = "needs_review"
        item = OutreachItem(
            item_id=str(uuid.uuid4()),
            campaign_id=campaign.campaign_id,
            research_domain=p.research_domain,
            stage=stage,
            channel=campaign.channel,
            subject=draft.subject,
            body=draft.body,
            personalized_from=draft.personalized_from,
            to_email=recipients.address(p),
        )
        db.create_item(conn, item)
        if getattr(draft, "failure", None):
            # Why this item got the generic template (no key, quota, auth, outage, no research ...). Recorded
            # beside the item; it changes no stage and approves nothing -- the item waits in Manual Review.
            draft_review.record_draft_failure(conn, item.item_id, draft.failure, source="campaign_creation")
        elif getattr(draft, "quality", None) is not None:
            # The automatic quality check of this draft (information only: it changes no stage, approves nothing).
            draft_quality.record(conn, item.item_id, draft.quality, source="campaign_creation",
                                 repaired=bool(getattr(draft, "repaired", False)),
                                 **_style_fields(getattr(draft, "styles", None)))
            siblings.append(draft_quality.Sibling(label=p.name or p.research_domain, subject=draft.subject,
                                                  body=draft.body, item_id=item.item_id))

    return campaign, excluded


def _style_fields(styles: Any) -> dict[str, str]:
    """The opening / closing-ask styles a draft was planned with, as event fields (so a redraft can avoid them)."""
    return {"opening_style": styles[0], "cta_style": styles[1]} if styles else {}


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
