"""Frozen client DC admission tests. All frames and window handles are synthetic."""
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace as NS

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "app"), str(ROOT / "experiments/qt_quick")]
from client_capture import CaptureUnavailable, ClientCaptureProvider
from client_live_runtime import LiveRuntime, _PreparationHost
from client_region_capture import CaptureContextChanged, ClientCaptureContext
from diagnostic_schema import CODES

CTX = ClientCaptureContext((320, 180), (0, 0, 320, 180), 96)
FRAME = np.arange(320 * 180 * 3, dtype=np.uint8).reshape(180, 320, 3)


@pytest.fixture
def rig():
    state = NS(context=CTX, foreground=5, calls=[], cancelled=threading.Event(), dc=FRAME)
    native = NS(is_window=lambda h: h == 5, foreground_window=lambda: state.foreground)
    backend = NS(context=lambda h: state.context, capture=lambda h, roi: state.dc)

    def trial(h):
        state.calls.append("trial")
        if hasattr(state, "during_capture"):
            state.during_capture()
        return FRAME, CTX.client_screen_bounds

    def standard(h):
        state.calls.append("standard")
        return FRAME, CTX.client_screen_bounds

    p = ClientCaptureProvider(native, backend, full_capture=standard, stale_capture=trial)
    p.bindFullClient(5)
    assert p.enable()
    state.provider = p
    runtime = LiveRuntime(engine_factories={}, evidence_kind="recorded", capture_provider=p)
    runtime._season = "s1"
    state.host = _PreparationHost(runtime, NS(pack=NS(mode="nightmare")), state.cancelled.is_set)
    return state


def test_unknown_changed_and_interrupted_sequences(rig):
    h, p = rig.host, rig.provider
    frame = p.capture()
    h.last_capture = (frame, p.generation)
    negative = dict(detected=False, mapOpen=False)

    def observe(obs=negative, pixels=FRAME):
        h._track_negative_dc_frame(frame, p.generation, pixels, obs)

    observe()
    h.fallback_probe["firstAt"] -= 1
    changed = FRAME.copy()
    changed[-1, -1, -1] ^= 1
    observe(pixels=changed)
    assert not h.fallback_probe["pending"]
    for obs in (dict(detected=False, mapOpen=None), dict(detected=True, mapOpen=True)):
        observe(obs)
        assert not h.fallback_probe
        observe()
    p.bindFullClient(5)
    assert p.enable()
    h.fallback_probe["firstAt"] -= 1
    observe()
    assert not h.fallback_probe["pending"]
    h.fallback_probe["firstAt"] -= 1
    observe()
    assert h.fallback_probe["pending"]
    assert not rig.calls


@pytest.mark.parametrize("change", ["cancel", "focus", "dpi", "rebind"])
def test_changed_during_capture(rig, change):
    p = rig.provider

    def invalidate():
        if change == "cancel":
            rig.cancelled.set()
        elif change == "focus":
            rig.foreground = 6
        elif change == "dpi":
            rig.context = ClientCaptureContext(CTX.full_client_size, CTX.client_screen_bounds, 144)
        else:
            p.bindFullClient(5)
            assert p.enable()

    rig.during_capture = invalidate
    with pytest.raises((CaptureUnavailable, CaptureContextChanged)):
        p.capture_map_open_fallback(rig.cancelled)
    assert not p.snapshot["captureCapability"]["fallbackRequired"]


@pytest.mark.parametrize("change", ["cancel", "later-frame", "rebind", "expired", "lost-focus"])
def test_confirm_requires_current_trial(rig, change):
    p = rig.provider
    generation = p.generation
    frame = p.capture_map_open_fallback()
    deadline = time.perf_counter() + 1
    if change == "cancel":
        rig.cancelled.set()
    elif change == "later-frame":
        p.capture()
    elif change == "rebind":
        p.bindFullClient(5)
        assert p.enable()
    elif change == "lost-focus":
        rig.foreground = 7
    else:
        deadline -= 2
    assert not p.confirm_map_open_fallback(frame, generation, rig.cancelled, deadline)
    assert not p.snapshot["captureCapability"]["fallbackRequired"]


def test_stale_scope_and_roi_request_no_pixels(rig):
    p = rig.provider
    with pytest.raises(CaptureUnavailable):
        p.capture_map_open_fallback(expected=(CTX, p.generation - 1))
    p.bind(5, (0, 0, 100, 100))
    assert p.enable()
    with pytest.raises(CaptureUnavailable):
        p.capture_map_open_fallback()
    assert not rig.calls


