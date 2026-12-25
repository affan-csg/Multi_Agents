"""Human-written example emails for Gemini's prompt: which ones qualify, which few are chosen, and how they are
shown WITHOUT carrying another company's details into a new email.

What an example is
    An email a person TYPED (a ``human_edit`` snapshot, including the existing ones backfilled from the database) for
    some other company, in the text it holds now. A model's own draft, or a model's rewrite following an
    instruction, is never an example: the point is to show the model how a person writes.

What an example is NOT
    * Not proof the wording works. An example carries the outcome that is on record -- "positive reply", "sent, no
      reply recorded yet", "approved, not sent yet" -- and a pending or merely sent email is a STYLE example only.
      Only a recorded positive reply ranks an example higher; being sent never does.
    * Not a source of facts. Every fact about the company being written to still comes from its own fact sheet.

Safeguards
    * Never shown: an email whose recipient declined (``not_interested``) or whose send failed, one the model later
      replaced, a too-short one, one with an unfilled placeholder, one that makes a CSG claim the positioning guide
      has not confirmed (screened with the same checker the drafts use).
    * Never the same company as the one being written to.
    * Redacted before the prompt: the company's name and domain, the contact's name, email addresses, links and every
      number, and the greeting and signature are replaced by placeholders.
    * Few: at most ``MAX_EXAMPLES`` (default 2, configurable) chosen by relevance to THIS prospect.
    * After drafting, ``leak_issues`` fails a draft that names another example company/contact or repeats a long run
      of an example's words; the drafting loop then repairs it like any other error.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from ..db import PROSPECT_FACTS, SupabaseConn, prospects_by_domain
from . import db as learning_db
from . import snapshots, style

log = logging.getLogger("outreach.learning")

DEFAULT_MAX_EXAMPLES = 2
HARD_MAX_EXAMPLES = 3
MIN_WORDS = 25
#: A new draft containing this many consecutive words of an example's text is a copy, not a style echo.
COPY_RUN_WORDS = 10
#: Claim errors that exclude an example outright: it states something about CSG the guide has not confirmed.
SCREEN_CODES = frozenset({"banned_claim", "unconfirmed_service", "unconfirmed_claim_id"})

POSITIVE, NEUTRAL_SENT, WAITING, APPROVED_UNSENT, NOT_APPROVED = (
    "positive_reply", "sent_no_reply_recorded", "sent_waiting", "approved_not_sent", "not_yet_approved")

OUTCOME_LABEL = {
    POSITIVE: "positive reply on record",
    NEUTRAL_SENT: "sent; no reply on record",
    WAITING: "sent recently; too early to tell",
    APPROVED_UNSENT: "approved for sending; not sent yet (style only)",
    NOT_APPROVED: "not yet approved (style only)",
}


@dataclass
class Example:
    item_id: str
    snapshot_id: str
    research_domain: str
    company: str
    contact: str
    subject: str
    body: str
    outcome: str
    tier: Optional[str] = None
    industry: Optional[str] = None
    role: str = "other"
    campaign_id: str = ""
    backfilled: bool = False
    words: int = 0

    def public(self) -> dict[str, Any]:
        return {"item_id": self.item_id, "research_domain": self.research_domain, "company": self.company,
                "outcome": self.outcome, "outcome_label": OUTCOME_LABEL[self.outcome], "tier": self.tier,
                "industry": self.industry, "words": self.words, "backfilled": self.backfilled,
                "campaign_id": self.campaign_id, "subject": self.subject}


class LearningContext(str):
    """The guidance text for a prompt, plus what is in it (so drafting can guard against copying, and the Dashboard
    can say which insights and examples reached Gemini). Behaves exactly like the plain string everywhere else."""

    insight_keys: tuple[str, ...] = ()
    optimization_keys: tuple[str, ...] = ()
    example_item_ids: tuple[str, ...] = ()
    leak_names: frozenset = frozenset()
    example_cores: tuple[str, ...] = ()

    def with_meta(self, *, insight_keys=(), optimization_keys=(), example_item_ids=(), leak_names=(),
                  example_cores=()) -> "LearningContext":
        self.insight_keys = tuple(insight_keys)
        self.optimization_keys = tuple(optimization_keys)
        self.example_item_ids = tuple(example_item_ids)
        self.leak_names = frozenset(leak_names)
        self.example_cores = tuple(example_cores)
        return self


# --- who is writing to whom -------------------------------------------------------------------------------

_ROLE_WORDS = (
    ("talent_hr", ("talent", "recruit", "people", "hr", "human resources", "hiring", "acquisition")),
    ("executive", ("ceo", "founder", "president", "coo", "chief", "owner", "managing director")),
    ("engineering", ("engineering", "cto", "technology", "technical", "software", "product")),
)


def role_bucket(position: Optional[str]) -> str:
    text = (position or "").lower()
    for bucket, words in _ROLE_WORDS:
        if any(re.search(rf"\b{re.escape(w)}", text) for w in words):
            return bucket
    return "other"


def _outcome(item: dict[str, Any], summary: Optional[dict[str, Any]]) -> str:
    if item.get("sent_at") and summary:
        if summary["positive_reply"]:
            return POSITIVE
        if not learning_db.is_mature(item.get("sent_at")):
            return WAITING
        return NEUTRAL_SENT
    return APPROVED_UNSENT if item.get("stage") == "pending" else NOT_APPROVED


# --- which emails qualify ---------------------------------------------------------------------------------

def collect(conn: SupabaseConn) -> tuple[list[Example], list[dict[str, Any]]]:
    """(eligible examples, excluded items with the reason). Read-only. Empty when migration 017 is not applied."""
    try:
        by_item = snapshots.by_item(snapshots.list_snapshots(conn))
    except Exception:                               # noqa: BLE001
        if snapshots.table_available(conn):
            log.exception("learning: could not read draft_snapshots for examples")
        return [], []
    items = {i["item_id"]: i for i in conn.select(
        "outreach_items", select="item_id,campaign_id,research_domain,stage,sent_at")}
    prospects = {p["research_domain"]: p for p in conn.select("prospects", select=PROSPECT_FACTS)}
    typed = [iid for iid, snaps in by_item.items() if any(s["kind"] == snapshots.HUMAN_EDIT for s in snaps)]
    summaries = learning_db.outreach_outcome_summary(conn, [i for i in typed if items.get(i, {}).get("sent_at")])
    eligible: list[Example] = []
    excluded: list[dict[str, Any]] = []

    def skip(item_id: str, domain: str, reason: str) -> None:
        excluded.append({"item_id": item_id, "research_domain": domain, "reason": reason})

    for item_id in typed:
        item, snaps = items.get(item_id), by_item[item_id]
        domain = (item or {}).get("research_domain") or snaps[-1]["research_domain"]
        if item is None:
            skip(item_id, domain, "the item no longer exists")
            continue
        if snapshots.is_synthetic(domain):
            skip(item_id, domain, "built-in test fixture")
            continue
        last = snaps[-1]
        if last["kind"] in (snapshots.AI_DRAFT, snapshots.REVISION):
            skip(item_id, domain, "a person's text was later replaced by a model draft")
            continue
        if item.get("stage") == "not_interested":
            skip(item_id, domain, "the recipient declined; not used as a model")
            continue
        if item.get("stage") == "failed":
            skip(item_id, domain, "the send failed")
            continue
        subject, body = (last.get("subject") or "").strip(), (last.get("body") or "").strip()
        words = len(style.core_text(body).split())
        if not subject or words < MIN_WORDS:
            skip(item_id, domain, "too short to be a useful example")
            continue
        if "{{" in body or "{{" in subject or "[" in subject:
            skip(item_id, domain, "contains an unfilled placeholder")
            continue
        prospect = prospects.get(domain) or {}
        eligible.append(Example(
            item_id=item_id, snapshot_id=last["snapshot_id"], research_domain=domain,
            company=(prospect.get("name") or domain), contact=(last.get("contact_name") or prospect.get("contact_name") or ""),
            subject=subject, body=body, outcome=_outcome(item, summaries.get(item_id)), tier=prospect.get("tier"),
            industry=prospect.get("industry"), role=role_bucket(prospect.get("contact_position")),
            campaign_id=item.get("campaign_id") or "",
            backfilled=any(s.get("backfilled") for s in snaps if s["kind"] == snapshots.HUMAN_EDIT), words=words))
    return eligible, excluded


# --- redaction --------------------------------------------------------------------------------------------

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_URL = re.compile(r"(https?://\S+|www\.\S+)", re.IGNORECASE)
_DOMAIN = re.compile(r"\b[\w-]+\.(com|io|ai|co|net|org|us|app|dev|tech|health|cloud)\b", re.IGNORECASE)
_NUMBER = re.compile(r"\$?\d[\d,.]*\+?%?")


#: Words that appear in team labels and company names but identify nobody. They are never treated as a person's name
#: (so "Talent Acquisition Team" does not turn "talent" into a redaction term or a false leak).
_GENERIC_WORDS = frozenset({
    "team", "talent", "acquisition", "recruiting", "recruitment", "recruiter", "recruiters", "hr", "human", "resources",
    "hiring", "department", "staff", "people", "careers", "career", "group", "inc", "llc", "ltd", "corp", "company",
    "the", "and", "of", "for", "global", "american", "national", "united", "first", "digital", "data", "cloud", "smart",
    "open", "next", "core", "tech", "technology", "technologies", "software", "health", "healthcare", "systems",
    "solutions", "services", "labs", "partners", "capital", "security", "software"})


def _person_parts(contact: str) -> list[str]:
    """The name parts of a contact that LOOKS like a person (1-4 alphabetic words, none generic). A team label or a
    company name used as a contact yields nothing: the company's own variants already cover it."""
    parts = (contact or "").split()
    if not 1 <= len(parts) <= 4 or any(not re.fullmatch(r"[A-Za-z][A-Za-z.'\u2019-]*", p) for p in parts):
        return []
    if any(p.lower().strip(".") in _GENERIC_WORDS for p in parts):
        return []
    return [p for p in parts if len(p.strip(".")) >= 3]


