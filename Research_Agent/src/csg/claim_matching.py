"""Does the text of one fetched page state one stored claim?

Pure functions: a page and a claim go in, a result comes out. A claim is
confirmed only when the page itself states every part of it, about this
company. Mentioning the words somewhere on the page is not enough: a role must
sit with its person, an amount with its round, a headcount with a headcount
word. Anything these rules cannot decide stays undecided.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Iterable, Optional

from . import titles
from .urls import safe_urlparse as urlparse

CONFIRMED = "confirmed"
# The page states it, but only for a time too long ago to settle a present claim,
# or without any date to say which time.
STATED_HISTORICAL = "confirmed_historical"
STATED_UNDATED = "stated_date_unknown"
# The page states it, but its publisher cannot establish a fact.
LOW_AUTHORITY = "stated_by_low_authority_source"
CONTRADICTED = "contradicted"
NOT_STATED = "not_stated"
IRRELEVANT = "irrelevant_page"
INCONCLUSIVE = "inconclusive"
UNAVAILABLE = "unavailable"
NOT_ATTEMPTED = "not_attempted"

# A page with less visible text than this may be a shell rendered by scripts:
# a claim missing from it proves nothing.
MIN_PAGE_TEXT = 600
_EXCERPT = 200

_BLOCK_TAGS = frozenset({
    "p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "td", "th", "table", "br",
    "section", "article", "header", "footer", "nav", "main", "aside", "dd", "dt", "dl", "address",
    "blockquote", "figure", "figcaption", "option", "button",
})
_UNSEEN_TAGS = frozenset({"script", "style", "noscript", "svg", "template", "iframe"})
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[\"'(A-Z0-9$])")


def _clean(text: str) -> str:
    return " ".join((text or "").replace("\u2019", "'").replace("\xa0", " ").split())


@dataclass
class Document:
    url: str
    heading: str = ""
    blocks: list[str] = field(default_factory=list)
    html: str = ""
    structured: list[Any] = field(default_factory=list)
    truncated: bool = False
    meta: dict[str, str] = field(default_factory=dict)   # what the page declares about itself

    @property
    def text(self) -> str:
        return " ".join(self.blocks)

    def sentences(self) -> list[str]:
        return [s for block in self.blocks for s in _SENTENCE.split(block) if s]

    def labelled(self) -> list[str]:
        """A short label line read with the figure under it, as in a fact panel."""
        return [f"{a}: {b}" for a, b in zip(self.blocks, self.blocks[1:])
                if len(a) <= 40 and len(b) <= 40 and re.search(r"\d", b) and not re.search(r"\d", a)]


class _PageText(HTMLParser):
    """The text a reader sees, in blocks, plus titles and structured data."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.headings: list[str] = []
        self.scripts: list[str] = []
        self.meta: dict[str, str] = {}
        self._unseen: list[str] = []
        self._title: Optional[list[str]] = None
        self._structured = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        values = {k: v or "" for k, v in attrs}
        if tag == "meta":
            key = (values.get("property") or values.get("name") or values.get("itemprop") or "").lower()
            if key in ("og:title", "og:site_name"):
                self.headings.append(values.get("content", ""))
            if key and values.get("content"):
                self.meta.setdefault(key, values["content"])
        elif tag == "time" and values.get("datetime") \
                and values.get("itemprop", "").lower() in ("datepublished", "datemodified"):
            self.meta.setdefault(values["itemprop"].lower(), values["datetime"])
        if tag in _UNSEEN_TAGS:
            self._unseen.append(tag)
            self._structured = tag == "script" and values.get("type", "").lower() == "application/ld+json"
            if self._structured:
                self.scripts.append("")
            return
        if tag in ("title", "h1"):
            self._title = []
        if tag in _BLOCK_TAGS:
            self.parts.append("\n")
        else:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in _UNSEEN_TAGS:
            if tag in self._unseen:
                del self._unseen[len(self._unseen) - 1 - self._unseen[::-1].index(tag):]
            self._structured = False
            return
        if tag in ("title", "h1") and self._title is not None:
            self.headings.append("".join(self._title))
            self._title = None
        self.parts.append("\n" if tag in _BLOCK_TAGS or tag == "title" else " ")

    def handle_data(self, data: str) -> None:
        if self._unseen:
            if self._structured:
                self.scripts[-1] += data
            return
        if self._title is not None:
            self._title.append(data)
            if self.lasttag == "title":
                return
        # Line breaks inside the source are not breaks on the page.
        self.parts.append(data.replace("\n", " "))


