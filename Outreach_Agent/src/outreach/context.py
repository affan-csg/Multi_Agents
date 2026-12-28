"""The fact sheet: everything a draft may say about one company, numbered, and nothing else.

Built ONLY from what Outreach already holds for the company (``ImportedProspect`` and the Research payload
cached in ``raw_prospect``): no Research call, no Research change, no model call, no web lookup. A fact that
Research stored without a source link, or flagged as estimated, is left out rather than guessed at.

The sheet has three parts, each item carrying an id the draft can cite (``facts_used``) and the quality
check can verify:

* **Company facts ``F1..Fn``**: the stored description and industry, region, and the few profile fields
  (business category, headquarters, headcount band) that Research recorded with a source link and a
  non-estimated method; plus what the company's current postings state (how many roles, technologies).
  A company whose research Research does not stand behind (``needs_evidence_review``) contributes only
  its description, industry and open roles, never the profile fields.
* **Roles ``R1..R3``**: up to three current openings, best first (the opening's own page, then technical openings in
  the confirmed US / LATAM pools before marketing, sales or content ones, then a practice area, a description),
  near-duplicate titles merged, each with location, employment type, how long it has been
  open and a short cleaned excerpt of its job description (equal-opportunity text, benefits and "about us"
  boilerplate removed).
* **Analyst notes**: Research's ``pain_summary`` / ``recommended_angle``. They are interpretation, not fact:
  the prompt shows them as "do not quote" and the quality check does not treat them as support for a claim.

``FactSheet.support_text()`` is the text the quality check measures a draft against (numbers, technologies,
role titles); it holds facts and roles only.
"""

from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from . import recipients, verified
from .models import ImportedProspect

MAX_ROLES = 3
EXCERPT_CHARS = 280
MAX_DESCRIPTION_CHARS = 360

# Closed vocabulary of technologies the sheet and the quality check recognise by name. A draft that names one
# the research never mentioned is reported (``unsupported_technology``).
TECH_TERMS: tuple[str, ...] = (
    "Python", "Java", "JavaScript", "TypeScript", "Golang", "Rust", "C++", "C#", ".NET", "Ruby", "PHP", "Scala",
    "Kotlin", "Swift", "React", "Angular", "Vue", "Node.js", "Django", "Flask", "Spring", "AWS", "Azure", "GCP",
    "Google Cloud", "Kubernetes", "Docker", "Terraform", "Ansible", "Jenkins", "Kafka", "Spark", "Snowflake",
    "Databricks", "Airflow", "dbt", "PostgreSQL", "MySQL", "MongoDB", "Redis", "Elasticsearch", "Salesforce",
    "SAP", "TensorFlow", "PyTorch", "LLM", "GenAI", "OpenAI", "SQL", "GraphQL", "Linux", "Splunk", "Tableau",
    "Power BI", "ServiceNow", "Workday",
)
# Names that are also ordinary words are matched with their capital letter only.
_CASE_SENSITIVE = frozenset({"Spring", "Swift", "Rust", "Ruby", "Angular", "Workday", "Flask", "Scala", "SAP", "SQL", "PHP"})
_TECH_PATTERNS = {
    t: re.compile(r"(?<![A-Za-z0-9+#.])" + re.escape(t) + r"(?![A-Za-z0-9+#])",
                  0 if (t in _CASE_SENSITIVE or len(t) <= 3) else re.IGNORECASE)
    for t in TECH_TERMS
}

_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")
# Sentences in a job description that say nothing about the work itself.
_BOILERPLATE = re.compile(
    r"equal (?:employment )?opportunity|\bEOE\b|affirmative action|without regard to|protected (?:class|status)|"
    r"reasonable accommodation|disabilit|veteran|background check|drug (?:test|screen)|"
    r"\b(?:salary|compensation|pay range|base pay|\$\s?\d)|\b401\(?k\)?|health(?:care)? (?:insurance|benefits)|"
    r"\bbenefits\b|paid (?:time off|vacation|leave)|\bPTO\b|dental|vision|perks|"
    r"(?:about|who) (?:us|we are)\b|our (?:mission|values|culture)|join (?:us|our team)|"
    r"\bapply (?:now|today|here|online)|click (?:here|the link)|sponsorship|work authori[sz]ation|"
    r"privacy (?:policy|notice)|cookies?\b",
    re.IGNORECASE,
)
_LEVEL = re.compile(r"\b(?:senior|sr|staff|principal|lead|junior|jr|associate|head of|director of|vp of|manager of)\b\.?",
                    re.IGNORECASE)


