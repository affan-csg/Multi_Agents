"""Shorter privacy and terms pages for the extraction (RESEARCH_V2_LEGAL_PAGE_CHARS, off by default)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from csg.discovery import pipeline_v2 as v2

RULES = [f"Clause {n}: you agree that we may process the data described in this clause for the stated purpose."
         for n in range(120)]
PRIVACY = ["Privacy Policy", *RULES[:60],
           "This site is run by Northwind Labs, Inc. (Northwind). We value privacy.", *RULES[60:],
           "Northwind Labs is headquartered in Austin, Texas.", "100 Main Street, Austin, TX 78701"]


def page(url, blocks):
    return SimpleNamespace(url=url, blocks=blocks)


def corpus(pages, legal=0):
    return v2.build_corpus(pages, total=160_000, per_page=14_000, legal=legal)


@pytest.mark.parametrize("path, legal", [
    ("privacy", True), ("privacy-policy/", True), ("legal/terms-of-use", True), ("legal/ccpa-notice", True),
    ("terms_of_service.html", True), ("en/privacy-policy", True), ("website-privacy-notice", True),
    ("", False), ("about", False), ("press/our-ceo-on-privacy-and-security", False), ("privacy-software", False),
    ("legal-services", False), ("products/privacy-manager", False), ("blog/terms-we-use-in-hiring", False),
    ("contact", False)])
def test_a_legal_page_is_told_by_its_whole_name(path, legal):
    assert v2.is_legal_page(f"https://northwind.com/{path}") is legal


def test_off_by_default_and_other_pages_are_never_shortened(monkeypatch):
    monkeypatch.delenv("RESEARCH_V2_LEGAL_PAGE_CHARS", raising=False)
    assert v2.limits()["legal_page_chars"] == 0
    pages = [page("https://northwind.com/about", RULES)]
    assert corpus(pages, legal=500).text == corpus(pages).text


def test_what_the_page_says_about_the_company_is_kept():
    pages = [page("https://northwind.com/privacy-policy", PRIVACY)]
    full, short = corpus(pages), corpus(pages, legal=1000)
    assert len(short.text) < len(full.text) / 4
    for kept in ("Privacy Policy", RULES[0], "Northwind Labs, Inc.", "headquartered in Austin, Texas",
                 "100 Main Street, Austin, TX 78701"):
        assert kept in short.text
    assert RULES[-1] not in short.text


def test_a_page_written_as_one_long_paragraph_is_read_sentence_by_sentence():
    pages = [page("https://northwind.com/terms", [" ".join(PRIVACY[1:])])]
    short = corpus(pages, legal=1000)
    assert "This site is run by Northwind Labs, Inc. (Northwind)." in short.text and len(short.text) < 3000


def test_the_whole_page_still_decides_whether_a_site_has_changed():
    pages = [page("https://northwind.com/privacy", PRIVACY)]
    assert corpus(pages, legal=1000).sha == corpus(pages).sha
    changed = [page("https://northwind.com/privacy", [*PRIVACY, "One more clause about nothing."])]
    assert corpus(changed, legal=1000).sha != corpus(pages, legal=1000).sha


def test_a_line_left_out_here_is_still_read_on_another_page():
    pages = [page("https://northwind.com/privacy", PRIVACY), page("https://northwind.com/zz", [RULES[-1]])]
    assert RULES[-1] in corpus(pages, legal=1000).text