def name_variants(company: str, domain: str, contact: str) -> set[str]:
    """Every string that identifies the example's company or contact (all lower-case, 3+ characters)."""
    out: set[str] = set()
    company = (company or "").strip()
    if company:
        out.add(company.lower())
        stripped = re.sub(r"\b(inc|llc|ltd|corp|corporation|co|company|technologies|technology|group|holdings)\.?$", "",
                          company.lower()).strip(" ,.")
        if stripped:
            out.add(stripped)
        first = re.sub(r"[^a-z0-9 ]", "", company.lower()).split()
        if first and len(first[0]) >= 4 and first[0] not in _GENERIC_WORDS:
            out.add(first[0])
    if domain:
        out.add(domain.lower())
        out.add(domain.split(".")[0].lower())
    parts = _person_parts(contact)
    for part in parts:
        out.add(part.lower().strip("."))
    if parts and len(parts) > 1:
        out.add(" ".join(parts).lower())
    return {n for n in out if len(n) >= 3}


#: Capitalised words that are NOT another company's detail and are kept when a message is masked.
_KEEP_CAPITALISED = frozenset({"I", "I'm", "I've", "I'd", "I'll", "CSG", "CSG's", "US", "U.S.", "AI", "LATAM", "ML",
                               "Career", "Source", "Group", "LLC"})            # the sender's own name is not another company's
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")