@dataclass(frozen=True)
class Fact:
    id: str
    text: str
    source: str                # where Outreach got it: "company profile", "research description", "job postings"
    # False for a fact that is only context (the region): it may be mentioned beside a real fact but is not, on
    # its own, anything a personalized email can be written from (see ``FactSheet.has_substance``).
    substantive: bool = True


@dataclass(frozen=True)
class Role:
    id: str
    title: str
    location: Optional[str] = None
    employment_type: Optional[str] = None
    age_days: Optional[int] = None
    own_page: bool = False            # the opening's own page is linked (not just a list of openings)
    practice_area: Optional[str] = None
    delivery_fit: Optional[str] = None
    excerpt: str = ""
    technologies: tuple[str, ...] = ()

    def age_phrase(self) -> str:
        """How long the role has been open, exactly as the fact sheet tells the model ("open about 108 days").
        One source for both the rendered sheet and the evidence a draft's numbers are checked against."""
        return f"open about {self.age_days} days" if self.age_days else ""


@dataclass
class FactSheet:
    company: str
    domain: str
    contact_first_name: str = ""
    contact_role: str = "unknown"          # talent | hr | engineering | executive | other | unknown
    hiring_signal: Optional[str] = None    # 'confirmed' | 'unknown' | None
    facts: list[Fact] = field(default_factory=list)
    roles: list[Role] = field(default_factory=list)
    analyst_notes: list[str] = field(default_factory=list)
    technologies: tuple[str, ...] = ()
    weak_research: bool = False
    other_openings: bool = False           # it has openings, none of them in technology

    @property
    def fact_ids(self) -> list[str]:
        return [f.id for f in self.facts] + [r.id for r in self.roles]

    @property
    def has_substance(self) -> bool:
        """True when there is something real to write a personalized email from: a substantive company fact (what
        it does, its industry, a sourced profile field, its job postings), an open role, or Research's analyst
        notes (its qualification, or why the scoring tool shortlisted it). A region alone is NOT enough -- it says
        where a company is, not what to write to it about -- and neither is a bare tier or score."""
        return bool(any(f.substantive for f in self.facts) or self.roles or self.analyst_notes)

    def support_text(self) -> str:
        """Everything a claim in a draft may rest on: facts and roles (never the analyst notes)."""
        parts = [self.company, self.domain]
        parts += [f.text for f in self.facts]
        for r in self.roles:
            parts += [r.title, r.location or "", r.employment_type or "", r.practice_area or "", r.excerpt,
                      " ".join(r.technologies), r.age_phrase()]
        parts += list(self.technologies)
        return "\n".join(p for p in parts if p)

    def role_titles(self) -> list[str]:
        return [r.title for r in self.roles]

    def render(self) -> str:
        """The block shown to the model."""
        lines = ["COMPANY FACTS (the only facts you may state about the company):"]
        if self.facts:
            lines += [f"{f.id}. {f.text}" for f in self.facts]
        else:
            lines.append("(none recorded)")
        lines.append("")
        lines.append("CURRENT OPEN ROLES (from the company's own job sources):")
        if self.roles:
            for r in self.roles:
                bits = [b for b in (r.location, r.employment_type, r.age_phrase()) if b]
                lines.append(f"{r.id}. {r.title}" + (f" ({'; '.join(bits)})" if bits else ""))
                if r.excerpt:
                    lines.append(f"    From the job description: {r.excerpt}")
        elif self.other_openings:
            lines.append("(their current openings are outside technology hiring: do not mention openings, and do not say "
                         "or imply they are not hiring)")
        elif self.hiring_signal == "unknown":
            lines.append("(no job posting data is available for this company -- this does NOT mean they are not hiring; "
                         "do not say or imply they have no open roles)")
        else:
            lines.append("(no open roles are listed)")
        if self.analyst_notes:
            lines.append("")
            lines.append("ANALYST NOTES (interpretation by an internal tool; do NOT quote or restate them as facts):")
            lines += [f"- {n}" for n in self.analyst_notes]
        return "\n".join(lines)


# --- helpers ----------------------------------------------------------------------------------------

