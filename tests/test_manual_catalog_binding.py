"""A picker selection is bound to the applied catalog, never a saved row number."""
from pathlib import Path
import sys
import threading
from types import SimpleNamespace as NS

import pytest
from PySide6.QtCore import QCoreApplication, QObject, Signal

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "experiments/qt_quick")]
from client_coordinator import ClientCoordinator
from client_live_runtime import LiveRuntime
from client_manual_map_service import ManualMapPickerService
from client_session import SessionService
from map_display_names import format_map_display_name
from nightmare_candidate import RouteDisplayGate
from s1_fourth_registration import SEASON_MAPS


class Source(QObject):
    changed = Signal()


def engine(mode, ids):
    entries = [NS(id=mid, name=mid, direction="") for mid in ids]
    return NS(pack=NS(mode=mode, maps=entries, by_id={m.id: m for m in entries}, default_entry_floor="1"))


def runtime_for(season, mode, ids):
    runtime = LiveRuntime(engine_factories={}, evidence_kind="recorded")
    runtime._season, runtime._mode = season, mode
    runtime._active, runtime._manual_alignment = True, season == "s1"
    runtime._engine = engine(mode, ids)
    runtime._gate = RouteDisplayGate(runtime._engine.pack)
    runtime._solve_retained = lambda *a, **kw: dict(success=True, reason="test")
    runtime._learn_confirmation = lambda *a, **kw: dict(status="skipped")
    return runtime


@pytest.mark.parametrize("season,mode,mid", [
    ("s0", "difficult", "difficult-map-09-2"), ("s0", "nightmare", "nightmare-01"),
    ("s1", "difficult", "106010"), ("s1", "nightmare", "107033"),
])
@pytest.mark.parametrize("change", ["pack", "round", "profile", "cancel"])
def test_worker_rechecks_generation_before_mutating_gate(season, mode, mid, change):
    runtime = runtime_for(season, mode, [mid])
    token = runtime.manual_map_catalog()["identity"]["catalogToken"]
    assert token == runtime.manual_map_catalog()["identity"]["catalogToken"]
    cancelled = threading.Event()
    if change == "pack":
        runtime._engine = engine(mode, [mid])
        runtime._gate = RouteDisplayGate(runtime._engine.pack)
    elif change == "round":
        runtime._round += 1
    elif change == "profile":
        runtime._profile = "another"
    else:
        cancelled.set()
    payload = dict(mapId=mid, manualCatalogToken=token)
    result = runtime.dispatch("confirm_route", payload, cancelled)
    assert not result["success"]
    assert not runtime._map_id and not runtime._gate.selected_id and not runtime._gate.confirmed_id
    assert not runtime._candidate_edit
    payload["manualCatalogToken"] = runtime.manual_map_catalog()["identity"]["catalogToken"]
    assert runtime.dispatch("confirm_route", payload)["success"]
    assert runtime._map_id == runtime._gate.confirmed_id == mid


@pytest.fixture
def picker(monkeypatch):
    app = QCoreApplication.instance() or QCoreApplication([])
    ids = ["106001", "106002", "106003", "106004", "106010"]
    runtime = runtime_for("s1", "difficult", ids)
    settings, session = Source(), Source()
    settings.values = dict(mapSelectionMode="manual")
    session.snapshot = dict(runtime._context(), roundActive=True)
    session.currentMode = "difficult"
    jobs, requests = [], []
    view = ManualMapPickerService(settings=settings, windows=None, input_backend=None, session=session,
        catalog_provider=runtime.manual_map_catalog, catalog_current=runtime.manual_catalog_current,
        commit=lambda *args: requests.append(args) or True)

    def schedule(generation):
        jobs.append(generation)
        view._job = object()

    monkeypatch.setattr(view, "_start_catalog", schedule)
    yield view, runtime, jobs, requests
    view.shutdown()
    app.processEvents()


def test_repeat_open_preserves_page_and_rebind_rejects_previous_selection(picker):
    view, runtime, jobs, requests = picker
    assert view.open() and view.open() and len(jobs) == 1
    view._catalog_finished(jobs[0], runtime.manual_map_catalog(), None)
    assert view.handleKey("PageDown") and view.open() and len(jobs) == 1
    assert view.options[0]["label"] == "困难 09 · 106010" and view.pageLabel == "2 / 2"
    runtime._engine = engine("difficult", ["106010"])
    assert not view.handleKey("F1") and not requests and view.busy and len(jobs) == 2
    catalog = runtime.manual_map_catalog()
    view._catalog_finished(jobs[-1], catalog, None)
    assert view.handleKey("F1") and not view.visible
    assert requests == [("106010", catalog["identity"]["catalogToken"])]


