"""Message personalization: draft a subject + body for one outreach item from
its cached prospect data.

One model, one key: every call goes through ``llm.generate`` (Gemini, using the
single ``GEMINI_API_KEY`` -- see llm.py). There is no Anthropic/Groq/Tavily
tier, no key rotation and no web-search drafting. When Gemini cannot answer,
``draft_message`` falls back to the static template AND says why through
``DraftedMessage.failure`` (a missing key, an exhausted quota, a rejected key,
an outage, an unparseable answer ...), so a generic draft is never a mystery.

`pain_summary`/`recommended_angle` come from the Research Agent's *optional*
`csg qualify` step, which runs separately from scoring/discovery and can
simply not have gotten to a domain yet (or hit a rate limit/error on it) even
though that domain scored A/B and has plenty of other research on file --
industry, description, region, open reqs, contacts, score explanation. That
data is real and LLM-usable on its own, so it is NOT treated as "not enough
information": draft_message uses an LLM to personalize from it directly (see
_render_research_prompt) whenever qualify data is missing but other research
fields are present. The static, non-LLM `_fallback_template` is a last-resort
path, used only when a prospect has neither qualify data nor any other usable
research field, or the model call fails -- so personalization never blocks a
send on missing research data or a missing LLM key, and (because every new
item waits in Manual Review for a person's approval) a template draft is never
sent without being seen.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

from . import context, llm, verified
from .config import Config, asset_path
from .models import ImportedProspect

_PROMPT_PATH = asset_path("prompts", "outreach_email.md")
_RESEARCH_PROMPT_PATH = asset_path("prompts", "outreach_email_from_research.md")
_REVISE_PROMPT_PATH = asset_path("prompts", "outreach_email_revise.md")

_DEFAULT_SENDER_SIGNATURE = (
    "Affan Jan\nCareer Source Group LLC\nAlpharetta, Georgia\nhttps://careersourcegroup.com/"
)


@dataclass
class DraftedMessage:
    subject: str
    body: str
    # 'pain_summary' | 'recommended_angle' -- LLM draft from Research's qualify output.
    # 'research_data' -- LLM draft from other cached research fields (qualify hasn't run/finished).
    # 'web_search' -- HISTORICAL ONLY: drafts written by the removed web-search redraft tier. Existing rows
    #   keep this value so they stay readable; nothing generates it any more.
    # 'template_only' -- static fallback, used only once every other tier above has failed. The
    #   only source that keeps a needs_review item stuck (see ingest.create_campaign_from_prospects).
    # 'revision' -- user-instructed edit of an existing draft.
    personalized_from: str
    # Why the static template was used (None for every LLM draft): a provider failure code from llm.py
    # (no_key, auth, quota_daily, rate_limited, unavailable, empty_response, bad_request, error) or one of
    # 'unparseable' / 'no_research_data'. Informational only: it never changes a stage or an approval.
    failure: Optional[llm.LlmFailure] = None
    # --- pipeline v2 extras (all optional; v1 and the static template leave them at their defaults) ---------------
    # The automatic quality check of this very text (draft_quality.QualityReport). Information only: it never
    # approves, promotes, blocks or sends anything.
    quality: Optional[Any] = None
    # (opening style, closing-ask style) the draft was planned with, so a redraft can avoid repeating them.
    styles: Optional[tuple[str, str]] = None
    # The fact/role ids the model says it relied on (F1, R1 ...), when it answered in the structured form.
    facts_used: Optional[list[str]] = None
    # True when the first draft had problems and one repair attempt produced the kept text.
    repaired: bool = False
    # A revision only: what could not be done as asked and why (shown to the reviewer).
    note: str = ""
    # A revision only: False when the requested change was NOT applied (it would have added an unsupported claim);
    # subject/body are then the unchanged current email.
    applied: bool = True


def _pipeline(cfg: Config) -> str:
    """``personalization.pipeline``: ``v2`` (default) or ``v1`` (the earlier prompts, kept for rollback)."""
    value = str((cfg.personalization or {}).get("pipeline", "v2")).strip().lower()
    return "v1" if value == "v1" else "v2"


def _render_open_reqs(prospect: ImportedProspect, max_reqs: int) -> str:
    """Render the open-req list for an LLM prompt. When there are none, the
    placeholder text must not read as "confirmed not hiring" unless it
    actually is -- `hiring_signal == "unknown"` means Research never
    successfully read this company's job board/careers page at all, so an
    empty list here is an absence of data, not evidence of no hiring need
    (see Research_Agent's models.HiringSignal). Every prompt that includes
    this (outreach_email.md, outreach_email_from_research.md) instructs the model accordingly -- this
    placeholder is what makes that distinction visible to it in the first
    place."""
    lines = []
    for req in (prospect.open_reqs or [])[:max_reqs]:
        title = req.get("title") or "Open role"
        location = req.get("location")
        lines.append(f"- {title}" + (f" ({location})" if location else ""))
    if lines:
        return "\n".join(lines)
    if prospect.hiring_signal == "unknown":
        return "- (no job posting data available for this company -- do not assume they are not hiring)"
    return "- (no open roles listed)"


def _fallback_template(prospect: ImportedProspect, signature: str) -> DraftedMessage:
    """Last-resort, non-LLM fallback: used when the prospect has no research
    data at all to personalize from (see _has_research_signal), or every LLM
    call/parse attempt failed despite data being available (no API key
    configured, network/API error, or an unparseable response). Still
    tailored to whatever we do know about the company (name, industry, open
    roles) rather than a one-size-fits-all pitch -- but this is the one path
    that leaves an item in needs_review (see
    ingest.create_campaign_from_prospects)."""
    prospect = verified.view(prospect)
    name = context.first_name(prospect) or "there"
    company = prospect.name or prospect.research_domain
    industry = prospect.industry

    role_titles = [r.get("title") for r in (prospect.open_reqs or [])
                   if r.get("title") and context.is_relevant(r)][:2]
    if role_titles:
        hook = f"I noticed {company} has open roles like {', '.join(role_titles)}"
    else:
        hook = f"I came across {company}" + (f" and your work in {industry}" if industry else "")

    subject = f"Hiring support for {company}"
    body = (
        f"Hi {name},\n\n"
        f"{hook}. CSG (Career Source Group) is a US talent delivery firm specialised in technology and AI "
        f"hiring, offering direct-hire, contract and contract-to-hire recruitment.\n\n"
        f"Worth a quick 15-minute call to see if there's a fit for {company}?\n\n"
        f"Best,\n{signature}"
    )
    return DraftedMessage(subject=subject, body=body, personalized_from="template_only")



def _parse_llm_output(text: str) -> Optional[tuple[str, str]]:
    subject_match = re.search(r"SUBJECT:\s*(.+)", text)
    body_match = re.search(r"BODY:\s*(.+)", text, re.S)
    if not subject_match or not body_match:
        return None
    return subject_match.group(1).strip(), body_match.group(1).strip()


def _append_learning_context(prompt: str, learning_context: Optional[str]) -> str:
    """Appends the Feedback Learning Agent's structured guidance blurb (see
    learning/context.py) as an extra instruction block, inserted just before
    the final "Return exactly two fields" footer every prompt template ends
    with. A no-op when learning_context is None (no active insight yet, or
    the learning layer is unavailable) -- prompt output is then byte-for-byte
    identical to before this parameter existed. Never hard-codes a specific
    learned sentence; the blurb itself is generated fresh from live insight
    rows -- see rl_prompt.md section 6."""
    if not learning_context:
        return prompt
    return (
        f"{prompt}\n\n"
        f"{learning_context}\n"
        "Apply this guidance only where it fits naturally -- do not force it, "
        "and do not mention that this guidance exists."
    )


def _render_prompt(prospect: ImportedProspect, max_reqs: int, signature: str) -> str:
    template = _PROMPT_PATH.read_text(encoding="utf-8")
    return (
        template
        .replace("{{company_name}}", prospect.name or prospect.research_domain)
        .replace("{{domain}}", prospect.research_domain)
        .replace("{{industry}}", prospect.industry or "unknown")
        .replace("{{contact_name}}", prospect.contact_name or "there")
        .replace("{{contact_position}}", prospect.contact_position or "")
        .replace("{{pain_summary}}", prospect.pain_summary or "not available")
        .replace("{{recommended_angle}}", prospect.recommended_angle or "not available")
        .replace("{{open_reqs}}", _render_open_reqs(prospect, max_reqs))
        .replace("{{signature}}", signature)
    )


def _fit_explanation(prospect: ImportedProspect) -> str:
    """Human-readable reason this company was shortlisted, pulled from the
    Research Agent's own scoring explanation (raw_prospect["score"]
    ["explanation"], a list[str] -- see Research_Agent's ScoreResult) when
    cached, falling back to the bare tier/score. This is deterministic
    scoring output, not an LLM guess, so it's always safe to hand to the
    prompt as grounding."""
    score_row = (prospect.raw_prospect or {}).get("score") or {}
    reasons = score_row.get("explanation")
    if reasons:
        return "\n".join(f"- {r}" for r in reasons)
    if prospect.tier or prospect.score:
        return f"Scored tier {prospect.tier or 'unknown'} ({prospect.score if prospect.score is not None else 'n/a'}/100)."
    return "not available"


def _has_research_signal(prospect: ImportedProspect) -> bool:
    """True when there is at least one real, LLM-usable research field to
    personalize from, even without the optional qualify step's
    pain_summary/recommended_angle. Mirrors what _render_research_prompt
    actually fills in -- if none of these are present there is nothing for
    the LLM to ground a personalized email in, and the static fallback
    template is the honest choice."""
    return bool(
        prospect.description
        or prospect.industry
        or prospect.open_reqs
        or (prospect.raw_prospect or {}).get("score", {}).get("explanation")
    )


def _render_research_prompt(prospect: ImportedProspect, max_reqs: int, signature: str) -> str:
    """Prompt used when qualify hasn't produced a pain_summary/recommended_angle
    for this domain yet, but other research data is available -- see module
    docstring. Lets the LLM infer the angle itself instead of leaving the
    email unpersonalized."""
    template = _RESEARCH_PROMPT_PATH.read_text(encoding="utf-8")
    return (
        template
        .replace("{{company_name}}", prospect.name or prospect.research_domain)
        .replace("{{domain}}", prospect.research_domain)
        .replace("{{industry}}", prospect.industry or "unknown")
        .replace("{{region}}", prospect.region or "unknown")
        .replace("{{contact_name}}", prospect.contact_name or "there")
        .replace("{{contact_position}}", prospect.contact_position or "")
        .replace("{{description}}", prospect.description or "not available")
        .replace("{{fit_explanation}}", _fit_explanation(prospect))
        .replace("{{open_reqs}}", _render_open_reqs(prospect, max_reqs))
        .replace("{{signature}}", signature)
    )


def _render_revise_prompt(
    prospect: ImportedProspect, current_subject: str, current_body: str,
    instruction: str, signature: str,
) -> str:
    template = _REVISE_PROMPT_PATH.read_text(encoding="utf-8")
    return (
        template
        .replace("{{company_name}}", prospect.name or prospect.research_domain)
        .replace("{{domain}}", prospect.research_domain)
        .replace("{{contact_name}}", prospect.contact_name or "there")
        .replace("{{contact_position}}", prospect.contact_position or "")
        .replace("{{current_subject}}", current_subject)
        .replace("{{current_body}}", current_body)
        .replace("{{instruction}}", instruction)
        .replace("{{signature}}", signature)
    )


def _sender_signature(cfg: Config) -> str:
    """The full sign-off block every prompt's {{sender_name}} placeholder is
    filled with -- name, company, location, site. Not just the bare name."""
    sig = cfg.personalization.get("sender_signature")
    return str(sig).strip("\n") if sig else _DEFAULT_SENDER_SIGNATURE


def _call_llm(prompt: str) -> Optional[str]:
    """Compatibility wrapper over ``llm.generate``: the model's text, or None.

    The reason for a None is available from ``llm.last_failure()``. Kept as a
    one-argument function because the drafting, conversation and learning code
    (and their tests) call -- and patch -- exactly this name."""
    return llm.generate(prompt).text


def _attempt_text(prompt: str) -> tuple[Optional[str], Optional[llm.LlmFailure]]:
    """One model call, unparsed. Returns (text, None) or (None, why)."""
    llm.reset_failure()
    text = _call_llm(prompt)
    if text:
        return text, None
    return None, llm.last_failure() or llm.LlmFailure(code="error", message="the model returned no text")


def _attempt(prompt: str) -> tuple[Optional[tuple[str, str]], Optional[llm.LlmFailure]]:
    """One model call, parsed. Returns ((subject, body), None) or (None, why)."""
    text, failure = _attempt_text(prompt)
    if failure is not None:
        return None, failure
    parsed = _parse_llm_output(text or "")
    if parsed:
        return parsed, None
    return None, llm.record_failure("unparseable")


def _attributed(prospect: ImportedProspect):
    """Label this company's Gemini calls with its research run: the campaign's run when the company came from it,
    else the company's own latest import."""
    of_campaign = llm.campaign_run_id()
    run = of_campaign if of_campaign and of_campaign in prospect.research_run_ids else prospect.research_run_id
    return llm.context(domain=prospect.research_domain, run_id=run)


