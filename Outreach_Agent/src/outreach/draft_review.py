"""After a person edits a held draft: is it really personalized now, and what still holds it?

One place for the rule, so every way of editing a draft (an instruction sent to /revise, text typed
and saved by hand, a re-check of what is already there) behaves the same.

A draft sits in ``needs_review`` for independent reasons: the recipient (missing, invalid, accept-all,
unknown, changed), research Research does not stand behind, or because personalization failed (the
static fallback template, ``personalized_from == "template_only"``). An edit can settle only the last:

* the edited message is checked (``check``): a real subject and body, no unresolved placeholder, not the
  fallback template with names filled in, and company-specific content taken from what Research knows;
* the result is recorded and reported (``Settled``): whether personalization is resolved and which other
  holds remain (``other_holds``), so a person can see what is left before deciding;
* **the item never moves forward.** Saving, revising, re-checking or redrafting an email never approves it and
  never moves it to ``pending``: only a person's explicit approval does (``POST /items/{id}/approve``, which
  still requires a usable address and records which one was approved). An edit that clears every hold
  leaves the item in ``needs_review``, ready for that approval;
* **an approved email that is edited goes back.** An item already in ``pending`` whose subject or body is
  changed by any of these routes returns to ``needs_review`` (``send_back_if_edited``) and needs approving
  again: what was approved is not what would be sent. Saving the same text changes nothing.

``pipeline.send_campaign`` still repeats the recipient check for every item immediately before its
email (``recipients.send_block``), and only a person starts a send.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from . import db, personalize, recipients, verified
from .config import Config
from .models import ImportedProspect, OutreachEvent

# What a person's own wording is stored as. 'revision' is also what an instruction-based edit has always
# been stored as (personalize.revise_message).
REVISION, MANUAL = "revision", "manual_edit"
EDITED_SOURCES = frozenset({REVISION, MANUAL})
EDIT_EVENT = "draft_edited"

MIN_BODY_WORDS = 30          # a real message, not a line
MIN_SUBJECT_WORDS = 2
MAX_SUBJECT_CHARS = 200
MIN_SPECIFIC_TERMS = 2       # distinct things Research knows about this company that the message states
GENERIC_SIMILARITY = 0.8     # this close to the fallback template (names aside) is the template

# Reasons an edit does not clear personalization, said to a person.
PROBLEMS: dict[str, str] = {
    "no_prospect": "the company's research is not cached, so the draft cannot be checked",
    "missing_subject": "the subject is empty or too short",
    "invalid_subject": "the subject is too long or has a line break",
    "missing_body": "the message is empty or too short to be a real email",
    "unresolved_placeholder": "the message still has a placeholder such as {{name}} or [Company]",
    "generic_template": "the message is still the generic template with the company's name filled in",
    "no_company_specifics": "the message says nothing specific to this company that Research knows",
}

_PLACEHOLDER = re.compile(
    r"\{\{[^}]*\}\}"
    r"|\{[A-Za-z_ ]{2,40}\}"
    r"|\[[^\]\n]{0,40}\b(?:name|company|first|last|insert|role|title|industry|position|your|their|recipient|"
    r"contact|sender|signature|link|date|city|domain)\b[^\]\n]{0,40}\]"
    r"|<[A-Za-z_ ]{2,30}>"
    r"|%\([a-z_]+\)s"
    r"|\bBODY_UNAVAILABLE\b"
    r"|^\s*(?:SUBJECT|BODY)\s*:"
    r"|\b(?:lorem ipsum|TODO|TBD|FIXME)\b",
    re.IGNORECASE | re.MULTILINE,
)
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9+#&-]*")
# Words every staffing pitch and every company description share: they never show the message is about
# THIS company.
_COMMON = frozenset("""
about above across after again against also although always among and another any are around because been before
being between both but can could did does doing done down during each either else even ever every few for from
further had has have having her here hers him his how however into its itself just like made make makes many may
more most much must myself near never new next not now off often once only onto other others our ours out over
own per same she should since some such than that the their theirs them then there these they this those though
through thus till too under until upon use used uses using very was way were what when where whether which while
who whom whose why will with within without would yet you your yours
company companies business businesses team teams hiring hire hires staffing recruiting recruit recruitment
talent roles role jobs job open opening openings position positions technical technology technologies software
services service solutions solution platform platforms product products customers customer clients client
industry industries market markets help helps helping support support work works working call chat quick
worth fit hello thanks thank best regards sincerely reach reaching touch connect time week day days
delivery model models engagement staff direct embedded faster fill supporting engineers engineering engineer
people global leading leader provider provides providing based
""".split())


@dataclass(frozen=True)
class Verdict:
    """What the check found: ``problems`` (codes of ``PROBLEMS``) and the company-specific ``specifics``
    the message states. Personalized only with no problem."""
    problems: tuple[str, ...] = ()
    specifics: tuple[str, ...] = ()

    @property
    def personalized(self) -> bool:
        return not self.problems


@dataclass
class Settled:
    """What an edit found out about the item, for the response and the Dashboard. ``promoted`` is always
    False: an edit never moves an item (the field stays so older clients keep reading the same answer)."""
    stage: str
    promoted: bool = False
    returned_to_review: bool = False             # an approved (pending) email was edited: it needs approving again
    personalization: str = "not_applicable"      # resolved | unresolved | not_applicable
    problems: list[str] = field(default_factory=list)
    still_held_for: list[str] = field(default_factory=list)
    specifics: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"stage": self.stage, "promoted": self.promoted, "returned_to_review": self.returned_to_review,
                "personalization": self.personalization,
                "problems": self.problems, "problem_messages": [PROBLEMS.get(p, p) for p in self.problems],
                "still_held_for": self.still_held_for}


# --- the content check -------------------------------------------------------------------------------

def _stem(word: str) -> str:
    return word.lower()[:6]


def _terms(text: str) -> set[str]:
    return {_stem(w) for w in _WORD.findall(text or "") if len(w) >= 4 and w.lower() not in _COMMON}


def _words(text: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(text or "")]


def _without_signature(body: str, signature: str) -> str:
    lines = {ln.strip() for ln in (signature or "").splitlines() if ln.strip()}
    return "\n".join(ln for ln in (body or "").splitlines() if ln.strip() not in lines)


def _name_words(prospect: ImportedProspect) -> set[str]:
    out: set[str] = set()
    for value in (prospect.name, prospect.research_domain, prospect.contact_name):
        out |= {w.lower() for w in _WORD.findall(value or "")}
        out |= {w.lower() for w in re.split(r"[.\-]", value or "") if w}
    return out


def _research_text(prospect: ImportedProspect) -> str:
    """What Research knows about the company, as text: nothing here comes from the message under check."""
    prospect = verified.view(prospect)
    score = (prospect.raw_prospect or {}).get("score") or {}
    explanation = score.get("explanation") if isinstance(score, dict) else None
    parts = [prospect.industry, prospect.region, prospect.description, prospect.pain_summary,
             prospect.recommended_angle,
             " ".join(str(r.get("title") or "") for r in (prospect.open_reqs or []) if isinstance(r, dict)),
             " ".join(str(x) for x in explanation) if isinstance(explanation, list) else None]
    return "\n".join(p for p in parts if p)


def check(cfg: Config, prospect: Optional[ImportedProspect], subject: Optional[str], body: Optional[str]) -> Verdict:
    """Is this message genuinely personalized to this company? Never calls a model: the same message and the
    same research always give the same answer, and it can only say no for a stated reason."""
    if prospect is None:
        return Verdict(("no_prospect",))
    problems: list[str] = []
    subject_text = (subject or "").strip()
    if len(_words(subject_text)) < MIN_SUBJECT_WORDS:
        problems.append("missing_subject")
    elif len(subject_text) > MAX_SUBJECT_CHARS or "\n" in subject_text or "\r" in subject_text:
        problems.append("invalid_subject")

    signature = personalize._sender_signature(cfg)
    message = _without_signature(body or "", signature)
    if len(_words(message)) < MIN_BODY_WORDS:
        problems.append("missing_body")
    if _PLACEHOLDER.search(subject_text) or _PLACEHOLDER.search(body or ""):
        problems.append("unresolved_placeholder")
    if problems:
        return Verdict(tuple(problems))

    # The generic template, as it would read for this very company: a message that is that text (names
    # aside) is the failure personalization already had, however it got here.
    baseline = personalize._fallback_template(prospect, signature)
    names = _name_words(prospect)

    def comparable(text: str) -> list[str]:
        return [w for w in _words(_without_signature(text, signature)) if w not in names]

    similarity = difflib.SequenceMatcher(None, comparable(message), comparable(baseline.body), autojunk=False).ratio()
    if similarity >= GENERIC_SIMILARITY:
        return Verdict(("generic_template",))

    # Company-specific: things Research knows that neither the template nor the company's own name carries.
    known = _terms(_research_text(prospect)) - _terms(baseline.body) - {_stem(n) for n in names}
    stated = sorted(_terms(message) & known)
    if len(stated) < MIN_SPECIFIC_TERMS:
        return Verdict(("no_company_specifics",), tuple(stated))
    return Verdict((), tuple(stated))


# --- why an item is held -----------------------------------------------------------------------------

def _last_edit(events: Iterable[OutreachEvent]) -> Optional[OutreachEvent]:
    last = None
    for e in events:
        if e.event_type == EDIT_EVENT:
            last = e
    return last


def unresolved(item: Any, events: Iterable[OutreachEvent]) -> bool:
    """True when personalization is the known reason the item is held: the fallback template is still its
    draft, or an edit was checked and did not clear it."""
    if item.stage != "needs_review":
        return False
    if item.personalized_from == "template_only":
        return True
    if item.personalized_from in EDITED_SOURCES:
        last = _last_edit(events)
        return bool(last and (last.detail or {}).get("personalization") == "unresolved")
    return False


def held_for_personalization(item: Any, events: Iterable[OutreachEvent]) -> bool:
    """True when this edit may settle the hold: ``unresolved``, or an item edited by an earlier version
    that recorded nothing and was not put back into review by a safety check (a changed or unusable
    recipient, an unconfirmed address). Whatever its reason, it still leaves review only through every
    other gate (``other_holds``)."""
    events = list(events)
    if unresolved(item, events):
        return True
    if item.stage != "needs_review" or item.personalized_from != REVISION or _last_edit(events):
        return False
    for e in reversed(events):
        if e.event_type == "stage_change" and e.to_stage == "needs_review":
            detail = e.detail or {}
            if detail.get("send_blocked") or "previous_recipient" in detail:
                return False
            break
    return True


def other_holds(item: Any, prospect: Optional[ImportedProspect]) -> list[str]:
    """Every independent reason, besides personalization, the item must stay in review. Empty means nothing
    else holds it. Same reasons the board shows (``api._recipient_view``)."""
    holds: list[str] = []
    prospect = recipients.for_item(prospect, item)
    reason = recipients.recipient_reason(prospect)
    if reason:
        holds.append(reason)
    elif item.to_email and not recipients.same_address(item.to_email, prospect.contact_email):  # type: ignore[union-attr]
        holds.append("recipient_changed")
    if prospect is not None and prospect.needs_evidence_review:
        holds.append("weak_research")
    if recipients.recipient_unsuitable(prospect):
        holds.append(recipients.UNSUITABLE_RECIPIENT)
    return holds


# --- why a draft is the generic template -------------------------------------------------------------

DRAFT_FAILED_EVENT = "draft_failed"


def record_draft_failure(conn: Any, item_id: str, failure: Any, *, source: str, **extra: Any) -> None:
    """Keep, on the item's audit trail, why its draft is the static template: the model could not answer (no
    key, rejected key, exhausted quota, rate limit, outage, empty or unparseable answer) or there was no research
    to write from. ``failure`` is an ``llm.LlmFailure`` -- fixed vocabulary, never a prompt, an exception text or
    a key. Informational only: it changes no stage and approves nothing. A failure to record it is swallowed (the
    draft itself must not be lost to a bookkeeping error). ``extra`` adds fixed fields to the event, e.g.
    ``kept_existing_draft=True`` when a failed redraft/revision left the previous text untouched."""
    try:
        now = db.utcnow()
        db.add_event(conn, OutreachEvent(
            event_id=f"{item_id}-draftfail-{int(now.timestamp() * 1000000)}", item_id=item_id,
            event_type=DRAFT_FAILED_EVENT, actor="system", detail={**failure.as_detail(), "source": source, **extra},
        ))
    except Exception:  # pragma: no cover - bookkeeping must never break drafting
        pass


def latest_draft_failure(events: Iterable[OutreachEvent]) -> Optional[dict]:
    """The most recent recorded reason (``code``, ``message``, ``source`` ...) a draft fell back to the template, or
    None if none was recorded (an item drafted before this was kept)."""
    last = None
    for e in events:
        if e.event_type == DRAFT_FAILED_EVENT:
            last = e
    return dict(last.detail or {}) if last else None


# --- settling the item after an edit -----------------------------------------------------------------

def _record_edit(conn: Any, item_id: str, *, source: str, personalization: str, problems: list[str],
                 still_held_for: list[str], stage: str) -> None:
    now = db.utcnow()
    db.add_event(conn, OutreachEvent(
        event_id=f"{item_id}-edit-{int(now.timestamp() * 1000000)}", item_id=item_id, event_type=EDIT_EVENT,
        from_stage=stage, to_stage=stage, actor="user",
        detail={"source": source, "personalization": personalization, "problems": problems,
                "still_held_for": still_held_for},
    ))


def send_back_if_edited(conn: Any, item: Any, *, subject: Optional[str], body: Optional[str], source: str) -> bool:
    """Take an approved (``pending``, unsent) email back to ``needs_review`` when its subject or body is being
    changed, so a person approves what will actually be sent. ``item`` is the item as it was BEFORE the edit.
    Saving identical text is not an edit. The old approval stays in the history; a new one is needed (the
    recipient and its verification are re-checked then). Returns whether it moved. Never sends."""
    if getattr(item, "stage", None) != "pending" or getattr(item, "sent_at", None) is not None:
        return False
    same = (subject or "").strip() == (item.subject or "").strip() and (body or "").strip() == (item.body or "").strip()
    if same:
        return False
    db.set_stage(conn, item.item_id, "needs_review", actor="system", detail={
        "reason": "the approved email was edited; it needs approving again", "trigger": source,
        "edited_after_approval": True})
    return True


def settle_after_edit(
    conn: Any, cfg: Config, item: Any, prospect: Optional[ImportedProspect], *,
    subject: Optional[str], body: Optional[str], source: str,
) -> Settled:
    """Record an edit and say whether it cleared personalization and what else still holds the item.
    The item is never moved to ``pending`` here, whatever the edit says (a person approves it); an
    approved (``pending``) item whose text was changed goes back to ``needs_review``.

    ``item`` is the item as it was BEFORE the edit; the new ``subject``/``body`` are already stored (or, for
    a re-check, are what is stored). Never approves, never changes the stage and never sends anything."""
    prospect = recipients.for_item(prospect, item)          # judged against this campaign's own recipient
    if send_back_if_edited(conn, item, subject=subject, body=body, source=source):
        holds = other_holds(item, prospect)
        _record_edit(conn, item.item_id, source=source, personalization="not_applicable", problems=[],
                     still_held_for=holds, stage="needs_review")
        return Settled(stage="needs_review", returned_to_review=True, still_held_for=holds)
    events = db.list_events(conn, item.item_id)
    if not held_for_personalization(item, events):
        _record_edit(conn, item.item_id, source=source, personalization="not_applicable", problems=[],
                     still_held_for=other_holds(item, prospect) if item.stage == "needs_review" else [],
                     stage=item.stage)
        return Settled(stage=item.stage)

    verdict = check(cfg, prospect, subject, body)
    if not verdict.personalized:
        _record_edit(conn, item.item_id, source=source, personalization="unresolved",
                     problems=list(verdict.problems), still_held_for=[], stage=item.stage)
        return Settled(stage=item.stage, personalization="unresolved", problems=list(verdict.problems),
                       specifics=list(verdict.specifics))

    holds = other_holds(item, prospect)
    _record_edit(conn, item.item_id, source=source, personalization="resolved", problems=[],
                 still_held_for=holds, stage=item.stage)
    # Nothing else holds it either: it stays in ``needs_review`` for a person to approve. No stage change, no
    # recipient written, no ``pending`` -- a person's approval is the only way in.
    return Settled(stage=item.stage, personalization="resolved", still_held_for=holds,
                   specifics=list(verdict.specifics))
