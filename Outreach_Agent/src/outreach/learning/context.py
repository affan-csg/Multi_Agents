"""Builds the guidance injected into draft/revise prompts (see personalize.py's `learning_context` param and
conversation/responder.py's equivalent). Never hard-codes a specific sentence -- always generated from live
`learning_insights` rows and from human-written example emails, per rl_prompt.md section 6: "Do NOT hard-code
individual learned sentences into the email generator. Use structured learning/context instead."

What goes in, and only this:

1. **Active insights** (up to 5) -- each said with its DIRECTION and its evidence ("emails in group X had a higher
   reply rate than group Y: 12% of 20 vs 5% of 15 sent emails; an observed correlation"), or, for an editing habit,
   as what reviewers do ("not validated against replies"). A pattern too thin to be `active` is never injected.
2. **The Optimization layer's strategy insights** (up to 5), unchanged.
3. **A few human-written style examples** (``examples.py``): at most two by default, chosen by relevance to the
   company being written to, redacted, never from that company, each labelled with the outcome on record.

Every injection is logged (``usage.py``) so the Dashboard can show whether an insight or an example actually
reached a prompt. When nothing qualifies the result is None and the prompt is byte-for-byte what it was.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from ..db import SupabaseConn
from . import db as learning_db
from . import examples as examples_mod
from . import usage
from .engine import recompute_insights
from .models import LearningInsight

log = logging.getLogger("outreach.learning")

_HEADER = (
    "Based on prior outreach performance, the following patterns have been "
    "observed (use as guidance, not hard rules):"
)
_RANK = {"high": 2, "medium": 1, "low": 0}


def select_insights(conn: SupabaseConn, *, max_insights: int = 5, recompute: bool = True) -> list[LearningInsight]:
    """The ``active`` insights that would be injected now, strongest first."""
    if recompute:
        recompute_insights(conn)
    insights = learning_db.list_insights(conn, status="active")
    # Strongest first: confidence, then how much evidence, then how pronounced (an editing habit's share, or the gap
    # between two groups), then the key -- so a tie never picks an arbitrary subset.
    ranked = sorted(insights, key=lambda i: (-_RANK.get(i.confidence, 0), -i.evidence_count, -_strength(i),
                                             _habit_order(i), i.pattern_key))
    return ranked[:max_insights]


def _habit_order(insight: LearningInsight) -> int:
    """Among equally strong editing habits, the order ``style.PATTERNS`` declares (length first)."""
    from .style import PATTERNS
    keys = list(PATTERNS)
    name = insight.pattern_key.split(":", 1)[-1]
    return keys.index(name) if name in keys else len(keys)


def _strength(insight: LearningInsight) -> float:
    mc = insight.metric_comparison or {}
    for key in ("pct", "effect_pct_points"):
        if isinstance(mc.get(key), (int, float)):
            return abs(float(mc[key]))
    return 0.0


def render_insight_line(insight: LearningInsight) -> str:
    """One bullet that says WHICH side did better and on how much evidence -- or, for an editing habit, what
    reviewers do and that it was not checked against replies."""
    mc = insight.metric_comparison or {}
    a, b = mc.get("group_a"), mc.get("group_b")
    if isinstance(a, dict) and isinstance(b, dict) and a.get("reply_rate") is not None and b.get("reply_rate") is not None \
            and a["reply_rate"] != b["reply_rate"]:
        hi, lo = (a, b) if a["reply_rate"] > b["reply_rate"] else (b, a)
        return (f"- Sent emails in the group \"{hi.get('label')}\" had a higher reply rate ({hi['reply_rate']}% of "
                f"{hi.get('n')}) than \"{lo.get('label')}\" ({lo['reply_rate']}% of {lo.get('n')}); an observed "
                "correlation, not a proven cause.")
    if "matching" in mc and "total" in mc:
        text = insight.description.rstrip()
        note = "" if "validated" in text else " (an editing habit, not validated against replies)"
        return f"- {text}{note}"
    return f"- {insight.description} (evidence: {insight.evidence_count} emails)"


def get_learning_context_summary(
    conn: SupabaseConn, *, max_insights: int = 5, recompute: bool = True,
) -> Optional[examples_mod.LearningContext]:
    """The bullet-list blurb built from only status='active' insights, or None when none qualify (draft generation
    then proceeds completely unmodified). The returned string carries ``insight_keys`` for the usage log."""
    insights = select_insights(conn, max_insights=max_insights, recompute=recompute)
    if not insights:
        return None
    lines = [_HEADER] + [render_insight_line(i) for i in insights]
    return examples_mod.LearningContext("\n".join(lines)).with_meta(insight_keys=[i.pattern_key for i in insights])


def _example_settings(cfg: Any) -> tuple[bool, int]:
    try:
        block = ((getattr(cfg, "personalization", None) or {}).get("learning") or {}).get("examples") or {}
    except AttributeError:
        block = {}
    return bool(block.get("enabled", True)), int(block.get("max", examples_mod.DEFAULT_MAX_EXAMPLES))


class ContextBuilder:
    """Builds the prompt guidance for a batch of drafts: the insights once, the example pool once, and the
    examples (which depend on the company) per prospect. Never raises; every failure is logged and the draft simply
    proceeds without that part of the guidance."""

    def __init__(self, conn: SupabaseConn, cfg: Any = None, *, purpose: str, campaign_id: Optional[str] = None) -> None:
        self.conn, self.cfg, self.purpose, self.campaign_id = conn, cfg, purpose, campaign_id
        self._learning: Optional[str] = None
        self._insight_keys: tuple[str, ...] = ()
        self._optimization: Optional[str] = None
        self._optimization_keys: tuple[str, ...] = ()
        self._pool: Optional[list[examples_mod.Example]] = None
        self._screening: dict[str, Any] = {}                 # the example companies' records, read once per batch
        self._load_insights()

    def _load_insights(self) -> None:
        try:
            from . import context as me                      # the module attribute, so a test can replace it
            self._learning = me.get_learning_context_summary(self.conn)
            self._insight_keys = tuple(getattr(self._learning, "insight_keys", ()) or ())
        except Exception:                                    # noqa: BLE001
            log.exception("learning: could not build the insight guidance; drafting continues without it")
            self._learning = None
        try:
            from ..optimization.context import fetch_optimization_context_safely, selected_keys
            self._optimization = fetch_optimization_context_safely(self.conn)
            self._optimization_keys = tuple(selected_keys(self.conn)) if self._optimization else ()
        except Exception:                                    # noqa: BLE001
            log.exception("learning: could not build the strategy guidance; drafting continues without it")
            self._optimization = None

    def _eligible(self) -> list[examples_mod.Example]:
        if self._pool is None:
            self._pool = examples_mod.collect(self.conn)[0]
        return self._pool

    def examples_for(self, prospect: Any) -> list[examples_mod.Example]:
        enabled, k = _example_settings(self.cfg)
        if not enabled or prospect is None:
            return []
        try:
            return examples_mod.select(self.conn, prospect, cfg=self.cfg, k=k, eligible=self._eligible(),
                                       loaded=self._screening)
        except Exception:                                    # noqa: BLE001
            log.exception("learning: could not choose example emails; drafting continues without them")
            return []

    def for_prospect(self, prospect: Any, *, item_id: Optional[str] = None) -> Optional[examples_mod.LearningContext]:
        chosen = self.examples_for(prospect)
        parts = [t for t in (self._learning, self._optimization, examples_mod.render_block(chosen)) if t]
        if not parts:
            return None
        names: set[str] = set()
        cores: list[str] = []
        for ex in chosen:
            names |= examples_mod.name_variants(ex.company, ex.research_domain, ex.contact)
            cores.append(examples_mod.shown_text(ex)[1])
        ctx = examples_mod.LearningContext("\n\n".join(parts)).with_meta(
            insight_keys=self._insight_keys, optimization_keys=self._optimization_keys,
            example_item_ids=[e.item_id for e in chosen], leak_names=names, example_cores=cores)
        usage.record_use(
            self.conn, purpose=self.purpose, insight_keys=ctx.insight_keys, optimization_keys=ctx.optimization_keys,
            example_item_ids=ctx.example_item_ids, context_chars=len(ctx), item_id=item_id,
            campaign_id=self.campaign_id, research_domain=getattr(prospect, "research_domain", None))
        return ctx


def learning_context_for(
    conn: SupabaseConn, cfg: Any, prospect: Any, *, purpose: str, item_id: Optional[str] = None,
    campaign_id: Optional[str] = None,
) -> Optional[examples_mod.LearningContext]:
    """One-shot form of ``ContextBuilder`` for the single-item endpoints (revise, redraft)."""
    return ContextBuilder(conn, cfg, purpose=purpose, campaign_id=campaign_id).for_prospect(prospect, item_id=item_id)
