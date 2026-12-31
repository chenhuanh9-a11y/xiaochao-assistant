"""Round and request ownership at the Qt preview/confirm command boundary."""
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace as NS

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "experiments/qt_quick")]
from client_live_runtime import LiveRuntime
from nightmare_candidate import RouteDisplayGate
from s1_private_experiment import PrivateRoundPool


def make_runtime(season="s1", mode="nightmare"):
    live = LiveRuntime(engine_factories={}, evidence_kind="recorded", recorded_s1_provisional_display=True)
    live._season, live._mode = season, mode
    entries = {mid: NS(id=mid, name=mid) for mid in ("first", "second")}
    pack = NS(by_id=entries, maps=list(entries.values()), mode=mode, floors=("1", "2"))
    live._engine = NS(pack=pack, identity_floors=pack.floors, qt_s1_structure_scan=lambda: None, qt_s1_private_coordinate_prepare=lambda: None)
    live._gate = RouteDisplayGate(pack)
    live._native_s1_final_round_lock = live._active = True
    scope = live._s1_native_identity_scope(NS(resource_key="test"), None)
    live._s1_private_pool = PrivateRoundPool(scope, tuple(entries))
    return live


@pytest.mark.parametrize("mode", ["nightmare", "difficult"])
@pytest.mark.parametrize("season", ["s0", "s1"])
def test_unseen_first_choice_does_not_become_the_manual_lock(season, mode):
    live = make_runtime(season, mode)
    before = live._identity_fields()
    assert len(before["s1AssistedCandidates"]) == 2
    assert not before["s1AssistedPreviewMapId"]
    assert not live.dispatch("lock_s1_candidate", {})["success"]
    assert not live._s1_round_locked_map()
    choice = dict(mapId="second", candidatePool=before["s1AssistedPool"])
    assert live.dispatch("preview_s1_candidate", choice)["success"]
    assert live._identity_fields()["s1AssistedPreviewMapId"] == "second"
    assert not live.dispatch("lock_s1_candidate", dict(choice, mapId="first"))["success"]
    assert live.dispatch("lock_s1_candidate", choice)["success"]
    assert live._s1_round_locked_map() == "second"
    assert not live.dispatch("unlock_s1_candidate", choice)["success"]
    lock = dict(mapId="second", candidatePool=live._identity_fields()["s1AssistedPool"])
    assert live.dispatch("unlock_s1_candidate", lock)["success"]
    assert not live._s1_round_locked_map()
    assert not live._identity_fields()["s1AssistedPreviewMapId"]
    assert live._s1_private_pool.remaining == ("first", "second")


@pytest.mark.parametrize("action", ["preview_s1_candidate", "lock_s1_candidate", "unlock_s1_candidate"])
@pytest.mark.parametrize("case", ["cancel", "replaced", "revision", "birth"])
def test_queued_actions_cannot_change_a_new_pool_or_generation(action, case):
    live = make_runtime()
    assert live.dispatch("preview_s1_candidate", {"mapId": "second"})["success"]
    if action == "unlock_s1_candidate":
        assert live.dispatch("lock_s1_candidate", {"mapId": "second"})["success"]
    p = live._s1_private_pool
    data = dict(mapId="first" if action == "preview_s1_candidate" else "second",
                candidatePool=live._identity_fields().get("s1AssistedPool", "stale"))
    cancel = Event()
    ticket = (live._epoch, live._request_lifetime_generation, live._settings_generation)
    if case == "cancel":
        cancel.set()
    elif case == "replaced":
        live._s1_private_pool = PrivateRoundPool(p.scope, p.map_ids)
    elif case == "revision":
        p.revision += 1
    else:
        live._settings_generation += 1
    before = live._identity_fields(), live._s1_private_pool.snapshot()
    receipt = (live._dispatch_owned(action, data, cancel, birth_ticket=ticket, request_id="old")
               if case == "birth" else live.dispatch(action, data, cancel))
    assert not receipt["success"]
    assert before == (live._identity_fields(), live._s1_private_pool.snapshot())


def test_valid_current_material_and_legacy_explicit_selection_still_work():
    live = make_runtime()
    live._provisional_display_map_id = "second"
    assert live._identity_fields()["s1AssistedPreviewMapId"] == "second"
    assert live.dispatch("lock_s1_candidate", {})["success"]
    assert live._s1_round_locked_map() == "second"
    assert live.dispatch("unlock_s1_candidate")["success"]
    assert live.dispatch("lock_s1_candidate", {"mapId": "first"})["success"]
    assert live._s1_round_locked_map() == "first"


def test_preview_with_open_map_keeps_candidate_distinct_from_confirmed_id(monkeypatch):
    live = make_runtime()
    live._map_open = True
    live._last_observation = dict(captured=None, frame=None, floor="1", digest="frame",
                                  capture_generation=None, generation=1, frame_id="f", cycle_id=1)
    events = []
    live._event_callback = events.append
    monkeypatch.setattr(live, "_identity_observation_current", lambda: True)
    monkeypatch.setattr(live, "_solve_observation", lambda *args: dict(success=True, chosen=args[-1]))
    request = dict(mapId="second", candidatePool=live.snapshot()["s1AssistedPool"])
    assert live.dispatch("preview_s1_candidate", request)["chosen"] == "second"
    event = next(x for x in events if x["event"] == "s1-assisted-preview-changed")
    assert event["candidateMapId"] == "second" and not event["mapId"]
    assert not live._s1_round_locked_map()
    assert not live.dispatch("lock_s1_candidate", dict(request, mapId=""))["success"]


def test_prior_choice_is_cleared_when_a_pool_is_discarded():
    live = make_runtime()
    assert live.dispatch("preview_s1_candidate", {"mapId": "second"})["success"]
    old = live._s1_private_pool
    live._clear_private_pool()
    live._s1_private_pool = PrivateRoundPool(old.scope, old.map_ids)
    assert not live.snapshot()["s1AssistedPreviewMapId"]
    assert not live.dispatch("lock_s1_candidate")["success"]
