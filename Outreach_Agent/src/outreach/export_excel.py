"""Excel export of one campaign: the dashboard's "Export to Excel" on /outreach/campaigns.

One row per campaign item (a company and the person it is written to), taken from the campaign's own records
and the prospect snapshot they were prepared from. Read-only and generated in memory: nothing is written to
disk, no model or provider is called, nothing is sent, and no stage changes.

Left out on purpose: every internal id (item, campaign, message, job), API keys and settings, the sending
mailbox, and the raw research payload. A cell is always written as text, so a subject, body or name that
begins with ``=``, ``+``, ``-`` or ``@`` can never run as a formula in Excel.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from io import BytesIO
from typing import Any, Optional

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from . import db, draft_quality, draft_review, recipients
from .db import SupabaseConn
from .models import STAGE_ORDER, ImportedProspect, OutreachItem

# Said as the Dashboard says them (CampaignDetail.tsx STAGE_LABEL, recipientHold.ts HOLD_LABEL).
STAGE_LABEL = {
    "needs_review": "Needs Review", "pending": "Pending", "sent": "Sent", "waiting": "No Reply / Waiting",
    "replied": "Replied", "booked": "Booked", "not_interested": "Failed", "bounced": "Bounced",
    "failed": "Send Failed",
}
REVIEW_LABEL = {
    recipients.NEEDS_CONTACT: "No contact email",
    recipients.INVALID_RECIPIENT: "Invalid email",
    recipients.ACCEPT_ALL_RECIPIENT: "Accept-all email: needs a person's approval",
    recipients.UNKNOWN_RECIPIENT: "Unverified email: needs a person's approval",
    "recipient_changed": "Recipient changed since the draft was written",
    "weak_research": "Weak research",
    "generic_draft": "Generic draft (personalization failed)",
    "draft_quality": "Draft needs fixes (see the draft check)",
    "awaiting_approval": "Awaiting approval",
}

COLUMNS: list[tuple[str, str, int]] = [   # key, heading, width
    ("company", "Company", 30),
    ("domain", "Company Domain", 28),
    ("contact_name", "Contact Name", 24),
    ("contact_email", "Contact Email", 34),
    ("job_title", "Contact Job Title", 28),
    ("subject", "Email Subject", 40),
    ("body", "Email Body", 80),
    ("stage", "Campaign Stage", 20),
    ("review_reason", "Why It Is Held", 44),
    ("verification", "Email Verification", 26),
    ("created", "Date Created", 18),
    ("updated", "Last Updated", 18),
    ("sent", "Date Sent", 18),
]
_VERIFICATION = {"valid": "Verified", "accept_all": "Accept-all (not confirmed)", "unknown": "Unverified",
                 "invalid": "Invalid", "disposable": "Invalid (disposable)", "webmail": "Unverified (webmail)"}
_CELL_LIMIT = 32000                       # Excel stores at most 32,767 characters in a cell
_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def filename(campaign: Any) -> str:
    """A name for the download from the campaign's own name: letters, digits, dashes."""
    base = re.sub(r"[^A-Za-z0-9]+", "-", str(getattr(campaign, "name", "") or "campaign")).strip("-") or "campaign"
    return f"campaign-{base[:60]}-{datetime.now(timezone.utc):%Y-%m-%d}.xlsx"


def all_campaigns_filename() -> str:
    """A name for the every-campaign workbook (one sheet per campaign)."""
    return f"all-campaigns-{datetime.now(timezone.utc):%Y-%m-%d}.xlsx"


# Excel worksheet-title rules: at most 31 characters and none of : \ / ? * [ ].
_SHEET_TITLE_ILLEGAL = re.compile(r"[:\\/?*\[\]]")


def _sheet_title(name: Optional[str], index: int, used: set[str]) -> str:
    """A legal, unique worksheet title from a campaign's name (<=31 chars, no :\\/?*[]).

    A blank or all-illegal name falls back to ``Campaign N``; a clash (two
    campaigns sharing a name, or one truncated to the same 31 chars) is settled
    with a `` (2)`` suffix so every sheet keeps a distinct, stable title."""
    cleaned = _SHEET_TITLE_ILLEGAL.sub(" ", str(name or "")).strip()
    base = cleaned[:31] or f"Campaign {index}"
    title = base
    bump = 2
    while title.casefold() in used:
        suffix = f" ({bump})"
        title = base[: 31 - len(suffix)].rstrip() + suffix
        bump += 1
    used.add(title.casefold())
    return title


def _verification(prospect: Optional[ImportedProspect]) -> str:
    state = recipients.status(prospect)
    if prospect is None or not prospect.contact_email:
        return "No email"
    raw = str(recipients.verification_of(prospect, prospect.contact_email) or "").strip().lower().replace("-", "_")
    if state == recipients.MISSING:
        return _VERIFICATION.get(raw, "Invalid")
    return _VERIFICATION.get(raw, "Unverified")


