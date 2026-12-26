"""Draft pipeline v2: fact sheet -> positioning -> style plan -> model -> assemble -> quality check -> one repair.

``personalize.draft_message`` / ``revise_message`` hand off to this module when ``personalization.pipeline`` is
``v2`` (the default; ``v1`` keeps the earlier prompts byte for byte, for rollback). Everything here sits on the
one model door, ``llm.generate``, through ``personalize._attempt`` (so every Phase 0 guarantee holds: one key, a
reason for every failure, no web search, hermetic tests).

What v2 adds, in order:

1. **Fact sheet** (``context.build``): the numbered facts and up to three open roles the draft may state.
2. **Positioning** (``positioning``): only *confirmed* CSG claims are shown; ``select_angle`` picks which fit.
3. **Style plan**: an opening style and a closing-ask style chosen by CODE from closed lists, constrained by the
   facts that exist and rotated across the campaign (by how many drafts it already has) and away from the
   previous draft on a redraft -- variety by construction, not by hoping the model varies.
4. **Structured output**: the model returns JSON (subject, body paragraphs, the fact and claim ids it used). A
   plain ``SUBJECT:/BODY:`` answer is still accepted. The greeting (the contact's first name, computed here) and
   the exact signature are added by code, so a whole class of format failures cannot happen.
5. **Quality gate** (``draft_quality.evaluate``) with the campaign's other drafts as siblings; when it finds errors
   or repetition the model is asked ONCE to fix exactly those problems (at most two model calls per draft) and the
   better of the two drafts is kept. A draft that still has problems is kept WITH them attached -- the check
   never blocks, approves or sends anything.
6. **Revision** uses the same sheet, the confirmed claims and the existing draft's known issues, may only add
   supported statements, explains in ``note`` what it could not do, and never applies a change that would add an
   unsupported claim.

A model failure still returns the static template with the reason, exactly as before (Phase 0).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from . import context, draft_quality, llm, personalize, positioning
from .config import Config, asset_path
from .models import ImportedProspect

_PROMPT = asset_path("prompts", "outreach_email_v2.md")
_REVISE_PROMPT = asset_path("prompts", "outreach_email_revise_v2.md")

# --- the style plan: closed lists, chosen by code ----------------------------------------------------

# name -> (instruction shown to the model, what must exist for it to be offered)
OPENING_STYLES: dict[str, tuple[str, str]] = {
    "role_observation": ("Open with one specific observation about one of the listed open roles (R1, R2 or R3): what it is, "
                         "or how long it has been open if the sheet says so.", "roles"),
    "company_focus": ("Open with something specific about what the company does, taken from a company fact, then connect it "
                      "to the hiring it implies.", "facts"),
    "hiring_picture": ("Open with the picture across the listed roles: what they have in common (a practice area, a "
                       "technology, a location) rather than one role.", "roles2"),
    "direct_question": ("Open with one short, specific question about how they are covering a listed role. It must be a "
                        "question a real person could answer.", "roles"),
}
CTA_STYLES: dict[str, tuple[str, str]] = {
    "short_call": ("Close by asking whether a short intro call would be worthwhile.", ""),
    "open_question": ("Close with one question about whether hiring for these roles is something they are working on "
                      "right now.", "roles"),
    "share_approach": ("Close by offering to send a short outline of how CSG would approach these roles, if useful.", "roles"),
    "right_person": ("Close by asking whether they are the right person for this, or who is.", "not_talent"),
}


def _eligible(table: dict[str, tuple[str, str]], sheet: context.FactSheet) -> list[str]:
    have = {"": True, "facts": bool(sheet.facts), "roles": bool(sheet.roles), "roles2": len(sheet.roles) >= 2,
            "not_talent": sheet.contact_role not in ("talent", "hr")}
    return [name for name, (_text, needs) in table.items() if have.get(needs, False)]


def choose_styles(sheet: context.FactSheet, *, position: int,
                  avoid: Optional[tuple[Optional[str], Optional[str]]] = None) -> tuple[str, str]:
    """(opening style, closing-ask style) for the draft that is number ``position`` in its campaign. Deterministic:
    the same sheet, position and ``avoid`` always give the same pair. A style the previous draft used is skipped
    while another is eligible."""
    openings = _eligible(OPENING_STYLES, sheet) or ["company_focus"]
    ctas = _eligible(CTA_STYLES, sheet) or ["short_call"]
    avoid_open, avoid_cta = avoid or (None, None)
    o_order = [openings[(position + i) % len(openings)] for i in range(len(openings))]
    c_start = position + position // max(len(OPENING_STYLES), 1)
    c_order = [ctas[(c_start + i) % len(ctas)] for i in range(len(ctas))]
    opening = next((o for o in o_order if o != avoid_open), o_order[0])
    cta = next((c for c in c_order if c != avoid_cta), c_order[0])
    return opening, cta


# --- prompt rendering ---------------------------------------------------------------------------------

def _csg_block(guide: positioning.Positioning, angle: positioning.Angle) -> str:
    claims = guide.confirmed()
    if not claims:
        return "(nothing is confirmed. Say only that CSG is a recruiting firm and offer a conversation. Add nothing else about CSG.)"
    lines = [f"{c.id}: {c.text}" for c in claims if c.kind != "proof_point" or c.id in angle.ids]
    proofs = [c for c in claims if c.kind == "proof_point"]
    lines += [f"{c.id} (proof point, cite exactly): {c.text}" for c in proofs if c.id not in angle.ids]
    lines.append("Nothing else about CSG may be stated: no other services, locations, results, clients, numbers or processes.")
    return "\n".join(lines)


def _angle_line(angle: positioning.Angle) -> str:
    if not angle.claims:
        return "CSG angle: no CSG claim is confirmed; say only that CSG is a recruiting firm and offer a conversation."
    services = angle.services
    if services:
        return ("CSG angle: the relevant confirmed claims are " + ", ".join(c.id for c in angle.claims)
                + ". Lead with these, in plain words. The other confirmed claims listed above may be named briefly where "
                "they fit; nothing outside that list may be said about CSG.")
    return "CSG angle: use only the identity claim (" + ", ".join(angle.ids) + "); do not describe any service."


def _contact_line(sheet: context.FactSheet) -> str:
    who = sheet.contact_first_name or "the contact (name unknown)"
    kind = {"talent": "owns recruiting", "hr": "works in HR", "engineering": "is an engineering leader",
            "executive": "is an executive"}.get(sheet.contact_role, "role unclear: do not assume they own recruiting")
    return f"{who}, who {kind}"


def _used_block(siblings: Iterable[draft_quality.Sibling], sig: str, limit: int = 6) -> str:
    """The openings and closing asks of the campaign's recent drafts, so this one does not repeat them."""
    rows = []
    for sib in list(siblings)[-limit:]:
        _g, core, _t = draft_quality.split_email(sib.body, sig)
        opening, ask = draft_quality._opening(core), draft_quality._closing_ask(core)
        if opening:
            rows.append(f'- opening: "{opening[:140]}"' + (f' | ask: "{ask[:120]}"' if ask else ""))
    if not rows:
        return ""
    return ("* Already used in this campaign (do NOT reuse these openings or asks, or their phrasing):\n"
            + "\n".join(rows) + "\n")


