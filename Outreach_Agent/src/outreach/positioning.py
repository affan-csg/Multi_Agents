"""CSG positioning guide: what an outreach email may say about CSG, and nothing more.

The guide is ``config/csg_positioning.yaml``. Every claim in it has a ``status``; only a ``confirmed`` claim
is ever shown to the model or counted as supported by the quality check. Nothing here authors a capability:
the file lists what already exists in the repository, marked as waiting for a person to confirm it.

* ``load()`` reads and VALIDATES the file (unique ids, known statuses, a verifiable source on every
  confirmed proof point, compilable ``never_claim`` patterns). A broken guide raises ``PositioningError``;
  ``load_or_empty()`` then falls back to an empty guide that confirms nothing, so a broken file makes emails say
  *less* about CSG, never more -- but never silently: the empty guide carries the reason in ``error``, the failure is
  logged, every draft check reports ``positioning_unavailable`` and ``status()`` (``GET /positioning/status``, the
  Dashboard's banner) says what is wrong with the file.
* ``select_angle`` is deterministic: given a fact sheet it picks which confirmed service claims are
  relevant (practice area, role keywords, delivery fit). With no confirmed service it returns the identity
  claim alone.
* ``mentioned_unconfirmed`` / ``never_claimed`` are what the quality check uses to find a draft that talks
  about a service that is not confirmed, or makes a claim that is banned outright.

Never calls a model and never touches the database or the network.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

import yaml

from .config import asset_path

logger = logging.getLogger(__name__)

CONFIRMED = "confirmed"
STATUSES = frozenset({"confirmed", "needs_confirmation", "disabled"})
KINDS = frozenset({"identity", "practice_area", "engagement_model", "delivery", "proof_point"})


class PositioningError(ValueError):
    """The guide is malformed. Nothing is loaded from it."""


@dataclass(frozen=True)
class Claim:
    id: str
    kind: str
    status: str
    text: str
    source: str = ""
    use_when: dict[str, tuple[str, ...]] = field(default_factory=dict)
    mentions: tuple[str, ...] = ()

    @property
    def confirmed(self) -> bool:
        return self.status == CONFIRMED


@dataclass(frozen=True)
class NeverClaim:
    id: str
    pattern: re.Pattern[str]
    reason: str


@dataclass(frozen=True)
class Angle:
    """What the email may offer: the confirmed claims chosen for this company, in order. ``claims`` always
    holds at least the identity claim when one is confirmed; it is empty only when nothing is confirmed."""
    claims: tuple[Claim, ...] = ()
    reason: str = ""

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(c.id for c in self.claims)

    @property
    def services(self) -> tuple[Claim, ...]:
        return tuple(c for c in self.claims if c.kind != "identity")


@dataclass(frozen=True)
class Positioning:
    claims: tuple[Claim, ...] = ()
    never: tuple[NeverClaim, ...] = ()
    style: dict[str, Any] = field(default_factory=dict)
    # Why this guide is empty although a file was meant to be read ("" for a guide that loaded, and for one that was
    # deliberately empty). Never part of equality: it only explains.
    error: str = field(default="", compare=False)

    @classmethod
    def empty(cls) -> "Positioning":
        return cls()

    def confirmed(self) -> list[Claim]:
        return [c for c in self.claims if c.confirmed]

    def by_id(self, claim_id: str) -> Optional[Claim]:
        return next((c for c in self.claims if c.id == claim_id), None)

    def confirmed_text(self) -> str:
        """The wording of every confirmed claim: what the quality check treats as supported."""
        return "\n".join(c.text for c in self.confirmed())

    def style_value(self, key: str, default: Any) -> Any:
        value = self.style.get(key, default)
        return default if value is None else value

    # --- angle ---------------------------------------------------------------------------------

    def select_angle(self, sheet: Any) -> Angle:
        """Which confirmed claims fit this company. Deterministic: the same fact sheet always gives the same
        angle. ``sheet`` is a ``context.FactSheet`` (only ``roles`` is read)."""
        roles = list(getattr(sheet, "roles", None) or [])
        chosen: list[Claim] = []
        identity = next((c for c in self.confirmed() if c.kind == "identity"), None)
        if identity:
            chosen.append(identity)
        titles = " ".join((getattr(r, "title", "") or "").lower() for r in roles)
        areas = {(getattr(r, "practice_area", None) or "").lower() for r in roles} - {""}
        fits = {(getattr(r, "delivery_fit", None) or "").lower() for r in roles} - {""}
        matched: list[tuple[int, Claim]] = []
        for claim in self.confirmed():
            if claim.kind in ("identity", "proof_point") or not claim.use_when:
                continue
            rule, score = claim.use_when, 0
            if {a.lower() for a in rule.get("practice_areas", ())} & areas:
                score += 3
            if any(k.lower() in titles for k in rule.get("keywords", ())):
                score += 2
            if {f.lower() for f in rule.get("delivery_fit", ())} & fits:
                score += 1
            if score:
                matched.append((score, claim))
        matched.sort(key=lambda pair: (-pair[0], pair[1].id))
        chosen.extend(c for _, c in matched[:2])
        if not chosen:
            return Angle((), "no claim is confirmed")
        if matched:
            return Angle(tuple(chosen), "confirmed services that match the open roles")
        return Angle(tuple(chosen), "no confirmed service matches these roles; identity only")

    # --- checks used by draft_quality ---------------------------------------------------------------

    def mentioned_unconfirmed(self, text: str, *, supported_by: str = "") -> list[Claim]:
        """Claims that are NOT confirmed but whose wording the text uses (a draft talking about nearshore
        delivery when that is not confirmed). A term shared with a confirmed claim does not count, and neither
        does one that the company's own research uses (``supported_by``: a role called "DevOps Engineer" may be
        named as the company's role -- it is the CSG service that must not be claimed)."""
        lowered = (text or "").lower()
        own = (supported_by or "").lower()
        confirmed_terms = {m.lower() for c in self.confirmed() for m in c.mentions}
        out: list[Claim] = []
        for claim in self.claims:
            if claim.confirmed:
                continue
            for term in claim.mentions:
                t = term.lower()
                if t in confirmed_terms or t in own:
                    continue
                if re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", lowered):
                    out.append(claim)
                    break
        return out

    def never_claimed(self, text: str) -> list[tuple[NeverClaim, str]]:
        """Banned claims found in the text, each with the matched words."""
        found: list[tuple[NeverClaim, str]] = []
        for rule in self.never:
            match = rule.pattern.search(text or "")
            if match:
                found.append((rule, match.group(0)))
        return found