def draft_message(
    cfg: Config, prospect: ImportedProspect, *, learning_context: Optional[str] = None,
    siblings: Any = (), avoid: Optional[tuple[Optional[str], Optional[str]]] = None,
    previous: Optional[tuple[str, str]] = None,
) -> DraftedMessage:
    """Draft a subject+body for one prospect. Never raises on missing
    research data or a missing API key -- falls back to a generic template
    so a send pipeline is never blocked by personalization, and records why
    in ``DraftedMessage.failure``.

    Tiers, richest data first:
    1. pain_summary/recommended_angle (Research Agent's `csg qualify` LLM
       output) -- the ideal case, drives _render_prompt.
    2. No qualify data yet, but other research is on file (industry,
       description, region, open reqs, score explanation) -- drives
       _render_research_prompt so the LLM still writes a genuinely
       personalized email instead of a static one. This is what keeps a
       well-researched A/B-tier company out of manual review just because
       the optional qualify step hasn't run or finished for it yet.
    3. Nothing usable, or the model call failed/was unparseable -- the
       static _fallback_template, with ``failure`` saying which. This is the
       last resort, and the only path that still earns 'needs_review' for
       its own sake (every new item waits for approval anyway).

    There is no web-search tier: a redraft works from the same cached
    research as the first draft, so it can never state anything Research
    did not record.

    Called once per item at campaign-creation time (see
    ingest.create_campaign_from_prospects) -- the drawer preview and the
    actual send both reuse that stored draft rather than calling this again,
    so what a user reviews is guaranteed to be what gets sent, until an
    explicit redraft regenerates it.

    `learning_context`: optional structured guidance blurb from the Feedback
    Learning Agent (see learning/context.py), appended to whichever prompt
    tier actually fires. None (the default -- and what every existing caller
    still passes) leaves every prompt byte-for-byte unchanged from before
    this parameter existed.

    ``siblings`` (the campaign's other drafts), ``avoid`` (the opening/ask styles of the draft being replaced) and
    ``previous`` (its subject and body) are used by pipeline v2 only -- see drafting.py. With
    ``personalization.pipeline: v1`` they are ignored and the earlier prompts below run unchanged.
    """
    prospect = verified.view(prospect)
    if _pipeline(cfg) == "v2":
        from . import drafting
        with _attributed(prospect):
            return drafting.draft(cfg, prospect, learning_context=learning_context, siblings=siblings, avoid=avoid,
                                  previous=previous)
    signature = _sender_signature(cfg)
    max_reqs = int(cfg.personalization.get("max_open_reqs_cited", 3))
    failure: Optional[llm.LlmFailure] = None

    with _attributed(prospect), llm.purpose("drafting"):
        if prospect.pain_summary or prospect.recommended_angle:
            prompt = _append_learning_context(_render_prompt(prospect, max_reqs, signature), learning_context)
            parsed, failure = _attempt(prompt)
            if parsed:
                subject, body = parsed
                source = "pain_summary" if prospect.pain_summary else "recommended_angle"
                return DraftedMessage(subject=subject, body=body, personalized_from=source)
            # The model failed even though we had qualify data -- still try the research-signal path
            # below, since industry/description/open_reqs may still let us produce a real draft. Not
            # when the failure would simply repeat (no key, rejected key, spent daily quota).

        if _has_research_signal(prospect) and not (failure and failure.code in llm.FATAL_CODES):
            prompt = _append_learning_context(_render_research_prompt(prospect, max_reqs, signature), learning_context)
            parsed, failure = _attempt(prompt)
            if parsed:
                subject, body = parsed
                return DraftedMessage(subject=subject, body=body, personalized_from="research_data")

    if failure is None:
        failure = llm.LlmFailure(code="no_research_data", purpose="drafting")
    template = _fallback_template(prospect, signature)
    template.failure = failure
    return template


