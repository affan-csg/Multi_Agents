"""The campaign's Excel export: one row per company/contact, the campaign's own records only, no internal data.

Read-only and in memory; every campaign and prospect here is invented.
"""

from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO

import pytest
from fastapi import HTTPException
from openpyxl import load_workbook

from outreach import api, db, export_excel
from outreach.models import Campaign, ImportedProspect, OutreachEvent, OutreachItem

T0 = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
T1 = datetime(2026, 12, 3, 16, 45, tzinfo=timezone.utc)


def prospect(domain, name, *, email=None, verification="valid", contact="Dana Lee", position="VP Talent", review=False):
    contacts = [{"email": email, "verification": verification}] if email else []
    raw = {"contacts": contacts, **({"handoff": {"advanced": True, "review_required": True}} if review else {})}
    return ImportedProspect(research_domain=domain, name=name, contact_email=email, contact_name=contact,
                            contact_position=position, raw_prospect=raw)


def seed(conn):
    db.create_campaign(conn, Campaign(campaign_id="c1", name="East Coast / Q4: Tier A", research_run_id="run1"))
    db.create_campaign(conn, Campaign(campaign_id="c2", name="Another campaign"))
    for p in (prospect("pathai.com", "PathAI", email="dana@pathai.com"),
              prospect("acme.com", "Acme", email="sam@acme.com", verification="accept_all", contact="Sam Roe", position="CTO"),
              prospect("bolt.com", "Bolt", email="kay@bolt.com", contact="Kay Fry", position="Head of Recruiting"),
              prospect("other.com", "Other Co", email="o@other.com")):
        db.upsert_prospect(conn, p)
    items = [
        OutreachItem(item_id="i1", campaign_id="c1", research_domain="pathai.com", stage="pending", subject="Hello PathAI",
                     body="Line one\nLine two", to_email="dana@pathai.com", created_at=T0, stage_updated_at=T1),
        OutreachItem(item_id="i2", campaign_id="c1", research_domain="acme.com", stage="needs_review", subject="Acme hiring",
                     body="Body", to_email="sam@acme.com", personalized_from="pain_summary", created_at=T0),
        OutreachItem(item_id="i3", campaign_id="c1", research_domain="bolt.com", stage="sent", subject="Bolt", body="Sent body",
                     to_email="kay@bolt.com", created_at=T0, stage_updated_at=T1, sent_at=T1,
                     provider_message_id="<secret-message-id@mail>", sender_email="me@csg.example"),
        OutreachItem(item_id="i4", campaign_id="c2", research_domain="other.com", stage="pending", subject="Not ours",
                     body="Other campaign", to_email="o@other.com", created_at=T0),
    ]
    for item in items:
        db.create_item(conn, item)


def sheet(content: bytes):
    book = load_workbook(BytesIO(content))
    ws = book.active
    rows = [[c.value for c in r] for r in ws.iter_rows()]
    return ws, rows[0], [dict(zip(rows[0], r)) for r in rows[1:]]


def test_one_row_per_company_of_this_campaign_only(conn):
    seed(conn)
    _, headings, rows = sheet(export_excel.to_bytes(conn, "c1"))

    assert headings == ["Company", "Company Domain", "Contact Name", "Contact Email", "Contact Job Title", "Email Subject",
                        "Email Body", "Campaign Stage", "Why It Is Held", "Email Verification", "Date Created",
                        "Last Updated", "Date Sent"]
    assert [r["Company Domain"] for r in rows] == ["acme.com", "pathai.com", "bolt.com"]      # board order, not another campaign's
    assert "other.com" not in {r["Company Domain"] for r in rows}


def test_the_row_carries_the_contact_the_email_and_its_state(conn):
    seed(conn)
    _, _, rows = sheet(export_excel.to_bytes(conn, "c1"))
    by = {r["Company Domain"]: r for r in rows}

    path = by["pathai.com"]
    assert (path["Company"], path["Contact Name"], path["Contact Email"], path["Contact Job Title"]) == (
        "PathAI", "Dana Lee", "dana@pathai.com", "VP Talent")
    assert (path["Email Subject"], path["Email Body"]) == ("Hello PathAI", "Line one\nLine two")
    assert path["Campaign Stage"] == "Pending" and path["Email Verification"] == "Verified" and path["Why It Is Held"] in (None, "")
    assert path["Date Created"] == datetime(2026, 12, 1, 9, 30) and path["Last Updated"] == datetime(2026, 12, 3, 16, 45)
    assert path["Date Sent"] in (None, "")
    assert by["bolt.com"]["Campaign Stage"] == "Sent" and by["bolt.com"]["Date Sent"] == datetime(2026, 12, 3, 16, 45)


def test_a_held_item_says_why(conn):
    seed(conn)
    _, _, rows = sheet(export_excel.to_bytes(conn, "c1"))
    acme = {r["Company Domain"]: r for r in rows}["acme.com"]
    assert acme["Campaign Stage"] == "Needs Review"
    assert acme["Email Verification"] == "Accept-all (not confirmed)"
    assert "Accept-all email" in acme["Why It Is Held"]


def test_weak_research_and_a_failed_personalization_are_named(conn):
    seed(conn)
    db.upsert_prospect(conn, prospect("acme.com", "Acme", email="sam@acme.com", review=True))
    db.update_item_fields(conn, "i2", personalized_from="template_only")
    _, _, rows = sheet(export_excel.to_bytes(conn, "c1"))
    reason = {r["Company Domain"]: r for r in rows}["acme.com"]["Why It Is Held"]
    assert "Weak research" in reason and "Generic draft" in reason