def read_document(url: str, html: str, *, truncated: bool = False) -> Document:
    parser = _PageText()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception:  # a broken page keeps whatever was read before the fault
        pass
    structured: list[Any] = []
    for script in parser.scripts:
        try:
            data = json.loads(script.strip())
        except (ValueError, TypeError):
            continue
        structured.extend(data if isinstance(data, list) else [data])
    blocks = [line for line in (_clean(part) for part in "".join(parser.parts).split("\n")) if line]
    return Document(url=url, heading=" | ".join(h for h in map(_clean, parser.headings) if h),
                    blocks=blocks, html=html or "", structured=structured, truncated=truncated,
                    meta=parser.meta)


# --- whose page is this ----------------------------------------------------------

@dataclass(frozen=True)
class Subject:
    """The company a claim is about, and the page's relationship to it."""

    names: tuple[str, ...]
    domain: str
    controlled: bool = False   # the company's own site, alias or job board
    tier: int = 4

    def named_in(self, text: str) -> bool:
        for name in self.names:
            words = name.split()
            # A one-word name is matched with its capital: "Scale" the company,
            # not "scale" the verb.
            flags = re.I if len(words) > 1 or "." in name else 0
            if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text, flags):
                return True
        return bool(self.domain and self.domain.lower() in text.lower())

    def about(self, document: Document, passage: str) -> bool:
        """Whether ``passage`` can be read as a statement about this company."""
        return self.controlled or self.named_in(document.heading) or self.named_in(passage)

    def relevant(self, document: Document) -> bool:
        return (self.controlled or self.named_in(document.heading)
                or self.named_in(document.text))


def company_names(name: Optional[str], domain: str, extra: Iterable[str] = ()) -> tuple[str, ...]:
    names: list[str] = []
    for value in (name, *extra):
        value = " ".join(str(value or "").split())
        if not value:
            continue
        bare = re.sub(r",?\s+(?:inc|llc|ltd|corp|corporation|plc|gmbh|co)\.?$", "", value, flags=re.I)
        names.extend((value, bare))
    stem = (domain or "").split(".")[0]
    if len(stem) >= 4:
        names.append(stem[0].upper() + stem[1:])
    return tuple(dict.fromkeys(n for n in names if len(n) >= 3))


@dataclass(frozen=True)
class Verdict:
    result: str
    reason: str
    excerpt: str = ""
    passage: str = ""        # the whole statement the result rests on
    lasting: bool = False    # a contradiction that stays true however old the page is


def _confirmed(passage: str, reason: str = "the page states the claim") -> Verdict:
    return Verdict(CONFIRMED, reason, passage[:_EXCERPT], passage)


def _absent(document: Document, subject: Subject, needles: Iterable[str], reason: str) -> Verdict:
    """The claim was not found. Say whether that means anything."""
    if not subject.relevant(document):
        return Verdict(IRRELEVANT, "the page does not mention the company")
    if len(document.text) < MIN_PAGE_TEXT:
        return Verdict(INCONCLUSIVE, "the page has too little readable text to rule the claim out")
    if document.truncated:
        return Verdict(INCONCLUSIVE, "the page was only partly downloaded")
    visible = document.text.lower()
    raw = document.html.lower()
    needles = [n.lower() for n in needles if len(n) >= 4]
    if needles and all(n in raw and n not in visible for n in needles):
        return Verdict(INCONCLUSIVE, "the value appears only inside page scripts")
    return Verdict(NOT_STATED, reason)


