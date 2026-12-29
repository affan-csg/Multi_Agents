"""Automatic quality checks for an outreach draft. Deterministic: never calls a model, never touches the network.

``evaluate`` reads a subject and body (and, when known, the company's fact sheet, the positioning guide and the
other drafts of the same campaign) and returns a ``QualityReport``: a list of coded issues, each an ``error``
(an unsupported or banned claim, a broken format -- worth an automatic repair) or a ``warning`` (worth a person's
attention). The checks:

* **format** -- subject present, one line, short; no markdown, leftover ``SUBJECT:``/``BODY:`` or placeholder;
  body length; the signature exactly once and last; a greeting that names the contact;
* **personalization** -- not the generic template, specific to this company (reuses ``draft_review.check``),
  and tied to at least one recorded fact or real open role (``missing_context``);
* **unsupported claims** -- every number, amount, percentage or year must come from the fact sheet or the
  confirmed positioning claims; named technologies and role titles must be in the sheet; banned claims
  (guarantees, past results, placement counts, client names, years in business, speed, vetting, savings), CSG
  services that are not confirmed, "not hiring" wording the research does not support, and fact/claim ids the
  sheet does not hold are errors;
* **language** -- internal jargon (Tier A, ICP, score ...) is an error; stock phrases are a warning;
* **repetition inside the email** -- a sentence said twice, more than one ask;
* **repetition across the campaign** (``siblings``) -- the same wording, opening, subject or closing ask as other
  drafts of the campaign, measured after names, greeting, signature and the confirmed CSG description are masked
  out, so only genuinely copied wording counts.

A report is information. It never approves, promotes, blocks or sends anything: an item with a failed check
stays exactly as approvable as one without (a person decides). The report is kept as a ``draft_checked`` event
beside the item and read back for the board.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Optional

from . import db, draft_review, positioning as positioning_mod, recipients
from .config import Config
from . import context as context_mod
from .context import FactSheet, technologies_in
from .models import ImportedProspect, OutreachEvent

QUALITY_EVENT = "draft_checked"
ERROR, WARNING = "error", "warning"

DEFAULTS: dict[str, Any] = {
    "max_subject_chars": 60,
    "min_body_words": 40,
    "max_body_words": 150,
    "max_sentence_asks": 2,
    # repetition across a campaign
    "ngram": 5,
    "body_overlap": 0.30,            # share of this email's 5-grams (after masking) that another email also has
    "opening_similarity": 0.75,
    "subject_similarity": 0.90,
    "subject_repeat_min": 2,         # this many other drafts must share the subject before it counts
    "cta_repeat_min": 3,             # ... and this many the closing ask
    "max_siblings": 200,
    "repair_attempts": 2,            # extra model calls (each told exactly what was wrong) after a first draft that fails
}

# What a person reads for each code. ``detail`` (the offending words) is appended by the report.
MESSAGES: dict[str, str] = {
    "missing_subject": "The subject line is missing or too short.",
    "subject_multiline": "The subject spans more than one line.",
    "subject_too_long": "The subject is longer than the recommended length.",
    "leftover_label": "A leftover SUBJECT: or BODY: label is in the text.",
    "placeholder": "An unfilled placeholder is in the text.",
    "markdown": "Markdown formatting is in a plain-text email.",
    "list_formatting": "The email uses a bulleted or numbered list.",
    "missing_body": "The message is empty or too short to be a real email.",
    "too_short": "The message is shorter than the recommended length.",
    "too_long": "The message is longer than the recommended length.",
    "signature_missing": "The signature block is missing.",
    "signature_repeated": "The signature appears more than once.",
    "signature_not_last": "Text follows the signature block.",
    "greeting_missing": "The email does not open with a greeting.",
    "greeting_mismatch": "The greeting does not use the contact's first name.",
    "generic_template": "The message is still the generic template with the company's name filled in.",
    "weak_personalization": "The message says little that is specific to this company.",
    "missing_context": "The message mentions neither a recorded fact nor an open role of this company.",
    "unsupported_number": "A number, amount, percentage or year is not in the company's research.",
    "unsupported_technology": "A technology is named that the company's research does not mention.",
    "unsupported_role": "A job title is mentioned that is not one of the company's recorded roles.",
    "unsupported_hiring_claim": "The email says the company is not hiring, which the research does not show.",
    "irrelevant_role": "The email is about hiring CSG does not do (a role outside technology hiring).",
    "banned_claim": "The email makes a claim CSG has not approved.",
    "unconfirmed_service": "The email describes a CSG service that is not confirmed in the positioning guide.",
    "unknown_fact_id": "The draft cites a fact that is not in the company's fact sheet.",
    "unconfirmed_claim_id": "The draft cites a CSG claim that is not confirmed.",
    "internal_jargon": "Internal wording (such as Tier A, ICP or score) is in an email to a prospect.",
    "generic_language": "Stock phrases make the email read like a template.",
    "generic_speculation": "The email claims hiring is hard or slow, which nothing about this company shows.",
    "internal_repetition": "A sentence is repeated inside the email.",
    "multiple_asks": "The email makes more than one ask.",
    "repetitive_body": "The wording closely matches another draft in this campaign.",
    "repetitive_opening": "The opening sentence closely matches another draft in this campaign.",
    "repetitive_subject": "The subject line matches other drafts in this campaign.",
    "repetitive_cta": "The closing ask matches several other drafts in this campaign.",
    "example_copied": "The draft repeats a name or wording from another company's example email.",
    "positioning_unavailable": "The CSG positioning guide could not be loaded, so no claim about CSG is confirmed and this "
                               "check cannot tell an approved claim from an unapproved one.",
}
CATEGORY: dict[str, str] = {
    **{c: "format" for c in ("missing_subject", "subject_multiline", "subject_too_long", "leftover_label",
                             "placeholder", "markdown", "list_formatting", "missing_body", "too_short", "too_long",
                             "signature_missing", "signature_repeated", "signature_not_last", "greeting_missing",
                             "greeting_mismatch")},
    **{c: "personalization" for c in ("generic_template", "weak_personalization", "missing_context",
                                      "irrelevant_role")},
    **{c: "claims" for c in ("unsupported_number", "unsupported_technology", "unsupported_role",
                             "unsupported_hiring_claim", "banned_claim", "unconfirmed_service", "unknown_fact_id",
                             "unconfirmed_claim_id", "example_copied")},
    **{c: "language" for c in ("internal_jargon", "generic_language", "generic_speculation", "internal_repetition",
                              "multiple_asks")},
    **{c: "repetition" for c in ("repetitive_body", "repetitive_opening", "repetitive_subject", "repetitive_cta")},
    "positioning_unavailable": "configuration",
}
REPETITION_CODES = frozenset(c for c, k in CATEGORY.items() if k == "repetition")

#: Warnings a person should never have to read past when they are the whole point of the email: it says little that is
#: specific to this company, it opens or closes with stock wording, or it never touches the company's own facts. They do
#: not claim anything false, so they are not errors, but a draft that still has one after its retries is NOT ready.
IMPROVABLE = frozenset({"weak_personalization", "generic_language", "generic_speculation", "missing_context"})


def is_unresolved(severity: Optional[str], code: Optional[str]) -> bool:
    """Whether one recorded issue means "this draft is not ready": any error, repeated wording, or an improvable
    warning (see ``IMPROVABLE``). One rule for a fresh report and for a stored result alike."""
    return severity == "error" or code in REPETITION_CODES or code in IMPROVABLE


def unresolved_in(issues: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The unresolved issues of a STORED result (``issues`` as ``QualityReport.as_dict`` wrote them)."""
    return [i for i in issues or [] if is_unresolved(i.get("severity"), i.get("code"))]