def test_unsupported_exclusion_no_promotion(rig):
    from client_capture_exclusion import CaptureFallbackUnsupported
    from client_preparation_diagnostics import capture_metadata

    def unsupported():
        raise CaptureFallbackUnsupported(dict(safeFallback="unsupported", reason="windows-build-too-old"))

    rig.during_capture = unsupported
    with pytest.raises(CaptureFallbackUnsupported) as exc:
        rig.provider.capture_map_open_fallback()
    meta = capture_metadata(error=exc.value)
    assert meta["fallbackTrigger"]["reason"] == "game-client-dc-repeated-non-map-frame"
    assert meta["fallbackTrigger"]["reason"] in CODES
    assert not rig.provider.snapshot["captureCapability"]["fallbackRequired"]


def test_ordinary_blank_fallback_unchanged(rig):
    rig.dc = np.zeros_like(FRAME)
    p = rig.provider
    assert p.capture().acquisition == "full-frame-fallback-crop"
    p.capture()
    assert rig.calls == ["standard", "standard"]


def test_unreadable_trial_cannot_grant_manual_floor_or_leak_into_recovery(rig):
    p, h = rig.provider, rig.host
    h.runtime._manual_alignment = True
    h.runtime._s1_floor_observer_available = lambda e: True
    h.runtime._observe = lambda e, f: (dict(detected=True, mapOpen=True), None, {})
    h.fallback_probe.update(pending=True, context=CTX, generation=p.generation)
    result, _ = h._capture_map_open_full_probe(None, 1, h.runtime._epoch, None,
        time.perf_counter() + 1, rig.cancelled)
    assert result is None and h.last_unresolved is None
    assert rig.calls == ["trial"] and not p.snapshot["captureCapability"]["fallbackRequired"]


@pytest.mark.parametrize("season,mode", [("s0", "difficult"), ("s0", "nightmare"),
                                         ("s1", "difficult"), ("s1", "nightmare")])
def test_repeated_negative_admission_and_rebind(rig, season, mode):
    host, provider = rig.host, rig.provider
    host.runtime._season, host.engine.pack.mode = season, mode
    frame = provider.capture()
    generation = provider.generation
    host.last_capture = (frame, generation)
    negative = dict(detected=False, mapOpen=False)
    padded = np.pad(FRAME, ((0, 0), (0, 3), (0, 0)))[:, :320]
    assert not padded.flags.c_contiguous
    host._track_negative_dc_frame(frame, generation, padded, negative)
    host.fallback_probe["firstAt"] -= 1
    host._track_negative_dc_frame(frame, generation, FRAME, negative)
    assert host.fallback_probe["pending"]
    trial = provider.capture_map_open_fallback(expected=(CTX, generation))
    assert provider.confirm_map_open_fallback(trial, generation, rig.cancelled, time.perf_counter() + 1)
    assert not provider.confirm_map_open_fallback(trial, generation, rig.cancelled, time.perf_counter() + 1)
    assert provider.capture().acquisition == "full-frame-fallback-crop"
    provider.bindFullClient(5)
    assert provider.enable()
    assert provider.capture().acquisition == "client-dc-roi"
    assert rig.calls == ["trial", "trial"]


def test_negative_capture_reuses_only_its_immutable_pixel_digest(rig):
    host, provider = rig.host, rig.provider
    frame = provider.capture()
    host.last_capture = (frame, provider.generation)
    obs = dict(detected=False, mapOpen=False)
    host._track_negative_dc_frame(frame, provider.generation, frame.frame_bgr, obs)
    assert host.fallback_probe["signature"] == frame.frame_snapshot.frame_key
    changed = frame.frame_bgr.copy()
    changed[0, 0, 0] ^= 1
    host._track_negative_dc_frame(frame, provider.generation, changed, obs)
    assert host.fallback_probe["signature"] != frame.frame_snapshot.frame_key


@pytest.mark.parametrize("pair", [(0, 0), (255, 255), (0, 2), (0, 3), (1, 2)])
def test_blank_detection_keeps_strict_boundary(pair):
    from map_interface_observation import client_frame_is_blank
    frame = np.tile(np.array(pair, dtype=np.uint8), 90).reshape(5, 12, 3)
    assert client_frame_is_blank(frame) == bool(frame.mean() < 1.0 or frame.std() < 1.0)
