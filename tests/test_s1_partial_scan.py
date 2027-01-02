"""S1 secondary geometry remains a proposal, never map confirmation."""
from collections import Counter
from pathlib import Path
import sys
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "experiments/qt_quick")]
import fast_structure_alignment as fast
import generic_structure_index as idx
import single_map_structure as sms
import nightmare_candidate
from client_live_runtime import _AlignmentHost, _is_left_hud_gear


def test_hud_needs_position_ring_and_teeth():
    frame = np.zeros((1000, 1800, 3), np.uint8)
    props = dict(x=42, y=272, width=40, height=43)
    island = (None, None, props)
    cv2.circle(frame, (62,292), 14, (110,)*3, 4)
    assert not _is_left_hud_gear(frame, island)
    for angle in np.arange(12) * (np.pi/6):
        point = (round(62 + 17*np.cos(angle)), round(292 + 17*np.sin(angle)))
        cv2.circle(frame, point, 2, (110,)*3, -1)
    assert _is_left_hud_gear(frame, island)
    frame[:, 400:500] = frame[:, :100]
    assert not _is_left_hud_gear(frame, (None, None, dict(props, x=442)))
    cv2.circle(frame, (62,292), 11, (110,)*3, -1)
    assert not _is_left_hud_gear(frame, island)


def test_no_descriptor_no_loading_or_pruning(monkeypatch):
    monkeypatch.setattr(sms, "current_geometry", lambda *a, **k: {})
    monkeypatch.setattr(idx, "_query_descriptors", lambda *a: Counter())
    monkeypatch.setattr(nightmare_candidate, "visible_map_components", lambda *a, **k: [])
    index = idx.GenericStructureIndex({}, floor_loader=lambda _: pytest.fail("unused load"))
    assert index.shortlist(np.zeros((1,1,3)), "-1", ("x","y")) == ("x","y")


def test_secondary_orders_only_when_automatic(monkeypatch):
    key = ("c",1,2,3)
    island = (None,None,dict(area=18000))
    monkeypatch.setattr(nightmare_candidate, "visible_map_components", lambda *a,**k: [island]*2)
    monkeypatch.setattr(sms, "current_geometry", lambda *a, **k: {"secondary": "visible_override" in k})
    monkeypatch.setattr(sms, "observed_corner_chains", lambda *a: [1]*6)
    monkeypatch.setattr(idx, "_query_descriptors", lambda f, c, minimum=1: (
        Counter([key]) if c.get("secondary") and minimum == 6 else Counter()))
    index = idx.GenericStructureIndex({"-1":{"a": Counter(), "b": Counter([key]), "c": Counter([key])}})
    pic = np.zeros((40,40,3))
    ids = ("a","c","b")
    assert index.shortlist(pic, "-1", ids) == ("c","b","a")
    assert index.shortlist(pic, "-1", ids, context={}) == ids
    island[2]["area"] = 900
    assert index.shortlist(pic, "-1", ids) == ids


def test_ranking_does_not_allocate_distance(monkeypatch):
    mask = np.zeros((180,200), np.uint8)
    cv2.rectangle(mask, (30,40), (120,140), 255, -1)
    ref = fast.prepare(mask)
    monkeypatch.setattr(cv2, "distanceTransform", lambda *a: pytest.fail("distance field"))
    got = idx.GenericStructureIndex._load_floor_descriptors(("m",), "-1", lambda *a: NS(clean_mask=mask))
    assert got["m"] == idx._chain_descriptors(ref.chains, ref.rays)
    assert len(ref.chains) > 0


@pytest.mark.parametrize("mode", ["nightmare","difficult"])
@pytest.mark.parametrize("guard", ["empty","prepared","index","marker","chain","s0","cancel","prior"])
def test_secondary_seed_guards(monkeypatch, mode, guard):
    frame = np.zeros((100,180,3),np.uint8)
    engine = NS(pack=None,qt_adapters=None,qt_season="s0" if guard=="s0" else "s1",
                mode=mode,qt_fast_structure_source=NS(entries={"k":1} if guard=="prepared" else {}),
                qt_shared_provider=lambda *a:NS(clean_mask=frame[:,:,0]))
    host = _AlignmentHost(engine,settings=dict(difficultGridEnabled=guard=="index"),
                          pose_priors={("m","-1"):1} if guard=="prior" else {})
    primary = dict(observationBounds=(0,0,50,50))
    secondary = dict(observationBounds=(70,0,120,50))
    island = (None,secondary["observationBounds"],dict(area=1200))
    calls = []
    def fake(*args,**kw):
        calls.append(kw["_context"])
        return dict(success=False,reason="initial-structure-supported-chains-insufficient")
    host._fit_observation = fake
    monkeypatch.setattr(sms,"observed_corner_chains",lambda f,c: [1] if c is secondary and guard=="chain" else [])
    monkeypatch.setattr(sms,"marker_occluded_corner_proposals",lambda f,c,q: [1] if c is secondary and guard=="marker" else [])
    result = host._fit_owned(frame, "m", "-1", lambda: guard=="cancel", observation_bounds=(0,0,180,100),
        _scan_observation=(lambda i=None: primary if i is None else secondary,lambda:[island]))
    assert not result["success"]
    assert len(calls)==(1 if guard in ("empty","cancel") else 2)
    if guard=="cancel":
        assert result["reason"]=="structure-work-obsolete"