def test_a_pending_item_send_would_hold_is_flagged(conn):
    seed(conn)
    db.upsert_prospect(conn, prospect("pathai.com", "PathAI", email="dana@pathai.com", verification="accept_all"))
    _, _, rows = sheet(export_excel.to_bytes(conn, "c1"))
    assert "Will be held at send" in {r["Company Domain"]: r for r in rows}["pathai.com"]["Why It Is Held"]


def test_no_internal_or_sensitive_data_is_exported(conn):
    seed(conn)
    content = export_excel.to_bytes(conn, "c1")
    ws, headings, rows = sheet(content)
    text = " ".join(str(v) for r in rows for v in r.values() if v is not None)
    assert not {"i1", "i2", "i3", "c1"} & set(text.split())
    for secret in ("secret-message-id", "me@csg.example", "run1", "pain_summary"):
        assert secret not in text
    for heading in headings:
        assert not any(w in heading.lower() for w in ("id", "key", "token", "message", "sender", "payload")) or heading in ("Contact Email",)
    assert len(rows[0]) == len(export_excel.COLUMNS)


def test_a_campaign_with_no_items_gets_a_workbook_with_headings_only(conn):
    seed(conn)
    db.create_campaign(conn, Campaign(campaign_id="empty", name="Nothing yet"))
    ws, headings, rows = sheet(export_excel.to_bytes(conn, "empty"))
    assert rows == [] and len(headings) == len(export_excel.COLUMNS) and ws.max_row == 1


@pytest.mark.parametrize("text", ["=HYPERLINK(\"http://evil.example\",\"x\")", "+1+1", "-2+3", "@SUM(A1)", "\t=1"])
def test_text_that_looks_like_a_formula_is_stored_as_text(conn, text):
    seed(conn)
    db.update_item_fields(conn, "i1", subject=text, body=text)
    db.upsert_prospect(conn, prospect("pathai.com", "PathAI", email="dana@pathai.com", contact=text))
    ws, headings, _ = sheet(export_excel.to_bytes(conn, "c1"))
    column = {h: i + 1 for i, h in enumerate(headings)}
    for heading in ("Email Subject", "Email Body", "Contact Name"):
        cell = next(ws.cell(row=r, column=column[heading]) for r in range(2, ws.max_row + 1)
                    if ws.cell(row=r, column=column["Company Domain"]).value == "pathai.com")
        assert cell.data_type == "s" and cell.value == text


def test_control_characters_and_very_long_text_do_not_break_the_file(conn):
    seed(conn)
    db.update_item_fields(conn, "i1", subject="Hi\x00 there\x0b", body="x" * 40000)
    _, _, rows = sheet(export_excel.to_bytes(conn, "c1"))
    path = {r["Company Domain"]: r for r in rows}["pathai.com"]
    assert path["Email Subject"] == "Hi there" and len(path["Email Body"]) <= 32000


def test_an_item_with_no_cached_prospect_still_gets_its_row(conn):
    seed(conn)
    db.create_item(conn, OutreachItem(item_id="i9", campaign_id="c1", research_domain="ghost.com", stage="needs_review"))
    _, _, rows = sheet(export_excel.to_bytes(conn, "c1"))
    ghost = {r["Company Domain"]: r for r in rows}["ghost.com"]
    assert ghost["Company"] == "ghost.com" and ghost["Email Verification"] == "No email"


def test_the_edited_draft_history_is_used_for_the_reason(conn):
    seed(conn)
    db.update_item_fields(conn, "i2", personalized_from="manual_edit")
    db.add_event(conn, OutreachEvent(event_id="e1", item_id="i2", event_type="draft_edited", actor="user",
                                     detail={"personalization": "unresolved", "problems": ["generic_template"]}))
    db.upsert_prospect(conn, prospect("acme.com", "Acme", email="sam@acme.com"))
    _, _, rows = sheet(export_excel.to_bytes(conn, "c1"))
    assert "Generic draft" in {r["Company Domain"]: r for r in rows}["acme.com"]["Why It Is Held"]


# --- the route ----------------------------------------------------------------------------------------

def test_the_route_returns_a_downloadable_workbook(conn, monkeypatch):
    seed(conn)
    monkeypatch.setattr(db, "connect", lambda: conn)

    response = api.export_campaign_excel("c1")

    assert response.media_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="campaign-East-Coast-Q4-Tier-A-') and disposition.endswith('.xlsx"')
    assert len(sheet(response.body)[2]) == 3


def test_an_unknown_campaign_is_a_404_and_a_failure_is_a_clear_500(conn, monkeypatch):
    seed(conn)
    monkeypatch.setattr(db, "connect", lambda: conn)
    with pytest.raises(HTTPException) as missing:
        api.export_campaign_excel("nope")
    assert missing.value.status_code == 404

    def boom(*a, **k):
        raise RuntimeError("disk full secret-key=abc123")
    monkeypatch.setattr(export_excel, "to_bytes", boom)
    with pytest.raises(HTTPException) as failed:
        api.export_campaign_excel("c1")
    assert failed.value.status_code == 500 and "abc123" not in failed.value.detail and "nothing was changed" in failed.value.detail


def test_exporting_changes_nothing(conn, monkeypatch):
    seed(conn)
    monkeypatch.setattr(db, "connect", lambda: conn)
    before = {t: [dict(r) for r in rows] for t, rows in conn.tables.items()}
    api.export_campaign_excel("c1")
    assert {t: [dict(r) for r in rows] for t, rows in conn.tables.items()} == before