def clean_text(value: Any) -> str:
    """Plain text from possibly-HTML job or company text: tags removed, entities decoded, whitespace collapsed."""
    text = html.unescape(_TAG.sub(" ", str(value or "")))
    return _SPACE.sub(" ", text).strip()


def excerpt(description: Any, limit: int = EXCERPT_CHARS) -> str:
    """A short, boilerplate-free excerpt of a job description: the first sentences that describe the work."""
    text = clean_text(description)
    if not text:
        return ""
    kept: list[str] = []
    total = 0
    for sentence in _SENTENCE.split(text):
        sentence = sentence.strip()
        if len(sentence) < 25 or _BOILERPLATE.search(sentence):
            continue
        if total + len(sentence) > limit and kept:
            break
        kept.append(sentence if len(sentence) <= limit else sentence[: limit - 1].rstrip() + "…")
        total += len(sentence) + 1
        if total >= limit:
            break
    return " ".join(kept)[: limit + 1]


def technologies_in(text: str) -> list[str]:
    """Technologies from the closed vocabulary that ``text`` names, in vocabulary order."""
    return [name for name, pattern in _TECH_PATTERNS.items() if pattern.search(text or "")]


def _title_key(title: str) -> frozenset[str]:
    words = re.findall(r"[a-z0-9+#]+", _LEVEL.sub(" ", title.lower()))
    return frozenset(w for w in words if w not in {"and", "the", "of", "for", "i", "ii", "iii"})


def _similar_titles(a: str, b: str) -> bool:
    ka, kb = _title_key(a), _title_key(b)
    if not ka or not kb:
        return a.strip().lower() == b.strip().lower()
    return len(ka & kb) / len(ka | kb) >= 0.8


def _age_days(posting: dict[str, Any], now: datetime) -> Optional[int]:
    raw = posting.get("posted_at") or posting.get("first_seen")
    if not raw:
        return None
    try:
        when = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    days = (now - when).days
    return days if days >= 0 else None


def _usable_posting(posting: Any) -> bool:
    if not isinstance(posting, dict) or not str(posting.get("title") or "").strip():
        return False
    # A lead a search suggested and no employer page confirmed is never something to write about.
    return str(posting.get("source") or "").lower() != "web_search"


# Which openings fit what CSG has confirmed it does (see ``config/csg_positioning.yaml``): technology hiring, from the US
# onshore and LATAM nearshore pools. Judged from the opening's own title and its
# delivery fit -- nothing is inferred beyond those. An opening outside technology hiring is never put in a draft; one
# outside the confirmed pools is only ordered later.
# Follows the technical practice areas of Research's ICP (Research_Agent/config/icp.yaml: AI/ML, MLOps, data, DevOps,
# DevSecOps/platform, cloud, software, product/PM/BA/QA, security/GRC), judged on the title alone: Research's own tag
# can come from words in the job description, so an office role that mentions "cloud" may carry one.
_TECHNICAL_TITLE = re.compile(
    r"\b(?:engineers?|engineering|developers?|programmers?|architects?|devops|devsecops|sre|site reliability|sdet|swe|"
    r"full[- ]?stack|back[- ]?end|front[- ]?end|infrastructure|scientists?|machine learning|mlops|llm|nlp|computer vision|"
    r"(?:data|business(?: systems?)?|security|risk|grc) analysts?|(?:database|network|cloud|systems?) administrators?|"
    r"head of (?:data|ai|it)|director of (?:data|ai|it)|"
    r"qa|quality assurance|product (?:manager|owner)|(?:project|program|delivery) manager|scrum master|agile coach|"
    r"cyber\s?security|information security|compliance|grc|penetration tester|incident response|ciso|"
    r"chief technology officer|cto)\b", re.IGNORECASE)
# A title that names a technical word but is a go-to-market or customer-facing job ("Developer Marketing Manager",
# "Customer Solutions Engineer", "GTM Engineer, Revenue Operations") is not what a technology search is about.
_NON_TECHNICAL_TITLE = re.compile(
    r"\b(?:marketing|sales|account (?:executive|manager)|business development|sdr|content|brand|customer|recruit(?:er|ing)|"
    r"talent|partnerships?|communications|public relations|gtm|go[- ]to[- ]market|revenue|pre-?sales|"
    r"mechanical|civil|chemical|structural|electrical|manufacturing|construction)\b", re.IGNORECASE)
_OUTSIDE_CONFIRMED_POOLS = frozenset({"pakistan", "other"})


