"""Ingest qualified prospects from the Research Agent into Outreach's local
`prospects` cache, and select the top-N of them into a new campaign.

Two-step, matching the ICP brief's "select the configured top prospects":
1. `import_prospects()` -- pull + cache research data (no campaign yet).
2. `create_campaign_from_prospects()` -- pick the configured top-N *already
   cached* prospects and create pending outreach_items for them.

3. `add_prospects_to_campaign()` -- put cached prospects into an EXISTING
   campaign the caller names (Manual Review cards, nothing approved or sent).

Kept separate so re-importing (refreshing stale research data) never
implicitly creates a new campaign or a campaign card -- an import only fills
the prospect cache unless it is started with a campaign_id -- and a campaign
can be built from prospects imported in an earlier step without re-hitting the
Research API.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from . import llm
from . import context, db, draft_review
from . import manual_contact
from . import verified
from . import recipients
from .config import Config, eligible_tiers, load_config
from .db import SupabaseConn
from .models import Campaign, ImportedProspect, OutreachEvent, OutreachItem
from .personalize import _sender_signature, draft_message
from . import draft_quality
from .research_client import ResearchClient


def _deterministic_campaign_id(research_run_id: Optional[str], name: str) -> str:
    """A stable campaign_id for a (run, name) pair, so two simultaneous creates
    of the same campaign converge on one row instead of racing to two. Only used
    when both a run and a name are given (the only case the (run, name) reuse
    guard applies to); a campaign with no run keeps a random id, exactly as
    before, since nothing dedups those. Mirrors Research's _handoff_campaign_id."""
    if not research_run_id or not name:
        return str(uuid.uuid4())
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"outreach-campaign:{research_run_id}:{name}"))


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
    imported, excluded, _, _ = import_prospects_detailed(
        conn, cfg, run_id, tiers=tiers, min_score=min_score, limit=limit, domains=domains)
    return imported, excluded