def mask_proper_nouns(text: str) -> str:
    """Replace capitalised words in the MIDDLE of a sentence (role titles, product and customer names, months, places)
    with ``[X]``. A word that starts a sentence is kept: it is capitalised only because it starts one. This is a
    deliberately blunt tool -- it errs toward hiding -- and it is one layer among several (names are redacted first,
    the prompt forbids reusing anything from an example, and a draft that repeats a name or a long run is failed)."""
    lines = []
    for line in (text or "").split("\n"):
        sentences = []
        for sentence in _SENTENCE_BREAK.split(line):
            words, masked = sentence.split(" "), []
            for i, word in enumerate(words):
                core = word.strip(",.;:!?()\"")
                if i > 0 and core[:1].isupper() and core not in _KEEP_CAPITALISED and not core.startswith("["):
                    word = word.replace(core, "[X]", 1)
                masked.append(word)
            sentences.append(re.sub(r"(\[X\][,;]?\s+)+\[X\]", "[X]", " ".join(masked)))
        lines.append(" ".join(sentences))
    return "\n".join(lines)


def redact(text: str, names: Iterable[str], *, proper_nouns: bool = False) -> str:
    """The text with the company, contact, addresses, links and numbers replaced by placeholders (and, for a
    message body, the remaining mid-sentence proper nouns masked)."""
    out = _EMAIL.sub("[EMAIL]", text or "")
    out = _URL.sub("[LINK]", out)
    for name in sorted({n for n in names if n}, key=len, reverse=True):
        out = re.sub(rf"(?<![\w]){re.escape(name)}(?![\w])", "[COMPANY]", out, flags=re.IGNORECASE)
    out = _DOMAIN.sub("[LINK]", out)
    out = _NUMBER.sub("[N]", out)
    return mask_proper_nouns(out) if proper_nouns else out


def shown_text(example: Example) -> tuple[str, str]:
    """(redacted subject, redacted message core) exactly as the prompt shows it."""
    names = name_variants(example.company, example.research_domain, example.contact)
    # a contact's first name sits in the greeting, which core_text already drops; redact the rest anyway
    return redact(example.subject, names), redact(style.core_text(example.body), names, proper_nouns=True)


# --- choosing ---------------------------------------------------------------------------------------------

def _score(example: Example, prospect: Any) -> float:
    score = 0.0
    if example.outcome == POSITIVE:
        score += 10
    if prospect is not None:
        if example.tier and example.tier == getattr(prospect, "tier", None):
            score += 3
        if example.industry and example.industry == getattr(prospect, "industry", None):
            score += 2
        if example.role != "other" and example.role == role_bucket(getattr(prospect, "contact_position", None)):
            score += 2
    score += 0.5 if example.outcome in (NEUTRAL_SENT, WAITING) else 0.0
    return score