# A title that mixes technology with a business function, or names neither clearly ("Revenue Systems Manager",
# "Solutions Consultant", "GTM Engineer"): the responsibilities decide, not the title.
_HYBRID_TITLE = re.compile(
    r"\b(?:engineers?|developers?|architects?|systems?|platform|solutions?|technical|technology|data|analytics|automation|"
    r"integrations?|implementation|salesforce|crm|erp|it|product|operations)\b", re.IGNORECASE)
# Functions a technology search never covers, whatever tools the description names.
_NEVER_TITLE = re.compile(
    r"\b(?:account (?:executive|manager)|business development|sdr|bdr|recruit(?:er|ing)|talent|sales representative|"
    r"marketing manager|content|brand|communications|public relations|mechanical|civil|chemical|structural|electrical|"
    r"manufacturing|construction)\b", re.IGNORECASE)
# Legal and finance jobs, unless the title says the person builds software for them ("Engineer, Legal Systems").
_OFFICE_TITLE = re.compile(r"\b(?:legal|counsel|paralegal|accountant|accounting)\b", re.IGNORECASE)
_BUILDER_TITLE = re.compile(r"\b(?:engineers?|developers?|architects?)\b", re.IGNORECASE)

# What the person in the role is asked to do. Each entry counts once, however often it appears.
_TECHNICAL_WORK = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"\b(?:write|writing|ship|shipping|develop|developing)\b[^.]{0,40}\b(?:code|software|scripts?)\b",
    r"\b(?:build|building|develop|developing|implement|implementing|maintain|maintaining|own|owning)\b[^.]{0,60}"
    r"\b(?:apis?|services?|applications?|integrations?|pipelines?|infrastructure|microservices|data models?|"
    r"automations?|architecture)\b",
    r"\b(?:design|designing|architect|architecting)\b[^.]{0,50}\b(?:systems?|architecture|apis?|integrations?|schemas?|"
    r"data models?|infrastructure)\b",
    r"\b(?:rest(?:ful)? apis?|graphql|webhooks?|sdks?|middleware|etl|elt|data (?:pipelines?|warehous\w+|model\w*))\b",
    r"\b(?:python|java|javascript|typescript|golang|sql|soql|apex|ruby|scala|kotlin|c\+\+|c#)(?![a-z])",
    r"(?:\b(?:ci/cd|terraform|kubernetes|docker|ansible|infrastructure as code)\b)",
    r"\b(?:debug|debugging|troubleshoot\w*)\b[^.]{0,50}\b(?:code|integrations?|technical|systems?|apis?|infrastructure)\b",
    r"\b(?:machine learning|llms?|model training|inference)\b",
    r"\b(?:vulnerabilit\w+|incident response|security controls?|penetration test\w*|threat model\w*)\b",
    r"\b(?:test automation|automated tests?|unit tests?)\b",
    r"\b(?:administer|administering|configure|configuring|customi[sz]e|customi[sz]ing)\b[^.]{0,50}"
    r"\b(?:systems?|platform|salesforce|netsuite|servers?|networks?|databases?|crm|erp)\b",
))
_SELLING_WORK = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"\bquota\b", r"\bprospecting\b|\boutbound\b|\bcold (?:call|email)", r"\bclos(?:e|ing)\b[^.]{0,30}\bdeals?\b",
    r"\bpipeline generation\b|\bgenerate pipeline\b|\bsales pipeline\b", r"\bupsell\w*|\brenewals?\b|\bcross-sell",
    r"\b(?:revenue|sales) targets?\b|\bbookings\b", r"\bmarketing campaigns?\b|\bdemand generation\b|\blead generation\b",
    r"\bsales cycles?\b|\bdiscovery calls?\b|\bproduct demo\w*",
))
# Sentences about the company's product say nothing about what this person does.
_ABOUT_PRODUCT = re.compile(r"\b(?:our (?:platform|product|solution|software|company|customers)|is (?:a|the) (?:leading|"
                            r"provider)|we (?:are|help|enable|empower|offer|provide))\b", re.IGNORECASE)


def work_signals(description: Any) -> tuple[int, int]:
    """(technical, selling) kinds of work a job description asks the person to do."""
    text = " ".join(s for s in _SENTENCE.split(clean_text(description))
                    if not _BOILERPLATE.search(s) and not _ABOUT_PRODUCT.search(s))
    return (sum(1 for p in _TECHNICAL_WORK if p.search(text)),
            sum(1 for p in _SELLING_WORK if p.search(text)))