def test_cancelled_cold_index_is_not_published_and_can_be_rebuilt(monkeypatch):
    seen = []
    ids = ("first", "second", "third")
    frame = np.zeros((80, 100, 3), np.uint8)

    def read(profile, mid, floor):
        seen.append(mid)
        return NS(clean_mask=frame[:, :, 0])

    monkeypatch.setattr(sms, "current_geometry", lambda *a, **k: {})
    monkeypatch.setattr(idx, "_query_descriptors", lambda *a: Counter([("c",)]))
    index = idx.GenericStructureIndex.from_provider(ids, ["-1"], read, lazy=True)
    assert index.shortlist(frame, "-1", ids, cancelled=lambda: bool(seen)) == ids
    assert seen == ["first"] and not index._by_floor and not index._attempted_floors
    assert index.shortlist(frame, "-1", ids, cancelled=lambda: False) == ids
    assert seen == ["first", *ids] and index.has_floor("-1")


@pytest.mark.parametrize("mode", ["nightmare", "difficult"])
def test_partial_plan_keeps_its_order_without_admitting_another_map(monkeypatch, mode, tmp_path):
    from client_original_providers import attach_original_s1_scanner
    from s1_structure_selection import StructureCandidateScanner

    ids = ("a", "b", "c", "d")
    pack = NS(mode=mode, by_id={mid: NS(name=mid) for mid in ids}, floors=("-1", "-2", "-3", "-4"))
    engine = NS(pack=pack, qt_season="s1", qt_shared_provider=lambda *a: None, qt_adapters=None)
    attach_original_s1_scanner(engine, None, NS(reader=NS(root=tmp_path), interfaces={}))
    monkeypatch.setattr(idx.GenericStructureIndex, "shortlist", lambda self, f, floor, pool, **k: tuple(reversed(pool)))
    fit = lambda *args, **kwargs: dict(success=False, reason="unknown")
    monkeypatch.setattr(_AlignmentHost, "prepare_structure_scan", lambda *a: fit)
    result = engine.qt_s1_structure_scan(np.zeros((36, 64, 3), np.uint8), floor="-2", planned_map_ids=("b", "d"))
    assert result["checkedMapIds"] == ["d", "b"]
    assert result["unscannedMapIds"] == ["a", "c"] and result["status"] == "subset-unresolved"
    assert result["expectedMapIds"] == result["unknownMapIds"] == list(ids)
    assert not result["identityHardGatePassed"] and not StructureCandidateScanner.rank_rows(result, pack)


@pytest.mark.parametrize("season,gear,expected", [("s1", True, 1), ("s1", False, 2), ("s0", True, 2)])
def test_manual_and_streaming_check_the_same_s1_hud_icon(monkeypatch, season, gear, expected):
    frame = np.zeros((100, 180, 3), np.uint8)
    engine = NS(pack=None, qt_adapters=None, qt_season=season,
                qt_shared_provider=lambda *a: NS(clean_mask=frame[:, :, 0]))
    primary = dict(observationBounds=(0, 0, 50, 50))
    island = (None, (70, 0, 120, 50), dict(area=1200))
    secondary = dict(observationBounds=island[1])
    monkeypatch.setattr("client_live_runtime._is_left_hud_gear", lambda f, i: gear)
    monkeypatch.setattr(nightmare_candidate, "visible_map_components", lambda *a, **k: [island])
    monkeypatch.setattr(sms, "current_geometry", lambda f, **k: secondary if k.get("visible_override") else primary)
    monkeypatch.setattr(sms, "observed_corner_chains", lambda *a: [])
    monkeypatch.setattr(sms, "marker_occluded_corner_proposals", lambda *a: [])
    for streamed in (False, True):
        host = _AlignmentHost(engine)
        calls = []
        def fit(*args, **kwargs):
            calls.append(kwargs.get("_context"))
            return dict(success=False, reason="manual-current-geometry-unavailable")
        host._fit_observation = fit
        scan = (lambda i=None: primary if i is None else secondary, lambda: [island])
        result = host._fit_owned(frame, "m", "-2", None, observation_bounds=(0, 0, 180, 100),
                                 _scan_observation=scan if streamed else None)
        assert not result["success"] and len(calls) == expected
