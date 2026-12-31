"""Cross-floor selection, with synthetic fit results and the real observation dispatcher."""
from pathlib import Path
import sys
from types import SimpleNamespace as NS

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "experiments/qt_quick")]
from client_live_runtime import LiveRuntime
from client_region_capture import ClientCaptureContext, RegionCapture
from nightmare_candidate import RouteDisplayGate
from s1_structure_selection import StructureCatalog, StructureCandidateScanner, StructureEvidenceSession

FLOORS = ("-1", "-2", "-3", "-4")
SHARED, DISTINCT, OTHER = "107001", "107022", "107033"


def pose():
    return dict(success=True, matrixSourceToClient=np.eye(3), coordinateSpace="shared-structure-to-client",
                selectedRouteCurrentFrameResidual=dict(verified=True, poseVerifiedAgainstSharedStructure=True,
                                                       withinThreePixels=0.99))


def scanner(ids, hits, mode="nightmare", season="s1"):
    entries = {mid: NS(id=mid, name=mid) for mid in ids}
    pack = NS(by_id=entries, maps=list(entries.values()), mode=mode, floors=FLOORS)
    engine = NS(pack=pack, qt_season=season)
    catalog = StructureCatalog.from_engine(engine)
    checked = []

    def fit(frame, mid, *args, **kwargs):
        checked.append(mid)
        return pose() if mid in hits else dict(success=False, reason="unknown")

    engine.qt_s1_structure_scan = StructureCandidateScanner(catalog, fit).scan
    return engine, catalog, checked


@pytest.mark.parametrize("mode,ids,hits,visible", [
    ("nightmare", [DISTINCT, SHARED], [DISTINCT, SHARED], []),
    ("nightmare", [DISTINCT, SHARED], [SHARED], []),
    ("nightmare", [DISTINCT, OTHER], [DISTINCT, OTHER], []),
    ("nightmare", [DISTINCT, OTHER], [DISTINCT], [DISTINCT]),
    ("difficult", ["106002", "106003"], ["106002", "106003"], []),
    ("difficult", ["106002", "106003"], ["106002"], []),
])
def test_partial_and_shared_geometry_cannot_grant_identity(mode, ids, hits, visible):
    engine, catalog, checked = scanner(ids, hits, mode)
    session = StructureEvidenceSession(catalog, "round-test")
    ticket = session.begin_observation("-4")

    def progress(report):
        assert session.commit(report, ticket)
        assert not StructureCandidateScanner.rank_rows(report, engine.pack)
        assert not session.choose_candidate(hits[0], ticket)["success"]
        assert session.snapshot()["currentSupportedMapIds"] == []

    report = engine.qt_s1_structure_scan(np.zeros((36, 64, 3), np.uint8), floor="-4",
        floor_source="current-frame-verified", candidate_order=ids, on_progress=progress)
    assert checked == ids and set(report["supportedMapIds"]) == set(hits)
    assert session.commit(report, ticket)
    assert [r["mapId"] for r in StructureCandidateScanner.rank_rows(report, engine.pack)] == visible
    assert list(session.priority_supported("-4")) == visible
    snapshot = session.snapshot()
    assert snapshot["currentSupportedMapIds"] == visible
    assert set(snapshot["supportedOnEveryObservation"]) == set(hits)
    runtime = LiveRuntime(engine_factories={}, evidence_kind="recorded")
    runtime._s1_structure_session = session
    runtime._s1_structure_ticket = ticket
    receipt = runtime._s1_structure_pending_receipt("map", {})
    assert receipt["success"] == bool(visible)
    if not visible:
        assert receipt["reason"] == "s1-fourth-needs-upper-floor"
    assert [mid for mid in hits if session.choose_candidate(mid, ticket)["success"]] == visible
    assert not report["uniqueIdentityVerified"] and not report["automaticSelectionAuthorized"]
    assert not report["liveAuthorization"]


@pytest.mark.parametrize("floor,season,visible", [("-2", "s1", True), ("-4", "s2", True), ("-4", "s1", False)])
def test_subset_cannot_certify_s1_fourth(floor, season, visible):
    engine, catalog, checked = scanner([DISTINCT, SHARED], [DISTINCT], season=season)
    report = engine.qt_s1_structure_scan(np.zeros((36, 64, 3), np.uint8), floor=floor,
        floor_source="current-frame-verified", planned_map_ids=[DISTINCT])
    assert checked == [DISTINCT] and report["status"] == "subset-unresolved"
    assert bool(StructureCandidateScanner.rank_rows(report, engine.pack)) == visible


