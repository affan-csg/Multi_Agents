"""Hiring and technology facts read from validated current job postings.

The employer's own postings state what it is hiring for and which
technologies those roles use. Reading them costs no provider call, and every
figure carries the postings it came from.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime
from typing import Any, Iterable, Optional

from .models import JobPosting
from .text_signals import role_text

LONG_OPEN_DAYS = 60
_EXAMPLES = 3
_NON_TECHNICAL = {"non_tech_ops"}

# name -> pattern. Ambiguous words ("go", "spring", "swift" as English) are
# only matched in their unambiguous technical spelling.
_TECHNOLOGIES: dict[str, str] = {
    "Python": r"\bpython\b", "Java": r"\bjava\b(?!\s*script)", "JavaScript": r"\bjavascript\b",
    "TypeScript": r"\btypescript\b", "Go": r"\bgolang\b|\bGo\b(?=\s*[,/)]|\s+(?:and|or)\s+[A-Z])",
    "Rust": r"\bRust\b", "C++": r"\bc\+\+", "C#": r"\bc#", ".NET": r"(?<![\w.])\.net\b",
    "Ruby": r"\bruby\b", "Scala": r"\bscala\b", "Kotlin": r"\bkotlin\b",
    "React": r"\bReact(?:\.js|JS)?\b", "Angular": r"\bangular\b", "Node.js": r"\bnode\.?js\b",
    "AWS": r"\baws\b|amazon web services", "Azure": r"\bazure\b", "Google Cloud": r"\bgcp\b|google cloud",
    "Kubernetes": r"\bkubernetes\b|\bk8s\b", "Docker": r"\bdocker\b", "Terraform": r"\bterraform\b",
    "Ansible": r"\bansible\b", "Jenkins": r"\bjenkins\b", "GitHub Actions": r"github actions",
    "Snowflake": r"\bsnowflake\b", "Databricks": r"\bdatabricks\b", "Spark": r"\b(?:apache spark|pyspark|Spark)\b",
    "Kafka": r"\bkafka\b", "Airflow": r"\bairflow\b", "dbt": r"\bdbt\b", "Trino": r"\btrino\b",
    "PostgreSQL": r"\bpostgres(?:ql)?\b", "MySQL": r"\bmysql\b", "MongoDB": r"\bmongodb\b",
    "Redis": r"\bredis\b", "Elasticsearch": r"\belasticsearch\b",
    "PyTorch": r"\bpytorch\b", "TensorFlow": r"\btensorflow\b", "LLMs": r"\bllms?\b|large language models?",
    "Salesforce": r"\bsalesforce\b", "Splunk": r"\bsplunk\b", "Okta": r"\bokta\b",
}
_CASE_SENSITIVE = {"Go", "Rust", "React", "Spark"}
_PATTERNS = {name: re.compile(pattern, 0 if name in _CASE_SENSITIVE else re.I)
             for name, pattern in _TECHNOLOGIES.items()}
_SENIORITY = (
    ("executive", r"\b(chief|c[a-z]o\b|vp\b|vice president|head of)"),
    ("director", r"\bdirector\b"), ("manager", r"\bmanager\b"),
    ("staff_principal", r"\b(staff|principal|distinguished)\b"),
    ("senior", r"\b(senior|sr\.?|lead)\b"), ("junior", r"\b(junior|jr\.?|intern|associate|entry)\b"),
)


def _seniority(title: str) -> str:
    lowered = title.lower()
    return next((level for level, pattern in _SENIORITY if re.search(pattern, lowered)), "mid_or_unstated")


def _technical(posting: JobPosting) -> bool:
    areas = posting.practice_areas or (posting.raw or {}).get("practice_areas") or []
    return any(area not in _NON_TECHNICAL for area in areas)


def build(postings: Iterable[JobPosting], as_of: datetime) -> Optional[dict[str, Any]]:
    """Summary of the current postings, or None when there are none."""
    postings = list(postings)
    if not postings:
        return None
    technical = [p for p in postings if _technical(p)]
    found: dict[str, list[JobPosting]] = {}
    for posting in technical:
        text = f"{posting.title} {role_text(posting.description)}"
        for name, pattern in _PATTERNS.items():
            if pattern.search(text):
                found.setdefault(name, []).append(posting)
    technologies = [
        {"name": name, "postings": len(hits), "examples": [p.url for p in hits if p.url][:_EXAMPLES]}
        for name, hits in sorted(found.items(), key=lambda item: (-len(item[1]), item[0]))
        # one passing mention in one description is not a stack
        if len(hits) >= 2 or _PATTERNS[name].search(hits[0].title)
    ]
    areas = Counter(a for p in postings for a in (p.practice_areas or []))
    long_open = sorted(
        ((p.age_days(as_of), p) for p in postings if p.posted_at and (p.age_days(as_of) or 0) > LONG_OPEN_DAYS),
        key=lambda item: -item[0])
    # A board only partly read: the figures here are a floor, and say so.
    board_total = max(
        (((p.raw or {}).get("_csg_validation") or {}).get("board_total") or 0 for p in postings), default=0)
    return {
        "source": "validated current job postings",
        "as_of": as_of.isoformat(),
        **({"incomplete": True, "board_total": board_total} if board_total else {}),
        "open_roles": len(postings),
        "titles": list(dict.fromkeys(" ".join(p.title.split()) for p in (*technical, *postings) if p.title))[:12],
        "technical_roles": len(technical),
        "practice_areas": dict(areas.most_common()),
        "departments": dict(Counter(p.department for p in postings if p.department).most_common(8)),
        "seniority": dict(Counter(_seniority(p.title) for p in postings).most_common()),
        "locations": dict(Counter(p.location for p in postings if p.location).most_common(8)),
        "technologies": technologies[:20],
        "open_over_60_days": len(long_open),
        "longest_open": [{"title": p.title, "days": int(days), "url": p.url} for days, p in long_open[:5]],
    }