def _phrase(value: str, text: str, *, flags: int = re.I) -> Optional[re.Match[str]]:
    pattern = r"\s+".join(map(re.escape, value.split()))
    return re.search(rf"(?<![\w]){pattern}(?![\w])", text, flags) if pattern else None


# --- people ----------------------------------------------------------------------

_ROLE_FORMS = (
    (r"chief executive officer", "ceo"), (r"chief technology officer", "cto"),
    (r"chief financial officer", "cfo"), (r"chief operating officer", "coo"),
    (r"chief information security officer", "ciso"), (r"chief information officer", "cio"),
    (r"chief marketing officer", "cmo"), (r"chief revenue officer", "cro"),
    (r"chief product officer", "cpo"),
    (r"chief (?:people|human resources) officer", "chro"),
    (r"senior vice[- ]president", "svp"), (r"executive vice[- ]president", "evp"),
    (r"vice[- ]president", "vp"), (r"co[- ]?founder", "cofounder"),
)
_UNIQUE_ROLES = ("ceo", "cto", "cfo", "coo", "cio", "ciso", "chro", "cmo", "cro", "cpo")
_ROLE_FILLER = frozenset({"of", "the", "and", "our", "a", "an", "at", "for"})
_ROLE_WORDS = frozenset({
    "ceo", "cto", "cfo", "coo", "cio", "ciso", "chro", "cmo", "cro", "cpo", "chief", "officer",
    "founder", "cofounder", "president", "vp", "svp", "evp", "head", "director", "manager",
    "chair", "chairman", "chairwoman", "partner", "lead", "executive",
})
# Capitalised words that are not part of a person's name.
_NOT_NAME = frozenset({
    "distinguished", "engineer", "development", "business", "manager", "general", "cofounder",
    "architect", "scientist", "principal", "research", "analyst", "partner", "chairman", "chairwoman",
    "chair", "member", "advisor", "adviser", "investor", "design", "program", "solutions", "field",
    "regional", "group", "staff", "software", "platform", "cloud", "international", "enterprise",
    "commercial", "corporate", "interim", "acting", "managing", "lead",
    "chief", "officer", "vice", "president", "senior", "head", "director", "founder", "executive",
    "technology", "marketing", "product", "engineering", "financial", "operating", "revenue",
    "people", "information", "security", "sales", "customer", "success", "general", "counsel",
    "global", "strategy", "operations", "finance", "legal", "data", "our", "the", "meet",
    "leadership", "team", "company", "about", "board", "directors", "management", "and",
})
_NAME = re.compile(r"\b([A-Z][a-z'\-]+(?:\s+[A-Z]\.)?(?:\s+(?:de|van|von|der|la|da))?\s+[A-Z][A-Za-z'\-]+)\b")
_FORMER = re.compile(
    r"\b(?:former|formerly|ex-|previously|past|stepped down|departed|retired|emeritus|until (?:19|20)\d\d"
    r"|left the company|was succeeded)\b", re.I)


def _role_text(text: str) -> str:
    value = " " + (text or "").lower().replace("&", " and ") + " "
    for pattern, short in _ROLE_FORMS:
        value = re.sub(pattern, short, value)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value).split())


def _role_tokens(title: str) -> list[str]:
    return [t for t in _role_text(title).split() if t not in _ROLE_FILLER]


def _person_names(text: str, subject: Subject) -> list[re.Match[str]]:
    company = {w.lower() for name in subject.names for w in name.split()}
    found = []
    for match in _NAME.finditer(text):
        words = {w.lower().strip(".") for w in match.group(1).split()}
        if not words & _NOT_NAME and not words & company:
            found.append(match)
    return found


def _windows(document: Document) -> list[tuple[str, bool]]:
    """Sentences, plus a short name line joined to the title line under it.

    The flag marks a joined pair: there only the text after the name can be
    that person's title.
    """
    windows = [(sentence, False) for sentence in document.sentences()]
    for first, second in zip(document.blocks, document.blocks[1:]):
        if len(first) <= 80 and len(second) <= 120 and not _SENTENCE.search(first):
            windows.append((f"{first} , {second}", True))
    return windows


