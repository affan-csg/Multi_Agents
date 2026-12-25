"""Whether a claim says anything at all, independent of where it was read.

A source can state a sentence word for word and the sentence still establish
nothing: a heading read as a customer's name, or careers-page copy offered as
evidence of a hiring need. These rules only ever lower what a claim counts as.
"""

from __future__ import annotations

import re
from typing import Optional
from .urls import safe_urlparse as urlparse

from .nav_labels import is_navigation_label, normalize_label

# --- customer names -----------------------------------------------------------------

# Words that appear in headings, buttons and slogans, never as a whole
# organisation's name on a customer page.
_NOT_A_NAME = re.compile(
    r"\b(?:browse|read|view|see|explore|discover|watch|learn|download|stories|story|case stud(?:y|ies)"
    r"|customers?|clients?|reviews?|used by|trusted|choose[sn]?|faster|slower|featured|testimonials?"
    r"|companies|how|why|our|your|logo|card|icon|thumbnail|image|photo|avatar)\b", re.I)
_METRIC = re.compile(r"^\W*[$€£]?\d[\d.,]*\s*(?:x|%|\+|k|m|bn?|hrs?|hours?|days?|weeks?)?\W*$|\d\s*(?:%|x\b)", re.I)


def customer_name_problem(name: str, company_name: str = "") -> Optional[str]:
    """Why a string cannot be an organisation named as a customer."""
    text = " ".join(str(name or "").split())
    if not 2 <= len(text) <= 45 or len(text.split()) > 5 or not re.search(r"[A-Za-z]", text):
        return "not shaped like an organisation name"
    if _METRIC.search(text):
        return "a figure, not a name"
    if is_navigation_label(text):
        return "a navigation label"
    if _NOT_A_NAME.search(text):
        return "a heading, button or slogan"
    if company_name and normalize_label(text) == normalize_label(company_name):
        return "the company itself"
    return None


# --- hiring fit -----------------------------------------------------------------------

_ROLE_NOUN = r"(?:roles?|jobs?|positions?|openings?|vacanc(?:y|ies))"
_PLACE_COUNT = re.compile(
    rf"(?=.*\d)(?=.*\b{_ROLE_NOUN}\b)(?=.*\b(?:remote(?:ly|-first|-friendly)?|hybrid|on-?site)\b)", re.I | re.S)
_STAFFING_MODEL = re.compile(
    r"\b(?:contractors?|contract (?:staff|workers|engineers|developers)|staff augmentation|outsourc\w+"
    r"|nearshor\w+|offshor\w+|staffing (?:partners?|agenc(?:y|ies)|vendors?|firms?)"
    r"|implementation partners?|systems? integrators?)\b", re.I)
_FUNCTION = re.compile(
    r"\b(?:engineer\w*|developers?|software|data|machine learning|ml|ai|devops|devsecops|sre"
    r"|reliability|infrastructure|platform|(?:cyber)?security|cloud|product|design\w*|qa"
    r"|quality assurance|architects?|analy(?:st|sts|tics)|scientists?|technical|technology|it"
    r"|r&d|research|sales|marketing|customer (?:success|support)|finance|operations)\b", re.I)
_HIRING_ACT = re.compile(
    r"\b(?:hir(?:e|es|ed|ing)|recruit\w*|headcount|openings?|vacanc(?:y|ies)|seeking|looking for"
    rf"|open (?:[\w&/-]+ ){{0,3}}{_ROLE_NOUN}|(?:lists?|has|have|posts?|advertis\w+) (?:[\w&/-]+ ){{0,4}}{_ROLE_NOUN}"
    rf"|{_ROLE_NOUN} (?:in|across|for)|{_ROLE_NOUN} (?:are |is )?(?:listed|posted|advertised|available)"
    r"|(?:grow|expand|scal|doubl|tripl|add)\w*\b[^.]{0,60}\b(?:teams?|headcount|workforce|staff)"
    rf"|\d+\s+(?:open\s+)?{_ROLE_NOUN})\b", re.I)
