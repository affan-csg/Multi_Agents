"""Observable writing features of an email, and the named patterns a person's edit shows.

Pure functions: no model, no database, no network. Every feature is something a reader can verify in the text
(a count, a question mark, a sentence's position) -- never an inferred judgement about intent. The same extraction
is used three ways:

* ``pattern_flags(before, after)``  -- what a person changed between the AI draft and their version
                                         (opening, personalization, tone, length, value proposition, CTA, closing),
* ``features(...)`` on every human-written final text -- the *style corpus* (what their emails look like), and
* ``summarize`` -- the corpus' averages/shares, shown on the Dashboard and used to describe a habit.

Nothing here claims an outcome. Whether a pattern correlates with replies is decided elsewhere
(``engine``), from sent emails only, behind sample-size gates.
"""

from __future__ import annotations

import re
import statistics
from typing import Any, Iterable, Optional

from . import diffing

_GREETING = re.compile(r"^\s*(hi|hello|hey|dear|good (morning|afternoon|evening))\b[^\n]{0,40}$", re.IGNORECASE)
_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_CONTRACTION = re.compile(r"\b\w+['\u2019](s|re|ve|ll|d|t|m)\b", re.IGNORECASE)
_YOU = re.compile(r"\b(you|your|you're|you've|yours)\b", re.IGNORECASE)
_I = re.compile(r"\b(I|I'm|I've|I'd|my)\b")
_WE = re.compile(r"\b(we|our|us|we're|we've)\b", re.IGNORECASE)
_CSG = re.compile(r"\b(CSG|Career Source Group|we|our|us)\b", re.IGNORECASE)
_SIGNOFF = re.compile(
    r"^\s*(best regards|best|thanks|thank you|regards|cheers|sincerely|talk soon|all the best|warm regards)\b[^\n]*$",
    re.IGNORECASE | re.MULTILINE)
_CTA_KINDS = (
    ("right_person", re.compile(r"\b(right person|who (is|would|owns|handles)|point me|someone else)\b", re.I)),
    ("offer_material", re.compile(r"\b(send|share|outline|walk you|put together|happy to (send|share))\b", re.I)),
    ("intro_call", re.compile(r"\b(call|chat|conversation|connect|intro|catch up|talk|minutes|time)\b", re.I)),
)

#: pattern key -> (label for a person, the verb phrase used in a one-line description)
PATTERNS: dict[str, tuple[str, str]] = {
    "shorter_body": ("Shortens the body", "shorten the body"),
    "longer_body": ("Lengthens the body", "lengthen the body"),
    "shorter_subject": ("Shortens the subject", "shorten the subject line"),
    "subject_rewritten": ("Rewrites the subject", "rewrite the subject line"),
    "opening_rewritten": ("Rewrites the opening sentence", "rewrite the opening sentence"),
    "opening_more_specific": ("Makes the opening company-specific", "make the opening specific to the company"),
    "personalization_added": ("Adds company or contact references", "add company-specific references"),
    "cta_rewritten": ("Rewrites the closing ask", "rewrite the closing ask"),
    "cta_shorter": ("Shortens the closing ask", "shorten the closing ask"),
    "cta_becomes_question": ("Turns the ask into a question", "turn the ask into a question"),
    "cta_kind_changed": ("Changes what the ask is for", "change the kind of ask (call, share, right person)"),
    "value_prop_trimmed": ("Trims the CSG pitch", "trim the CSG description"),
    "value_prop_expanded": ("Expands the CSG pitch", "add more about CSG"),
    "stock_phrases_removed": ("Removes stock phrasing", "remove stock sales phrasing"),
    "more_you_focused": ("Talks more about the reader", "speak more to the reader (you/your)"),
    "more_conversational": ("Adds contractions", "make the tone more conversational (contractions)"),
    "exclamations_removed": ("Removes exclamation marks", "remove exclamation marks"),
    "closing_rewritten": ("Changes the sign-off", "change the sign-off line"),
}


def _words(text: str) -> int:
    return len((text or "").split())


def _sentences(text: str) -> list[str]:
    flat = re.sub(r"\s+", " ", text or "").strip()
    return [s.strip() for s in _SENTENCE.split(flat) if s.strip()] if flat else []


def core_text(body: str) -> str:
    """The message itself: no greeting line, no sign-off, no signature block."""
    lines = (body or "").replace("\r\n", "\n").split("\n")
    for idx, line in enumerate(lines):
        if line.strip():
            if _GREETING.match(line) and len(line.split()) <= 8:
                lines = lines[idx + 1:]
            break
    return diffing._strip_signature("\n".join(lines)).strip()


def _signoff(body: str) -> Optional[str]:
    matches = _SIGNOFF.findall(body or "")
    if not matches:
        return None
    last = [m for m in _SIGNOFF.finditer(body or "")][-1].group(0).strip().lower().rstrip(",.! ")
    return last


def _cta_kind(sentence: str) -> str:
    for kind, rx in _CTA_KINDS:
        if rx.search(sentence or ""):
            return kind
    return "other"


def _stock_count(text: str) -> int:
    try:
        from .. import draft_quality
        return len(draft_quality.stock_phrases(text))
    except Exception:                               # noqa: BLE001 - a feature must never fail an analysis
        return 0