def _role_beside(document: Document, name: str, tokens: list[str]) -> bool:
    """The role sits in a line near the name, in a layout that cannot say whose it is."""
    for index, block in enumerate(document.blocks):
        if _phrase(name, block):
            near = document.blocks[max(0, index - 2):index] + document.blocks[index + 1:index + 3]
            if any(len(line) <= 120 and set(tokens) <= set(_role_text(line).split()) for line in near):
                return True
    return False


def _around(window: str, match: re.Match[str], subject: Subject) -> tuple[str, str]:
    """The text that belongs to this person: after the name up to the next
    person, and before it only when no other person precedes in the window."""
    others = [m for m in _person_names(window, subject)
              if m.end() <= match.start() or m.start() >= match.end()]
    following = [m.start() for m in others if m.start() >= match.end()]
    after = window[match.end():min([match.end() + 110, *following])]
    preceding = [m for m in others if m.end() <= match.start()]
    before = "" if preceding else window[max(0, match.start() - 60):match.start()]
    return before, after


def _holds_role(before: str, after: str, tokens: list[str]) -> bool:
    """The role follows the name, or immediately precedes it."""
    trailing = _role_text(after).split()
    if set(tokens) <= set(trailing):
        return True
    if set(trailing[:6]) & _ROLE_WORDS:
        return False  # the text after the name gives this person another role
    leading = _role_text(before).split()
    return bool(leading) and leading[-1] in tokens and set(tokens) <= set(leading[-(len(tokens) + 3):])


def _at_another_organisation(after: str, subject: Subject) -> Optional[str]:
    match = re.match(
        r"[\s,\-–—|:]*(?:is |was |serves as )?(?:the |a |an )?"
        r"(?:(?:chief \w+ officer|ceo|cto|cfo|coo|cio|ciso|co-?founder|founder|president|and|&)[\s,]*)+"
        r"\s*(?:of|at|@)\s+(?:the\s+)?([A-Z][\w&.\-]+(?:\s+[A-Z][\w&.\-]+)?)", after, re.I)
    if not match:
        return None
    organisation = match.group(1)
    if not organisation[0].isupper() or subject.named_in(organisation):
        return None
    if organisation.split()[0].lower() in _NOT_NAME:
        return None
    return organisation


def _holder_of(document: Document, subject: Subject, role: str, claimed: str) -> bool:
    """Whether the page names somebody else as holding a one-person role."""
    for window, _ in _windows(document):
        for person in _person_names(window, subject):
            if person.group(1).lower() == claimed.lower():
                continue
            _, after = _around(window, person, subject)
            text = _role_text(after[:50])
            if re.match(rf"(?:is |serves as )?(?:our |the )?(?:cofounder (?:and )?)?{role}\b", text) \
                    and not _FORMER.search(window) and not _at_another_organisation(after, subject) \
                    and not re.search(rf"\b{role} (?:(?:of|for) (?:(?!based |in |at )\w+ ){{0,4}}?)?(?:{titles.REGION})\b", text):
                return True
    return False