@dataclass(frozen=True)
class Issue:
    code: str
    severity: str
    detail: str = ""

    @property
    def message(self) -> str:
        return MESSAGES.get(self.code, self.code)

    @property
    def category(self) -> str:
        return CATEGORY.get(self.code, "other")

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "severity": self.severity, "message": self.message,
                "category": self.category, **({"detail": self.detail} if self.detail else {})}


@dataclass(frozen=True)
class Sibling:
    """Another draft of the same campaign, as far as comparing wording needs it."""
    label: str                      # the company it is written to
    subject: str
    body: str
    item_id: Optional[str] = None


@dataclass
class QualityReport:
    issues: list[Issue] = field(default_factory=list)
    similar_to: list[dict[str, Any]] = field(default_factory=list)

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == ERROR]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == WARNING]

    @property
    def ok(self) -> bool:
        return not self.issues

    @property
    def repetition(self) -> list[Issue]:
        return [i for i in self.issues if i.code in REPETITION_CODES]

    @property
    def score(self) -> int:
        """Lower is better: what a repair attempt must beat to be kept."""
        return 10 * len(self.errors) + 3 * len(self.repetition) + len(self.warnings)

    def codes(self) -> list[str]:
        return [i.code for i in self.issues]

    def has(self, code: str) -> bool:
        return any(i.code == code for i in self.issues)

    def needs_repair(self) -> bool:
        return bool(self.errors or self.repetition)

    def unresolved(self) -> list[Issue]:
        """What keeps this draft from being ready: errors, repeated wording, weak or generic writing."""
        return [i for i in self.issues if is_unresolved(i.severity, i.code)]

    def needs_improvement(self) -> bool:
        """Worth another attempt: ``needs_repair`` plus the improvable warnings (``IMPROVABLE``)."""
        return bool(self.unresolved())

    def improvement_feedback(self) -> list[str]:
        """``feedback`` plus a line for each improvable warning, for the next attempt's prompt."""
        lines = self.feedback()
        for i in self.issues:
            if i.code in IMPROVABLE and not i.severity == ERROR:
                lines.append(f"{i.message}" + (f" ({i.detail})" if i.detail else ""))
        return lines

    def feedback(self) -> list[str]:
        """The problems as one line each, for a repair prompt."""
        return [f"{i.message}" + (f" ({i.detail})" if i.detail else "") for i in self.issues
                if i.severity == ERROR or i.code in REPETITION_CODES]

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "errors": len(self.errors), "warnings": len(self.warnings),
                "issues": [i.as_dict() for i in self.issues], "similar_to": list(self.similar_to)}


def settings(cfg: Optional[Config]) -> dict[str, Any]:
    """Thresholds: the built-in defaults, overridden by ``personalization.quality`` in outreach.yaml."""
    out = dict(DEFAULTS)
    try:
        custom = ((cfg.personalization or {}).get("quality") or {}) if cfg is not None else {}
    except Exception:
        custom = {}
    for key, value in custom.items():
        if key in out and isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = type(DEFAULTS[key])(value)
    return out


# --- text helpers -----------------------------------------------------------------------------------

_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’+#&.-]*")
_GREETING = re.compile(r"^\s*(?:hi|hello|hey|dear|good (?:morning|afternoon|evening))\b[ ,]*([^\n,!:]*)", re.IGNORECASE)
_CLOSING = re.compile(r"^\s*(?:best(?: regards)?|regards|kind regards|sincerely|thanks|thank you|cheers|warm regards|"
                      r"best wishes|many thanks)[,!.]?\s*$", re.IGNORECASE)
_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_LABEL = re.compile(r"^\s*[*_`#>\s]*(?:SUBJECT|BODY)\s*[*_`]*\s*:", re.IGNORECASE | re.MULTILINE)
_MD_STRONG = re.compile(r"\*\*[^*\n]+\*\*|__[^_\n]+__|^\s{0,3}#{1,6}\s+\S|```|\[[^\]\n]+\]\([^)\n]+\)", re.MULTILINE)
_MD_LIST = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.)])\s+\S", re.MULTILINE)
_MD_SUBJECT = re.compile(r"[*_`#]|^\s*[-•>]")

_NUMBER = re.compile(
    r"(?<![A-Za-z0-9])(?:US)?\$?\s?\d[\d,]*(?:\.\d+)?\s?(?:%|percent\b|k\b|m\b|bn\b|million\b|billion\b|x\b)?(?![A-Za-z0-9])",
    re.IGNORECASE)
_DURATION_AFTER = re.compile(r"^\s*[- ]?(?:minutes?|mins?|min)\b", re.IGNORECASE)
# "2 years", "6 months", "3 weeks", "108 days" right after a number: a span of time, checked against how long the
# company's roles have been open (``_age_spans``) instead of being waved through as a lone digit.
_UNIT_AFTER = re.compile(r"^\s*[- ]?(years?|months?|weeks?|days?)\b", re.IGNORECASE)
_HIRING_NEGATION = re.compile(
    r"\b(?:aren'?t|are not|isn'?t|is not|not currently|no longer|not actively|stopped)\s+(?:currently\s+|actively\s+)?"
    r"(?:hiring|recruiting)\b|\bno (?:open|current|active) (?:roles|positions|openings|jobs|requisitions)\b|"
    r"\b(?:don'?t|do not|doesn'?t|does not) (?:currently )?have (?:any )?(?:open|active)\b|"
    r"\bwithout (?:any )?(?:open|active) (?:roles|positions|openings)\b|\bnot hiring\b",
    re.IGNORECASE)