_BOILERPLATE = re.compile(
    r"equal[- ]opportunity|regardless of (?:race|gender|age)|inclusive (?:work )?(?:environment|workplace|culture)"
    r"|passionate|love to learn|driven (?:people|individuals)|join (?:us|our (?:team|mission))|our (?:values|culture|mission)"
    r"|great place to work|benefits|perks|work[- ]life|competitive (?:salary|compensation)", re.I)


# A bullet from a job advert ("Build and lead a team of engineers and
# contractors"): it starts with the bare verb, where a statement about a company
# starts with who is doing it.
_JOB_DUTY = re.compile(
    r"^(?:you(?:'ll| will)\s+)?(?:build|lead|manage|mentor|coach|own|drive|develop|partner|collaborate|define"
    r"|design|oversee|ensure|recruit|hire|coordinate|establish|grow|scale|support)\s", re.I)


_DENIES = re.compile(
    r"\b(?:not|no|never|none|without|stop(?:s|ped)?|end(?:s|ed)|paus(?:es|ed)|freeze|froze|frozen|cease[sd]?"
    r"|lay(?:s|ing)? off|laid off|layoffs?|job cuts)\b|n['\u2019]t\b", re.I)


def hiring_contradiction(claims) -> bool:
    """One statement affirms hiring or a staffing arrangement and another denies it."""
    denied = [bool(_DENIES.search(str(c))) for c in claims]
    return any(denied) and not all(denied)


def hiring_fit_problem(text: str) -> Optional[str]:
    """Why a statement does not establish a hiring need or a staffing fit.

    It must name hiring in a specific function, or how the company staffs work.
    """
    claim = " ".join(str(text or "").replace("’", "'").split())
    if not claim:
        return "empty statement"
    if _JOB_DUTY.match(claim):
        return "a duty from one job description, not a statement about how the company staffs work"
    if _STAFFING_MODEL.search(claim):
        return None
    if _PLACE_COUNT.search(claim):
        return "a count of remote or on-site roles says nothing about hiring need"
    if _FUNCTION.search(claim) and _HIRING_ACT.search(claim):
        return None
    if _BOILERPLATE.search(claim):
        return "generic careers-page wording"
    return "names no hiring in a specific function and no staffing arrangement"


# --- one statement, two wordings ------------------------------------------------------
# Fields holding a sentence rather than a figure: a reply routinely states one in
# its value and rewords it in its evidence list. Figures are compared elsewhere.
FREE_TEXT_FIELDS = frozenset({"hiring_service_fit", "description", "industry"})

# A statement carrying one of these, set against one that does not, may say the opposite.
_REVERSAL = re.compile(
    r"\b(?:no|not|never|none|nor|without|only|exclusively|stopped|ceased|paused|frozen|freeze|"
    r"refuses|doesn't|don't|isn't|aren't|won't|cannot|can't)\b"
)
_FILLER = frozenset(
    "the and for with from that this its their his her our are was were has have had into onto "
    "inc llc ltd company which who also such more than over about they them will can may all any "
    "including across".split()
)


def _words(text: str, ignore: frozenset[str]) -> set[str]:
    words = set()
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if len(word) <= 2 or word in _FILLER or word in ignore:
            continue
        # A six-letter stem lets "engineers" meet "engineering" and "extensions"
        # meet "extension"; short words only lose a plural "s".
        words.add(word[:6] if len(word) > 6 else word[:-1] if len(word) > 3 and word.endswith("s") else word)
    return words