def match_person(document: Document, subject: Subject, name: str, title: str) -> Verdict:
    name = " ".join(name.replace("’", "'").split())
    tokens = _role_tokens(title)
    if len(name.split()) < 2 or not tokens:
        return Verdict(INCONCLUSIVE, "a full name and a role are needed to check a person")
    founder = bool({"founder", "cofounder"} & set(tokens))
    if {"interim", "acting"} & set(tokens) and re.search(r"\b(?:appoints?|names|new)\b", document.heading, re.I) \
            and not _phrase(name, document.heading) \
            and set(tokens) - {"interim", "acting"} <= set(_role_text(document.heading).split()):
        return Verdict(CONTRADICTED, "the page announces a successor in this role", document.heading[:_EXCERPT],
                       lasting=True)
    former, elsewhere, named = None, None, False
    for window, paired in _windows(document):
        match = _phrase(name, window)
        if not match:
            continue
        named = True
        if not subject.about(document, window):
            continue
        before, after = _around(window, match, subject)
        if paired:
            before = ""
        holds = _holds_role(before, after, tokens)
        if not holds and founder and set(tokens) <= {"founder", "cofounder"} \
                and re.search(r"\b(?:co-?)?founded\b", window, re.I) and subject.named_in(window):
            holds = True
        if not holds:
            continue
        if _FORMER.search(before[-30:] + " " + after[:60]) and not founder:
            former = window
            continue
        organisation = _at_another_organisation(after, subject)
        if organisation:
            elsewhere = organisation
            continue
        return Verdict(CONFIRMED, "the page states the claim",
                       window[max(0, match.start() - 60):match.end() + 90][:_EXCERPT], window)
    if former:
        return Verdict(CONTRADICTED, "the page describes this person as a former holder of the role",
                       passage=former, lasting=True)
    if elsewhere:
        return Verdict(NOT_STATED, "the page gives this role at a different organisation")
    if named and _role_beside(document, name, tokens):
        return Verdict(INCONCLUSIVE, "the role appears beside the name but the layout does not settle whose it is")
    unique = [t for t in tokens if t in _UNIQUE_ROLES]
    if not named and subject.controlled and unique and _holder_of(document, subject, unique[0], name):
        return Verdict(CONTRADICTED,
                       f"the company's own page names somebody else as {unique[0].upper()}")
    reason = ("the page names the person but not with this role" if named
              else "the page does not name this person")
    return _absent(document, subject, [name], reason)


# --- money -----------------------------------------------------------------------

_MONEY = re.compile(
    r"([$€£])\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s?(billion|million|thousand|bn|mm|[kmb])?\b",
    re.I)
_SCALE = {"thousand": 1e3, "k": 1e3, "million": 1e6, "m": 1e6, "mm": 1e6,
          "billion": 1e9, "bn": 1e9, "b": 1e9}
_ROUND = re.compile(r"\b(pre-seed|seed|series\s+[a-k])\b", re.I)
_CUES = {
    "funding": re.compile(r"\b(?:rais\w+|fund\w*|round|invest\w*|series|financing|led by|secur\w+|clos\w+)\b", re.I),
    "revenue": re.compile(r"\b(?:revenues?|arr|annual recurring|run[- ]rate|sales)\b", re.I),
}
_VALUATION_BEFORE = re.compile(r"(?:valued at|valuation (?:of |to |at )?)\s*(?:over |about |nearly )?$", re.I)
_VALUATION_AFTER = re.compile(r"^\s*(?:post-money |pre-money )?valuation\b", re.I)


@dataclass(frozen=True)
class _Amount:
    currency: str
    value: float
    start: int
    end: int


def _amounts(text: str) -> list[_Amount]:
    found = []
    for m in _MONEY.finditer(text):
        value = float(m.group(2).replace(",", "") + (m.group(3) or ""))
        value *= _SCALE.get((m.group(4) or "").lower(), 1.0)
        found.append(_Amount(m.group(1), value, m.start(), m.end()))
    return found


def _round_of(text: str) -> Optional[str]:
    match = _ROUND.search(text)
    return " ".join(match.group(1).lower().split()) if match else None