_JARGON = re.compile(
    r"\b(?:ICP|Tier\s?[A-D]|fit score|lead score|prospect score|qualification|qualified (?:lead|prospect)|"
    r"scored (?:highly|as)|ranked (?:A|B)\b|research agent|outreach agent|needs[_ ]review|manual review|job sources?)\b",
    re.IGNORECASE)
_STOCK = (
    "hope this finds you well", "hope this email finds you", "hope this message finds you", "hope this note finds you",
    "hope you're doing well", "hope you are doing well", "hope you're well", "hope you are well",
    "touch base", "touching base", "circle back", "circling back", "best-in-class", "best in class", "world-class",
    "world class", "top talent", "top-tier talent", "cutting-edge", "cutting edge", "state-of-the-art", "game-changer",
    "game changer", "synergy", "synergies", "one-size-fits-all", "in today's fast-paced", "fast-paced world",
    "unlock the", "revolutioni", "take your business to the next level", "i came across your company",
    "i hope you don't mind", "pick your brain", "low-hanging fruit", "move the needle", "at the end of the day",
    "leverage our",
    # Filler that tells the reader what they already know.
    "your company operates as", "named in your job posting", "named in your current job posting",
)
# The stock way to open a cold email, whatever the person or tense ("I'm reaching out", "we are reaching out", "just
# wanted to reach out", "I'd love to reach out", "writing to introduce myself"). Matched on text normalised by
# ``_plain`` so typographic apostrophes and extra spaces cannot hide it. A plain closing such as "feel free to reach
# out" or "thanks for reaching out" is NOT matched: only the announcement of the email itself is.
_STOCK_OPENERS = (
    re.compile(r"(?<!for )(?<!by )\breaching out\b"),
    re.compile(r"\b(?:wanted|want|would like|'d like|'d love|would love|love|like) to reach out\b"),
    re.compile(r"\b(?:i|we)(?: am|'m|'re| are)? (?:just )?writing to (?:introduce|let you know|connect|share)\b"),
    re.compile(r"\b(?:i|we) (?:just )?wanted to (?:introduce|touch base|connect|follow up|say hi|check in)\b"),
    # A truism about hiring in general, true of any company: "X searches often require ...".
    re.compile(r"\b(?:searches|roles|hires|positions|teams) (?:often|typically|usually|generally|frequently) "
               r"(?:require|need|call for|take|demand|involve)\b"),
    re.compile(r"\bnot actively (?:reviewing|looking|applying|searching)\b|\bpassive candidates\b"),
)
# Hiring for a function CSG does not recruit for, however the opening is worded.
_NON_TECH_HIRING = re.compile(
    r"\b(?:sales|marketing|business development|customer (?:success|support))\s+"
    r"(?:roles?|hires?|hiring|search(?:es)?|positions?|openings?|recruiting|recruitment)\b"
    r"|\baccount executives?\b|\bsales (?:development )?representatives?\b", re.IGNORECASE)


def _plain(text: str) -> str:
    """Lower-cased text with typographic quotes and dashes made plain and runs of space collapsed, so a phrase is the
    same phrase however an editor or a phone typed it."""
    t = (text or "").lower()
    t = t.replace("\u2019", "'").replace("\u2018", "'").replace("\u02bc", "'").replace("\u201c", '"').replace("\u201d", '"')
    t = t.replace("\u2010", "-").replace("\u2011", "-").replace("\u2013", "-").replace("\u2014", "-")
    return re.sub(r"\s+", " ", t)


# A claim about how hiring goes that nothing in the company's research says: true of anyone, or of no one.
_SPECULATION = tuple(re.compile(p) for p in (
    r"\b(?:finding|hiring|sourcing|recruiting|filling|attracting|securing|landing)\b[^.]{0,120}?\b(?:can|often|may|might|"
    r"tends? to|usually|typically|is|are)\b[^.]{0,40}?\b(?:time[- ]consuming|challenging|difficult|hard|competitive|slow|"
    r"(?:require|take|demand|involve)s? [^.]{0,40}?(?:time|effort|resources))\b",
    r"\b(?:can|often|may|might|usually|typically) (?:require|take|demand)s? (?:significant|considerable|substantial|a lot of|"
    r"real) (?:sourcing |recruiting )?(?:time|effort|resources)\b",
    r"\b(?:hard|difficult|challenging|slow|tough)(?:er)? to (?:find|hire|fill|source|land|recruit)\b",
    r"\b(?:competitive|tight) (?:talent |hiring |job |labor |labour )?market\b",
    r"\bas (?:you|your team|teams|companies) (?:scales?|grows?|expands?)\b",
    r"\b(?:teams|companies) (?:often|typically|usually|generally|frequently) (?:find|face|struggle|need)\b",
    r"\b(?:usually|often|typically) (?:runs? ahead of|outpaces?) [^.]{0,30}?(?:recruiting|hiring)\b",
))


def speculation(text: str) -> list[str]:
    """Sentences' worth of unsupported generalities about hiring in ``text``."""
    plain = _plain(text)
    found = (m.group(0).strip() for p in _SPECULATION if (m := p.search(plain)))
    return list(dict.fromkeys(found))


def stock_phrases(text: str) -> list[str]:
    """The stock or template phrases in ``text`` (each once, in the order they appear)."""
    plain = _plain(text)
    hits: list[tuple[int, str]] = []
    for phrase in _STOCK:
        at = plain.find(phrase)
        if at >= 0:
            hits.append((at, phrase))
    for pattern in _STOCK_OPENERS:
        m = pattern.search(plain)
        if m:
            hits.append((m.start(), m.group(0).strip().lstrip("'")))
    seen: set[str] = set()
    out: list[str] = []
    for _, phrase in sorted(hits):
        if phrase not in seen:
            seen.add(phrase)
            out.append(phrase)
    return out