# --- loading --------------------------------------------------------------------------------------

def _tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise PositioningError(f"expected a list, got {type(value).__name__}")
    return tuple(str(v) for v in value if str(v).strip())


def parse(data: Any) -> Positioning:
    """Validate a parsed guide and build a ``Positioning``. Raises ``PositioningError`` on any problem."""
    if not isinstance(data, dict):
        raise PositioningError("the positioning guide must be a mapping")
    claims: list[Claim] = []
    seen: set[str] = set()
    for raw in data.get("claims") or []:
        if not isinstance(raw, dict):
            raise PositioningError("every claim must be a mapping")
        cid = str(raw.get("id") or "").strip()
        if not cid:
            raise PositioningError("a claim has no id")
        if cid in seen:
            raise PositioningError(f"duplicate claim id: {cid}")
        seen.add(cid)
        kind, status = str(raw.get("kind") or ""), str(raw.get("status") or "")
        if kind not in KINDS:
            raise PositioningError(f"{cid}: unknown kind {kind!r}")
        if status not in STATUSES:
            raise PositioningError(f"{cid}: unknown status {status!r}")
        text = str(raw.get("text") or "").strip()
        if not text:
            raise PositioningError(f"{cid}: no text")
        source = str(raw.get("source") or "").strip()
        if status == CONFIRMED and not source:
            raise PositioningError(f"{cid}: a confirmed claim must name its source")
        use_when_raw = raw.get("use_when") or {}
        if not isinstance(use_when_raw, dict):
            raise PositioningError(f"{cid}: use_when must be a mapping")
        use_when = {str(k): _tuple(v) for k, v in use_when_raw.items()}
        unknown = set(use_when) - {"practice_areas", "keywords", "delivery_fit"}
        if unknown:
            raise PositioningError(f"{cid}: unknown use_when keys {sorted(unknown)}")
        claims.append(Claim(id=cid, kind=kind, status=status, text=text, source=source,
                            use_when=use_when, mentions=_tuple(raw.get("mentions"))))
    never: list[NeverClaim] = []
    for raw in data.get("never_claim") or []:
        try:
            never.append(NeverClaim(str(raw["id"]), re.compile(str(raw["pattern"]), re.IGNORECASE),
                                    str(raw.get("reason") or "")))
        except (KeyError, TypeError, re.error) as exc:
            raise PositioningError(f"bad never_claim entry: {exc}") from exc
    style = data.get("style") or {}
    if not isinstance(style, dict):
        raise PositioningError("style must be a mapping")
    return Positioning(tuple(claims), tuple(never), dict(style))


_LOCK = threading.Lock()
_CACHE: dict[tuple[str, float], Positioning] = {}


def load(path: Optional[Path] = None) -> Positioning:
    """The guide from ``path`` (default: the packaged ``config/csg_positioning.yaml``), cached until the file
    changes. Raises ``PositioningError`` when it is missing or malformed."""
    try:
        target = Path(path) if path else asset_path("config", "csg_positioning.yaml")
        stamp = (str(target), target.stat().st_mtime)
    except (FileNotFoundError, OSError) as exc:
        raise PositioningError(f"the positioning guide could not be found: {exc}") from exc
    with _LOCK:
        cached = _CACHE.get(stamp)
        if cached is not None:
            return cached
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise PositioningError(f"the positioning guide could not be read: {exc}") from exc
    guide = parse(data)
    with _LOCK:
        _CACHE.clear()
        _CACHE[stamp] = guide
    return guide


_LOGGED: set[str] = set()


def load_or_empty(path: Optional[Path] = None) -> Positioning:
    """``load`` that never raises: a broken or missing guide confirms nothing, and says why (``Positioning.error``).

    The reason is also logged once per distinct problem, so a malformed file is found in the logs and on the
    Dashboard rather than showing up only as emails that say nothing about CSG."""
    try:
        return load(path)
    except PositioningError as exc:
        message = str(exc)
        if message not in _LOGGED:
            _LOGGED.add(message)
            logger.error("CSG positioning guide is unusable, so NO CSG claim is confirmed and drafts say only that CSG "
                         "is a recruiting firm: %s", message)
        return Positioning(error=message)


def status(path: Optional[Path] = None) -> dict[str, Any]:
    """Whether the guide loads, for the Dashboard: ``{"ok", "error", "confirmed_claims", "claims"}``. Reads only."""
    guide = load_or_empty(path)
    return {"ok": not guide.error, "error": guide.error or None, "confirmed_claims": len(guide.confirmed()),
            "claims": len(guide.claims)}


def confirmed_ids(guide: Positioning, ids: Iterable[str]) -> list[str]:
    """The ids in ``ids`` that are confirmed claims of ``guide`` (the rest are unknown or not confirmed)."""
    ok = {c.id for c in guide.confirmed()}
    return [i for i in ids if i in ok]
