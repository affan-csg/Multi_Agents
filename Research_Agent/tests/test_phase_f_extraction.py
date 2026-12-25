"""Phase F extraction/classification + robustness regressions.

The 20-company live trial (2026-12-24) surfaced two real issues behind
"verified openings still produce Tier D":

1. **Engineering-leadership titles were unclassified.** `config.classify`'s
   fallback matched the whole word "engineer" but not "engineering", so
   "Engineering Manager", "VP/Director/Head of Engineering" mapped to no
   practice area -- a company hiring only engineering leaders was read as
   hiring nothing technical and disqualified. Fixed by adding "engineering" to
   the software_dev fallback keywords (whole-word, so prose like
   "reverse-engineering" is unaffected: no such standalone word).

2. **A naive/aware datetime mix crashed scoring.** `JobPosting.age_days` and
   `research_quality`'s age calc normalised only one side; a live tz-aware ATS
   posting date against a tz-aware `now` raised TypeError and crashed a whole
   company's score/report. Fixed by normalising both sides to naive UTC.

Both fixes preserve scoring formulas and thresholds: they fix *coverage* and
*robustness*, not weights. The trial also confirmed the dq correctly keeps a
genuinely non-technical hirer (all sales roles) in Tier D -- the classification
fix does not rescue it.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from csg.config import load_config
from csg.models import Company, JobPosting


cfg = load_config()


# --- Fix 1: engineering-leadership classification -------------------------

@pytest.mark.parametrize("title", [
    "Engineering Manager",
    "Senior Engineering Manager",
    "VP of Engineering",
    "Director of Engineering",
    "Head of Engineering",
    "Engineering Lead",
])
def test_engineering_leadership_now_classifies_as_software_dev(title):
    assert cfg.classify(title, "") == ["software_dev"], title


@pytest.mark.parametrize("title", [
    "Software Engineer", "Senior Backend Engineer", "DevOps Engineer",
    "Data Engineer", "Machine Learning Engineer", "Platform Engineer",
])
def test_core_technical_titles_still_classify(title):
    assert cfg.classify(title, ""), title


@pytest.mark.parametrize("title", [
    "Regional Sales Manager", "Office Manager",
])
def test_non_technical_titles_still_unclassified(title):
    assert cfg.classify(title, "") == [], title


def test_classification_fix_does_not_rescue_a_sales_only_hirer():
    # carnow.com's real confirmed openings were all "Regional Sales Manager".
    # It must stay disqualified (no technical reqs) -- the fix is targeted, not
    # a yield inflator.
    from csg import scoring
    c = Company(domain="carnow.com", name="CarNow", hiring_signal="confirmed")
    posts = [JobPosting(domain="carnow.com", ats_provider="applicantpro", source="ats",
                        external_id=str(i), title="Regional Sales Manager- Auto SaaS",
                        location="Atlanta, GA, US") for i in range(12)]
    assert scoring.disqualify(cfg, c, posts)  # dq fires: no reqs in enabled practice areas
    r = scoring.evaluate(cfg, c, posts, datetime.now())
    assert r.tier == "D"


def test_engineering_leadership_hirer_is_not_disqualified():
    # The mirror case: a company hiring engineering managers IS a technical
    # hirer and must not be disqualified for "no reqs in enabled practice areas".
    from csg import scoring
    c = Company(domain="eng.example", name="EngCo", hiring_signal="confirmed")
    posts = [JobPosting(domain="eng.example", ats_provider="greenhouse", source="ats",
                        external_id=str(i), title=t, location="Austin, TX, US")
             for i, t in enumerate(["Engineering Manager", "VP of Engineering",
                                     "Director of Engineering", "Senior Engineering Manager"])]
    dq = scoring.disqualify(cfg, c, posts)
    assert dq is None or "practice area" not in dq


# --- Fix 2: naive/aware datetime no longer crashes scoring ----------------

def _posting(posted_at):
    return JobPosting(domain="x.com", ats_provider="workday", source="ats",
                      external_id="1", title="Software Engineer",
                      location="Remote - US", posted_at=posted_at)


@pytest.mark.parametrize("now", [
    datetime.now(),                       # naive (production db.utcnow)
    datetime.now(timezone.utc),           # tz-aware (a rescore / future caller)
])
@pytest.mark.parametrize("posted_tz", [None, timezone.utc])
def test_age_days_never_crashes_on_mixed_tz(now, posted_tz):
    dt = datetime(2026, 12, 1, tzinfo=posted_tz)
    age = _posting(dt).age_days(now)
    assert age is not None and age >= 0.0


def test_evaluate_with_aware_now_and_aware_posting_does_not_crash():
    from csg import scoring
    c = Company(domain="x.com", name="X", hiring_signal="confirmed")
    p = _posting(datetime(2026, 12, 1, tzinfo=timezone.utc))
    r = scoring.evaluate(cfg, c, [p], datetime.now(timezone.utc))  # both aware
    assert r.tier in {"A", "B", "C", "D"}