def revise_message(
    cfg: Config, prospect: ImportedProspect, *,
    current_subject: str, current_body: str, instruction: str,
    learning_context: Optional[str] = None, siblings: Any = (),
) -> DraftedMessage:
    """Edit an already-drafted email per a user's free-text instruction,
    instead of generating a new one from scratch. Requires the model --
    raises RuntimeError (with the specific reason) if it cannot answer, since
    there's no sensible template fallback for an arbitrary edit instruction.

    `learning_context`: see draft_message's docstring -- same optional,
    additive guidance blurb, same no-op behavior when None.

    Pipeline v2 (the default) edits with the company's fact sheet, the confirmed CSG claims and the draft's known
    quality issues, never adds an unsupported claim (``DraftedMessage.applied`` is then False and ``note`` says why)
    and may explain in ``note`` what it could not do; see drafting.revise."""
    prospect = verified.view(prospect)
    if _pipeline(cfg) == "v2":
        from . import drafting
        with _attributed(prospect):
            return drafting.revise(cfg, prospect, current_subject=current_subject, current_body=current_body,
                                   instruction=instruction, learning_context=learning_context, siblings=siblings)
    signature = _sender_signature(cfg)
    prompt = _append_learning_context(
        _render_revise_prompt(prospect, current_subject, current_body, instruction, signature),
        learning_context,
    )
    with _attributed(prospect), llm.purpose("revision"):
        parsed, failure = _attempt(prompt)
    if not parsed:
        assert failure is not None
        if failure.code == "unparseable":
            raise RuntimeError("LLM response could not be parsed into SUBJECT/BODY")
        raise RuntimeError(f"could not revise this message: {failure}")

    subject, body = parsed
    return DraftedMessage(subject=subject, body=body, personalized_from="revision")