def _previous_block(previous: Optional[tuple[str, str]]) -> str:
    if not previous:
        return ""
    subject, body = previous
    return ("* This is a REDRAFT. The previous version is below; write something clearly different (new opening, new "
            "subject, new ask wording) while staying inside the fact sheet.\n"
            f"  Previous subject: {subject}\n  Previous body: {re.sub(chr(10) + '+', ' / ', body.strip())[:600]}\n")


def render_prompt(
    cfg: Config, prospect: ImportedProspect, sheet: context.FactSheet, guide: positioning.Positioning,
    angle: positioning.Angle, styles: tuple[str, str], *, learning_context: Optional[str] = None,
    siblings: Iterable[draft_quality.Sibling] = (), previous: Optional[tuple[str, str]] = None,
    feedback: Optional[list[str]] = None,
) -> str:
    opts = draft_quality.settings(cfg)
    sig = personalize._sender_signature(cfg)
    template = _PROMPT.read_text(encoding="utf-8")
    learning = ""
    if learning_context:
        learning = (f"{learning_context}\nApply this guidance only where it fits naturally and never conflicts with the "
                    "rules above; do not mention that this guidance exists.\n")
    prompt = (
        template
        .replace("{{fact_sheet}}", sheet.render())
        .replace("{{csg_block}}", _csg_block(guide, angle))
        .replace("{{contact_description}}", _contact_line(sheet))
        .replace("{{angle}}", _angle_line(angle))
        .replace("{{opening_style}}", OPENING_STYLES[styles[0]][0])
        .replace("{{cta_style}}", CTA_STYLES[styles[1]][0])
        .replace("{{already_used}}", _used_block(siblings, sig))
        .replace("{{previous_draft}}", _previous_block(previous))
        .replace("{{target_words}}", str(guide.style_value("target_body_words", "70 to 120")))
        .replace("{{max_subject}}", str(int(opts["max_subject_chars"])))
        .replace("{{learning_context}}", learning)
    )
    if feedback:
        prompt += ("\n\n# FIX THESE PROBLEMS\n\nYour previous attempt had the problems below. Write the email again with every "
                   "one fixed, keeping everything else inside the rules above:\n" + "\n".join(f"- {f}" for f in feedback) + "\n")
    return prompt


