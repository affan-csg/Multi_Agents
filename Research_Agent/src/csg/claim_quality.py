"""Whether a claim says anything at all, independent of where it was read.

A source can state a sentence word for word and the sentence still establish
nothing: a heading read as a customer's name, or careers-page copy offered as
evidence of a hiring need. These rules only ever lower what a claim counts as.
"""

from __future__ import annotations

import re
from typing import Optional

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
    r"|(?:grow|expand|scal|doubl|tripl|add)\w*\b[^.]{0,60}\b(?:teams?|headcount|workforce|staff))\b", re.I)
_BOILERPLATE = re.compile(
    r"equal[- ]opportunity|regardless of (?:race|gender|age)|inclusive (?:work )?(?:environment|workplace|culture)"
    r"|passionate|love to learn|driven (?:people|individuals)|join (?:us|our (?:team|mission))|our (?:values|culture|mission)"
    r"|great place to work|benefits|perks|work[- ]life|competitive (?:salary|compensation)", re.I)


def hiring_fit_problem(text: str) -> Optional[str]:
    """Why a statement does not establish a hiring need or a staffing fit.

    It must name hiring in a specific function, or how the company staffs work.
    """
    claim = " ".join(str(text or "").replace("’", "'").split())
    if not claim:
        return "empty statement"
    if _STAFFING_MODEL.search(claim):
        return None
    if _PLACE_COUNT.search(claim):
        return "a count of remote or on-site roles says nothing about hiring need"
    if _FUNCTION.search(claim) and _HIRING_ACT.search(claim):
        return None
    if _BOILERPLATE.search(claim):
        return "generic careers-page wording"
    return "names no hiring in a specific function and no staffing arrangement"