def import_prospects_detailed(
    conn: SupabaseConn, cfg: Config, run_id: str, *,
    tiers: Optional[list[str]] = None, min_score: Optional[float] = None,
    limit: Optional[int] = None, domains: Optional[list[str]] = None,
) -> tuple[list[ImportedProspect], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Pull qualified prospects from the Research Agent's API and cache them
    locally. Returns `(imported, excluded, blocked, fetch_failed)` -- does not
    create a campaign.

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

    `fetch_failed` lists any selected company whose detail could not be read
    from the Research Agent even after retries (a timeout, a transient error):
    it is NOT imported and NOT silently dropped, so a person -- or a repeat of
    this import, which is idempotent (prospects are keyed by domain, campaign
    items are de-duplicated) -- can bring it in once Research answers. One
    company failing never aborts the import of the rest.
    """
    tiers = eligible_tiers(tiers or cfg.qualified_tiers)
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
        fetch_failed = list(getattr(client, "fetch_failed", []) or [])
    finally:
        client.close()

    imported = []
    for detail in details:
        imported.append(_refresh_prospect(conn, detail, run_id, cfg))
    # A company Research reports with no usable address is imported like any other (an address that disappeared
    # from a cached one takes its unsent drafts out of ``pending``, see ``_follow_recipient``).
    for detail in without_contact:
        domain = (detail.get("company") or {}).get("domain")
        if domain and db.get_prospect(conn, domain) is not None:
            _refresh_prospect(conn, detail, run_id, cfg)
    return imported, excluded, blocked, fetch_failed


def _refresh_prospect(conn: SupabaseConn, detail: dict[str, Any], run_id: str,
                      cfg: Optional[Config] = None) -> ImportedProspect:
    """Cache what Research says now about one company and bring its unsent items in line: the recipient follows the
    contacts (``_follow_recipient``) and the stored text is re-checked against what is now known
    (``_revalidate_draft``). The text itself is never rewritten here."""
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
        _revalidate_draft(conn, cfg, item, previous, p)
    return p


def _revalidate_draft(conn: SupabaseConn, cfg: Optional[Config], before: OutreachItem,
                      previous: Optional[ImportedProspect], now: ImportedProspect) -> None:
    """After a re-import, make sure an unsent email is not kept on stale grounds.

    When the facts a draft may rest on changed (the company's description, roles, locations or technologies: the fact
    sheet's content) or the person it is written to changed, the stored text is checked again against the NEW research
    and the result recorded (``source: "reimport"``). A ``pending`` card whose re-check finds a NEW unresolved problem
    (an error, repeated wording, weak or generic writing it did not have before) goes back to ``needs_review`` with the
    reason: what a person approved was written for facts that no longer hold. If the re-check cannot be run at all the
    same happens, because outdated text is never kept silently. Deterministic: no model call, and the subject and body are
    never touched; the card is still approved or changed only by a person. A card nothing relevant changed for is not
    re-checked, so a refresh costs nothing when nothing moved."""
    try:
        item = db.get_item(conn, before.item_id)
        if item is None or item.stage not in ("needs_review", "pending") or not ((item.subject or "").strip() and (item.body or "").strip()):
            return
        cfg = cfg if cfg is not None else load_config()
        same_facts = previous is not None and context.fingerprint(context.sheet_for(cfg, previous)) \
            == context.fingerprint(context.sheet_for(cfg, now))
        same_person = recipients.same_address(before.to_email, item.to_email) and bool(before.to_email) == bool(item.to_email)
        if same_facts and same_person:
            return
        recorded = draft_quality.quality_by_item(conn, [item.item_id]).get(item.item_id)
        known = {i.get("code") for i in draft_quality.unresolved_in((recorded or {}).get("issues") or [])}
        report = draft_quality.check_and_record(conn, cfg, item, now, item.subject, item.body, source="reimport")
        new_problems = sorted({i.code for i in report.unresolved()} - known)
        if item.stage == "pending" and new_problems:
            db.set_stage(conn, item.item_id, "needs_review", actor="system", detail={
                "reason": "the company's research or recipient changed and the approved draft no longer passes its check; "
                          "read it, then approve it again",
                "draft_quality": new_problems, "previous_recipient": before.to_email})
    except Exception as exc:  # the text could not be re-checked: never keep it silently
        try:
            current = db.get_item(conn, before.item_id)
            if current is not None and current.stage == "pending":
                db.set_stage(conn, current.item_id, "needs_review", actor="system", detail={
                    "reason": f"the company's research changed and the draft could not be re-checked ({type(exc).__name__}); "
                              "read it, then approve it again", "previous_recipient": before.to_email})
        except Exception:  # pragma: no cover - the refresh itself must still finish
            pass


def _greet_new_recipient(conn: SupabaseConn, item: OutreachItem, previous: Optional[str], new: Optional[str],
                         now: ImportedProspect) -> None:
    """A card written with no recipient opens "Hi there,". When a contact first arrives for it, address that person.

    Only the code-added salutation changes, and only on a draft nobody has edited (a revised or hand-written draft is
    never touched), only when the card had no recipient before, and only when the new contact's first name is known.
    The draft as it was is kept in the audit trail. The card stays where it is: this never approves and never sends.
    Tier C cards only: a Tier A/B card that gains a contact follows it exactly as before (its opening is not touched)."""
    if previous or not new or (now.tier or "").upper() != "C" or item.personalized_from in draft_review.EDITED_SOURCES:
        return
    contact = next((c for c in recipients.known_contacts(now) if recipients.same_address(c.get("email"), new)), None)
    first = ((contact or {}).get("first_name") or "").strip()
    if not first:
        return
    from .recipient_change import swap_greeting
    body, changed = swap_greeting(item.body, "there", first)
    if not changed:
        return
    db.update_item_fields(conn, item.item_id, body=body)
    from .learning import snapshots as lifecycle
    lifecycle.capture(conn, item.item_id, lifecycle.SYSTEM_EDIT, source="greeting_update", actor="system")
    stamp = db.utcnow()
    db.add_event(conn, OutreachEvent(
        event_id=f"{item.item_id}-greeting-{int(stamp.timestamp() * 1000000)}", item_id=item.item_id,
        event_type="greeting_updated", from_stage=item.stage, to_stage=item.stage, actor="system",
        detail={"recipient": new, "first_name": first, "previous_body": item.body,
                "reason": "a contact arrived for a card that had none; only the salutation changed"}))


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
        _greet_new_recipient(conn, item, own, new, now)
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
    tiers = eligible_tiers(tiers or cfg.qualified_tiers)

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

    # Resolve the target campaign BEFORE deciding what to create, so the whole
    # operation is idempotent. An explicit campaign_id is the target; with no id
    # we reuse an existing campaign that already has this run + this exact name
    # rather than minting a second one -- this is what stops a retry or a
    # double-submit of "create a campaign for this run" from splitting its
    # prospects across two identical campaigns (the real incident). Two
    # campaigns for one run with DIFFERENT names stay separate (intentional,
    # distinct campaigns), and an explicit id never triggers the name guard.
    campaign = db.get_campaign(conn, campaign_id) if campaign_id else None
    if campaign is not None and campaign.research_run_id != research_run_id:
        raise ValueError("campaign_id is already assigned to another research run")
    resolved_name = name or f"Campaign {db.utcnow().isoformat(timespec='seconds')}"
    # The id this create targets when none was given: DETERMINISTIC from
    # (run, name) so two SIMULTANEOUS creates of the same campaign converge on
    # one row (both compute the same id; db.create_campaign upserts on the
    # campaign_id primary key, so a twin is a no-op merge, never a second
    # campaign). A campaign with no run keeps a random id (nothing dedups those).
    target_id = campaign_id or _deterministic_campaign_id(research_run_id, resolved_name)
    if campaign is None and campaign_id is None:
        # Reuse an existing same-(run, name) campaign -- whether an older one
        # (found by name) or this create's own deterministic id already written
        # by a concurrent twin (found by id). Either way we never make a second.
        campaign = (db.find_campaign_by_run_and_name(conn, research_run_id, resolved_name)
                    or db.get_campaign(conn, target_id))

    if not top:
        # Every selected prospect is already carded. If the campaign exists
        # (a retry / double-submit / concurrent twin of the same create), that is
        # success: return it unchanged -- the earlier call already made the cards.
        if campaign is not None:
            return campaign, excluded
        # With an explicit campaign_id this call's job is to ENSURE that campaign
        # exists so companies can be carded into it afterward -- the Research
        # hand-off creates the campaign first and then imports every selected
        # company straight into it in a separate idempotent job. An empty campaign
        # here is expected, not an error: fall through and create the row.
        if campaign_id is None:
            # No id and nothing to card: a brand-new campaign would be a useless
            # zero-item row that would just have to be deleted and redone.
            raise ValueError(
                f"no eligible cached prospects for research_run_id={research_run_id!r} tiers={tiers!r} -- "
                "none have been imported yet, every one already has an item in a campaign, or none were advanced by "
                "a run's recorded Top-N selection (a prospect cached before that selection existed must be re-imported)"
            )

    if campaign is None:
        campaign = Campaign(
            campaign_id=target_id,
            name=resolved_name,
            research_run_id=research_run_id,
            channel=cfg.sending.get("channel", "email"),
            selection={"limit": limit, "tiers": tiers, "min_score": sel.get("min_score")},
        )
        db.create_campaign(conn, campaign)
        # Re-read: under a race the row we just upserted may be the twin's (same
        # id). Reading it back makes both callers agree on one campaign object.
        campaign = db.get_campaign(conn, target_id) or campaign

    _create_items(conn, cfg, campaign, top)

    return campaign, excluded


# --- adding cached prospects to an EXISTING campaign --------------------------------------------------------
#
# An import only fills the local prospect cache (``import_prospects``); it has never made a campaign item. A
# campaign card exists only because ``_create_items`` made one, and that happens at campaign creation or here.
# ``add_prospects_to_campaign`` is the explicit step "put these cached companies into THAT campaign": the caller
# names the campaign (nothing is ever assigned to a campaign by guess), every company is judged by the same
# rules as campaign creation, and the answer says what happened to each one.

NOT_ADVANCED = "not_advanced"
TIER_NOT_QUALIFIED = "tier_not_qualified"
_REASON_TEXT = {
    NOT_ADVANCED: "Research did not select this company for outreach (it is not in a run's recorded Top-N "
                  "selection). Import its run again to refresh it.",
    TIER_NOT_QUALIFIED: "Its tier is not one of the qualified tiers ({tiers}).",
}


class AddProspectsError(ValueError):
    """A request that cannot be carried out at all (unknown campaign, synthetic test campaign, nothing named)."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class AddPlan:
    """What adding prospects to a campaign would do, worked out without writing anything."""
    campaign: Campaign
    addable: list[ImportedProspect] = field(default_factory=list)
    already_in_campaign: list[dict[str, Any]] = field(default_factory=list)
    not_eligible: list[dict[str, Any]] = field(default_factory=list)
    not_imported: list[dict[str, Any]] = field(default_factory=list)
    # domain -> the company's cards in OTHER campaigns (a company may be in several; see ``_elsewhere``)
    elsewhere: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def engaged_elsewhere(self, domain: str) -> bool:
        """True when another campaign has already contacted (or lost) this company: a new card would write to it again."""
        return any(o["engaged"] for o in self.elsewhere.get(domain, []))


# A company may sit in several campaigns (uniqueness is per campaign), each card with its own recipient and draft. A
# card in another campaign is only a reason for care when that campaign already reached the company. `bounced` counts
# (the email was sent, even if it bounced); `failed` does not (the send errored and never left).
ENGAGED_STAGES = frozenset({"sent", "waiting", "replied", "booked", "not_interested", "bounced"})


def _row(p: ImportedProspect, **extra: Any) -> dict[str, Any]:
    return {"domain": p.research_domain, "name": p.name or p.research_domain, **extra}


def _campaign_for_adding(conn: SupabaseConn, campaign_id: str) -> Campaign:
    campaign = db.get_campaign(conn, campaign_id) if campaign_id else None
    if campaign is None:
        raise AddProspectsError(f"campaign {campaign_id!r} not found", 404)
    if (campaign.selection or {}).get("test"):
        raise AddProspectsError("the synthetic Test Campaign only holds its own fixtures; real prospects cannot be added to it")
    return campaign


def plan_add_to_campaign(
    conn: SupabaseConn, cfg: Config, campaign_id: str, *, domains: Optional[list[str]] = None,
    run_id: Optional[str] = None, all_cached: bool = False, tiers: Optional[list[str]] = None, preview: bool = False,
) -> AddPlan:
    """Sort cached prospects into: ``addable`` (would get a new Manual Review item), ``already_in_campaign``
    (this campaign already has a card for the company, in any stage -- never touched), ``not_eligible``
    (not selected by Research, or not a qualified tier) and ``not_imported`` (named but not in the cache).
    A company that also has cards in OTHER campaigns is still addable: they are listed in ``plan.elsewhere`` (and
    ``plan.engaged_elsewhere`` says whether one of them already reached the company).

    Scope: the named ``domains``, else every cached prospect of ``run_id``, else (``all_cached``) the whole
    cache -- one of them is required, so nothing is added by default. Reads only.

    ``preview`` is for a caller that only SHOWS the plan: a run's or the whole cache's prospects are then read without
    their research records (only Research's hand-off decision, which eligibility needs). Cards are never created from
    a preview."""
    def cached_prospects(**scope: Any) -> list[ImportedProspect]:
        return (db.prospect_cards(conn, raw_keys=("handoff",), **scope) if preview else db.list_prospects(conn, **scope))

    campaign = _campaign_for_adding(conn, campaign_id)
    tiers = eligible_tiers(tiers or cfg.qualified_tiers)
    plan = AddPlan(campaign=campaign)
    if domains is not None:
        wanted = list(dict.fromkeys(d.strip().lower() for d in domains if d and d.strip()))
        cached = db.prospects_by_domain(conn, wanted)
        prospects = [cached[d] for d in wanted if d in cached]
        plan.not_imported = [{"domain": d, "name": d} for d in wanted if d not in cached]
    elif run_id:
        prospects = cached_prospects(run_id=run_id)
    elif all_cached:
        prospects = cached_prospects()
    else:
        raise AddProspectsError("name the companies to add (domains) or the research run to take them from (run_id)")

    existing: dict[str, list[OutreachItem]] = {}
    for item in db.items_for_domains(conn, [p.research_domain for p in prospects]):
        existing.setdefault(item.research_domain, []).append(item)
    other_names = {c.campaign_id: (c.name or c.campaign_id) for c in db.list_campaigns(conn)} if existing else {}

    for p in prospects:
        items = existing.get(p.research_domain, [])
        here = next((i for i in items if i.campaign_id == campaign.campaign_id), None)
        others = [{"campaign_id": i.campaign_id, "campaign_name": other_names.get(i.campaign_id, i.campaign_id),
                   "stage": i.stage, "engaged": i.stage in ENGAGED_STAGES}
                  for i in items if i.campaign_id != campaign.campaign_id]
        if here is not None:
            plan.already_in_campaign.append(_row(p, stage=here.stage, item_id=here.item_id, other_campaigns=others))
        elif (p.tier or "").upper() not in tiers:
            plan.not_eligible.append(_row(p, reason=TIER_NOT_QUALIFIED, message=_REASON_TEXT[TIER_NOT_QUALIFIED].format(
                tiers=", ".join(tiers))))
        elif not p.advanced:
            plan.not_eligible.append(_row(p, reason=NOT_ADVANCED, message=_REASON_TEXT[NOT_ADVANCED]))
        else:
            plan.addable.append(p)
            if others:
                plan.elsewhere[p.research_domain] = others
    plan.addable.sort(key=lambda p: p.score or 0, reverse=True)
    return plan


def add_prospects_to_campaign(
    conn: SupabaseConn, cfg: Config, campaign_id: str, *, domains: Optional[list[str]] = None,
    run_id: Optional[str] = None, tiers: Optional[list[str]] = None, confirm_engaged: bool = False,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
) -> dict[str, Any]:
    """Create a Manual Review card in ``campaign_id`` for each ELIGIBLE cached prospect that has none, and report
    every company's outcome (``added`` / ``already_in_campaign`` / ``engaged_elsewhere`` / ``not_eligible`` /
    ``not_imported``).

    A company may be in several campaigns, each card with its own recipient and draft, so a card in another campaign
    does not stop the add; every added row lists those other cards (``other_campaigns``). The exception is a company
    another campaign has ALREADY contacted (sent, answered, booked, declined, waiting): a new card would write to it
    again, so unless the caller confirms (``confirm_engaged``, which the Dashboard sends only for companies a person
    ticked) it is held back and reported under ``engaged_elsewhere``.

    Safe to repeat: a company that already has a card in this campaign is left exactly as it is (stage, draft,
    recipient, history), so a second call adds nothing. It never touches an existing item, never overwrites a
    campaign's own recipient, never approves, never moves anything to ``pending`` and never sends. Like campaign
    creation it needs Research's recorded Top-N selection (``p.advanced``) and a qualified tier: nothing else
    becomes a card."""
    plan = plan_add_to_campaign(conn, cfg, campaign_id, domains=domains, run_id=run_id, tiers=tiers)
    held = [] if confirm_engaged else [p for p in plan.addable if plan.engaged_elsewhere(p.research_domain)]
    to_add = [p for p in plan.addable if p not in held]
    created = _create_items(conn, cfg, plan.campaign, to_add, on_progress=on_progress) if to_add else []
    by_domain = {p.research_domain: p for p in to_add}
    return {
        "campaign_id": plan.campaign.campaign_id,
        "campaign_name": plan.campaign.name or plan.campaign.campaign_id,
        "added": [_row(by_domain[i.research_domain], item_id=i.item_id, stage=i.stage, to_email=i.to_email,
                       other_campaigns=plan.elsewhere.get(i.research_domain, []))
                  for i in created],
        "engaged_elsewhere": [_row(p, other_campaigns=plan.elsewhere[p.research_domain]) for p in held],
        "awaiting_contact": [i.research_domain for i in created if not i.to_email],
        "already_in_campaign": plan.already_in_campaign,
        "not_eligible": plan.not_eligible,
        "not_imported": plan.not_imported,
    }


def _create_items(
    conn: SupabaseConn, cfg: Config, campaign: Campaign, prospects: list[ImportedProspect], *,
    on_progress: Optional[Callable[[int, int, str], None]] = None,
) -> list[OutreachItem]:
    """Draft and store one ``needs_review`` item per prospect in ``campaign``; returns the items created.

    The one place a campaign item is made from a cached prospect (campaign creation and "add prospects to an
    existing campaign" both come through here). It never approves, never moves an item to ``pending`` and never
    sends: every item waits in Manual Review for a person. Callers decide WHO is eligible and make sure no item
    exists for the company in this campaign; this only creates."""
    # Guidance from the Feedback Learning Agent (active insights + a few human-written examples chosen for each
    # company) and the Campaign-Level Optimization layer, before drafting. Built once per batch; the examples are
    # chosen per company. Optional and failure-isolated: a problem is logged and the draft simply has less guidance,
    # it never blocks campaign creation. See learning/__init__.py and optimization/__init__.py invariant 2.
    from .learning.context import ContextBuilder
    context_builder = ContextBuilder(conn, cfg, purpose="campaign_creation", campaign_id=campaign.campaign_id)

    # The campaign's other drafts (earlier ones already in the database, and each one made in this loop) are what a
    # new draft is compared with for repeated wording, and what it is told not to copy (draft_quality / drafting).
    try:
        siblings = draft_quality.siblings_for(conn, campaign.campaign_id)
    except Exception:  # pragma: no cover - repetition control must never block campaign creation
        siblings = []

    created: list[OutreachItem] = []
    for done, p in enumerate(prospects, start=1):
        with llm.campaign_context(conn, campaign.campaign_id):
            draft = draft_message(cfg, p, learning_context=context_builder.for_prospect(p), siblings=siblings)
        # Every new item waits in Manual Review for a person's approval, whatever it looks like. What else may
        # hold it is shown on the card (``api._recipient_view``): no contact yet ("Contact needed"), an address
        # Hunter has not confirmed, nothing to personalize from (a 'template_only' draft means every tier of
        # draft_message failed, see personalize.py), research Research does not stand behind, or a recipient
        # whose role is unrelated to hiring; with none of those it reads "Awaiting approval".
        item = OutreachItem(
            item_id=str(uuid.uuid4()),
            campaign_id=campaign.campaign_id,
            research_domain=p.research_domain,
            stage="needs_review",
            channel=campaign.channel,
            subject=draft.subject,
            body=draft.body,
            personalized_from=draft.personalized_from,
            to_email=recipients.address(p),
        )
        try:
            db.create_item(conn, item)
        except db.SupabaseError:
            # One card per company per campaign: another request made this one while it was being drafted.
            # Theirs stands; the rest of the batch goes on.
            if any(i.campaign_id == campaign.campaign_id for i in db.items_for_domains(conn, [p.research_domain])):
                continue
            raise
        created.append(item)
        # The first draft, kept for good: every later edit, the approval and the send are snapshots beside it.
        from .learning import snapshots as lifecycle
        lifecycle.capture(conn, item.item_id, lifecycle.AI_DRAFT, source="campaign_creation", actor="system")
        if getattr(draft, "failure", None):
            # Why this item got the generic template (no key, quota, auth, outage, no research ...). Recorded
            # beside the item; it changes no stage and approves nothing -- the item waits in Manual Review.
            draft_review.record_draft_failure(conn, item.item_id, draft.failure, source="campaign_creation")
        # EVERY draft is checked and the result kept, whichever way it was written: the v2 pipeline brings its own
        # report (it already used it to retry); the generic template (judged for format only) and the v1 pipeline do not,
        # so they are checked here. Information for the card; it changes no stage and approves nothing.
        report = getattr(draft, "quality", None)
        if report is not None:
            draft_quality.record(conn, item.item_id, report, source="campaign_creation", evidence=verified.EVIDENCE_MARK,
                                 repaired=bool(getattr(draft, "repaired", False)),
                                 **_style_fields(getattr(draft, "styles", None)))
        else:
            try:
                draft_quality.check_and_record(conn, cfg, item, p, draft.subject, draft.body, source="campaign_creation", evidence=verified.EVIDENCE_MARK)
            except Exception:  # pragma: no cover - a check must never block a campaign or lose a draft
                pass
        if draft.personalized_from != "template_only":
            siblings.append(draft_quality.Sibling(label=p.name or p.research_domain, subject=draft.subject,
                                                  body=draft.body, item_id=item.item_id))
        if on_progress is not None:
            on_progress(done, len(prospects), p.research_domain)

    # The campaign as a whole: each new draft is judged against EVERY other draft (a draft written first never saw
    # the ones after it), one that the campaign made unresolved is improved and re-checked, and results recorded under
    # older rules are refreshed. Appends audit events and may rewrite only these new, never-edited, model-written
    # drafts; it approves nothing and moves nothing. Never blocks creation.
    try:
        from . import quality_gate
        with llm.background(False):     # reports no progress while it works, so it must stay quick
            quality_gate.settle_campaign(conn, cfg, campaign.campaign_id, item_ids=[i.item_id for i in created])
        draft_quality.refresh_stale(conn, cfg, campaign.campaign_id, apply=True)
    except Exception:  # pragma: no cover - quality bookkeeping must never block a campaign
        pass
    return created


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