@pytest.mark.parametrize("lock,hits,expected", [
    ("", [SHARED, DISTINCT], None), ("", [DISTINCT], DISTINCT),
    (SHARED, [SHARED, DISTINCT], SHARED), (SHARED, [DISTINCT], None),
])
def test_streaming_before_and_after_round_lock(monkeypatch, lock, hits, expected):
    engine, catalog, checked = scanner([SHARED, DISTINCT], hits)
    engine.qt_s1_private_coordinate_prepare = lambda *a, **kw: pytest.fail("unexpected comparison")
    runtime = LiveRuntime(engine_factories={}, evidence_kind="recorded",
                          recorded_s1_provisional_display=True, recorded_s1_streaming=True)
    runtime._season, runtime._engine = "s1", engine
    runtime._gate = RouteDisplayGate(engine.pack)
    runtime._active = runtime._map_open = True
    runtime._native_s1_round_lock = runtime._native_s1_final_round_lock = True
    runtime._s1_round_map_id = lock
    runtime._frame_id = "frame"
    runtime._floor = runtime._observed_floor = "-4"
    ctx = ClientCaptureContext((64, 36), (1, 1, 65, 37), 96)
    bounds = (0, 0, 64, 36)
    captured = RegionCapture(np.zeros((36, 64, 3), np.uint8), bounds, bounds, ctx, "fixture")
    digest = captured.frame_snapshot.frame_key
    runtime._last_observation = dict(captured=captured, frame=captured.frame_bgr, digest=digest,
                                     frame_id="frame", capture_generation=None)
    material, queued = [], []

    def paint(*args, **kwargs):
        mid = args[-1]
        material.append((mid, list(checked)))
        runtime._render = dict(token="test", mapId=mid, frameId="frame", candidateDisplayOnly=True)
        return dict(success=True, renderToken="test", reason="test")

    monkeypatch.setattr(runtime, "_solve_observation", paint)
    monkeypatch.setattr(runtime, "_display_current", lambda *_: True)
    monkeypatch.setattr(runtime, "_prepare_s1_static_reference", lambda *a: None)
    monkeypatch.setattr(runtime, "_enqueue_private_observation", lambda *a, **kw: queued.append(kw))
    result = runtime._stream_s1_observation("open_map", {}, None, engine, runtime._epoch, captured,
        captured.frame_bgr, "-4", digest, None, runtime._frame_generation, "frame", runtime._cycle,
        captured.frame_snapshot)
    assert checked == ([lock] if lock else list(catalog.map_ids))
    assert material == ([(expected, checked)] if expected else [])
    assert result["success"] == bool(expected)
    assert runtime._s1_round_map_id == lock
    assert [kw["fourth_material"] for kw in queued] == ([expected] if expected and not lock else [])
    if not lock and not expected:
        assert result["reason"] == "s1-fourth-needs-upper-floor"
        assert not runtime._automatic_candidate_rows


def test_retired_ticket_cannot_carry_a_round_lock_into_the_next_round():
    engine, catalog, _ = scanner([SHARED, DISTINCT], [SHARED])
    report = engine.qt_s1_structure_scan(np.zeros((36, 64, 3), np.uint8), floor="-4",
        floor_source="current-frame-verified", planned_map_ids=[SHARED])
    previous = StructureEvidenceSession(catalog, "first")
    ticket = previous.begin_observation("-4", locked_map_id=SHARED)
    assert previous.commit(report, ticket) and previous.choose_candidate(SHARED, ticket)["success"]
    assert previous.snapshot()["currentSupportedMapIds"] == [SHARED]
    previous.end_round()
    fresh = StructureEvidenceSession(catalog, "next")
    current = fresh.begin_observation("-4")
    assert not previous.choose_candidate(SHARED, ticket)["success"]
    assert not fresh.commit(report, ticket)
    assert fresh.commit(report, current) and not fresh.choose_candidate(SHARED, current)["success"]
    with pytest.raises(ValueError):
        fresh.begin_observation("-4", locked_map_id="unknown")
