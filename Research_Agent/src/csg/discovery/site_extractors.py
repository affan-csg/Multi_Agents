"""Reading a company page the way it is laid out.

Most sites do not mark their leaders or offices up as structured data. They
write a heading ("Our leadership"), then a name and a title, over and over; or
a plain line such as "Headquarters: San Francisco, CA". This module reads those
from the page's visible text in order. Every result carries the lines it was
read from, and nothing is inferred: a name without a title, or a place without
a label saying what it is, is not a fact.

No imports from ``site_profile``: it imports this module and applies its own
acceptance checks to what is returned here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Optional
from ..urls import safe_urljoin as urljoin, safe_urlparse as urlparse

from ..nav_labels import is_navigation_label

# Menus, footers, forms and quotations are not the page's own statements about
# who works at the company.
_SKIPPED = frozenset({"script", "style", "noscript", "svg", "template", "nav", "footer",
                      "aside", "blockquote", "form", "select"})
_HEADINGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_INLINE = frozenset({"strong", "em", "b", "i", "u", "sup", "sub", "mark", "small", "abbr"})
_MAX_BLOCKS = 4000


@dataclass(frozen=True)
class Block:
    text: str
    heading: int = 0      # 1-6 for a heading, 0 otherwise


class _Blocks(HTMLParser):
    def __init__(self, skipped: frozenset[str] = _SKIPPED) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_tags = skipped
        self.blocks: list[Block] = []
        self._skipped: list[str] = []
        self._heading = 0
        self._buffer: list[str] = []

    def _flush(self) -> None:
        text = " ".join(" ".join(self._buffer).split())
        self._buffer = []
        if text and len(self.blocks) < _MAX_BLOCKS:
            self.blocks.append(Block(text, self._heading))

    def handle_starttag(self, tag, attrs):
        if tag in self._skip_tags:
            self._flush()
            self._skipped.append(tag)
        elif tag in _HEADINGS:
            self._flush()
            self._heading = int(tag[1])
        elif tag not in _INLINE and not self._heading:
            self._flush()

    def handle_startendtag(self, tag, attrs):
        if tag == "br" and not self._heading:
            self._flush()

    def handle_endtag(self, tag):
        if tag in self._skip_tags:
            if tag in self._skipped:
                while self._skipped.pop() != tag:
                    pass
        elif tag in _HEADINGS:
            self._flush()
            self._heading = 0
        elif tag not in _INLINE and not self._heading:
            self._flush()

    def handle_data(self, data):
        if not self._skipped and data.strip():
            self._buffer.append(data)


def text_blocks(html: str, *, read_anyway: frozenset[str] = frozenset()) -> list[Block]:
    """The page's visible text, in reading order; a heading is one block. ``read_anyway`` names tags that are
    normally left out (``footer``) and are read here: an address printed in every page's footer is the company's."""
    parser = _Blocks(_SKIPPED - read_anyway)
    try:
        parser.feed(html or "")
        parser.close()
    except (AssertionError, ValueError):
        pass
    parser._flush()
    return parser.blocks


# --- people ---------------------------------------------------------------------------

ROLE = re.compile(
    r"\b(?:chief\s+(?:[a-z&,\-]+\s+){1,4}officer|chief\s+of\s+staff|ceo|cto|cfo|coo|cro|cpo|cmo|cio|ciso|chro|cdo|cco"
    r"|co[- ]?founder|founder|president|[se]?vp|vice\s+president|head\s+of\s+[a-z&]{2,}|managing\s+director"
    r"|managing\s+partner|general\s+manager|general\s+counsel|director|owner|principal"
    r"|partner(?!\s+(?:offers|deals|program|with|ecosystem|portal|network))"
    r"|distinguished\s+engineer)\b", re.I)
_SECTION_OPEN = re.compile(
    r"^(?:meet\s+)?(?:(?:our|the)\s+)?(?:[\w&'’.]+\s+)?(?:leadership(?:\s+team)?|executive\s+(?:team|leadership|officers)"
    r"|management(?:\s+team)?|leaders|executives|founders|founding\s+team|team)\s*:?$", re.I)
_SECTION_CLOSE = re.compile(
    r"\b(?:advisors?|advisory|board|investors?|backed\s+by|our\s+customers|testimonials?|what\s+(?:people|our)"
    r"|in\s+the\s+news|press|our\s+story|careers|open\s+(?:roles|positions)|join\s+us|alumni|former"
    r"|events|blog|podcast|webinars?|resources)\b", re.I)
# After this many blocks without a person, a section opened by a heading is over.
_SECTION_REACH = 40
_NAME_PARTICLES = frozenset({"van", "von", "de", "da", "del", "der", "den", "di", "du", "la", "le", "bin", "al", "y"})
_NOT_NAME_WORDS = frozenset("""
team our about leadership contact services solutions company careers products customers partners news blog privacy
terms home menu search login support sales marketing operations engineering security platform data cloud digital
global group inc llc ltd corp read more learn view click submit download watch request book schedule meet join open
roles story mission values board advisors executive management founder founders chief officer president director
manager head vice senior junior staff principal lead designer engineer developer consultant analyst scientist
architect specialist associate product technology revenue finance people human resources legal design research
strategy growth success customer experience the and for with your their see all new york san francisco london
remote office offices location locations ceo cto cfo coo cmo cpo cro ciso chro vp svp evp fractional interim partner offers deals tools apps integrations
benefits pricing
""".split())
_NAME_SUFFIXES = frozenset({"jr", "jr.", "sr", "sr.", "ii", "iii", "iv", "phd", "ph.d.", "md", "m.d.", "mba", "cpa"})
_QUOTE_MARKS = ('"', "“", "‘", "«")


def is_person_name(value: str) -> bool:
    text = (value or "").strip()
    if not 4 <= len(text) <= 45 or any(ch.isdigit() for ch in text):
        return False
    tokens = text.split()
    while tokens and tokens[-1].lower().strip(",") in _NAME_SUFFIXES:
        tokens.pop()
    if not 2 <= len(tokens) <= 4:
        return False
    for index, token in enumerate(tokens):
        bare = token.strip(",.()\"“”'’")
        if not bare or not all(ch.isalpha() or ch in "-'’." for ch in bare):
            return False
        if bare.lower() in _NAME_PARTICLES and 0 < index < len(tokens) - 1:
            continue
        if bare.lower() in _NOT_NAME_WORDS or not bare[0].isupper():
            return False
    return True


def is_role_title(value: str) -> bool:
    """A short label naming a role, not a sentence that mentions one."""
    text = (value or "").strip()
    if not 2 <= len(text) <= 90 or len(text.split()) > 12 or not ROLE.search(text):
        return False
    return not re.search(r"[.!?](?:\s|$)", text.rstrip(".")) and not text.startswith(_QUOTE_MARKS)


def _is_section_marker(block: Block) -> bool:
    return bool(block.heading) or (len(block.text) <= 40 and len(block.text.split()) <= 5)


def people_in_sections(html: str, *, team_page: bool) -> list[tuple[str, str, str]]:
    """(name, title, excerpt) for each person a leadership section lists.

    On a team or leadership page the whole body counts, apart from advisors,
    boards, investors and the like. Elsewhere only what follows a leadership
    heading counts.

    Some sites print the title above the name. Reading such a page the usual
    way would give every person the next one's title, so both readings are
    made and the one that pairs more people is used for the whole page.
    """
    blocks = text_blocks(html)
    below = _read_people(blocks, team_page=team_page, title_first=False)
    above = _read_people(blocks, team_page=team_page, title_first=True)
    # One such pairing is chance; a page laid out that way repeats it.
    if len(above) < 2:
        return below
    if len(above) > len(below):
        return above
    if len(above) == len(below):
        # A tie: the page's order is whichever pairing starts first.
        first = lambda found: next(
            (i for i, b in enumerate(blocks) if b.text in (found[0][0], found[0][1])), len(blocks))
        return above if first(above) < first(below) else below
    return below


def _read_people(blocks: list[Block], *, team_page: bool, title_first: bool) -> list[tuple[str, str, str]]:
    people: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    open_section, since = team_page, 0
    index = 0
    while index < len(blocks):
        block = blocks[index]
        text = block.text
        name_here = is_person_name(text)
        if not name_here and _is_section_marker(block) and not is_role_title(text):
            if _SECTION_OPEN.match(text):
                open_section, since = True, 0
                index += 1
                continue
            if _SECTION_CLOSE.search(text):
                open_section = False
                index += 1
                continue
        # A board or advisor heading often contains a role word ("Board of Directors").
        if block.heading and re.search(r"\b(?:board|advisors?|investors?)\b", text, re.I):
            open_section = False
        if open_section:
            found = None
            if title_first and is_role_title(text) and not name_here:
                following = blocks[index + 1].text if index + 1 < len(blocks) else ""
                if is_person_name(following):
                    found = (following, text, f"{text}\n{following}")
            elif title_first:
                pass
            elif name_here:
                for offset in (1, 2):
                    if index + offset >= len(blocks):
                        break
                    candidate = blocks[index + offset].text
                    if candidate.casefold() == text.casefold():
                        continue
                    if is_role_title(candidate):
                        found = (text, candidate, f"{text}\n{candidate}")
                    break
            else:
                parts = re.split(r"\s*(?:,|\s[–—|-]\s)\s*", text, maxsplit=1)
                if len(parts) == 2 and is_person_name(parts[0]) and is_role_title(parts[1]):
                    found = (parts[0], parts[1], text)
            quoted = index > 0 and blocks[index - 1].text.startswith(_QUOTE_MARKS)
            if found and not quoted:
                since = 0
                if found[0].casefold() not in seen:
                    seen.add(found[0].casefold())
                    people.append(found)
            else:
                since += 1
                if not team_page and since > _SECTION_REACH:
                    open_section = False
        index += 1
    return people


# --- places ---------------------------------------------------------------------------

_US_STATES = frozenset("""
AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA
RI SC SD TN TX UT VT VA WA WV WI WY DC
""".split())
_US_STATE_NAMES = frozenset("""
alabama alaska arizona arkansas california colorado connecticut delaware florida georgia hawaii idaho illinois
indiana iowa kansas kentucky louisiana maine maryland massachusetts michigan minnesota mississippi missouri montana
nebraska nevada ohio oklahoma oregon pennsylvania tennessee texas utah vermont virginia washington wisconsin wyoming
""".split()) | {"new york", "new jersey", "new hampshire", "new mexico", "north carolina", "north dakota",
                "south carolina", "south dakota", "rhode island", "west virginia"}
_COUNTRIES = frozenset("""
usa us uk england scotland wales ireland canada mexico brazil argentina colombia chile peru france germany spain
portugal italy netherlands belgium switzerland austria sweden norway denmark finland poland czechia romania
hungary greece turkey israel egypt nigeria kenya india pakistan china japan singapore malaysia indonesia
philippines vietnam thailand australia uruguay estonia lithuania latvia ukraine serbia bulgaria
""".split()) | {"united states", "united kingdom", "czech republic", "new zealand", "south korea", "costa rica",
                "south africa", "united arab emirates", "saudi arabia", "hong kong"}
_PLACE = re.compile(
    r"^(?P<city>[A-Z][A-Za-zÀ-ÿ.'’\- ]{1,38}?),\s*(?P<region>[A-Z][A-Za-z.'’\- ]{1,30}?)"
    r"(?:,\s*(?P<country>[A-Z][A-Za-z. ]{1,30}?))?(?=$|\s*[.;,|(]|\s+(?:with|and|where|we)\b)")


def parse_place(text: str) -> Optional[dict[str, str]]:
    """'Austin, TX', 'London, England' or 'Boston, Massachusetts, USA'."""
    match = _PLACE.match((text or "").strip())
    if not match:
        return None
    city, region, country = (part.strip(" .") if part else "" for part in match.group("city", "region", "country"))
    if region in _US_STATES or region.lower() in _US_STATE_NAMES:
        return {"city": city, "state": region, **({"country": country} if country else {})}
    if region.lower().replace(".", "") in _COUNTRIES:
        return {"city": city, "country": region}
    if country and country.lower().replace(".", "") in _COUNTRIES:
        return {"city": city, "state": region, "country": country}
    return None


_HQ_LABEL = re.compile(
    r"^(?:our\s+)?(?:company\s+|global\s+|corporate\s+|world\s+)?(?:headquarters|head\s+office|hq)\s*[:\-–|]\s*(?P<place>.+)$",
    re.I)
_HQ_PROSE = r"(?:\bwe\s+are|\bwe['’]re|\b(?:{names})\s+is|\bcompany)\s+(?:now\s+)?(?:proudly\s+)?headquartered\s+in\s+(?P<place>[^.;()]{{3,60}})"


def _name_pattern(names: tuple[str, ...]) -> str:
    cleaned = sorted({n.strip() for n in names if n and len(n.strip()) >= 3}, key=len, reverse=True)
    return "|".join(re.escape(n).replace(r"\ ", r"\s+") for n in cleaned) or r"(?!x)x"


def headquarters_statement(html: str, names: tuple[str, ...]) -> Optional[tuple[dict[str, str], str]]:
    """A place the page labels as the company's headquarters."""
    prose = re.compile(_HQ_PROSE.format(names=_name_pattern(names)), re.I)
    blocks = text_blocks(html)
    for index, block in enumerate(blocks):
        match = _HQ_LABEL.match(block.text)
        if match:
            place = parse_place(match.group("place"))
            if place:
                return place, block.text
        if re.fullmatch(r"(?:global\s+|corporate\s+)?(?:headquarters|head office|hq)\s*:?", block.text, re.I) \
                and index + 1 < len(blocks):
            place = parse_place(blocks[index + 1].text)
            if place:
                return place, f"{block.text}\n{blocks[index + 1].text}"
        said = prose.search(block.text)
        if said:
            place = parse_place(said.group("place").strip())
            if place:
                return place, block.text[:400]
    return None