_ASK = re.compile(
    r"\b(?:would you|could we|can we|could you|can you|are you open|open to|worth a|happy to|let me know|reply|"
    r"schedule|book a|jump on|hop on|set up a|interested in|do you have|who (?:owns|handles|should))\b", re.IGNORECASE)
_ROLE_PHRASE = re.compile(
    r"\b((?:[A-Z][A-Za-z0-9+#./&-]*\s+){1,4}(?:Engineers?|Developers?|Architects?|Scientists?|Analysts?|"
    r"Administrators?|Managers?|Designers?|Recruiters?|Specialists?|Consultants?|Leads?|Directors?))\b")
_ROLE_SKIP = frozenset({"your", "our", "the", "a", "an", "and", "of", "for", "to", "in", "on", "with", "senior", "sr",
                        "staff", "principal", "lead", "junior", "jr", "these", "those", "this", "that", "their",
                        "hiring", "technical", "engineering", "software", "product", "data"})


def _words(text: str) -> list[str]:
    return [w.lower().strip(".'’-") for w in _WORD.findall(text or "")]


_NUMBER_PARTS = re.compile(
    r"(?:us)?\$?\s?(\d[\d,]*(?:\.\d+)?)\s?(%|percent|k|m|bn|million|billion|x)?", re.IGNORECASE)
_NUMBER_SCALE = {"k": 1_000, "m": 1_000_000, "million": 1_000_000, "bn": 1_000_000_000, "billion": 1_000_000_000}


def _norm_number(token: str) -> str:
    """The exact quantity a number token states, so equal quantities compare equal and nothing else does:
    "1,200" = "1200", "$50M" = "50 million" = "50,000,000", "30%" = "30 percent". "50" is NOT "500", "50%" or
    "50k" -- a number is supported only by the same number, never by a longer one that happens to contain it."""
    m = _NUMBER_PARTS.fullmatch(token.strip().rstrip(",").strip())
    if not m:
        return re.sub(r"[^0-9.%a-z]", "", token.lower())
    try:
        value = Decimal(m.group(1).replace(",", ""))
    except InvalidOperation:
        return re.sub(r"[^0-9.%a-z]", "", token.lower())
    unit = (m.group(2) or "").lower()
    if unit in _NUMBER_SCALE:
        value *= _NUMBER_SCALE[unit]
        unit = ""
    elif unit in ("%", "percent"):
        unit = "%"
    text = format(value.normalize(), "f")
    return text + unit


norm_number = _norm_number


def _age_spans(sheet: Optional[FactSheet]) -> set[tuple[int, str]]:
    """The (number, unit) spans the company's recorded roles support: how long each has been open, in days and --
    rounded either way -- in the larger units ("open about 730 days" supports "2 years" and "24 months")."""
    out: set[tuple[int, str]] = set()
    for role in (sheet.roles if sheet is not None else []):
        days = role.age_days
        if not days:
            continue
        out.add((days, "day"))
        for unit, size in (("week", 7), ("month", 30.4), ("year", 365)):
            if days >= size:
                value = days / size
                out |= {(int(value), unit), (int(round(value)), unit)}
    return out


def split_email(body: str, signature: str) -> tuple[str, str, str]:
    """(greeting line, message core, closing+signature) of an email. The core is what the person actually
    wrote about the company: no greeting, no "Best,", no signature."""
    lines = (body or "").replace("\r\n", "\n").split("\n")
    sig_lines = [ln.strip() for ln in (signature or "").splitlines() if ln.strip()]
    greeting = ""
    start = 0
    for idx, ln in enumerate(lines):
        if ln.strip():
            if _GREETING.match(ln) and len(ln.split()) <= 8:
                greeting, start = ln.strip(), idx + 1
            break
    end = len(lines)
    if sig_lines:
        for idx in range(len(lines) - 1, -1, -1):
            if lines[idx].strip() == sig_lines[0]:
                end = idx
                break
    while end > start and (not lines[end - 1].strip() or _CLOSING.match(lines[end - 1])):
        end -= 1
    core = "\n".join(lines[start:end]).strip()
    return greeting, core, "\n".join(lines[end:]).strip()


def _sentences(text: str) -> list[str]:
    flat = re.sub(r"\s+", " ", text or "").strip()
    return [s.strip() for s in _SENTENCE.split(flat) if s.strip()]


def _signature(cfg: Optional[Config]) -> str:
    from . import personalize
    try:
        return personalize._sender_signature(cfg) if cfg is not None else personalize._DEFAULT_SENDER_SIGNATURE
    except Exception:
        return personalize._DEFAULT_SENDER_SIGNATURE


def _count_block(body: str, signature: str) -> int:
    norm = lambda s: re.sub(r"\s+", " ", s).strip()  # noqa: E731
    sig = norm(signature)
    return norm(body).count(sig) if sig else 0


# --- evaluation -------------------------------------------------------------------------------------