# --- reading the model's answer -------------------------------------------------------------------------

@dataclass
class Parsed:
    subject: str
    body: str
    facts_used: Optional[list[str]] = None
    csg_claims: Optional[list[str]] = None
    note: str = ""
    structured: bool = False


def _json_object(text: str) -> Optional[dict[str, Any]]:
    cleaned = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", (text or "").strip(), flags=re.IGNORECASE)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(cleaned[start:end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _ids(value: Any) -> Optional[list[str]]:
    if value is None:
        return None
    if not isinstance(value, list):
        return []
    return [str(v).strip() for v in value if str(v).strip()]


def parse_answer(text: str) -> Optional[Parsed]:
    """The model's answer as subject/body (+ ids, note): JSON first, then the older ``SUBJECT:``/``BODY:`` form."""
    obj = _json_object(text)
    if obj is not None:
        subject, body = obj.get("subject"), obj.get("body")
        if isinstance(subject, str) and isinstance(body, str) and subject.strip() and body.strip():
            return Parsed(subject.strip(), body.strip(), _ids(obj.get("facts_used")), _ids(obj.get("csg_claims")),
                          str(obj.get("note") or "").strip(), structured=True)
        return None
    legacy = personalize._parse_llm_output(text or "")
    return Parsed(legacy[0], legacy[1]) if legacy else None


def assemble(first_name: str, middle: str, signature: str) -> str:
    """Greeting + the model's paragraphs + sign-off + the exact signature, all added by code. Any greeting,
    sign-off or signature the model wrote anyway is removed first, so each appears exactly once."""
    _greeting, core, _tail = draft_quality.split_email(middle, signature)
    core = re.sub(r"\n{3,}", "\n\n", (core or middle).strip())
    greeting = f"Hi {first_name}," if first_name else "Hi there,"
    return f"{greeting}\n\n{core}\n\nBest,\n{signature}"


def ensure_signature(body: str, signature: str) -> str:
    """A revised email with the signature exactly once, last. Untouched when it already is."""
    if draft_quality._count_block(body, signature) == 1 and body.rstrip().endswith(signature.strip().splitlines()[-1].strip()):
        return body
    greeting, core, _tail = draft_quality.split_email(body, signature)
    parts = ([greeting] if greeting else []) + [core.strip()] + [f"Best,\n{signature}"]
    return "\n\n".join(p for p in parts if p)


# --- one attempt -----------------------------------------------------------------------------------------

def _guard_examples(report: draft_quality.QualityReport, subject: str, body: str, learning_context: Any,
                    prospect: ImportedProspect) -> None:
    """Fail a draft that carries another company's details out of a human-written example in the prompt: its name or
    contact, or a long run of the example's own words. The added error makes the ordinary repair attempt fix it, exactly
    like an unsupported claim. A context with no examples (or a plain string) finds nothing."""
    if not getattr(learning_context, "example_cores", None) and not getattr(learning_context, "leak_names", None):
        return
    from .learning import examples as learning_examples
    for issue in learning_examples.leak_issues(subject, body, learning_context, prospect):
        if not any(i.code == issue.code and i.detail == issue.detail for i in report.issues):
            report.issues.append(issue)



def _source(prospect: ImportedProspect) -> str:
    if prospect.pain_summary:
        return "pain_summary"
    if prospect.recommended_angle:
        return "recommended_angle"
    return "research_data"


def _template(prospect: ImportedProspect, signature: str, failure: llm.LlmFailure) -> personalize.DraftedMessage:
    template = personalize._fallback_template(prospect, signature)
    template.failure = failure
    return template