# --- a headquarters the company's pages state in other shapes ------------------------------
#
# ``headquarters_statement`` above finds a NEW value: a complete place, in a labelled line. This reads what a
# page says about the company's headquarters so an ALREADY accepted value can be checked against it: a
# sentence ("ActiveCampaign is headquartered in Chicago, with offices in ..."), a labelled address block in a
# contact page or a footer ("Corporate Headquarters 11095 Viking Drive, Eden Prairie, MN 55344"), a map
# marker ("New York HQ"). A place is only ever read from a statement that says "headquarters", "HQ" or "head
# office" about the company itself (its name, "we", "our"): "based in" and "offices in" say nothing here,
# nor do a customer's or a partner's headquarters, a press-release dateline, or a job's location.

@dataclass(frozen=True)
class HqStatement:
    city: str            # as the page spells it ("Avis Drive Ann Arbor" when a street ran into it)
    state: str           # "" when the page names none
    excerpt: str
    kind: str            # "prose" | "label"
    several: bool = False  # the sentence names more than one place as headquarters ("New York and Brussels")


_CAP_WORD = r"[A-Z][A-Za-z.'’\-]*"
_CITY = rf"{_CAP_WORD}(?:\s+(?:of\s+|de\s+)?{_CAP_WORD}){{0,3}}"
_REGION = r"(?:[A-Z]{2}\b|D\.C\.|[A-Z][a-z]+(?:\s[A-Z][a-z]+)?)"
_PLACE_LIST = re.compile(
    rf"(?P<city>{_CITY})(?:\s*,\s*(?P<region>{_REGION}))?(?:\s+\d{{5}}(?:-\d{{4}})?)?")