def evaluate(
    cfg: Optional[Config], prospect: Optional[ImportedProspect], subject: Optional[str], body: Optional[str], *,
    sheet: Optional[FactSheet] = None, guide: Optional[positioning_mod.Positioning] = None,
    siblings: Iterable[Sibling] = (), facts_used: Optional[Iterable[str]] = None,
    csg_claims: Optional[Iterable[str]] = None, is_template: bool = False,
) -> QualityReport:
    """Check a draft. ``is_template`` is the static fallback: only its format is judged (the generic wording is
    already reported as ``generic_draft``). Never raises for odd text."""
    opts = settings(cfg)
    guide = guide if guide is not None else positioning_mod.load_or_empty()
    subject_text, body_text = (subject or "").strip(), (body or "").strip()
    signature = _signature(cfg)
    issues: list[Issue] = []

    def add(code: str, severity: str, detail: str = "") -> None:
        if not any(i.code == code and i.detail == detail for i in issues):
            issues.append(Issue(code, severity, detail))

    # -- configuration: a guide that failed to load confirms nothing -- visible on every draft, never silent
    if guide.error:
        add("positioning_unavailable", WARNING, guide.error[:160])

    # -- subject
    if len(_words(subject_text)) < 2:
        add("missing_subject", ERROR)
    if "\n" in subject_text or "\r" in subject_text:
        add("subject_multiline", ERROR)
    if len(subject_text) > int(opts["max_subject_chars"]):
        add("subject_too_long", WARNING, f"{len(subject_text)} characters")
    if _MD_SUBJECT.search(subject_text):
        add("markdown", ERROR, "in the subject")

    # -- labels, placeholders, markdown
    if _LABEL.search(subject_text) or _LABEL.search(body_text):
        add("leftover_label", ERROR)
    for text in (subject_text, body_text):
        m = draft_review._PLACEHOLDER.search(text)
        if m and not re.match(r"\s*(?:SUBJECT|BODY)\s*:", m.group(0), re.IGNORECASE):
            add("placeholder", ERROR, m.group(0).strip()[:40])
    if _MD_STRONG.search(body_text):
        add("markdown", ERROR, "in the message")
    elif _MD_LIST.search(body_text):
        add("list_formatting", WARNING)

    # -- body: length, signature, greeting
    greeting, core, _tail = split_email(body_text, signature)
    n_words = len(_words(core))
    if n_words < 8:
        add("missing_body", ERROR)
    elif n_words < int(opts["min_body_words"]):
        add("too_short", WARNING, f"{n_words} words")
    elif n_words > int(opts["max_body_words"]):
        add("too_long", ERROR if n_words > 1.5 * int(opts["max_body_words"]) else WARNING, f"{n_words} words")
    seen = _count_block(body_text, signature)
    if seen == 0:
        add("signature_missing", ERROR)
    elif seen > 1:
        add("signature_repeated", ERROR)
    else:
        after = body_text.rstrip().split(signature.strip().splitlines()[-1].strip())[-1] if signature.strip() else ""
        if after.strip():
            add("signature_not_last", ERROR)
    contact_first = (sheet.contact_first_name if sheet is not None else "") or ""
    if not greeting:
        add("greeting_missing", WARNING)
    elif contact_first:
        m = _GREETING.match(greeting)
        named = (m.group(1).strip() if m else "").split(" ")[0].strip(",.!") if m else ""
        if named and named.lower() not in {contact_first.lower(), "there", "team"}:
            add("greeting_mismatch", ERROR, f"greeting says {named}, the contact is {contact_first}")

    # -- personalization (never for the template: that is already "generic_draft")
    if not is_template and prospect is not None:
        verdict = draft_review.check(cfg, prospect, subject_text, body_text) if cfg is not None else None
        if verdict is not None and "generic_template" in verdict.problems:
            add("generic_template", ERROR)
        elif sheet is not None and sheet.has_substance:
            # Specific = states at least two things from THIS company's fact sheet (its roles, locations, technologies,
            # what it does) beyond its name and the words every staffing email shares.
            if len(_specifics(prospect, sheet, core)) < draft_review.MIN_SPECIFIC_TERMS:
                add("weak_personalization", WARNING)
            if (sheet.facts or sheet.roles) and not _references_sheet(sheet, core):
                add("missing_context", WARNING)
        elif verdict is not None and "no_company_specifics" in verdict.problems:
            add("weak_personalization", WARNING)

    # -- unsupported claims
    support = (sheet.support_text() if sheet is not None else "") + "\n" + guide.confirmed_text()
    full_text = f"{subject_text}\n{core}"
    if sheet is not None and not is_template:
        supported_numbers = {_norm_number(m.group(0)) for m in _NUMBER.finditer(support)}
        age_spans = _age_spans(sheet)
        for m in _NUMBER.finditer(full_text):
            raw = m.group(0).strip()
            after = full_text[m.end():m.end() + 12]
            if _DURATION_AFTER.match(after) or re.match(r"^[- ]?(?:minute|min)\b", after, re.IGNORECASE):
                continue                                   # a call length ("15-minute call") is a request, not a claim
            span = _UNIT_AFTER.match(after)
            if span and re.fullmatch(r"\d{1,4}", raw):
                unit = span.group(1).lower().rstrip("s")
                if (int(raw), unit) in age_spans:
                    continue                               # how long a recorded role has been open ("open for 2 years")
                if re.fullmatch(r"\d", raw):
                    # A lone digit with a unit is a span of time, not "a digit that counts nothing": unless the
                    # research states that span, it is a claim like any other number.
                    stated = re.search(r"(?<![\w.])" + raw + r"\s*[- ]?" + unit + r"s?\b", support, re.IGNORECASE)
                    if not stated:
                        add("unsupported_number", ERROR, f"{raw} {unit}" + ("" if raw == "1" else "s"))
                    continue
            if re.fullmatch(r"\d", raw) and not re.search(r"\b" + raw + r"\s+(?:open\s+)?(?:roles?|positions?|openings?)",
                                                          full_text, re.IGNORECASE):
                continue                                   # a lone digit that counts nothing ("1:1")
            norm = _norm_number(raw)
            if norm and norm not in supported_numbers:       # exact quantity only; no substring ("50" is not "500")
                add("unsupported_number", ERROR, raw)
        sheet_tech = {t.lower() for t in technologies_in(support)}
        for tech in technologies_in(full_text):
            if tech.lower() not in sheet_tech:
                add("unsupported_technology", ERROR, tech)
        support_words = set(_words(support))
        for m in _ROLE_PHRASE.finditer(core):
            content = [w for w in _words(m.group(1)) if w not in _ROLE_SKIP and len(w) > 2]
            content = [w for w in content if not re.fullmatch(r"engineers?|developers?|architects?|scientists?|analysts?|"
                                                              r"administrators?|managers?|designers?|recruiters?|"
                                                              r"specialists?|consultants?|leads?|directors?", w)]
            if content and not all(w in support_words or w.rstrip("s") in support_words for w in content):
                add("unsupported_role", WARNING, m.group(1))
        if _HIRING_NEGATION.search(core) and (sheet.roles or sheet.other_openings or sheet.hiring_signal != "confirmed"):
            add("unsupported_hiring_claim", ERROR)

    if prospect is not None:
        about = _plain(full_text)
        allowed_titles = " ".join(r.title.lower() for r in sheet.roles) if sheet is not None else ""
        for title in context_mod.irrelevant_titles(prospect):
            if title in about:
                add("irrelevant_role", ERROR, title)
        for m in _NON_TECH_HIRING.finditer(full_text):
            if m.group(0).lower() not in allowed_titles:
                add("irrelevant_role", ERROR, m.group(0).lower())

    for rule, matched in guide.never_claimed(full_text):
        add("banned_claim", ERROR, f'"{matched}" -- {rule.reason}')
    for claim in guide.mentioned_unconfirmed(full_text, supported_by=sheet.support_text() if sheet is not None else ""):
        add("unconfirmed_service", ERROR, claim.text)
    if facts_used is not None and sheet is not None:
        unknown = [f for f in facts_used if f not in set(sheet.fact_ids)]
        if unknown:
            add("unknown_fact_id", ERROR, ", ".join(sorted(map(str, unknown)))[:80])
    if csg_claims is not None:
        bad = [c for c in csg_claims if c not in {x.id for x in guide.confirmed()}]
        if bad:
            add("unconfirmed_claim_id", ERROR, ", ".join(sorted(map(str, bad)))[:80])

    # -- language
    if _JARGON.search(full_text):
        add("internal_jargon", ERROR, _JARGON.search(full_text).group(0))
    stock = stock_phrases(full_text)
    if stock:
        add("generic_language", WARNING, "; ".join(stock[:4]))
    if not is_template:
        claims = speculation(core)
        if claims:
            add("generic_speculation", WARNING, "; ".join(claims[:2])[:160])
    sents = [re.sub(r"\W+", " ", s).strip().lower() for s in _sentences(core)]
    long_sents = [s for s in sents if len(s.split()) >= 4]
    if len(long_sents) != len(set(long_sents)):
        add("internal_repetition", WARNING)
    if sum(1 for s in _sentences(core) if _ASK.search(s)) > int(opts["max_sentence_asks"]):
        add("multiple_asks", WARNING)

    report = QualityReport(issues)
    _repetition(report, cfg, prospect, sheet, guide, subject_text, core, list(siblings), opts)
    return report


