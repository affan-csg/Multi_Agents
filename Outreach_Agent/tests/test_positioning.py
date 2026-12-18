"""Phase 3 -- the CSG positioning guide: only CONFIRMED claims are ever usable, nothing is authored by the code.

Offline and deterministic: the guide is a YAML file; nothing here calls a model.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from outreach import config, positioning
from outreach.positioning import Positioning, PositioningError

PACKAGED = Path(config.PROJECT_ROOT) / "config" / "csg_positioning.yaml"


def _guide(claims, never=None, style=None):
    return positioning.parse({"claims": claims, "never_claim": never or [], "style": style or {}})


def _claim(cid, kind="practice_area", status="confirmed", text="CSG recruits for DevOps roles", source="a source", **kw):
    return {"id": cid, "kind": kind, "status": status, "text": text, "source": source, **kw}


def _role(**kw):
    return SimpleNamespace(title=kw.get("title", ""), practice_area=kw.get("practice_area"),
                           delivery_fit=kw.get("delivery_fit"))


# --- the shipped guide ------------------------------------------------------------------------------------

def test_the_packaged_guide_loads_and_validates():
    guide = positioning.load(PACKAGED)
    assert guide.claims and guide.never and guide.style["max_subject_chars"] == 60


CONFIRMED_BY_OWNER = ("model_contract", "model_contract_to_hire", "model_direct_hire", "delivery_us_onshore",
                      "delivery_latam_nearshore")


def test_only_the_identity_claim_and_the_five_owner_confirmed_capabilities_are_confirmed():
    guide = positioning.load(PACKAGED)
    assert sorted(c.id for c in guide.confirmed()) == sorted(("csg_identity",) + CONFIRMED_BY_OWNER)
    assert not [c for c in guide.claims if c.kind == "proof_point"]


def test_every_unconfirmed_claim_names_where_its_wording_came_from():
    guide = positioning.load(PACKAGED)
    for claim in guide.claims:
        assert claim.source, claim.id
        if claim.id == "csg_identity":
            continue
        if claim.id in CONFIRMED_BY_OWNER:
            assert claim.status == "confirmed" and "business owner" in claim.source and "2026-12-18" in claim.source, claim.id
        else:
            assert claim.status == "needs_confirmation", claim.id


def test_the_packaged_services_are_exactly_the_ones_already_in_the_repository():
    """Nothing was authored: the practice areas, models and pools are the ones Research's qualify prompt lists; the three
    'legacy' entries are the old outreach prompt's wording, with no source, and stay off."""
    qualify = Path(config.PROJECT_ROOT).parent / "Research_Agent" / "prompts" / "qualify.md"
    if not qualify.is_file():
        pytest.skip("the Research prompt is not beside this package (standalone checkout)")
    text = qualify.read_text(encoding="utf-8")
    guide = positioning.load(PACKAGED)
    for claim in guide.claims:
        if claim.id.startswith("legacy_"):
            assert "no supporting source" in claim.source
        elif claim.kind != "identity":
            assert "qualify.md" in claim.source
    for phrase in ("AI/ML", "MLOps", "Data Engineering", "DevOps", "Cloud", "Contract-to-Hire", "Direct Hire",
                   "LATAM nearshore", "Pakistan offshore"):
        assert phrase in text


def test_the_guide_is_shipped_in_the_wheel():
    pyproject = (Path(config.PROJECT_ROOT) / "pyproject.toml").read_text(encoding="utf-8")
    assert '"config/csg_positioning.yaml" = "outreach/config/csg_positioning.yaml"' in pyproject


def test_unconfirmed_claims_never_reach_the_confirmed_text():
    guide = positioning.load(PACKAGED)
    text = guide.confirmed_text()
    assert "talent delivery firm" in text
    for wording in ("DevOps", "executive search", "pakistan", "offshore", "embedded", "recruiting-as-a-service",
                    "machine learning", "cybersecurity"):
        assert wording.lower() not in text.lower(), wording


# --- validation -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("data, message", [
    ("not a mapping", "mapping"),
    ({"claims": [{"kind": "identity", "status": "confirmed", "text": "x", "source": "s"}]}, "no id"),
    ({"claims": [_claim("a"), _claim("a")]}, "duplicate"),
    ({"claims": [_claim("a", kind="slogan")]}, "unknown kind"),
    ({"claims": [_claim("a", status="maybe")]}, "unknown status"),
    ({"claims": [_claim("a", text="  ")]}, "no text"),
    ({"claims": [_claim("a", source="")]}, "must name its source"),
    ({"claims": [_claim("a", use_when={"colour": ["red"]})]}, "unknown use_when"),
    ({"claims": [_claim("a", use_when=["x"])]}, "use_when must be a mapping"),
    ({"claims": [], "never_claim": [{"id": "x", "pattern": "("}]}, "never_claim"),
    ({"claims": [], "style": ["x"]}, "style"),
])
def test_a_malformed_guide_is_refused(data, message):
    with pytest.raises(PositioningError, match=message):
        positioning.parse(data)


def test_an_unconfirmed_claim_may_have_no_source_but_a_confirmed_one_may_not():
    assert _guide([_claim("a", status="needs_confirmation", source="")]).confirmed() == []
    with pytest.raises(PositioningError):
        _guide([_claim("a", status="confirmed", source="")])


