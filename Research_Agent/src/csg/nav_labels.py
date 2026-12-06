"""Recognising site navigation and call-to-action labels.

Menus, footers and buttons look like lists of offerings or job titles to a
naive page reader. One definition is shared by job discovery, the site
crawler and the quality report.
"""

from __future__ import annotations

import re

NAV_LABELS = frozenset({
    "open roles", "all roles", "all jobs", "view all jobs", "view all", "see all", "search jobs",
    "jobs", "careers", "join us", "why join", "stories", "employee stories", "customer stories",
    "benefits", "perks", "culture", "our culture", "life at", "values", "our values", "teams",
    "our team", "locations", "offices", "students", "internships", "university", "early careers",
    "events", "blog", "news", "press", "newsroom", "about", "about us", "company", "faq", "apply",
    "solutions", "platform", "products", "product", "customers", "resources", "pricing",
    "contact", "contact us", "partners", "login", "log in", "sign in", "sign up", "get started",
    "request a demo", "book a demo", "get a demo", "demo", "learn more", "read more", "overview",
    "docs", "documentation", "support", "home", "menu", "integrations", "trust", "legal",
    "privacy", "terms", "diversity", "inclusion", "leadership", "investors", "research",
    "case studies", "webinars", "community", "developers", "enterprise", "industries",
    "use cases", "explore", "discover", "watch now", "start free", "try free", "free trial",
})


def normalize_label(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9& ]+", " ", (text or "").lower())).strip()


_NAV_PATTERN = re.compile(
    r"(life|careers|working|jobs) at .+|our (customers|products|solutions|platform|team|story)|"
    r".*\bcookie(s)?\b.*|.* docs|.*\bby (industry|role|use case|team|size)|security & trust|"
    r"trust center|(view|see|explore) (all|more) .+",
)


def is_navigation_label(text: str) -> bool:
    """True when ``text`` is a site navigation / call-to-action label rather
    than a description of something the company sells or a job title."""
    label = normalize_label(text)
    if not label:
        return False
    if label in NAV_LABELS:
        return True
    return bool(_NAV_PATTERN.fullmatch(label))