# This many kinds of technical work, and more of it than selling, make a hybrid role a technology role.
_MIN_TECHNICAL_WORK = 3


def is_relevant(posting: dict[str, Any]) -> bool:
    """Whether this opening is one CSG recruits for: a technology role.

    A clear technical title counts, unless its description asks for selling and no technical work. A mixed or
    unclear title counts only when its responsibilities are mostly technical; without a description it does not."""
    title = clean_text(posting.get("title"))
    if _NEVER_TITLE.search(title) or (_OFFICE_TITLE.search(title) and not _BUILDER_TITLE.search(title)):
        return False
    technical, selling = work_signals(posting.get("description"))
    if _TECHNICAL_TITLE.search(title) and not _NON_TECHNICAL_TITLE.search(title):
        return not (selling >= 2 and selling > technical)
    if not _HYBRID_TITLE.search(title):
        return False
    if re.search(r"\bsales\b", title, re.IGNORECASE) and selling:     # a sales job that carries a target stays one
        return False
    return technical >= _MIN_TECHNICAL_WORK and technical > selling


def base_title(title: Any) -> str:
    """A title without the place or team hung after it ("Account Executive - Los Angeles")."""
    return re.split(r"\s+[-\u2013\u2014|]\s+|\s*\(", clean_text(title))[0].strip().lower()


def irrelevant_titles(prospect: ImportedProspect) -> list[str]:
    """Titles of this company's openings that no draft may be about."""
    postings = [p for p in posting_pool(prospect) if _usable_posting(p)]
    relevant = {base_title(p.get("title")) for p in postings if is_relevant(p)}
    return sorted({t for p in postings if not is_relevant(p)
                   if " " in (t := base_title(p.get("title"))) and t not in relevant})


def _relevance(posting: dict[str, Any]) -> int:
    """0: a technology opening in (or not known to be outside) the confirmed US / LATAM pools; 1: one that Research
    placed outside them; 2: not a technology opening (never used, see ``build_roles``)."""
    if not is_relevant(posting):
        return 2
    fit = clean_text(posting.get("delivery_fit")).lower()
    return 1 if fit in _OUTSIDE_CONFIRMED_POOLS else 0


def _rank(posting: dict[str, Any], index: int, focus: frozenset[str] = frozenset()) -> tuple[int, ...]:
    return (0 if base_title(posting.get("title")) in focus else 1,
            0 if posting.get("url_kind") == "job" else 1,
            _relevance(posting),
            0 if (posting.get("practice_area") or posting.get("practice_areas")) else 1,
            0 if clean_text(posting.get("description")) else 1,
            index)


def build_roles(postings: list[Any], *, max_roles: int = MAX_ROLES, now: Optional[datetime] = None,
                focus: frozenset[str] = frozenset()) -> list[Role]:
    now = now or datetime.now(timezone.utc)
    usable = [(i, p) for i, p in enumerate(postings or []) if _usable_posting(p) and is_relevant(p)]
    usable.sort(key=lambda pair: _rank(pair[1], pair[0], focus))
    roles: list[Role] = []
    for _, p in usable:
        title = clean_text(p.get("title"))
        if any(_similar_titles(title, r.title) for r in roles):
            continue
        text = clean_text(p.get("description"))
        roles.append(Role(
            id=f"R{len(roles) + 1}", title=title[:120],
            location=clean_text(p.get("location")) or None,
            employment_type=clean_text(p.get("employment_type")) or None,
            age_days=_age_days(p, now), own_page=p.get("url_kind") == "job",
            practice_area=clean_text(p.get("practice_area")) or None,
            delivery_fit=clean_text(p.get("delivery_fit")) or None,
            excerpt=excerpt(text), technologies=tuple(technologies_in(title + " " + text))[:6]))
        if len(roles) >= max_roles:
            break
    return roles