def same_statement(first: str, second: str, *, same_source: bool, ignore: tuple[str, ...] = ()) -> bool:
    """True when two texts say one thing: a rewording, not a disagreement.

    Never true when one negates or restricts what the other states, or when they
    give different numbers. Two texts citing the same page need less overlap
    than two citing different pages.
    """
    a, b = " ".join(first.lower().split()), " ".join(second.lower().split())
    if a.strip(" .!;,") == b.strip(" .!;,"):
        return True
    if bool(_REVERSAL.search(a)) != bool(_REVERSAL.search(b)):
        return False
    numbers_a, numbers_b = set(re.findall(r"\d+(?:\.\d+)?", a)), set(re.findall(r"\d+(?:\.\d+)?", b))
    if numbers_a and numbers_b and not (numbers_a <= numbers_b or numbers_b <= numbers_a):
        return False
    skip = frozenset(w for text in ignore for w in re.findall(r"[a-z0-9]+", text.lower()))
    words_a, words_b = _words(a, skip), _words(b, skip)
    if not words_a or not words_b:
        return False
    shared, smaller = len(words_a & words_b), min(len(words_a), len(words_b))
    if smaller >= 2 and shared == smaller:     # one is contained in the other
        return True
    if same_source:
        return shared >= 3 or (shared >= 2 and shared / smaller >= 0.6)
    return shared >= 3 and shared / smaller >= 0.75


def all_same_statement(claims: list[tuple[dict, str | None]], *, ignore: tuple[str, ...] = ()) -> bool:
    """True when every pair of ``(claim, cited page)`` says one thing."""
    texts = [(" ".join(str(v) for v in claim.values()), page) for claim, page in claims]
    return all(
        same_statement(a, b, same_source=bool(page_a) and page_a == page_b, ignore=ignore)
        for index, (a, page_a) in enumerate(texts)
        for b, page_b in texts[index + 1:]
    )


# --- contract wording -----------------------------------------------------------------
# Terms of service say what a contract covers, not what a company sells.

# Fields that describe the business, which a legal page does not do.
DESCRIBES_THE_BUSINESS = frozenset({
    "services", "products", "description", "target_industries", "target_customers", "business_model",
})
_LEGAL_WORDING = re.compile(
    # "“Acme Services” means the ..."
    r"[\"“”][^\"“”]{2,60}[\"“”]\s*(?:\([^)]{0,60}\)\s*)?(?:means|shall mean|has the meaning)\b"
    r"|\b(?:shall mean|has the meanings? (?:set forth|given|ascribed))\b"
    r"|\b(?:as )?(?:defined|set forth|specified) (?:in|under) (?:this|the|an?|each)(?: applicable)? "
    r"(?:agreement|order form|statement of work|sow|exhibit|schedule)\b"
    r"|\b(?:hereunder|hereinafter|hereto|thereunder)\b"
    r"|\bpursuant to (?:this|these|the|an?|each|any)(?: applicable)? "
    r"(?:agreement|terms|order form|statement of work|sow)\b"
    r"|\b(?:under|subject to|in accordance with) (?:this|these) (?:agreement|terms|order form|addendum)\b"
    r"|\b(?:customer|client|licensee|subscriber|vendor|provider|either party|each party|the parties|you)\s+"
    r"(?:shall|agrees? (?:to|that)|acknowledges? (?:and agrees? )?that|hereby)\b"
    r"|\bwill control the (?:method|manner|means)\b|\bmethod and manner of performing\b"
    r"|\bto the (?:maximum|fullest) extent (?:permitted|allowed)\b|\blimitation of liability\b"
    r"|\bthese terms(?: of (?:service|use))? (?:govern|apply to|are entered)\b",
    re.I)
# A path that is a contract or a privacy notice. A product about privacy or
# contracts ("/privacy", "/contract-management") is not one.
_LEGAL_PATH = re.compile(
    r"^/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:(?:legal|policies)/)?"
    r"(?:terms(?:[-_](?:of[-_](?:service|use)|and[-_]conditions|conditions))?|tos|eula|privacy[-_](?:policy|notice)"
    r"|msa|master[-_](?:services?|subscription)[-_]agreement|(?:subscription|license|licence|customer|user)"
    r"[-_](?:agreement|terms)|(?:service|services)[-_]terms|data[-_]processing[-_](?:addendum|agreement)|dpa"
    r"|acceptable[-_]use(?:[-_]policy)?|cookie[-_]policy)(?:\.html?|\.pdf)?(?:/.*)?$"
    r"|^/(?:[a-z]{2}(?:-[a-z]{2})?/)?legal/[^/]*(?:terms|agreement|addendum|policy|eula|notice)[^/]*/?$",
    re.I)