def match_money(document: Document, subject: Subject, claim: str, kind: str) -> Verdict:
    claimed = _amounts(claim)
    if not claimed:
        return Verdict(INCONCLUSIVE, "the claim states no amount that can be checked")
    wanted, stage = claimed[0], _round_of(claim)
    cue = _CUES[kind]
    other: Optional[str] = None
    stated_anywhere, unlabelled = False, False
    for block in (*document.blocks, *document.labelled()):
        for sentence in _SENTENCE.split(block):
            if not subject.about(document, sentence):
                continue
            amounts = _amounts(sentence)
            if not cue.search(sentence):
                # An amount listed without saying what it is neither confirms nor refutes.
                unlabelled = unlabelled or (
                    not any(c.search(sentence) for c in _CUES.values())
                    and not re.search(r"valuation|valued", sentence, re.I)
                    and any(a.currency == wanted.currency
                            and abs(a.value - wanted.value) <= wanted.value * 0.005 for a in amounts))
                continue
            usable = [a for a in amounts if kind != "funding" or not (
                _VALUATION_BEFORE.search(sentence[:a.start]) or _VALUATION_AFTER.search(sentence[a.end:]))]
            equal = [a for a in usable if a.currency == wanted.currency
                     and abs(a.value - wanted.value) <= wanted.value * 0.005]
            here = _round_of(sentence)
            if equal:
                stated_anywhere = True
                if not stage or here == stage or (here is None and _round_of(block) == stage):
                    return _confirmed(sentence)
            elif (kind == "funding" and stage and here == stage and len(amounts) == 1 and usable
                    and abs(usable[0].value - wanted.value) > wanted.value * 0.05
                    and len(_ROUND.findall(sentence)) == 1
                    and (subject.controlled or subject.named_in(document.heading)
                         or subject.named_in(sentence))):
                other = sentence
    if other and not stated_anywhere:
        return Verdict(CONTRADICTED, f"the page gives a different amount for the {stage} round",
                       other[:_EXCERPT])
    if unlabelled and not stated_anywhere:
        return Verdict(INCONCLUSIVE, "the page lists the amount without saying what it is")
    reason = ("the page states the amount but not for this round" if stated_anywhere
              else "the page does not state this amount")
    return _absent(document, subject, [], reason)


# --- headcount -------------------------------------------------------------------

_NUMBER = r"(\d{1,3}(?:,\d{3})+|\d+)"
_SPAN = rf"{_NUMBER}(?:\s*(?:-|–|—|to)\s*{_NUMBER})?\s*(\+)?"
_HEADCOUNT = (
    re.compile(rf"(?<![$\d.,]){_SPAN}\s+(?:full[- ]time\s+)?(?:employees|team members|staff|teammates)\b", re.I),
    re.compile(rf"\b(?:employees|company size|headcount|team size|number of employees)\s*(?:[:\-–]\s*|of\s+)"
               rf"(?:about\s+|over\s+|approximately\s+)?{_SPAN}(?![\d.]|\s*%)", re.I),
    re.compile(rf"\b(?:team of|we are|we're)\s+(?:over\s+|about\s+|more than\s+)?{_SPAN}\s+(?:people|employees|strong)\b", re.I),
)
# "companies with 1,000 employees" counts somebody else's staff.
_OTHERS_STAFF = re.compile(
    r"\b(?:customers?|clients?|companies|organi[sz]ations?|businesses|enterprises|teams?) (?:with|of|over)\b"
    r"[^.]{0,30}$", re.I)


def claimed_headcount(value: Any) -> Optional[tuple[int, int]]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value), int(value)
    if isinstance(value, dict):
        if value.get("min") is not None:
            return int(value["min"]), int(value.get("max") or value["min"])
        value = next(iter(value.values()), None)
        return claimed_headcount(value)
    numbers = [int(n.replace(",", "")) for n in re.findall(_NUMBER, str(value or ""))]
    return (min(numbers[:2]), max(numbers[:2])) if numbers else None