_HQ_WORDS = re.compile(r"\b(?:headquarter(?:s|ed)|HQ|head\s+office)\b", re.I)
_HQ_PLACE = re.compile(
    r"(?:\bheadquarter(?:s|ed)|\bHQ|\bhead\s+office)\s+(?:(?:is|are)\s+)?(?:now\s+|currently\s+)?"
    r"(?:(?:located|based)\s+)?(?:in|at|on)\s+(?P<place>.{3,90})", re.I)
_OWN_HQ_PLACE = r"(?:{names})['’]s\s+(?P<place>" + _CITY + r"(?:\s*,\s*" + _REGION + r")?)\s+(?:headquarters|HQ|head\s+office)\b"
# "We are headquartered in ...", "Our HQ is in ...", "With our headquarters in ...": the company about itself.
_FIRST_PERSON_HQ = re.compile(
    r"\bwe\s+(?:are|['’]re)\s+(?:\w+\s+){0,2}headquartered\b|\b[Oo]ur\s+(?:\w+\s+){0,2}(?:headquarters|HQ|head\s+office)\b"
    r"|\bwe\s+(?:have\s+)?(?:our\s+)?(?:headquarters|HQ)\b", re.I)
# A sentence that begins "Headquartered in ..." or "Privately held and headquartered in ..." is about the
# company the sentence before it was about.
_PARTICIPLE_START = re.compile(
    r"^(?:privately[- ]held\s+(?:and\s+)?|publicly[- ]traded\s+(?:and\s+)?|family[- ]owned\s+(?:and\s+)?)?"
    r"headquartered\b", re.I)