def _sourced(value: Any) -> Optional[str]:
    """The text of a Research provenance value, only when it carries a source link and is not an estimate."""
    if not isinstance(value, dict):
        return None
    if not value.get("url"):
        return None
    if value.get("method") != "reported" and value.get("confidence") != "high":
        return None
    rng = value.get("range")
    if isinstance(rng, dict) and rng.get("min") is not None:
        low, high = rng.get("min"), rng.get("max")
        try:
            text = f"{int(low):,}+" if high is None else (f"{int(low):,}-{int(high):,}" if high != low else f"{int(low):,}")
        except (TypeError, ValueError):
            text = ""
        if text:
            return text
    shown = value.get("value")
    if shown in (None, "", [], {}):
        return None
    return clean_text(shown)[:160] or None


# One line of Research's score explanation: "+8 Hiring: 14 open reqs, 9 in the last 30 days".
_SCORE_LINE = re.compile(r"^\s*[+-]?\d+(?:\.\d+)?\s+(?P<dimension>[^:]{2,40}):\s*(?P<detail>.+?)\s*$")
_SCORE_NOISE = re.compile(r"\b(?:unavailable|unscorable|scaled|rescale[ds]?|cap(?:ped)?|completeness|tier|score[sd]?|"
                          r"scoring|points?)\b", re.IGNORECASE)
MAX_FIT_REASONS = 4


def score_reasons(score: Any) -> str:
    """The reasons Research gave for a company's score, as one plain line, or "" when it recorded none that say anything
    about the company. The points, the tier and the scoring mechanics ("unavailable ...", "scaled 1.4x", "Data
    Completeness") are never kept -- only what was observed ("Hiring: 14 open reqs"), and only from lines that earned
    points. The text is interpretation for the analyst notes, not a fact the draft may state."""
    lines = (score or {}).get("explanation") if isinstance(score, dict) else None
    if isinstance(lines, str):
        lines = [lines]
    kept: list[str] = []
    for line in lines if isinstance(lines, list) else []:
        m = _SCORE_LINE.match(clean_text(line))
        if not m or clean_text(line).lstrip().startswith("-") or m.group("dimension").strip().lower() == "data completeness":
            continue
        detail = m.group("detail").strip()
        if not detail or _SCORE_NOISE.search(detail):
            continue
        kept.append(f"{m.group('dimension').strip()}: {detail}")
        if len(kept) >= MAX_FIT_REASONS:
            break
    return "; ".join(kept)[:400]


def contact_role(prospect: ImportedProspect) -> str:
    fit = recipients.suitability(prospect)
    category = getattr(fit, "category", "unknown") if fit else "unknown"
    if category.startswith("talent") or category.startswith("recruiting"):
        return "talent"
    if category.startswith("hr"):
        return "hr"
    return category or "unknown"


def first_name(prospect: ImportedProspect) -> str:
    """The contact's first name, computed here (never by the model). Empty when none is known."""
    full = (prospect.contact_name or "").strip()
    if not full:
        return ""
    token = re.split(r"[\s,]+", re.sub(r"^(?:dr|mr|mrs|ms|prof)\.?\s+", "", full, flags=re.IGNORECASE))[0]
    token = token.strip(".,;")
    if len(token) < 2 or not re.match(r"^[A-Za-zÀ-ÿ'’-]+$", token):
        return ""
    return token[:1].upper() + token[1:] if token.islower() else token


def posting_pool(prospect: ImportedProspect) -> list[dict[str, Any]]:
    """The openings the sheet may choose its roles from: everything Research handed over (``raw_prospect["postings"]``),
    not just the first ten that import caches in ``open_reqs``. The import keeps the whole list on the record and caches
    its first ten, so ranking only those would hide an engineering role that Research listed eleventh (OneTrust lists 106
    openings, BeyondTrust 34). The full list is used only when it provably EXTENDS the cached one (same openings, same
    order); anything else falls back to the cached list. Nothing is invented or re-labelled: these are Research's own
    records, ranked and capped exactly as before."""
    cached = [p for p in (prospect.open_reqs or []) if isinstance(p, dict)]
    full = (prospect.raw_prospect or {}).get("postings")
    if (isinstance(full, list) and len(full) > len(cached) and all(isinstance(p, dict) for p in full)
            and [p for p in full[:len(cached)]] == cached):
        return list(full)
    return cached