def draft(
    cfg: Config, prospect: ImportedProspect, *, learning_context: Optional[str] = None,
    siblings: Iterable[draft_quality.Sibling] = (), avoid: Optional[tuple[Optional[str], Optional[str]]] = None,
    previous: Optional[tuple[str, str]] = None, guide: Optional[positioning.Positioning] = None,
) -> personalize.DraftedMessage:
    """One draft through the v2 pipeline. Never raises for a provider problem: the static template comes back with
    the reason in ``failure``."""
    signature = personalize._sender_signature(cfg)
    sibling_list = list(siblings)
    sheet = context.sheet_for(cfg, prospect)
    if not sheet.has_substance:
        return _template(prospect, signature, llm.LlmFailure(code="no_research_data", purpose="drafting"))
    guide = guide if guide is not None else positioning.load_or_empty()
    angle = guide.select_angle(sheet)
    styles = choose_styles(sheet, position=len(sibling_list), avoid=avoid)

    def attempt(feedback: Optional[list[str]], style_pair: tuple[str, str]):
        prompt = render_prompt(cfg, prospect, sheet, guide, angle, style_pair, learning_context=learning_context,
                               siblings=sibling_list, previous=previous, feedback=feedback)
        # Attribute every Gemini attempt to the company for the AI usage per-company
        # breakdown. Label only; never affects drafting.
        with llm.context(domain=prospect.research_domain), llm.purpose("drafting"):
            parsed_text, failure = personalize._attempt_text(prompt)
        if failure is not None:
            return None, None, failure
        parsed = parse_answer(parsed_text)
        if parsed is None:
            return None, None, llm.record_failure("unparseable")
        body = parsed.body if not parsed.structured and draft_quality._GREETING.match(parsed.body or "") else \
            assemble(sheet.contact_first_name, parsed.body, signature)
        report = draft_quality.evaluate(cfg, prospect, parsed.subject, body, sheet=sheet, guide=guide,
                                        siblings=sibling_list, facts_used=parsed.facts_used, csg_claims=parsed.csg_claims)
        _guard_examples(report, parsed.subject, body, learning_context, prospect)
        return (parsed.subject, body, parsed), report, None

    first, report, failure = attempt(None, styles)
    if failure is not None:
        return _template(prospect, signature, failure)
    subject, body, parsed = first
    chosen_styles = styles
    repaired = False
    # Up to ``repair_attempts`` more tries while the draft still has something unresolved (an error, repeated wording,
    # weak or generic writing). Every try is judged by the SAME checker and kept only if it scores strictly better, so
    # nothing is ever accepted by loosening a rule; a failed attempt leaves the best draft so far exactly as it is.
    quality_opts = cfg.personalization.get("quality") or {}
    tries = 0 if quality_opts.get("repair", True) is False else max(0, min(3, int(draft_quality.settings(cfg)["repair_attempts"])))
    for _ in range(tries):
        if not report.needs_improvement():
            break
        next_styles = choose_styles(sheet, position=len(sibling_list) + 1, avoid=chosen_styles) if report.repetition else chosen_styles
        retry, retry_report, retry_failure = attempt(report.improvement_feedback(), next_styles)
        if retry_failure is not None:
            break                                   # the model could not answer: keep what we have
        if retry_report.score < report.score:
            (subject, body, parsed), report, chosen_styles, repaired = retry, retry_report, next_styles, True
    return personalize.DraftedMessage(
        subject=subject, body=body, personalized_from=_source(prospect), quality=report,
        styles=chosen_styles, facts_used=parsed.facts_used, repaired=repaired)


# --- revision ---------------------------------------------------------------------------------------------

# Errors that mean the revision ADDED something the research or the positioning guide does not support.
CLAIM_ERRORS = frozenset({"unsupported_number", "unsupported_technology", "unsupported_hiring_claim", "banned_claim",
                          "unconfirmed_service", "unknown_fact_id", "unconfirmed_claim_id", "internal_jargon",
                          "example_copied"})


def claim_key(issue: draft_quality.Issue) -> tuple[str, str]:
    """What an error is ABOUT, so two errors of one category are told apart: an unsupported claim is its category
    plus the claim itself ("banned_claim", "we've helped"; "unsupported_number", the quantity), any other error is
    its category alone. A revision is judged on these keys, never on the category by itself."""
    if issue.code not in CLAIM_ERRORS:
        return (issue.code, "")
    detail = " ".join((issue.detail or "").lower().split())
    if issue.code == "unsupported_number":
        detail = draft_quality.norm_number(detail)         # "$200,000" and "200,000" are one claim
    return (issue.code, detail)