_POSTAL_THEN_CITY = re.compile(rf"\b\d{{4,5}}(?:-\d{{4}})?\s+(?P<city>{_CITY})")
_ADDRESS_TAIL = re.compile(
    r"(?P<city>[A-Z][A-Za-z.'’\- ]{1,40}?)\s*,\s*(?P<state>[A-Z]{2}|[A-Z][a-z]+(?:\s[A-Z][a-z]+)?)\s+\d{5}(?:-\d{4})?")
_HQ_LABEL_WORDS = re.compile(r"\b(?:headquarters|head\s+office|HQ)\b", re.I)
_REGIONAL_LABEL = re.compile(r"\b(?:regional|northern|southern|eastern|western|apac|emea|latam|europe\w*|asia\w*)\b", re.I)


def _regions(text: str) -> bool:
    return text.strip(" .").lower().replace(".", "") in {r.lower() for r in _US_STATES} \
        or text.strip(" .").lower() in _US_STATE_NAMES or text.strip(" .").lower() in {"dc", "d c"} \
        or text.strip(" .").lower().replace(".", "") in _COUNTRIES


def _places_in(text: str) -> list[tuple[str, str]]:
    """The places a phrase such as "New York City, with ..." or "New York and Brussels, we" begins with."""
    found: list[tuple[str, str]] = []
    rest = (text or "").strip()
    while rest:
        match = _PLACE_LIST.match(rest)
        if not match:
            break
        city, region = match.group("city").strip(" .,"), (match.group("region") or "").strip(" .,")
        if region and not _regions(region):
            region = ""
        if not city or city.lower().replace(".", "") in _COUNTRIES or city.lower() in {"the", "a", "an"}:
            break
        found.append((city, region))
        rest = rest[match.end():].lstrip()
        link = re.match(r"(?:,\s*)?(?:and|&)\s+", rest)
        if not link:
            break
        rest = rest[link.end():]
    return found