def build(prospect: ImportedProspect, *, max_roles: int = MAX_ROLES, now: Optional[datetime] = None) -> FactSheet:
    """The fact sheet for ``prospect``. Pure: the same prospect always gives the same sheet. Verified facts only."""
    prospect = verified.view(prospect)
    raw = prospect.raw_prospect or {}
    company_raw = raw.get("company") if isinstance(raw.get("company"), dict) else {}
    weak = bool(prospect.needs_evidence_review)
    sheet = FactSheet(
        company=prospect.name or prospect.research_domain, domain=prospect.research_domain,
        contact_first_name=first_name(prospect), contact_role=contact_role(prospect),
        hiring_signal=prospect.hiring_signal, weak_research=weak)

    def add(text: Optional[str], source: str, substantive: bool = True) -> None:
        text = (text or "").strip()
        if text and text.lower() not in {f.text.lower() for f in sheet.facts}:
            sheet.facts.append(Fact(f"F{len(sheet.facts) + 1}", text, source, substantive))

    description = clean_text(prospect.description)
    if description:
        short = description if len(description) <= MAX_DESCRIPTION_CHARS else (
            description[:MAX_DESCRIPTION_CHARS].rsplit(" ", 1)[0].rstrip(",;:") + "…")
        add(f"What {sheet.company} does: {short}", "research description")
    if prospect.industry:
        add(f"Industry: {clean_text(prospect.industry)}", "company profile")
    if prospect.region:
        add(f"Region: {clean_text(prospect.region)}", "company profile", substantive=False)
    if not weak:
        category = _sourced(company_raw.get("business_category"))
        hq = _sourced(company_raw.get("headquarters"))
        size = _sourced(company_raw.get("employee_count"))
        if category and category.lower() != clean_text(prospect.industry).lower():
            add(f"Business category: {category}", "company profile")
        if hq:
            add(f"Headquarters: {hq}", "company profile")
        if size:
            add(f"Headcount: {size} employees", "company profile")

    pool = posting_pool(prospect)
    focus = frozenset(raw.get(verified.ROLE_FOCUS) or ())
    roles = build_roles(pool, max_roles=max_roles, now=now, focus=focus)
    sheet.roles = roles
    if roles and base_title(roles[0].title) in focus:
        sheet.analyst_notes.append(f"Qualification picked the opening {roles[0].id} as the best entry point.")
    # Openings CSG does not recruit for are no reason to write: their count and tools are left out too.
    sheet.other_openings = none_relevant = not roles and any(_usable_posting(p) for p in pool)
    intel = (company_raw.get("research_outcomes") or {}).get("_job_intelligence") if isinstance(
        company_raw.get("research_outcomes"), dict) else None
    if isinstance(intel, dict) and not none_relevant:
        count = intel.get("open_roles")
        if isinstance(count, int) and count > 0:
            add(f"{count} open role{'s' if count != 1 else ''} found on the company's own job sources", "job postings")
        stack = [t.get("name") for t in (intel.get("technologies") or []) if isinstance(t, dict) and t.get("name")]
        if stack:
            add("Technologies named in its current job postings: " + ", ".join(stack[:6]), "job postings")
            sheet.technologies = tuple(str(t) for t in stack[:10])

    for label, value in (("Why they were shortlisted", prospect.pain_summary), ("Suggested angle", prospect.recommended_angle)):
        value = clean_text(value)
        if value:
            sheet.analyst_notes.append(f"{label}: {value[:400]}")
    # Research's own scoring reasons (deterministic scoring output, not a model's guess) are what the earlier
    # drafting pipeline already treated as enough to personalize from. They are shown as an analyst note, never as a
    # fact: the draft may not quote them, and nothing in them counts as support for a claim in the email.
    fit = score_reasons(raw.get("score"))
    if fit:
        sheet.analyst_notes.append(f"What Research recorded about their fit: {fit}")
    return sheet


def sheet_for(cfg: Any, prospect: ImportedProspect, *, now: Optional[datetime] = None) -> FactSheet:
    """The fact sheet a draft for ``prospect`` is written from AND checked against: ``build`` with the configured number
    of cited roles (``personalization.max_open_reqs_cited``). Drafting, revising and every quality check call this, so
    they can never disagree about which roles and facts a draft may rest on."""
    try:
        cap = int((getattr(cfg, "personalization", None) or {}).get("max_open_reqs_cited", MAX_ROLES))
    except (TypeError, ValueError):
        cap = MAX_ROLES
    return build(prospect, max_roles=cap, now=now)


def fingerprint(sheet: FactSheet) -> str:
    """A short stable id for a sheet's content (used to tell whether a draft was written from the same facts)."""
    payload = "|".join([sheet.support_text()])
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:10]