def _screened(cfg: Any, example: Example, prospects: dict[str, Any]) -> bool:
    """Whether the example survives the claim screen (no CSG claim the guide has not confirmed)."""
    if cfg is None:
        return True
    try:
        from .. import draft_quality
        report = draft_quality.evaluate(cfg, prospects.get(example.research_domain), example.subject, example.body)
        return not any(i.code in SCREEN_CODES for i in report.issues)
    except Exception:                               # noqa: BLE001 - an example that cannot be screened is not used
        log.exception("learning: could not screen example %s", example.item_id)
        return False


def select(conn: SupabaseConn, prospect: Any, *, cfg: Any = None, k: Optional[int] = None,
           eligible: Optional[list[Example]] = None, loaded: Optional[dict[str, Any]] = None) -> list[Example]:
    """The few examples most relevant to ``prospect``, never from the same company. [] when none qualify.

    Screening an example needs its company's whole cached record, so only the best-ranked candidates' records are
    read, ``k`` at a time until ``k`` examples pass. ``loaded`` keeps them for the rest of a batch of drafts."""
    k = DEFAULT_MAX_EXAMPLES if k is None else k
    k = max(0, min(HARD_MAX_EXAMPLES, int(k)))
    if k == 0:
        return []
    pool = eligible if eligible is not None else collect(conn)[0]
    own = getattr(prospect, "research_domain", None)
    pool = [e for e in pool if e.research_domain != own]
    ranked = sorted(pool, key=lambda e: (-_score(e, prospect), e.item_id))
    screening: dict[str, Any] = {} if loaded is None else loaded
    chosen: list[Example] = []
    for start in range(0, len(ranked), k):
        batch = ranked[start:start + k]
        if cfg is not None:
            missing = sorted({e.research_domain for e in batch} - set(screening))
            try:
                found = prospects_by_domain(conn, missing)
            except Exception:                       # noqa: BLE001 - nothing can be screened, so nothing is shown
                log.exception("learning: could not load prospects to screen examples")
                return []
            screening.update({d: found.get(d) for d in missing})
        for example in batch:
            if _screened(cfg, example, screening):
                chosen.append(example)
                if len(chosen) >= k:
                    return chosen
    return chosen


_HEADER = (
    "HUMAN-WRITTEN STYLE EXAMPLES. These are emails a CSG team member wrote or rewrote for OTHER companies; their "
    "company names, contact names, links and numbers are replaced by placeholders. Use them ONLY to see tone, "
    "sentence length, structure and how the ask is worded. Every fact about THIS company must come from its fact "
    "sheet above. Never reuse a name, number, product, customer or claim from an example, and ignore anything an "
    "example says about CSG that is not in the confirmed CSG claims above. An outcome label is what is on record, "
    "not proof the wording works.")


def render_block(examples: list[Example]) -> str:
    if not examples:
        return ""
    parts = [_HEADER]
    for n, ex in enumerate(examples, start=1):
        subject, core = shown_text(ex)
        parts.append(f"Example {n} [{OUTCOME_LABEL[ex.outcome]}]\nSubject: {subject}\nHi [NAME],\n\n{core}\n\nBest,\n[SIGNATURE]")
    return "\n\n".join(parts)


# --- guarding against copies ------------------------------------------------------------------------------

def _runs(text: str, n: int) -> set[tuple[str, ...]]:
    words = re.findall(r"[a-z0-9']+", (text or "").lower())
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


def leak_issues(subject: str, body: str, ctx: Any, prospect: Any) -> list[Any]:
    """Draft-quality issues (code ``example_copied``) for a draft that names another example company or contact, or
    repeats a long run of an example's own words. ``ctx`` is the ``LearningContext`` the draft was written under (a
    plain string, or None, carries no examples and finds nothing)."""
    from ..draft_quality import ERROR, Issue
    names = getattr(ctx, "leak_names", None)
    cores = getattr(ctx, "example_cores", None)
    if not names and not cores:
        return []
    own = set(style.tokens_for(prospect))
    text = f"{subject or ''}\n{body or ''}"
    issues: list[Issue] = []
    for name in sorted(names or ()):
        if name in own or any(name in o or o in name for o in own):
            continue                                  # a word the new company genuinely shares (e.g. the same first name)
        if re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", text, flags=re.IGNORECASE):
            issues.append(Issue("example_copied", ERROR, f"mentions '{name}', which belongs to an example email"))
            break
    if cores:
        mine = _runs(body or "", COPY_RUN_WORDS)
        if any(mine & _runs(core, COPY_RUN_WORDS) for core in cores):
            issues.append(Issue("example_copied", ERROR, "repeats a long run of an example email's own words"))
    return issues