def _sentences_of(blocks: list[Block]) -> list[str]:
    out: list[str] = []
    for block in blocks:
        out.extend(part.strip() for part in re.split(r"(?<=[.!?])\s+(?=[A-Z])", block.text) if part.strip())
    return out


def hq_statements(html: str, names: tuple[str, ...]) -> list[HqStatement]:
    """Every place the page says is the company's headquarters, in the shapes described above."""
    blocks = text_blocks(html, read_anyway=frozenset({"footer", "aside"}))
    own = re.compile(rf"\b(?:{_name_pattern(names)})\b", re.I)
    found: list[HqStatement] = []
    own_possessive = re.compile(_OWN_HQ_PLACE.replace("{names}", _name_pattern(names)))
    sentences = _sentences_of(blocks)
    for position, sentence in enumerate(sentences):
        if not _HQ_WORDS.search(sentence) or len(sentence) > 400:
            continue
        context = sentence
        if _PARTICIPLE_START.match(sentence) and position:
            context = f"{sentences[position - 1]} {sentence}"
        if not (own.search(context) or _FIRST_PERSON_HQ.search(sentence)):
            continue
        said = _HQ_PLACE.search(sentence)
        possessive = own_possessive.search(sentence)
        place_text = said.group("place") if said else (possessive.group("place") if possessive else "")
        places = _places_in(place_text)
        if not places and said:
            # "headquarters are located on 9 rue des Colonnes, 75002 Paris, France": a street address, the
            # city follows the postal code.
            after_code = _POSTAL_THEN_CITY.search(place_text)
            places = [(after_code.group("city").strip(), "")] if after_code else []
        if not places:
            continue
        for city, region in places:
            found.append(HqStatement(city, region, sentence[:400], "prose", several=len(places) > 1))
    for index, block in enumerate(blocks):
        text = block.text
        if len(text) > 240 or not _HQ_LABEL_WORDS.search(text):
            continue
        # A regional office labelled with a region ("Northern European Headquarters") is not the company's.
        label = text[:_HQ_LABEL_WORDS.search(text).end()]
        if _REGIONAL_LABEL.search(label) and not re.search(r"\b(?:global|corporate|world)\b", label, re.I):
            continue
        # An address is often laid out one line per block: "1100 Wilson Blvd," / "Ste 2100" / "Rosslyn, VA 22209".
        following: list[str] = []
        for block_after in blocks[index + 1:index + 5]:
            if len(block_after.text) > 80 or _HQ_LABEL_WORDS.search(block_after.text):
                break
            following.append(block_after.text)
        nearby = " ".join([text, *following])[:300]
        tail = text[_HQ_LABEL_WORDS.search(text).end():] + (" " + " ".join(following)
                                                            if not _ADDRESS_TAIL.search(text) else "")
        address = _ADDRESS_TAIL.search(tail)
        if address:
            found.append(HqStatement(address.group("city").strip(), address.group("state").strip(),
                                     nearby[:400], "label"))
            continue
        marker = re.fullmatch(rf"(?P<city>{_CITY})\s+(?:HQ|Headquarters)", text.strip())
        if marker:
            found.append(HqStatement(marker.group("city"), "", text, "label"))
    return found