def _review_reason(item: OutreachItem, prospect: Optional[ImportedProspect], events: list[Any], moves: list[Any],
                   quality: Optional[dict[str, Any]] = None) -> str:
    """Why an unsent item is held, in the Dashboard's words; empty for an item nothing holds."""
    if item.stage == "needs_review":
        codes: list[str] = []
        reason = recipients.recipient_reason(prospect)
        if reason:
            codes.append(reason)
        if prospect is not None and prospect.needs_evidence_review:
            codes.append("weak_research")
        if draft_review.unresolved(item, events):
            codes.append("generic_draft")
        if quality and draft_quality.unresolved_in(quality.get("issues") or []):
            codes.append("draft_quality")
        return "; ".join(REVIEW_LABEL.get(c, c) for c in (codes or ["awaiting_approval"]))
    if item.stage == "pending":
        block = recipients.send_block(prospect, item, moves)
        return f"Will be held at send: {block.message}" if block else ""
    return ""


def _when(value: Any) -> Optional[datetime]:
    """A naive UTC datetime (what Excel stores), or None."""
    if not value:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    return None


def _text(value: Any) -> str:
    return _ILLEGAL.sub("", str(value or ""))[:_CELL_LIMIT]


def rows(conn: SupabaseConn, campaign_id: str) -> list[dict[str, Any]]:
    """The campaign's items as export rows, in the board's order: held items first, then the rest by stage."""
    items = db.list_items(conn, campaign_id=campaign_id)
    prospects = db.prospects_by_domain(conn, sorted({i.research_domain for i in items}))
    moves = db.pending_moves_by_item(conn, [i.item_id for i in items if i.stage == "pending"])
    edited = [i.item_id for i in items if i.stage == "needs_review" and i.personalized_from in draft_review.EDITED_SOURCES]
    history = db.events_by_item(conn, edited) if edited else {}
    quality = draft_quality.quality_by_item(conn, [i.item_id for i in items if i.stage == "needs_review"])
    order = {stage: n for n, stage in enumerate(STAGE_ORDER)}
    def company_of(item: OutreachItem) -> str:
        prospect = prospects.get(item.research_domain)
        return (prospect.name if prospect and prospect.name else item.research_domain)

    out: list[dict[str, Any]] = []
    for item in sorted(items, key=lambda i: (order.get(i.stage, len(order)), company_of(i).lower())):
        prospect = recipients.for_item(prospects.get(item.research_domain), item)   # this campaign's own recipient
        email = item.to_email or (prospect.contact_email if prospect else None)
        out.append({
            "company": company_of(item),
            "domain": item.research_domain,
            "contact_name": prospect.contact_name if prospect else None,
            "contact_email": email,
            "job_title": prospect.contact_position if prospect else None,
            "subject": item.subject,
            "body": item.body,
            "stage": STAGE_LABEL.get(item.stage, item.stage),
            "review_reason": _review_reason(item, prospect, history.get(item.item_id, []), moves.get(item.item_id) or [],
                                           quality.get(item.item_id)),
            "verification": _verification(prospect),
            "created": _when(item.created_at),
            "updated": _when(item.stage_updated_at or item.created_at),
            "sent": _when(item.sent_at),
        })
    return out


def _write_sheet(sheet: Any, data: list[dict[str, Any]]) -> None:
    """Write the headings and the given export rows into ``sheet`` with the one
    layout and formatting every campaign export uses (shared by the single-campaign
    workbook and the all-campaigns one, so a sheet is identical whichever route built
    it). ``data`` is the output of ``rows()`` for the campaign."""
    head_fill = PatternFill("solid", start_color="1F3A5F")
    for column, (_, heading, width) in enumerate(COLUMNS, start=1):
        cell = sheet.cell(row=1, column=column, value=heading)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = head_fill
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        sheet.column_dimensions[get_column_letter(column)].width = width
    sheet.row_dimensions[1].height = 24
    for number, row in enumerate(data, start=2):
        for column, (key, _, _) in enumerate(COLUMNS, start=1):
            value = row.get(key)
            cell = sheet.cell(row=number, column=column)
            if isinstance(value, datetime):
                cell.value = value
                cell.number_format = "yyyy-mm-dd hh:mm"
            else:
                cell.value = _text(value)
                cell.data_type = "s"          # always text: never a formula, whatever it begins with
            cell.alignment = Alignment(vertical="top", wrap_text=key in ("body", "subject", "review_reason"))
    sheet.freeze_panes = "A2"
    if sheet.max_row > 1:
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(COLUMNS))}{sheet.max_row}"


def to_bytes(conn: SupabaseConn, campaign_id: str) -> bytes:
    """The workbook. A campaign with no items still gets a valid workbook with the headings only."""
    book = Workbook()
    sheet = book.active
    sheet.title = "Campaign"
    _write_sheet(sheet, rows(conn, campaign_id))
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def all_campaigns_to_bytes(conn: SupabaseConn, campaigns: list[Any]) -> bytes:
    """Every campaign in one workbook, a worksheet per campaign (same layout, formatting
    and data as the single-campaign export; the sheet order follows ``campaigns``).

    Each sheet is titled from its campaign's name (made legal and unique for Excel).
    With no campaigns at all, the workbook has a single empty "Campaigns" sheet with
    only the headings, so the download is always a valid .xlsx."""
    book = Workbook()
    book.remove(book.active)      # drop the default sheet; add one per campaign below
    used: set[str] = set()
    for index, campaign in enumerate(campaigns, start=1):
        sheet = book.create_sheet(title=_sheet_title(getattr(campaign, "name", None), index, used))
        _write_sheet(sheet, rows(conn, campaign.campaign_id))
    if not book.worksheets:
        _write_sheet(book.create_sheet(title="Campaigns"), [])
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()
