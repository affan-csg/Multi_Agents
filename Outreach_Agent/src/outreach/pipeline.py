"""Send pipeline: personalize + send every pending item in a campaign.

This module owns the only stage transitions this agent ever makes:
pending -> sent (success) or pending -> failed (send error). It never sets
waiting/replied/booked -- those belong to a person or a future reply-tracking
agent (see config/outreach.yaml stages.manual_or_future_agent).
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Callable, Optional

from . import llm
from . import db, draft_quality, draft_review, recipients, verified
from .channels import SendError, send as send_via_channel, sender_identity
from .config import Config
from .db import SupabaseConn
from .personalize import draft_message

ProgressFn = Callable[[int, int, str], None]


@dataclass
class SendStats:
    total: int = 0
    sent: int = 0
    failed: int = 0
    skipped: int = 0
    errors: dict[str, str] = field(default_factory=dict)
    # Items Send held back and returned to review because their recipient could not be emailed as it
    # stood (domain -> why). Nothing was sent for them and they were not marked failed.
    held: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"total": self.total, "sent": self.sent, "failed": self.failed,
                "skipped": self.skipped, "errors": self.errors, "held": self.held}


def _hold_for_review(conn: SupabaseConn, item, prospect, block: recipients.SendBlock) -> None:
    """Take an item Send may not email back to ``needs_review``, with the reason in its audit trail. The
    current address (or none) is written on it so the card shows who it would go to now. Nothing is
    deleted and no draft changes."""
    if block.code != "approval_required":
        db.update_item_fields(conn, item.item_id, to_email=recipients.address(prospect))
    db.set_stage(conn, item.item_id, "needs_review", actor="system",
                 detail={"reason": block.message, "send_blocked": block.code, "previous_recipient": item.to_email})


def _hold_unseen_or_unchecked(conn: SupabaseConn, item, reason: str, detail_code: str) -> None:
    """Return a ``pending`` item to ``needs_review`` because a person has not read the text Send would use, or it could not
    be checked. Nothing is deleted, nothing is sent, nothing is marked failed."""
    db.set_stage(conn, item.item_id, "needs_review", actor="system",
                 detail={"reason": reason, "send_blocked": detail_code, "previous_recipient": item.to_email})


def _draft_for_review(conn: SupabaseConn, cfg: Config, item, prospect) -> str:
    """A ``pending`` card with NO stored email (a row from before drafts were stored at creation): write it, check it,
    keep it on the card and hand it to a person. It is NEVER sent in the same breath: the person approved a card, not an
    email they had read, so sending text nobody has seen would send an email no human approved. Returns what Send reports.
    """
    siblings = draft_quality.siblings_for(conn, item.campaign_id, exclude_item_id=item.item_id)
    with llm.campaign_context(conn, item.campaign_id):
        draft = draft_message(cfg, prospect, siblings=siblings)
    db.update_item_fields(conn, item.item_id, subject=draft.subject, body=draft.body,
                          personalized_from=draft.personalized_from, to_email=prospect.contact_email)
    from .learning import snapshots as lifecycle
    lifecycle.capture(conn, item.item_id, lifecycle.AI_DRAFT, source="send_time", actor="system")
    if getattr(draft, "failure", None):
        draft_review.record_draft_failure(conn, item.item_id, draft.failure, source="send_time")
    stored = db.get_item(conn, item.item_id) or item
    report = getattr(draft, "quality", None)
    if report is not None:
        styles = getattr(draft, "styles", None)
        draft_quality.record(conn, item.item_id, report, source="send_time", evidence=verified.EVIDENCE_MARK, repaired=bool(getattr(draft, "repaired", False)),
                             **({"opening_style": styles[0], "cta_style": styles[1]} if styles else {}))
    else:
        draft_quality.check_and_record(conn, cfg, stored, prospect, draft.subject, draft.body, source="send_time", evidence=verified.EVIDENCE_MARK)
    _hold_unseen_or_unchecked(conn, item, "this card had no stored email: it was written just now and checked; read it, then "
                                          "approve it again", "no_stored_draft")
    return "no stored email: drafted and checked now, returned to review for a person to read"


class SendBusy(RuntimeError):
    """Another send of this campaign is under way."""


# How long a stopped process keeps a campaign from being sent; renewed before every email.
SEND_LEASE = timedelta(minutes=10)


def send_campaign(
    conn: SupabaseConn, cfg: Config, campaign_id: str, *,
    on_progress: Optional[ProgressFn] = None, sender_email: Optional[str] = None,
    only: Optional[set] = None, claim: Optional[Callable[[Any], bool]] = None,
) -> SendStats:
    """``_send_campaign`` under a per-campaign lease, so a Send click and a scheduled send
    (or two servers) can never both be mailing one campaign."""
    if not any(i.stage == "pending" and (only is None or i.item_id in only)
               for i in db.list_items(conn, campaign_id=campaign_id)):
        return SendStats(total=0)               # nothing to send: nothing is locked or written
    job, holder = f"send:{campaign_id}", uuid.uuid4().hex
    now = db.utcnow()
    if not db.claim_automation_lease(conn, job, holder, now=now, until=now + SEND_LEASE):
        raise SendBusy("this campaign is already being sent; wait for that to finish")

    def still_ours() -> None:
        if not db.renew_automation_lease(conn, job, holder, until=db.utcnow() + SEND_LEASE):
            raise SendBusy("another send took over this campaign")

    try:
        return _send_campaign(conn, cfg, campaign_id, on_progress=on_progress, sender_email=sender_email,
                              only=only, claim=claim, before_each=still_ours)
    finally:
        db.release_automation_lease(conn, job, holder)


def _send_campaign(
    conn: SupabaseConn, cfg: Config, campaign_id: str, *,
    on_progress: Optional[ProgressFn], sender_email: Optional[str],
    only: Optional[set], claim: Optional[Callable[[Any], bool]], before_each: Callable[[], None],
) -> SendStats:
    """Send every `pending` item in a campaign: draft a message, send it via
    the item's channel, and record the outcome. Rate-limited per
    outreach.yaml sending.rate_limit_per_minute.

    Idempotent: only touches items currently in `pending`, so re-running a
    partially-failed campaign never re-sends an already-sent item.
    """
    items = [i for i in db.list_items(conn, campaign_id=campaign_id)
             if i.stage == "pending" and (only is None or i.item_id in only)]
    stats = SendStats(total=len(items))

    rate_per_min = int(cfg.sending.get("rate_limit_per_minute", 20))
    min_interval = 60.0 / rate_per_min if rate_per_min > 0 else 0.0

    for i, item in enumerate(items):
        if on_progress:
            on_progress(i, len(items), item.research_domain)

        # The company as THIS campaign's email sees it: the item's own recipient, not the company's default (a
        # person may have chosen different people in different campaigns).
        prospect = recipients.for_item(db.get_prospect(conn, item.research_domain), item)
        if prospect is None or not prospect.has_contact:
            db.mark_failed(conn, item.item_id, "no cached prospect or contact email")
            stats.skipped += 1
            stats.errors[item.research_domain] = "no cached prospect or contact email"
            continue

        # The last check before an email leaves, whatever put this item in `pending` (an approval, a
        # redraft, an import, a row from before these rules): an address that cannot be used, that is not
        # the one the draft was prepared for, or that Hunter has not confirmed and no person approved,
        # is never written to. The item goes back to review instead of failing.
        block = recipients.send_block(
            prospect, item, db.pending_moves_by_item(conn, [item.item_id]).get(item.item_id, []))
        if block is not None:
            _hold_for_review(conn, item, prospect, block)
            stats.skipped += 1
            stats.held[item.research_domain] = block.message
            continue

        # The message was already drafted once, at campaign-creation time
        # (see ingest.create_campaign_from_prospects), so what gets sent here
        # is exactly what the user reviewed in the drawer -- never
        # regenerated at send time. Only draft here as a fallback for items
        # created before this existed.
        if not (item.subject and item.body):
            try:
                message = _draft_for_review(conn, cfg, item, prospect)
            except Exception as exc:          # nothing was sent; the card goes to a person with the reason
                message = f"no stored email and it could not be drafted ({type(exc).__name__}): a person must write it"
                try:
                    _hold_unseen_or_unchecked(conn, item, message, "no_stored_draft")
                except Exception:
                    stats.failed += 1
                    stats.errors[item.research_domain] = message
                    continue
            stats.skipped += 1
            stats.held[item.research_domain] = message
            continue
        subject, body = item.subject, item.body

        # An email written before drafts were limited to verified facts goes back to a person once.
        if verified.omitted(prospect) and verified.predates_rule(
                prospect, item.personalized_from, db.events_by_item(conn, [item.item_id]).get(item.item_id, [])):
            reason = ("this email was written before drafts were limited to verified facts, and some of what Research "
                      "holds about this company is unverified: check it or redraft it, then approve it again")
            _hold_unseen_or_unchecked(conn, item, reason, verified.HOLD_CODE)
            stats.skipped += 1
            stats.held[item.research_domain] = reason
            continue

        # Never send a text that has no current check: one with no recorded result, or recorded under older rules, is checked
        # now (deterministic, no model). The result is information for the person and does not stop an approved email; if the
        # check cannot be run at all, the card goes back to review instead.
        try:
            recorded = draft_quality.quality_by_item(conn, [item.item_id]).get(item.item_id)
            if recorded is None or recorded.get("stale"):
                draft_quality.check_and_record(conn, cfg, item, prospect, subject, body, source="send_time")
        except Exception as exc:
            reason = f"its quality check could not be run ({type(exc).__name__}): check the draft, then approve it again"
            _hold_unseen_or_unchecked(conn, item, reason, "unchecked_draft")
            stats.skipped += 1
            stats.held[item.research_domain] = reason
            continue

        # Resolve once and use the same value for the send and the stored
        # sender, so analytics attribute the email to the mailbox that
        # actually sent it (never to a campaign-level setting).
        actual_sender = sender_identity(cfg, sender_email)
        before_each()
        # A scheduled email is taken here, after every check and immediately before it leaves.
        if claim is not None and not claim(item):
            stats.skipped += 1
            continue
        try:
            message_id = send_via_channel(
                cfg, item.channel, to_email=prospect.contact_email,
                subject=subject, body=body, sender_email=actual_sender,
            )
            db.mark_sent(conn, item.item_id, provider_message_id=message_id, sender_email=actual_sender)
            stats.sent += 1
            # What actually left, kept as its own snapshot (a failure to record it never undoes or blocks a send).
            from .learning import snapshots as lifecycle
            lifecycle.capture(conn, item.item_id, lifecycle.SENT, source="send", actor="system",
                              subject=subject, body=body,
                              detail={"provider_message_id": message_id, "sender": actual_sender,
                                      "recipient": prospect.contact_email})
        except SendError as exc:
            db.mark_failed(conn, item.item_id, str(exc), sender_email=actual_sender)
            stats.failed += 1
            stats.errors[item.research_domain] = str(exc)

        if min_interval and i < len(items) - 1:
            time.sleep(min_interval)

    if on_progress:
        on_progress(len(items), len(items), "")
    return stats