_OFFICES_MARKER = re.compile(r"\b(?:offices|locations)\b[^.]{0,20}:?$|\boffices\s+in\s*:?$", re.I)


def office_list(html: str) -> Optional[tuple[list[dict[str, str]], str]]:
    """Two or more places listed directly under an offices or locations line."""
    blocks = text_blocks(html)
    for index, block in enumerate(blocks):
        if len(block.text) > 140 or not _OFFICES_MARKER.search(block.text):
            continue
        places: list[dict[str, str]] = []
        lines = [block.text]
        misses = 0
        for following in blocks[index + 1:index + 25]:
            place = parse_place(following.text) if len(following.text) <= 50 else None
            if place is None:
                misses += 1
                if misses > 2:
                    break
                continue
            misses = 0
            entry = {"addressLocality": place["city"]}
            if place.get("state"):
                entry["addressRegion"] = place["state"]
            if place.get("country"):
                entry["country_name"] = place["country"]
            if entry not in places:
                places.append(entry)
                lines.append(following.text)
        if len(places) >= 2:
            return places[:12], "\n".join(lines)
    return None


# --- history --------------------------------------------------------------------------

def _sentences(html: str) -> list[str]:
    found: list[str] = []
    blocks = text_blocks(html)
    for index, block in enumerate(blocks):
        # A statement is often split by a link: "In May 2025," / "Acme was acquired by Big".
        joined = block.text
        if joined.endswith(",") and index + 1 < len(blocks):
            joined = f"{joined} {blocks[index + 1].text}"
        found.extend(part.strip() for part in re.split(r"(?<=[.!?])\s+", joined) if 10 <= len(part.strip()) <= 400)
    return found