def _specifics(prospect: ImportedProspect, sheet: FactSheet, core: str) -> set[str]:
    """Stems of what the message states that the company's fact sheet records, minus its name and the words every
    staffing pitch shares (and minus what the generic template already says)."""
    from . import personalize
    baseline = personalize._fallback_template(prospect, _signature(None))
    names = {draft_review._stem(n) for n in draft_review._name_words(prospect)}
    known = draft_review._terms(sheet.support_text()) - draft_review._terms(baseline.body) - names
    return draft_review._terms(core) & known


def _references_sheet(sheet: FactSheet, core: str) -> bool:
    """True when the message names an open role or states something the sheet records."""
    text = (core or "").lower()
    words = set(_words(core))
    for role in sheet.roles:
        key = [w for w in _words(role.title) if w not in _ROLE_SKIP and len(w) > 2]
        if key and all(w in words or w.rstrip("s") in words for w in key):
            return True
        if role.title and role.title.lower() in text:
            return True
    name_words = set(_words(sheet.company)) | set(_words(sheet.domain.replace(".", " ")))
    sheet_terms = {draft_review._stem(w) for w in _words(" ".join(f.text for f in sheet.facts))
                   if len(w) >= 4 and w not in draft_review._COMMON and w not in name_words}
    mine = {draft_review._stem(w) for w in words if len(w) >= 4 and w not in draft_review._COMMON and w not in name_words}
    return bool(sheet_terms & mine)


# --- repetition across a campaign -------------------------------------------------------------------

def _is_approved_sentence(sentence: str, allowed: list[str]) -> bool:
    """True when ``sentence`` is (a light paraphrase of) a confirmed CSG claim: the approved description every email may
    share, which is not repeated wording."""
    mine = _words(re.sub(r"\([^)]*\)", " ", sentence))
    if len(mine) < 4:
        return False
    for phrase in allowed:
        theirs = _words(re.sub(r"\([^)]*\)", " ", phrase))
        if theirs and difflib.SequenceMatcher(None, mine, theirs, autojunk=False).ratio() >= 0.6:
            return True
    return False


def _mask(text: str, names: set[str], allowed: list[str]) -> list[str]:
    """Words of ``text`` with company/contact names replaced and the approved CSG description left out, so what is
    left is the wording the author actually chose."""
    out: list[str] = []
    for sentence in _sentences(text):
        if _is_approved_sentence(sentence, allowed):
            continue
        out.extend("NAME" if w in names else w for w in _words(sentence))
    return out


def _names(prospect: Optional[ImportedProspect], sheet: Optional[FactSheet], extra: str = "") -> set[str]:
    out: set[str] = set()
    values = [extra]
    if prospect is not None:
        values += [prospect.name, prospect.research_domain, prospect.contact_name]
    if sheet is not None:
        values += [sheet.company, sheet.domain, sheet.contact_first_name]
    for v in values:
        out |= {w for w in _words(v or "") if len(w) > 1}
        out |= {w for w in re.split(r"[.\-_\s]+", (v or "").lower()) if len(w) > 1}
    return out - {"the", "and", "inc", "llc", "com", "co", "corp", "group", "labs", "ai", "io", "net", "org"}


def _grams(words: list[str], n: int) -> set[tuple[str, ...]]:
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)} if len(words) >= n else set()


def _opening(core: str) -> str:
    sents = _sentences(core)
    return sents[0] if sents else ""


def _closing_ask(core: str) -> str:
    sents = _sentences(core)
    for s in reversed(sents):
        if "?" in s or _ASK.search(s):
            return s
    return ""