def features(subject: Optional[str], body: Optional[str], tokens: Iterable[str] = ()) -> dict[str, Any]:
    """The observable features of one email. ``tokens`` are lower-case strings that make a sentence specific to the
    company or the contact (name, domain label, first name); they never come from another company."""
    toks = [t.lower() for t in tokens if t and len(t.strip()) >= 3]
    core = core_text(body or "")
    sentences = _sentences(core)
    first, last = (sentences[0] if sentences else ""), (sentences[-1] if sentences else "")
    lower = core.lower()
    return {
        "words": _words(core),
        "sentences": len(sentences),
        "subject_words": _words(subject or ""),
        "subject_is_question": (subject or "").strip().endswith("?"),
        "opening": first,
        "opening_words": _words(first),
        "opening_is_question": first.endswith("?"),
        "opening_specific": any(t in first.lower() for t in toks),
        "cta": last,
        "cta_words": _words(last),
        "cta_is_question": last.endswith("?"),
        "cta_kind": _cta_kind(last) if last else "none",
        "token_hits": sum(lower.count(t) for t in toks),
        "csg_sentences": sum(1 for s in sentences if _CSG.search(s)),
        "you_count": len(_YOU.findall(core)),
        "i_count": len(_I.findall(core)),
        "we_count": len(_WE.findall(core)),
        "contractions": len(_CONTRACTION.findall(core)),
        "exclamations": core.count("!"),
        "questions": core.count("?"),
        "stock_phrases": _stock_count(core),
        "signoff": _signoff(body or ""),
    }


def pattern_flags(before: dict[str, Any], after: dict[str, Any]) -> dict[str, bool]:
    """Which named patterns the move from ``before`` (the AI draft) to ``after`` (the person's version) shows.
    Thresholds are deliberately material (a one-word change is noise, not a habit)."""
    bw, aw = before["words"], after["words"]
    material = max(8, int(0.10 * bw))
    return {
        "shorter_body": aw <= bw - material,
        "longer_body": aw >= bw + material,
        "shorter_subject": after["subject_words"] <= before["subject_words"] - 2,
        "subject_rewritten": (before.get("subject") or "") != (after.get("subject") or "") if "subject" in before else False,
        "opening_rewritten": before["opening"].strip() != after["opening"].strip(),
        "opening_more_specific": (not before["opening_specific"]) and after["opening_specific"],
        "personalization_added": after["token_hits"] > before["token_hits"],
        "cta_rewritten": before["cta"].strip() != after["cta"].strip(),
        "cta_shorter": bool(before["cta"]) and bool(after["cta"]) and after["cta_words"] <= before["cta_words"] - 3,
        "cta_becomes_question": (not before["cta_is_question"]) and after["cta_is_question"],
        "cta_kind_changed": before["cta_kind"] != after["cta_kind"] and after["cta_kind"] != "none",
        "value_prop_trimmed": after["csg_sentences"] < before["csg_sentences"],
        "value_prop_expanded": after["csg_sentences"] > before["csg_sentences"],
        "stock_phrases_removed": after["stock_phrases"] < before["stock_phrases"],
        "more_you_focused": after["you_count"] >= before["you_count"] + 2,
        "more_conversational": after["contractions"] > before["contractions"],
        "exclamations_removed": after["exclamations"] < before["exclamations"],
        "closing_rewritten": (before.get("signoff") or "") != (after.get("signoff") or ""),
    }


def features_for_pair(
    before_subject: Optional[str], before_body: Optional[str], after_subject: Optional[str], after_body: Optional[str],
    tokens: Iterable[str] = (),
) -> tuple[dict[str, Any], dict[str, Any]]:
    b = features(before_subject, before_body, tokens)
    a = features(after_subject, after_body, tokens)
    b["subject"], a["subject"] = (before_subject or "").strip(), (after_subject or "").strip()
    return b, a


def summarize(feature_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Averages and shares across a set of emails -- a description of a style, never a claim about results."""
    n = len(feature_rows)
    if not n:
        return {"n": 0}

    def share(pred) -> float:
        return round(100.0 * sum(1 for f in feature_rows if pred(f)) / n, 1)

    words = [f["words"] for f in feature_rows]
    kinds: dict[str, int] = {}
    for f in feature_rows:
        kinds[f["cta_kind"]] = kinds.get(f["cta_kind"], 0) + 1
    return {
        "n": n,
        "avg_words": round(sum(words) / n, 1),
        "median_words": float(statistics.median(words)),
        "avg_subject_words": round(sum(f["subject_words"] for f in feature_rows) / n, 1),
        "avg_csg_sentences": round(sum(f["csg_sentences"] for f in feature_rows) / n, 2),
        "pct_cta_question": share(lambda f: f["cta_is_question"]),
        "pct_subject_question": share(lambda f: f["subject_is_question"]),
        "pct_opening_specific": share(lambda f: f["opening_specific"]),
        "pct_uses_contractions": share(lambda f: f["contractions"] > 0),
        "pct_you_focused": share(lambda f: f["you_count"] >= 2),
        "pct_stock_phrases": share(lambda f: f["stock_phrases"] > 0),
        "cta_kinds": {k: round(100.0 * v / n, 1) for k, v in sorted(kinds.items(), key=lambda kv: -kv[1])},
    }


def _get(obj: Any, key: str) -> str:
    value = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
    return (value or "").strip() if isinstance(value, str) else ""


def tokens_for(prospect: Any) -> list[str]:
    """Company and contact tokens for ONE prospect (its own name, domain label and contact first name), from a
    prospect model or a raw prospects row."""
    out: list[str] = []
    if prospect is None:
        return out
    name, domain, contact = _get(prospect, "name"), _get(prospect, "research_domain"), _get(prospect, "contact_name")
    if name:
        out.append(name.lower())
        first = re.sub(r"[^a-z0-9 ]", "", name.lower()).split()
        if first and len(first[0]) >= 4:
            out.append(first[0])
    if domain:
        out.append(domain.split(".")[0].lower())
    if contact:
        out.append(contact.split()[0].lower())
    return [t for t in dict.fromkeys(out) if len(t) >= 3]