def _revise_prompt(cfg: Config, sheet: context.FactSheet, guide: positioning.Positioning, subject: str, body: str,
                   instruction: str, issues: list[str], signature: str, learning_context: Optional[str],
                   feedback: Optional[list[str]] = None) -> str:
    opts = draft_quality.settings(cfg)
    learning = ""
    if learning_context:
        learning = (f"{learning_context}\nApply this guidance only where it fits naturally and never conflicts with the "
                    "rules above; do not mention that this guidance exists.\n")
    angle = guide.select_angle(sheet)
    prompt = (
        _REVISE_PROMPT.read_text(encoding="utf-8")
        .replace("{{fact_sheet}}", sheet.render())
        .replace("{{csg_block}}", _csg_block(guide, angle))
        .replace("{{current_subject}}", subject)
        .replace("{{current_body}}", body)
        .replace("{{issues}}", "\n".join(f"- {i}" for i in issues) if issues else "(none found)")
        .replace("{{instruction}}", instruction)
        .replace("{{signature}}", signature)
        .replace("{{max_words}}", str(int(opts["max_body_words"])))
        .replace("{{max_subject}}", str(int(opts["max_subject_chars"])))
        .replace("{{learning_context}}", learning)
    )
    if feedback:
        prompt += ("\n\n# FIX THESE PROBLEMS\n\nYour previous revision added the problems below. Make the requested change "
                   "again WITHOUT them; if the request cannot be met with the facts and claims above, make the smallest "
                   "supported change and explain in `note`:\n" + "\n".join(f"- {f}" for f in feedback) + "\n")
    return prompt


def revise(
    cfg: Config, prospect: ImportedProspect, *, current_subject: str, current_body: str, instruction: str,
    learning_context: Optional[str] = None, siblings: Iterable[draft_quality.Sibling] = (),
    guide: Optional[positioning.Positioning] = None,
) -> personalize.DraftedMessage:
    """Edit an existing draft per an instruction, using the fact sheet, the confirmed claims and the draft's own
    known issues. Raises ``RuntimeError`` (with the reason) when the model cannot answer, as before. A revision that
    would ADD an unsupported claim is never applied: the result then has ``applied=False``, the text unchanged and a
    ``note`` saying what could not be added."""
    signature = personalize._sender_signature(cfg)
    sheet = context.sheet_for(cfg, prospect)
    guide = guide if guide is not None else positioning.load_or_empty()
    sibling_list = list(siblings)
    before = draft_quality.evaluate(cfg, prospect, current_subject, current_body, sheet=sheet, guide=guide,
                                    siblings=sibling_list)
    known = [f"{i.message}" + (f" ({i.detail})" if i.detail else "") for i in before.issues]

    def attempt(feedback: Optional[list[str]]):
        prompt = _revise_prompt(cfg, sheet, guide, current_subject, current_body, instruction, known, signature,
                                learning_context, feedback)
        with llm.purpose("revision"):
            text, failure = personalize._attempt_text(prompt)
        if failure is not None:
            return None, failure
        parsed = parse_answer(text)
        if parsed is None:
            return None, llm.record_failure("unparseable")
        body = ensure_signature(parsed.body, signature)
        report = draft_quality.evaluate(cfg, prospect, parsed.subject, body, sheet=sheet, guide=guide,
                                        siblings=sibling_list, facts_used=parsed.facts_used, csg_claims=parsed.csg_claims)
        _guard_examples(report, parsed.subject, body, learning_context, prospect)
        return (parsed, body, report), None

    first, failure = attempt(None)
    if failure is not None:
        if failure.code == "unparseable":
            raise RuntimeError("LLM response could not be parsed into SUBJECT/BODY")
        raise RuntimeError(f"could not revise this message: {failure}")
    parsed, body, report = first
    # What the draft ALREADY had stays allowed; anything else is new -- including a second, different claim of a
    # category the draft already had an error in.
    old_keys = {claim_key(i) for i in before.errors}

    def introduced(rep: draft_quality.QualityReport) -> list[draft_quality.Issue]:
        return [i for i in rep.errors if claim_key(i) not in old_keys]

    if introduced(report):
        retry, retry_failure = attempt([f"{i.message}" + (f" ({i.detail})" if i.detail else "") for i in introduced(report)])
        if retry_failure is None and len(introduced(retry[2])) < len(introduced(report)):
            parsed, body, report = retry
    note = parsed.note
    unsupported = [i for i in introduced(report) if i.code in CLAIM_ERRORS]
    if unsupported:
        what = "; ".join(f"{i.message.rstrip('.')}" + (f" ({i.detail})" if i.detail else "") for i in unsupported[:3])
        return personalize.DraftedMessage(
            subject=current_subject, body=current_body, personalized_from="revision", quality=before, applied=False,
            note=("The change was not applied because it would add something the company's research or the approved CSG "
                  f"positioning does not support: {what}. Edit the email by hand if you want to say it anyway."))
    return personalize.DraftedMessage(
        subject=parsed.subject, body=body, personalized_from="revision", quality=report, note=note,
        facts_used=parsed.facts_used)