def founded_statement(html: str, names: tuple[str, ...]) -> Optional[tuple[int, str]]:
    who = _name_pattern(names)
    pattern = re.compile(
        rf"(?:\b(?:{who}|we|the\s+company)\b[^.]{{0,60}}?\b(?:founded|established)\b[^.]{{0,100}}?\bin"
        rf"|^(?:founded|established)\s+in)\s+((?:19|20)\d\d)\b", re.I)
    for sentence in _sentences(html):
        match = pattern.search(sentence)
        if match:
            return int(match.group(1)), sentence
    return None


_ORG = r"([A-Z][\w&'’\-]*(?:\.[a-z]{2,3})?(?:\s+[A-Z][\w&'’\-]*){0,3})"
_NOT_ORG = frozenset({"we", "it", "the", "today", "in", "a", "an", "this", "january", "february", "march", "april",
                      "may", "june", "july", "august", "september", "october", "november", "december"})


def parent_statement(html: str, names: tuple[str, ...]) -> Optional[tuple[str, str]]:
    """The page says this company was acquired by, or is part of, another."""
    who = _name_pattern(names)
    patterns = (
        re.compile(rf"(?i:\b(?:{who})\b)(?:\s+(?i:was|has\s+been|is\s+being))?\s+(?i:acquired\s+by)\s+{_ORG}"),
        re.compile(rf"(?i:\b(?:{who})\b)\s+(?i:is\s+(?:now\s+)?(?:a\s+)?(?:part|subsidiary|division)\s+of)\s+{_ORG}"),
        re.compile(rf"{_ORG}\s+(?i:(?:has\s+)?acquired)\s+(?i:(?:{who})\b)"),
    )
    own = {re.sub(r"[^a-z0-9]", "", n.lower()) for n in names}
    for sentence in _sentences(html):
        for pattern in patterns:
            match = pattern.search(sentence)
            if not match:
                continue
            parent = match.group(1).strip(" .,")
            if parent.lower() in _NOT_ORG or re.sub(r"[^a-z0-9]", "", parent.lower()) in own:
                continue
            return parent, sentence
    return None


# --- products -------------------------------------------------------------------------

_PRODUCT_PATH = re.compile(r"^/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:site/)?(?:products?|platform)/([a-z0-9][a-z0-9\-]{1,40})/?$", re.I)
_ANCHOR = re.compile(r"""(?is)<a\b[^>]*?\bhref\s*=\s*["']([^"'#?]+)["'?#][^>]*>(.*?)</a>""")


def _squash(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def product_links(html: str, base_url: str, host_ok) -> Optional[tuple[list[str], str]]:
    """Products the site links to under /products/ or /platform/, where the
    link's own text and the page address name the same thing."""
    names: list[str] = []
    proof: list[str] = []
    for match in _ANCHOR.finditer(html or ""):
        absolute = urljoin(base_url, match.group(1).strip())
        parsed = urlparse(absolute)
        found = _PRODUCT_PATH.match(parsed.path or "")
        if not found or not host_ok(parsed.hostname or ""):
            continue
        inner = text_blocks(f"<div>{match.group(2)}</div>")
        if not inner:
            continue
        name = inner[0].text.strip()
        if not 3 <= len(name) <= 40 or _squash(name) != _squash(found.group(1)):
            continue
        if is_navigation_label(name) or _squash(name) in {_squash(n) for n in names}:
            continue
        names.append(name)
        proof.append(f"{name}: {parsed.path}")
        if len(names) >= 10:
            break
    if len(names) < 2:
        return None
    return names, "\n".join(proof)


def places_as_text(value: Any) -> str:
    return ", ".join(str(v) for v in value.values() if v) if isinstance(value, dict) else str(value)