def _repetition(report: QualityReport, cfg: Optional[Config], prospect: Optional[ImportedProspect],
                sheet: Optional[FactSheet], guide: positioning_mod.Positioning, subject: str, core: str,
                siblings: list[Sibling], opts: dict[str, Any]) -> None:
    if not siblings or not core:
        return
    sig = _signature(cfg)
    allowed = [c.text for c in guide.confirmed()]
    mine_names = _names(prospect, sheet)
    n = int(opts["ngram"])
    body_hits, open_hits, subject_hits, cta_hits = [], [], [], []
    for sib in siblings[: int(opts["max_siblings"])]:
        _g, sib_core, _t = split_email(sib.body, sig)
        if not sib_core:
            continue
        names = mine_names | _names(None, None, sib.label)
        mine_m, sib_m = _mask(core, names, allowed), _mask(sib_core, names, allowed)
        a, b = _grams(mine_m, n), _grams(sib_m, n)
        if a and b:
            overlap = len(a & b) / min(len(a), len(b))
            if overlap >= float(opts["body_overlap"]):
                body_hits.append((sib.label, overlap))
        o1 = " ".join(_mask(_opening(core), names, allowed))
        o2 = " ".join(_mask(_opening(sib_core), names, allowed))
        if len(o1.split()) >= 6 and len(o2.split()) >= 6:
            ratio = difflib.SequenceMatcher(None, o1.split(), o2.split(), autojunk=False).ratio()
            if ratio >= float(opts["opening_similarity"]):
                open_hits.append((sib.label, ratio))
        s1, s2 = " ".join(_mask(subject, names, allowed)), " ".join(_mask(sib.subject, names, allowed))
        if s1 and s2 and difflib.SequenceMatcher(None, s1, s2, autojunk=False).ratio() >= float(opts["subject_similarity"]):
            subject_hits.append((sib.label, 1.0))
        c1, c2 = " ".join(_mask(_closing_ask(core), names, allowed)), " ".join(_mask(_closing_ask(sib_core), names, allowed))
        if len(c1.split()) >= 4 and c1 == c2:
            cta_hits.append((sib.label, 1.0))

    def similar(kind: str, hits: list[tuple[str, float]]) -> None:
        for label, value in hits[:3]:
            report.similar_to.append({"company": label, "kind": kind, "similarity": round(value, 2)})

    if body_hits:
        top = max(body_hits, key=lambda h: h[1])
        report.issues.append(Issue("repetitive_body", WARNING, f"{round(top[1] * 100)}% of its wording also appears in the email to {top[0]}"))
        similar("body", sorted(body_hits, key=lambda h: -h[1]))
    if open_hits:
        top = max(open_hits, key=lambda h: h[1])
        report.issues.append(Issue("repetitive_opening", WARNING, f"the opening matches the email to {top[0]}"))
        similar("opening", sorted(open_hits, key=lambda h: -h[1]))
    if len(subject_hits) >= int(opts["subject_repeat_min"]):
        report.issues.append(Issue("repetitive_subject", WARNING, f"{len(subject_hits)} other drafts use this subject"))
        similar("subject", subject_hits)
    if len(cta_hits) >= int(opts["cta_repeat_min"]):
        report.issues.append(Issue("repetitive_cta", WARNING, f"{len(cta_hits)} other drafts end with this ask"))
        similar("cta", cta_hits)


# --- keeping the result beside the item ---------------------------------------------------------------

def siblings_for(conn: Any, campaign_id: str, *, exclude_item_id: Optional[str] = None,
                 items: Optional[list[Any]] = None) -> list[Sibling]:
    """The campaign's other drafts that are real wording (not the generic template, not empty), oldest first, each
    labelled with its company's name for a repetition message. Read-only. ``items`` are the campaign's cards when the
    caller has just read them, so they are not read twice."""
    items = [it for it in (db.list_items(conn, campaign_id=campaign_id) if items is None else items)
             if it.item_id != exclude_item_id and it.subject and it.body and it.personalized_from != "template_only"]
    items.sort(key=lambda it: (it.created_at is None, it.created_at))
    try:
        names = db.prospect_names(conn, sorted({it.research_domain for it in items}))
    except Exception:  # pragma: no cover - a label is a nicety
        names = {}
    return [Sibling(label=names.get(it.research_domain) or it.research_domain, subject=it.subject, body=it.body,
                    item_id=it.item_id) for it in items]


def check_stored(cfg: Config, item: Any, prospect: Optional[ImportedProspect],
                  everyone: list[Sibling]) -> Optional[QualityReport]:
    """The check of the draft stored on ``item`` as the item sees its company (None: no cached company to check
    against). No model, no write."""
    prospect = recipients.for_item(prospect, item) if prospect is not None else None
    if prospect is None:
        return None
    return evaluate(cfg, prospect, item.subject, item.body, sheet=context_mod.sheet_for(cfg, prospect),
                    siblings=[s for s in everyone if s.item_id != item.item_id],
                    is_template=item.personalized_from == "template_only")


def summarize(detail: Optional[dict[str, Any]]) -> dict[str, Any]:
    detail = detail or {}
    return {"errors": detail.get("errors"), "warnings": detail.get("warnings"),
            "issues": [f"{i.get('severity')}:{i.get('code')}" + (f" ({i.get('detail')})" if i.get("detail") else "")
                       for i in detail.get("issues") or []]}


def refresh_stale(conn: Any, cfg: Config, campaign_id: str, *, apply: bool = False,
                  item_ids: Optional[Iterable[str]] = None, also_changed: bool = False) -> dict[str, Any]:
    """Re-check every unsent draft of a campaign whose RECORDED result was not produced by today's rules (an older
    positioning guide or checker, or a result recorded before results carried a fingerprint), and, only when
    ``apply`` is true, keep the new result beside the item as one more ``draft_checked`` event (``source: "refresh"``).

    The default is a dry run: it reads and reports, writes nothing. Applying only ever APPENDS audit events: it never
    changes an item's stage, approval, recipient, subject or body, never calls a model, and never re-checks an item
    that has no recorded result (``check_unchecked`` does that). ``item_ids`` limits it to those drafts.
    ``also_changed`` re-checks every unsent draft against the campaign AS IT NOW STANDS (a later draft can make an
    earlier one a copy, an edit can change a sibling) and keeps a result only when it differs from the recorded one.
    Returns the plan, item by item (old result, new result, whether anything changed), and how many events were
    written."""
    items = db.list_items(conn, campaign_id=campaign_id)
    wanted = set(item_ids) if item_ids is not None else None
    unsent = [i for i in items if i.stage in ("needs_review", "pending") and (i.subject or "").strip()
              and (i.body or "").strip() and (wanted is None or i.item_id in wanted)]
    recorded = quality_by_item(conn, [i.item_id for i in unsent])
    # Which drafts need checking is decided from the recorded results alone, BEFORE any company is loaded: a cached
    # company is a large record, and on an ordinary pass nothing is stale.
    todo = [i for i in unsent if recorded.get(i.item_id) is not None
            and (also_changed or recorded[i.item_id].get("rules_current") is not True)]
    rows: list[dict[str, Any]] = []
    written = 0
    prospects = db.prospects_by_domain(conn, sorted({i.research_domain for i in todo})) if todo else {}
    everyone = siblings_for(conn, campaign_id, items=items) if todo else []
    for item in todo:
        old = recorded[item.item_id]
        stale = old.get("rules_current") is not True
        report = check_stored(cfg, item, prospects.get(item.research_domain), everyone)
        if report is None:
            rows.append({"item_id": item.item_id, "domain": item.research_domain, "stage": item.stage,
                         "skipped": "no cached company to check against"})
            continue
        new = {**report.as_dict(), "rules": rules_fingerprint()}
        before, after = summarize(old), summarize(new)
        if not stale and before == after:
            continue                                   # current rules, same result: nothing to keep
        rows.append({"item_id": item.item_id, "domain": item.research_domain, "stage": item.stage,
                     "old": before, "new": after, "changed": before != after, "reason": "stale" if stale else "context_changed",
                     "old_rules": old.get("rules"), "new_rules": new["rules"]})
        if apply:
            record(conn, item.item_id, report, source="refresh", refreshed_from=old.get("source"))
            written += 1
    return {"apply": apply, "rules": rules_fingerprint(), "items": rows, "events_written": written}


