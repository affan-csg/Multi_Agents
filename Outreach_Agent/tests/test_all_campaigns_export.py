"""The "Export All Campaigns" workbook: one worksheet per campaign, each sheet identical to that
campaign's individual export.

Read-only and in memory, like the single-campaign export it reuses; every campaign and prospect is invented.
It must stay dynamic (a sheet for whatever campaigns exist now) and leave the per-campaign export untouched.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from io import BytesIO

from fastapi import HTTPException
from openpyxl import load_workbook

from outreach import api, db, export_excel
from outreach.models import Campaign, OutreachItem

# Reuse the exact fixtures the single-campaign export is tested with, so "identical to the individual
# export" is tested against the same data (bare-module import: neither agent ships a tests package).
from test_campaign_export import seed, sheet


def _book(content: bytes):
    return load_workbook(BytesIO(content))


def _rows_of(ws):
    rows = [[c.value for c in r] for r in ws.iter_rows()]
    return rows[0], [dict(zip(rows[0], r)) for r in rows[1:]]


def test_one_worksheet_per_campaign_named_for_each(conn):
    seed(conn)   # c1 "East Coast / Q4: Tier A" (3 items), c2 "Another campaign" (1 item)
    book = _book(export_excel.all_campaigns_to_bytes(conn, db.list_campaigns(conn)))

    # A sheet per campaign; the "/" and ":" in c1's name are made legal in the sheet title.
    assert len(book.worksheets) == 2
    titles = book.sheetnames
    assert "Another campaign" in titles
    assert any("East Coast" in t for t in titles)
    assert all(not set(t) & set(':\\/?*[]') for t in titles)       # every title is legal for Excel


def test_each_sheet_is_identical_to_that_campaigns_individual_export(conn):
    seed(conn)
    campaigns = db.list_campaigns(conn)
    book = _book(export_excel.all_campaigns_to_bytes(conn, campaigns))
    by_id = {c.campaign_id: c for c in campaigns}

    # Match each sheet back to its campaign by title, then compare headings + every row cell
    # against what the single-campaign export produces for that campaign.
    title_to_id = {}
    used: set[str] = set()
    for index, c in enumerate(campaigns, start=1):
        title_to_id[export_excel._sheet_title(c.name, index, used)] = c.campaign_id

    assert set(title_to_id) == set(book.sheetnames)
    for title, campaign_id in title_to_id.items():
        head_all, rows_all = _rows_of(book[title])
        _, head_one, rows_one = sheet(export_excel.to_bytes(conn, campaign_id))
        assert head_all == head_one                                 # same columns, same order
        assert rows_all == rows_one                                 # same data, same order, cell for cell


def test_it_is_dynamic_covering_campaigns_added_later(conn):
    seed(conn)
    before = len(db.list_campaigns(conn))
    db.create_campaign(conn, Campaign(campaign_id="c3", name="Brand New", research_run_id="run9"))
    db.create_item(conn, OutreachItem(item_id=str(uuid.uuid4()), campaign_id="c3", research_domain="new.com",
                                      stage="needs_review", channel="email"))
    book = _book(export_excel.all_campaigns_to_bytes(conn, db.list_campaigns(conn)))
    assert len(book.worksheets) == before + 1
    assert "Brand New" in book.sheetnames


def test_campaigns_sharing_a_name_get_distinct_sheet_titles(conn):
    db.create_campaign(conn, Campaign(campaign_id="d1", name="Same Name", research_run_id="r1"))
    db.create_campaign(conn, Campaign(campaign_id="d2", name="Same Name", research_run_id="r2"))
    book = _book(export_excel.all_campaigns_to_bytes(conn, db.list_campaigns(conn)))
    assert len(book.sheetnames) == len(set(book.sheetnames)) == 2   # unique titles, no silent overwrite


def test_a_very_long_campaign_name_is_truncated_to_a_legal_title(conn):
    db.create_campaign(conn, Campaign(campaign_id="e1", name="X" * 60, research_run_id="r1"))
    book = _book(export_excel.all_campaigns_to_bytes(conn, db.list_campaigns(conn)))
    assert all(len(t) <= 31 for t in book.sheetnames)


def test_no_campaigns_gives_a_valid_workbook_with_headings_only(conn):
    book = _book(export_excel.all_campaigns_to_bytes(conn, db.list_campaigns(conn)))
    assert len(book.worksheets) == 1
    head, rows = _rows_of(book.worksheets[0])
    assert head[0] == "Company" and rows == []


def test_the_route_returns_a_downloadable_all_campaigns_workbook(conn, monkeypatch):
    seed(conn)
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    resp = api.export_all_campaigns_excel()
    assert resp.media_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert "all-campaigns-" in resp.headers["content-disposition"] and ".xlsx" in resp.headers["content-disposition"]
    book = _book(resp.body)
    assert len(book.worksheets) == 2


def test_a_build_failure_is_a_clear_500(conn, monkeypatch):
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(api.export_excel, "all_campaigns_to_bytes", boom)
    try:
        api.export_all_campaigns_excel()
        assert False, "expected HTTPException"
    except HTTPException as exc:
        assert exc.status_code == 500 and "nothing was changed" in exc.detail


def test_exporting_all_changes_nothing(conn, monkeypatch):
    seed(conn)
    monkeypatch.setattr(api.db, "connect", lambda: conn)
    before_campaigns = {c.campaign_id for c in db.list_campaigns(conn)}
    before_items = {(i.item_id, i.stage) for i in db.list_items(conn)}
    api.export_all_campaigns_excel()
    assert {c.campaign_id for c in db.list_campaigns(conn)} == before_campaigns
    assert {(i.item_id, i.stage) for i in db.list_items(conn)} == before_items