def test_a_broken_or_missing_file_confirms_nothing(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("claims: [", encoding="utf-8")
    assert positioning.load_or_empty(bad).confirmed() == []
    assert positioning.load_or_empty(tmp_path / "missing.yaml").confirmed() == []
    with pytest.raises(PositioningError):
        positioning.load(bad)


def test_the_guide_is_reread_when_the_file_changes(tmp_path):
    path = tmp_path / "g.yaml"
    path.write_text(yaml.safe_dump({"claims": [_claim("a", status="needs_confirmation")]}), encoding="utf-8")
    assert positioning.load(path).confirmed() == []
    path.write_text(yaml.safe_dump({"claims": [_claim("a", status="confirmed")]}), encoding="utf-8")
    import os
    os.utime(path, (path.stat().st_atime + 5, path.stat().st_mtime + 5))
    assert [c.id for c in positioning.load(path).confirmed()] == ["a"]


# --- choosing the angle -----------------------------------------------------------------------------------

def test_with_nothing_confirmed_the_angle_is_empty():
    assert Positioning.empty().select_angle(SimpleNamespace(roles=[])).claims == ()
    guide = _guide([_claim("a", status="needs_confirmation", use_when={"keywords": ["devops"]})])
    assert guide.select_angle(SimpleNamespace(roles=[_role(title="DevOps Engineer")])).claims == ()


def test_the_identity_claim_alone_when_no_service_matches():
    guide = positioning.load(PACKAGED)
    angle = guide.select_angle(SimpleNamespace(roles=[_role(title="DevOps Engineer", practice_area="DevOps")]))
    assert angle.ids == ("csg_identity",) and angle.services == ()


def test_a_confirmed_service_is_chosen_only_when_the_roles_match_it():
    guide = _guide([
        _claim("ident", kind="identity", text="CSG is a recruiting firm"),
        _claim("devops", use_when={"practice_areas": ["DevOps"], "keywords": ["devops"]}),
        _claim("security", text="CSG recruits security roles", use_when={"practice_areas": ["Cybersecurity/GRC"]}),
        _claim("nearshore", kind="delivery", status="needs_confirmation", text="nearshore",
               use_when={"delivery_fit": ["latam_nearshore"]}),
    ])
    sheet = SimpleNamespace(roles=[_role(title="DevOps Engineer", practice_area="DevOps", delivery_fit="latam_nearshore")])
    angle = guide.select_angle(sheet)
    assert angle.ids == ("ident", "devops")                    # the unconfirmed nearshore claim is never offered
    assert guide.select_angle(SimpleNamespace(roles=[_role(title="Product Manager")])).ids == ("ident",)


def test_the_angle_is_deterministic_and_capped():
    guide = _guide([_claim("ident", kind="identity", text="x")] +
                   [_claim(f"s{i}", text=f"s{i}", use_when={"keywords": ["engineer"]}) for i in range(5)])
    sheet = SimpleNamespace(roles=[_role(title="Software Engineer")])
    assert guide.select_angle(sheet).ids == guide.select_angle(sheet).ids
    assert len(guide.select_angle(sheet).services) == 2


def test_a_confirmed_claim_with_no_rule_is_never_picked_on_its_own():
    guide = _guide([_claim("ident", kind="identity", text="x"), _claim("loose", text="loose")])
    assert guide.select_angle(SimpleNamespace(roles=[_role(title="DevOps")])).ids == ("ident",)


# --- what a draft may not say ------------------------------------------------------------------------------

def test_unconfirmed_service_wording_is_found_unless_the_company_itself_uses_it():
    guide = positioning.load(PACKAGED)
    text = "We can staff your team with offshore engineers in Pakistan and DevOps specialists."
    found = {c.id for c in guide.mentioned_unconfirmed(text)}
    assert {"delivery_pakistan_offshore", "practice_devops"} <= found
    own = guide.mentioned_unconfirmed(text, supported_by="Hiring a Senior DevOps Engineer")
    assert "practice_devops" not in {c.id for c in own}        # that is the company's own role, not a CSG service
    assert "delivery_pakistan_offshore" in {c.id for c in own}


def test_a_confirmed_claim_stops_being_reported():
    guide = _guide([_claim("n", kind="delivery", text="nearshore", mentions=["nearshore"])])
    assert guide.mentioned_unconfirmed("our nearshore teams") == []
    off = _guide([_claim("n", kind="delivery", status="needs_confirmation", text="nearshore", mentions=["nearshore"])])
    assert [c.id for c in off.mentioned_unconfirmed("our nearshore teams")] == ["n"]


@pytest.mark.parametrize("text, rule", [
    ("We guarantee results.", "guarantee"),
    ("We've helped dozens of firms.", "past_results"),
    ("We placed three engineers last year.", "placement_counts"),
    ("Trusted by leading brands.", "client_names"),
    ("With over 20 years in staffing.", "years_in_business"),
    ("We fill roles in 10 days.", "speed_claim"),
    ("Our pre-vetted candidates are ready.", "vetting_claim"),
    ("We can save you 30% on agency fees.", "cost_claim"),
])
def test_banned_claims_are_found(text, rule):
    found = {r.id for r, _ in positioning.load(PACKAGED).never_claimed(text)}
    assert rule in found


@pytest.mark.parametrize("text", [
    "CSG is a US talent delivery firm specialised in technology and AI hiring.",
    "Would a short call make sense next week?",
    "Northwind has a Senior Platform Engineer role open in Austin.",
])
def test_ordinary_sentences_are_not_banned(text):
    assert positioning.load(PACKAGED).never_claimed(text) == []