def check_unchecked(conn: Any, cfg: Config, campaign_id: str) -> dict[str, Any]:
    """Give every unsent draft of a campaign that has NO recorded check one (drafts made before the check existed, or
    whose record was lost). Deterministic and read-mostly: it never calls a model, never changes an item and never
    touches a draft that already has a recorded check. The campaign is read once, not once per draft.

    Returns ``{"checked": n, "already_checked": n, "skipped": n}`` (``skipped``: no cached company to check against)."""
    items = db.list_items(conn, campaign_id=campaign_id)
    unsent = [i for i in items if i.stage in ("needs_review", "pending") and (i.subject or "").strip()
              and (i.body or "").strip()]
    recorded = quality_by_item(conn, [i.item_id for i in unsent])
    todo = [i for i in unsent if not recorded.get(i.item_id)]
    if not todo:                                       # the ordinary case: every unsent draft already has a result
        return {"checked": 0, "already_checked": len(unsent), "skipped": 0}
    prospects = db.prospects_by_domain(conn, sorted({i.research_domain for i in todo}))
    everyone = siblings_for(conn, campaign_id, items=items)
    checked = skipped = 0
    for item in todo:
        report = check_stored(cfg, item, prospects.get(item.research_domain), everyone)
        if report is None:
            skipped += 1
            continue
        record(conn, item.item_id, report, source="backfill")
        checked += 1
    return {"checked": checked, "already_checked": len(unsent) - len(todo), "skipped": skipped}


# --- which rules produced a recorded result ----------------------------------------------------------------

#: Bump when the deterministic checks change (a new or narrowed rule in this module, or in how the fact sheet they
#: measure a draft against is built, ``context.py``), so results recorded by an older version are known to be out of date. The positioning guide's own content is fingerprinted separately.
CHECKER_VERSION = 6


def rules_fingerprint(guide: Optional[positioning_mod.Positioning] = None) -> str:
    """A short stable id of everything that decides a draft's quality result besides the draft and its company: the
    checker's version, the positioning guide (each claim's status, wording and trigger terms, the banned patterns, the
    style) and nothing else. Two checks with the same fingerprint used the same rules."""
    import hashlib
    import json
    guide = guide if guide is not None else positioning_mod.load_or_empty()
    material = {
        "checker": CHECKER_VERSION,
        "claims": sorted((c.id, bool(c.confirmed), c.text, sorted(c.mentions)) for c in guide.claims),
        "never": sorted((n.id, n.pattern.pattern) for n in guide.never),
        "style": sorted((str(k), str(v)) for k, v in dict(guide.style).items()),
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]


def record(conn: Any, item_id: str, report: QualityReport, *, source: str, **extra: Any) -> None:
    """Keep ``report`` on the item's audit trail (a ``draft_checked`` event). Informational only: it changes no
    stage and approves nothing. A failure to record is swallowed (the draft must not be lost to bookkeeping)."""
    try:
        now = db.utcnow()
        db.add_event(conn, OutreachEvent(
            event_id=f"{item_id}-quality-{int(now.timestamp() * 1000000)}", item_id=item_id,
            event_type=QUALITY_EVENT, actor="system",
            detail={**report.as_dict(), "source": source, "rules": rules_fingerprint(), **extra}))
    except Exception:  # pragma: no cover - bookkeeping must never break drafting
        pass


def latest(events: Iterable[OutreachEvent]) -> Optional[dict[str, Any]]:
    """The most recent recorded check (``errors``, ``warnings``, ``issues``, ``source`` ...), or None."""
    last = None
    for e in events:
        if e.event_type == QUALITY_EVENT:
            last = e
    if last is None:
        return None
    detail = dict(last.detail or {})
    # True: produced by today's rules. False: produced by older rules (the result may be out of date -- see
    # ``refresh_stale``). None: recorded before results carried a fingerprint, so it cannot be told.
    stamp = detail.get("rules")
    detail["rules_current"] = (stamp == rules_fingerprint()) if stamp else None
    detail["stale"] = detail["rules_current"] is not True            # unknown counts as stale: it cannot be shown current
    detail["unresolved"] = [i.get("code") for i in unresolved_in(detail.get("issues") or [])]
    if last.created_at is not None:
        detail["checked_at"] = last.created_at.isoformat() if hasattr(last.created_at, "isoformat") else str(last.created_at)
    return detail


def check_and_record(conn: Any, cfg: Config, item: Any, prospect: Optional[ImportedProspect], subject: Optional[str],
                     body: Optional[str], *, source: str, **extra: Any) -> QualityReport:
    """Check the text now stored on ``item`` against its company's fact sheet, the confirmed positioning claims and the
    campaign's other drafts, and keep the result beside the item. For every way a draft changes after creation (a
    redraft, a revision, a typed save, a re-check, a change of recipient). Never moves the item and never calls a model.

    The company is always read as THIS item sees it (``recipients.for_item``): the greeting is judged against the person
    the item is written to, not the company's default contact, whichever caller passed the prospect."""
    prospect = recipients.for_item(prospect, item) if prospect is not None else None
    sheet = context_mod.sheet_for(cfg, prospect) if prospect is not None else None
    siblings = siblings_for(conn, item.campaign_id, exclude_item_id=item.item_id)
    report = evaluate(cfg, prospect, subject, body, sheet=sheet, siblings=siblings,
                      is_template=getattr(item, "personalized_from", None) == "template_only")
    record(conn, item.item_id, report, source=source, **extra)
    return report


def quality_by_item(conn: Any, item_ids: list[str]) -> dict[str, Optional[dict[str, Any]]]:
    """The most recent recorded check of each item (None when never checked), in one batched read."""
    if not item_ids:
        return {}
    events = db.events_by_item(conn, item_ids, event_type=QUALITY_EVENT)
    return {i: latest(events.get(i, [])) for i in item_ids}