def match_headcount(document: Document, subject: Subject, value: Any) -> Verdict:
    claimed = claimed_headcount(value)
    if claimed is None:
        return Verdict(INCONCLUSIVE, "the claim states no headcount that can be checked")
    low, high = claimed
    disagreeing: Optional[str] = None
    unread = False
    for first, second in zip(document.blocks, document.blocks[1:]):
        if len(first) <= 40 and re.search(rf"(?<![$\d.,])(?:{low:,}|{low})(?![\d%])", first)                 and re.fullmatch(r"(?:full[- ]time )?(?:employees|team members|staff|headcount)", second, re.I):
            unread = True  # a figure above its label: the layout does not settle it
    for sentence in (*document.sentences(), *document.labelled()):
        if not subject.about(document, sentence):
            continue
        found = re.search(rf"(?<![$\d.,]){low:,}(?![\d%])|(?<![$\d.,]){low}(?![\d%])", sentence)
        if found and re.search(r"\b(?:our|we|team)\b", sentence, re.I) \
                and not _OTHERS_STAFF.search(sentence[:found.start()]):
            unread = True
        for pattern in _HEADCOUNT:
            for m in pattern.finditer(sentence):
                if _OTHERS_STAFF.search(sentence[:m.start()]):
                    continue
                first = int(m.group(1).replace(",", ""))
                second = int(m.group(2).replace(",", "")) if m.group(2) else None
                exact = (first, second or first)
                if exact == (low, high) or (low == high and first == low) \
                        or (second is None and low < high and low <= first <= high):
                    return _confirmed(sentence)
                if (second or first) * 1.5 < low or (not m.group(3) and first > high * 1.5):
                    if subject.controlled or subject.named_in(document.heading):
                        disagreeing = sentence
    if disagreeing:
        return Verdict(CONTRADICTED, "the page states a clearly different headcount",
                       disagreeing[:_EXCERPT], disagreeing)
    if unread:
        return Verdict(INCONCLUSIVE, "the number appears beside the team but not as a headcount")
    return _absent(document, subject, [], "the page does not state this headcount")


# --- identity --------------------------------------------------------------------

_HQ_CUE = re.compile(r"\b(?:headquarter\w*|hq|head office|corporate office|based in|main office)\b", re.I)
_HQ_IN = re.compile(
    r"\bheadquartered (?:in|at)\s+([A-Z][A-Za-z.'\-]*(?:\s+[A-Z][A-Za-z.'\-]*){0,3})")


def _structured_nodes(value: Any):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _structured_nodes(item)
    elif isinstance(value, list):
        for item in value:
            yield from _structured_nodes(item)


def match_headquarters(document: Document, subject: Subject, value: Any) -> Verdict:
    city = str(value.get("city") or "") if isinstance(value, dict) else str(value or "").split(",")[0]
    city = " ".join(city.split())
    if len(city) < 3:
        return Verdict(INCONCLUSIVE, "the claim names no city that can be checked")
    for node in _structured_nodes(document.structured):
        address = node.get("address") if subject.named_in(str(node.get("name") or "")) else None
        for entry in address if isinstance(address, list) else [address]:
            if isinstance(entry, dict) and str(entry.get("addressLocality") or "").lower() == city.lower():
                return _confirmed(f"structured address: {entry.get('addressLocality')}")
    blocks = document.blocks
    passages = document.sentences() + [
        f"{a} {b}" for a, b in zip(blocks, blocks[1:]) if len(a) <= 40 and _HQ_CUE.search(a)]
    for passage in passages:
        if _phrase(city, passage) and _HQ_CUE.search(passage) and subject.about(document, passage):
            return _confirmed(passage)
    if subject.controlled and not _phrase(city, document.text):
        for passage in document.sentences():
            stated = _HQ_IN.search(passage)
            if stated and (subject.named_in(passage) or re.search(r"\b(?:we|our)\b", passage, re.I)):
                return Verdict(CONTRADICTED, "the company's own page gives a different headquarters",
                               passage[:_EXCERPT], passage)
    return _absent(document, subject, [city], "the page does not state this headquarters")


_OWNERSHIP = re.compile(
    r"\b(?:acquir\w+|acquisition|subsidiary|part of|parent|owned by|joins?|joined|joining|merg\w+"
    r"|a [A-Z]\w+ company)\b", re.I)


def match_parent(document: Document, subject: Subject, value: str) -> Verdict:
    parent = re.sub(r",?\s+(?:inc|llc|ltd|corp|corporation|plc)\.?$", "", " ".join(str(value).split()), flags=re.I)
    mentioned = False
    for sentence in document.sentences():
        if not _phrase(parent, sentence):
            continue
        mentioned = True
        if _OWNERSHIP.search(sentence) and subject.about(document, sentence):
            return _confirmed(sentence)
    if mentioned:
        return Verdict(INCONCLUSIVE, "the page mentions the other company but states no ownership")
    return _absent(document, subject, [parent], "the page does not name this parent or acquirer")