@pytest.mark.parametrize("field", ["profileId", "roundId", "season", "mode"])
def test_late_completion_and_timer_cannot_own_a_new_request(picker, field):
    view, runtime, jobs, requests = picker
    view.open()
    old = dict(runtime.manual_map_catalog(), **{field: "stale"})
    view._catalog_finished(jobs[0], old, None)
    assert not view.options and not requests
    view._retry_stale_catalog(jobs[0])
    assert len(jobs) == 2 and view.busy
    current = view._job
    view._catalog_finished(jobs[0], None, "late failure")
    assert view._job is current and view.busy
    view.close()
    view.open()
    view._catalog_finished(jobs[1], runtime.manual_map_catalog(), None)
    view._retry_stale_catalog(jobs[0])
    assert view.busy and not view.options and len(jobs) == 3
    view._catalog_finished(jobs[-1], runtime.manual_map_catalog(), None)
    assert len(view.options) == 4 and not view.busy
    view.session.snapshot["roundActive"] = False
    view.session.changed.emit()
    assert not view.visible and not view.options and not requests


def test_exclusive_lease_refusal_is_not_reported_as_enqueued():
    runtime = runtime_for("s1", "nightmare", ["107033"])
    runtime.snapshot = lambda: dict(runtime._context(), manualMapPickAvailable=True,
                                    manualAlignmentSession=True, availableCommands=[])
    token = runtime.manual_map_catalog()["identity"]["catalogToken"]
    session = SessionService(runtime)
    session._leases.add("maintenance")
    coordinator = NS(_closing=False, _closed=False, session=session, runtime=runtime, resources=NS(busy=False),
                     _is_package_season=ClientCoordinator._is_package_season)
    assert ClientCoordinator.confirmManualMap(coordinator, "107033", token) is False
    assert not session.busy and not session._jobs


def test_known_numbers_do_not_renumber_holes_or_change_other_scenarios():
    assert len(SEASON_MAPS) == 55
    for mid, (mode, name) in SEASON_MAPS.items():
        shown = format_map_display_name(mid, name.split()[0] + " " + mid, season="s1", mode=mode)
        assert shown == f"{name} · {mid}"
        assert format_map_display_name(mid, shown, season="s1", mode=mode) == shown
    assert format_map_display_name("106007", season="s1") == "困难 06 · 106007"
    assert format_map_display_name("107019", season="s1") == "噩梦 19 · 107019"
    assert format_map_display_name("107018", "旧版", season="s1") == "旧版"
    assert format_map_display_name("107019", "个人命名", season="s1") == "个人命名"
    assert format_map_display_name("107019", "未来地图", season="s2") == "未来地图"
    assert format_map_display_name("106010", season="s1", mode="nightmare") == "106010"
    assert format_map_display_name("nightmare-layout-104028") == "圣诞树 · 104028"


@pytest.mark.parametrize("outcome", ["ok", "operator", "cancel", "other-round", "other-engine", "failure"])
def test_manual_capture_reuses_only_the_current_operation(outcome, monkeypatch):
    from contextlib import contextmanager
    runtime = runtime_for("s1", "nightmare", ["107033"])
    original = runtime._engine
    cancel = threading.Event()
    calls = []

    @contextmanager
    def read_scope(cancelled):
        assert cancelled is cancel
        calls.append("enter")
        if outcome == "cancel":
            cancel.set()
        if outcome == "other-round":
            runtime._epoch += 1
        if outcome == "other-engine":
            runtime._engine = engine("nightmare", ["107033"])
        try:
            yield
        finally:
            calls.append("exit")

    def observe(current):
        assert current is original and calls == ["enter"]
        calls.append("contract")
        return outcome != "operator"

    def capture(*args, **kwargs):
        assert calls == ["enter", "contract"]
        calls.append("capture")
        if outcome == "failure":
            raise ValueError("unavailable")
        return dict(success=True)

    original.qt_resource_read_scope = read_scope
    monkeypatch.setattr(runtime, "_s1_floor_observer_available", observe)
    path = "_capture_operator_alignment" if outcome == "operator" else "_capture_s1_observed_floor"
    monkeypatch.setattr(runtime, path, capture)
    if outcome == "failure":
        with pytest.raises(ValueError, match="unavailable"):
            runtime._capture_manual_alignment("fit_manual_frame", {}, cancel)
    else:
        result = runtime._capture_manual_alignment("fit_manual_frame", {}, cancel)
        if outcome not in ("ok", "operator"):
            assert result["stale"] and not result["success"] and calls == ["enter", "exit"]
            return
        assert result["success"]
    assert calls == ["enter", "contract", "capture", "exit"]
