"""Remove benefits, compensation and equal-opportunity boilerplate from text.

Urgency, contract and growth patterns describe the *role* or the company's
momentum. "401(k) with immediate vesting" or "reasonable accommodation:
contact us immediately" say nothing about either, so they are removed before
those patterns are matched. Only unambiguous benefit/legal phrases count: a
sentence about raising equity funding or selling insurance is role text.

Stored descriptions are collapsed to one line, so lists without punctuation
arrive as very long "sentences". Those are cut around each boilerplate phrase
instead of being dropped whole.
"""

from __future__ import annotations

import re

_BOILERPLATE = re.compile(
    r"401\s*\(?k\)?|vest(?:ing|ed|s)?\b(?=[^.]{0,60}(?:401|match|schedule|equity|option|immediate))|"
    r"immediate(?:ly)?[- ](?:vest\w*|eligib\w*)|"
    r"(?:vest\w*|eligib\w*)\s+immediately|"
    r"equal (?:employment )?opportunit\w*|\beeo\b|affirmative action|e-verify|"
    r"reasonable accommodations?|without regard to|"
    r"paid time off|\bpto\b|(?:parental|family|medical|sick) leave|"
    r"(?:medical|health|dental|vision|life|disability)[\w ,/&-]{0,40}\b(?:insurance|coverage|plans?|benefits)\b|"
    r"medical,\s*dental|"
    r"benefits (?:package|include\w*|start\w*|begin\w*|eligib\w*)|(?:comprehensive|our|great|competitive) benefits|"
    r"perks (?:and|&) benefits|benefits (?:and|&) perks|"
    r"(?:wellness|home office|learning|commuter) stipend|"
    r"(?:salary|pay|compensation) range|base (?:salary|pay)\b|pay transparency|"
    r"stock options?\b|equity (?:grant|package|compensation)\w*|"
    r"background check|applicant privacy|privacy notice|"
    r"gender identity|sexual orientation|veteran status|protected (?:class|veteran)\w*|"
    r"national origin|genetic information|marital status",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+|•|;\s+")
_LONG = 280
_WINDOW = 90


def _cut_around(chunk: str) -> str:
    """Remove a window around each boilerplate phrase, on word boundaries."""
    spans: list[list[int]] = []
    for match in _BOILERPLATE.finditer(chunk):
        start = chunk.rfind(" ", 0, max(0, match.start() - _WINDOW)) + 1
        end = chunk.find(" ", min(len(chunk), match.end() + _WINDOW))
        end = len(chunk) if end < 0 else end
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])
    kept, position = [], 0
    for start, end in spans:
        kept.append(chunk[position:start])
        position = end
    kept.append(chunk[position:])
    return " ".join(part.strip() for part in kept if part.strip())


def role_text(text: str | None) -> str:
    """``text`` without its benefits/compensation/EEO boilerplate."""
    if not text:
        return ""
    out = []
    for chunk in _SENTENCE.split(text):
        if not chunk:
            continue
        if not _BOILERPLATE.search(chunk):
            out.append(chunk.strip())
        elif len(chunk) > _LONG:
            out.append(_cut_around(chunk))
    return " ".join(part for part in out if part)
