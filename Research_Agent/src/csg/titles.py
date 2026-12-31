"""Comparing job titles and people's names the way sources write them.

One source writes "Co-CEO", another "Co-Chief Executive Officer"; one writes
"CEO & Co-Founder", another "co-founder and chief executive"; a name may carry a
nickname ('Maria "Mia" Santos'). These are the same claim. Nothing here makes a
different title or person match: it only removes differences of spelling.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

# Only abbreviations with one meaning. CPO (product or people), CCO, CSO and CDO
# have several and are left as written.
_ABBREVIATIONS = {
    "ceo": "chief executive officer", "cfo": "chief financial officer", "coo": "chief operating officer",
    "cto": "chief technology officer", "cio": "chief information officer", "cmo": "chief marketing officer",
    "cro": "chief revenue officer", "ciso": "chief information security officer",
    "chro": "chief human resources officer", "cpto": "chief product and technology officer",
    "vp": "vice president", "svp": "senior vice president", "evp": "executive vice president",
    "avp": "assistant vice president", "gm": "general manager",
}
_ABBREVIATION = re.compile(r"\b(" + "|".join(sorted(_ABBREVIATIONS, key=len, reverse=True)) + r")\b(?!\.\w)")
_SPELLINGS = (
    (re.compile(r"\bco[ -]?founder\b"), "co-founder"),
    (re.compile(r"\bvice[ -]president\b"), "vice president"),
    (re.compile(r"\bsr\.(?=\s)|\bsr\b"), "senior"),
    (re.compile(r"\bchief people officer\b"), "chief human resources officer"),
    (re.compile(r"\bchief executive\b(?!\s+officer)"), "chief executive officer"),
)
_NICKNAME = re.compile(r"(?<=\w)\s+[(\"“][^()\"“”]{1,24}[)\"”]\s+(?=[^\W\d_])")
_ROLE_WORD = re.compile(
    r"\b(?:officer|president|founder|co-founder|director|head|chief|chair(?:man|woman|person)?|partner|manager"
    r"|counsel|secretary|treasurer|owner|principal)\b")
_JOINED = re.compile(r"\s*(?:&|\band\b|,|/|\|)\s*")
_MAX_TITLE_WORDS = 12
# A place in a title makes it one part of a company: the CEO of Acme India does not run Acme.
REGION = (r"emea|apac|americas|north america|south america|latin america|europe|middle east|africa|asia|latam|india|china"
          r"|japan|germany|france|canada|mexico|brazil|israel|australia|new zealand|singapore|ireland|spain|italy|netherlands"
          r"|poland|philippines|pakistan|uk|united kingdom")


def without_nicknames(text: Any) -> str:
    """'Maria "Mia" Santos' and "Maria (Mia) Santos" are Maria Santos."""
    return _NICKNAME.sub(" ", str(text or ""))


def canonical(text: Any) -> str:
    """Lower case, with abbreviations spelled out and spelling variants unified."""
    value = str(text or "").lower().replace("’", "'")
    value = value.replace("&", " and ")
    value = _ABBREVIATION.sub(lambda m: _ABBREVIATIONS[m.group(1)], value)
    for pattern, spelling in _SPELLINGS:
        value = pattern.sub(spelling, value)
    return " ".join(value.split())


def parts(title: Any) -> list[str]:
    """The offices a joined title names, each canonical; otherwise the title whole.

    "CEO & Co-Founder" is two offices a source may state in either order.
    "Chief Product and Supply Chain Officer" is one: "chief product" names no
    office by itself, so it is not split.
    """
    whole = str(title or "")
    if len(whole.split()) > _MAX_TITLE_WORDS:
        return [canonical(whole)]
    pieces = [canonical(p) for p in _JOINED.split(whole) if p.strip()]
    if len(pieces) > 1 and all(_ROLE_WORD.search(p) for p in pieces) and not any(p == "chief" for p in pieces):
        return pieces
    return [canonical(whole)]


def _without_accents(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def person_key(name: Any) -> str:
    """The same person however the name is punctuated, accented or nicknamed."""
    return re.sub(r"[\W_]", "", _without_accents(without_nicknames(name).lower()))


_HONORIFIC = re.compile(r"^(?:dr|mr|mrs|ms|prof|sir)\.?\s+", re.I)
_SUFFIX = re.compile(r"(?:,\s*|\s+)(jr|sr|ii|iii|iv|ph\.?\s?d|m\.?d|cpa|esq|mba)\.?(?=\s*(?:,|$))", re.I)
_GENERATION = {"jr", "sr", "ii", "iii", "iv"}
# Short forms that are not simply the start of the full name, or that name one
# of several full names.
_SHORT_FORMS = (
    ("robert", "bob", "bobby", "rob", "robbie"), ("william", "bill", "billy", "will", "liam"),
    ("richard", "rick", "rich", "dick", "ricky"), ("james", "jim", "jimmy", "jamie"),
    ("john", "jack", "johnny"), ("michael", "mike", "mikey", "mick"), ("anthony", "tony"),
    ("edward", "ed", "eddie", "ted", "ned"), ("theodore", "ted", "theo"), ("margaret", "peggy", "meg", "maggie"),
    ("elizabeth", "liz", "beth", "betsy", "eliza", "libby"), ("katherine", "kate", "kathy", "katie", "kat"),
    ("catherine", "cathy", "cate", "cat", "kate"), ("jennifer", "jen", "jenny"), ("andrew", "andy", "drew"),
    ("charles", "charlie", "chuck"), ("lawrence", "larry"), ("gerald", "jerry", "gerry"), ("henry", "hank", "harry"),
    ("rebecca", "becky", "becca"), ("victoria", "vicky", "tori"), ("susan", "sue", "susie"),
    ("deborah", "deb", "debbie"), ("cynthia", "cindy"), ("patricia", "pat", "patty", "trish"),
    ("steven", "steve", "stephen"), ("jeffrey", "jeff", "geoff", "geoffrey"), ("joseph", "joe", "joey"),
    ("anthony", "ant"), ("nicholas", "nick", "nicolas"), ("frederick", "fred", "freddy"),
)
_MIN_SHORTENED = 3


def _name_parts(name: Any) -> tuple[list[str], set[str]]:
    """(first, ..., last) without honorifics, suffixes or middle initials; and the generation suffix."""
    text = _HONORIFIC.sub("", " ".join(without_nicknames(name).split()))
    generation = {m.lower() for m in _SUFFIX.findall(text)} & _GENERATION
    text = _SUFFIX.sub("", text)
    words = [w for w in (re.sub(r"[\W_]", "", p) for p in _without_accents(text.lower()).split()) if w]
    if len(words) > 2:
        words = [words[0], *(w for w in words[1:-1] if len(w) > 1), words[-1]]
    return words, generation


def _short_for(one: str, other: str) -> bool:
    short, long = sorted((one, other), key=len)
    if len(short) >= _MIN_SHORTENED and long.startswith(short):
        return True
    return any(one in group and other in group for group in _SHORT_FORMS)


def same_person(name: Any, title: Any, other_name: Any, other_title: Any) -> bool:
    """Whether two entries at one company are one person.

    The same first and last name is one person, with or without a middle name or
    suffix. A shortened first name ("Saji" for "Sajith", "Bob" for "Robert") is
    accepted only when both entries also give them a role in common, so two
    relatives with similar names stay two people.
    """
    if person_key(name) and person_key(name) == person_key(other_name):
        return True
    words, generation = _name_parts(name)
    others, other_generation = _name_parts(other_name)
    if len(words) < 2 or len(others) < 2 or words[-1] != others[-1]:
        return False
    if generation and other_generation and generation != other_generation:
        return False
    if words[0] == others[0]:
        shorter, longer = sorted((set(words[1:-1]), set(others[1:-1])), key=len)
        return shorter <= longer
    if not _short_for(words[0], others[0]):
        return False
    return bool(title and other_title and set(parts(title)) & set(parts(other_title)))


def combined_title(title: str, other: str) -> str:
    """``title``, with any role ``other`` names that it does not."""
    if not title:
        return other
    held = canonical(title)
    new = [p.strip() for p in _JOINED.split(other or "") if p.strip() and canonical(p) not in held]
    if not new:
        return title
    if len(parts(other)) == 1:
        return title if canonical(other) in held else f"{title}; {other.strip()}"
    return f"{title}; {', '.join(new)}"