def match_legal_name(document: Document, subject: Subject, value: str) -> Verdict:
    def squash(text: str) -> str:
        return " ".join(re.sub(r"[.,]", " ", text).split())

    wanted = squash(str(value))
    for block in document.blocks:
        if _phrase(wanted, squash(block)):
            return _confirmed(block)
    return _absent(document, subject, [str(value)], "the page does not state this legal name")


def _host(url: str) -> str:
    return (urlparse(url if "://" in url else f"https://{url}").hostname or "").lower().removeprefix("www.")


def match_website(document: Document, subject: Subject, value: str) -> Verdict:
    claimed = _host(str(value))
    landed = _host(document.url)
    if not claimed:
        return Verdict(INCONCLUSIVE, "the claim is not a web address")
    if subject.controlled:
        shown = document.heading + " " + " ".join(
            str(n.get("name") or "") for n in _structured_nodes(document.structured))
        if subject.named_in(shown):
            # The acceptance rules require the supporting text to carry the address
            # itself. It may only when this very page is on the claimed host.
            passage = document.heading or landed
            if claimed == landed:
                passage = f"{passage} -- {value}"
            return _confirmed(passage, "the site identifies itself as the company")
        return Verdict(INCONCLUSIVE, "the site does not identify itself by the company name")
    if claimed in document.text.lower() and subject.named_in(document.heading):
        return _confirmed(f"{document.heading} -- {claimed}")
    return _absent(document, subject, [claimed], "the page does not give this website for the company")


# --- hiring and technology ---------------------------------------------------------

_USAGE = re.compile(
    r"\b(?:we use|we build|our (?:tech(?:nology)? )?stack|built (?:with|on|in)|experience (?:with|in)"
    r"|proficien\w+|tech(?:nology)? stack|technologies(?: we use)?\s*:|tools we use|powered by our)\b", re.I)
_JOB_PATH = re.compile(r"/(?:careers?|jobs?|openings?|positions?)(?:[/?]|$)|gh_jid=", re.I)


def technology_pattern(name: str) -> re.Pattern[str]:
    flags = 0 if len(name) <= 4 else re.I
    return re.compile(rf"(?<![\w+#-]){re.escape(name)}(?![\w+#-])", flags)


def match_technology(document: Document, subject: Subject, value: str) -> Verdict:
    name = re.sub(r"\.\s+(?=[a-z])", ".", " ".join(str(value).split()))  # "Node. js"
    if len(name) < 3:
        return Verdict(INCONCLUSIVE, "the name is too short to search for reliably")
    pattern = technology_pattern(name)
    hiring_page = bool(_JOB_PATH.search(document.url))
    mentioned = False
    for passage in document.sentences():
        if not pattern.search(passage):
            continue
        mentioned = True
        if subject.about(document, passage) and (_USAGE.search(passage) or (hiring_page and subject.controlled)):
            return _confirmed(passage)
    if mentioned:
        return Verdict(INCONCLUSIVE, "the page mentions the technology without saying the company uses it")
    return _absent(document, subject, [name], "the page does not mention this technology")


def match_role_title(document: Document, subject: Subject, value: str) -> Verdict:
    title = " ".join(str(value).split())
    for block in document.blocks:
        if _phrase(title, block) and subject.about(document, block) \
                and (_JOB_PATH.search(document.url) or len(block) <= len(title) + 80):
            return _confirmed(block)
    return _absent(document, subject, [title], "the page does not list this role")


def match_statement(document: Document, subject: Subject, value: str) -> Verdict:
    """Free text is confirmed only word for word; a paraphrase stays undecided."""
    wanted = " ".join(str(value).replace("’", "'").split()).rstrip(".!?")
    if len(wanted) >= 20:
        for block in document.blocks:
            if wanted.lower() in block.lower() and subject.about(document, block):
                return _confirmed(block[max(0, block.lower().find(wanted.lower()) - 20):])
    if not subject.relevant(document):
        return Verdict(IRRELEVANT, "the page does not mention the company")
    return Verdict(INCONCLUSIVE, "the page does not state this wording; a paraphrase is not checked")