def is_legal_page(url: str) -> bool:
    return bool(_LEGAL_PATH.match(urlparse(str(url or "")).path or ""))


# --- marketing copy where a name belongs ----------------------------------------------
_ADDRESSED_TO_READER = re.compile(r"\b(?:we|we're|we’re|our|you|your|you're|you’re)\b", re.I)


def _not_an_industry(item: str) -> bool:
    return len(item.split()) > 15 or bool(_ADDRESSED_TO_READER.search(item))


def offering_problem(field: str, text: str, url: str = "") -> Optional[str]:
    """Why a statement cannot describe the company's business."""
    if field not in DESCRIBES_THE_BUSINESS:
        return None
    claim = " ".join(str(text or "").split())
    if _LEGAL_WORDING.search(claim):
        return "contract wording, not a description of what the company offers"
    if is_legal_page(url):
        return "taken from a terms or privacy page, not a description of what the company offers"
    if field == "target_industries" and _not_an_industry(claim):
        return "marketing copy, not the name of an industry"
    return None


# Website-instrumentation tags: evidence of the marketing site's build (tag
# managers, CMS, analytics, CDN), not the engineering stack a staffing pitch
# would reference. This is the single source of truth; evidence_strength
# re-exports it as _WEBSITE_TAGS (that module imports this one, not the reverse,
# so the set lives here to avoid an import cycle).
WEBSITE_TAGS = frozenset({
    "google tag manager", "google analytics", "wordpress", "segment", "hubspot", "marketo",
    "hotjar", "drift", "intercom", "webflow", "optimizely", "cloudflare", "next js", "nextjs",
    "gatsby", "contentful", "onetrust", "cookiebot", "6sense", "clearbit", "linkedin insight",
    "facebook pixel", "vwo", "mixpanel", "heap", "fullstory", "zendesk", "wix", "squarespace",
    "jquery", "bootstrap", "font awesome", "google fonts", "new relic", "datadog rum",
})


def _norm_tag(value: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", str(value or "").lower()).strip()


def is_website_tag(value: str) -> bool:
    """True when a technology_stack entry names marketing-site instrumentation
    rather than part of the engineering stack."""
    norm = re.sub(r"\s+", " ", _norm_tag(value))
    return norm in WEBSITE_TAGS


def technology_stack_items(items: list) -> list:
    """The engineering-stack entries, with marketing-site instrumentation (tag
    managers, CMS, analytics, CDN) removed. Returns [] when every entry is such
    a tag -- an all-tags result is not a real technology stack, so recovery
    records it as not-found rather than a false positive."""
    return [item for item in items if not is_website_tag(str(item))]


def usable_items(field: str, items: list, url: str = "") -> list:
    """A list with the entries that are contract wording or marketing copy taken out."""
    if field == "technology_stack":
        return technology_stack_items(items)
    return [item for item in items if offering_problem(field, str(item), url) is None]


# --- an acquisition is not funding ----------------------------------------------------
_ACQUISITION = re.compile(r"\b(?:acquir\w+|acquisition|bought|buys|buyout|merger|merged|take-private)\b", re.I)
_MONEY_RAISED = re.compile(
    r"\b(?:rais\w+|series\s+[a-k]\b|seed|pre-seed|funding|financing|round|invest(?:ed|ment|ments)|grant"
    r"|debt|loan|credit facility|ipo|convertible|equity)\b", re.I)


def acquisition_not_funding(value: str) -> Optional[str]:
    """Why a value that reports a purchase cannot be stored as money the company raised."""
    text = str(value or "")
    if _ACQUISITION.search(text) and not _MONEY_RAISED.search(text):
        return "this describes an acquisition, not money the company raised"
    return None
