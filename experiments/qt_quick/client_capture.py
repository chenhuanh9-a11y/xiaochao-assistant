"""Bound foreground capture; fallback requires an owner's exclusion transaction."""
from __future__ import annotations

import operator
import sys
import threading
import time
import weakref

from client_paths import APP_ROOT
APP = APP_ROOT
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))
from session_state_machine import global_key_is_allowed
from client_input import NativeWindowAPI


class CaptureUnavailable(RuntimeError):
    pass


class CaptureForegroundUnavailable(CaptureUnavailable):
    """Only a foreground refusal before any pixels were requested."""


class ClientCaptureProvider:
    """Worker-safe provider returning the existing RegionCapture contract.

    bind() records a fixed half-open client ROI. bindFullClient() records only
    the full-client intent: each worker capture derives its rectangle from that
    transaction's backend context. Neither binding method takes a frame.
    """
    def __init__(self, native=None, backend=None, *, full_capture=None, stale_capture=None):
        # Same callback contract as client_region_capture: (hwnd) -> (BGR,
        # physical client bounds). The owner must exclude ALL its Qt surfaces
        # through its existing owner-thread lane and restore them before return
        # or exception. No callback means no screen fallback at all.
        if full_capture is not None and not callable(full_capture):
            raise TypeError("A display-excluding full capture callback is required")
        self._native = native if native is not None else NativeWindowAPI()
        self._backend = backend
        self._full_capture = full_capture
        # Same owner exclusion contract, but never retry the stale window DC.
        self._stale_capture = stale_capture
        self._frozen_generation = None
        self._lock = threading.RLock()
        self._hwnd, self._region = 0, None
        self._full_client = False
        self._expected_context = None
        self._enabled, self._closed = False, False
        self._generation = 0
        self._status, self._message = "disabled", "Client capture is disabled."
        self._last_capture_observation = None
        self._map_open_trial = None
        self._capture_capability = dict(clientDc="not-probed",
            safeFallback="not-probed" if full_capture is not None else "not-configured",
            fallbackRequired=False)

    @property
    def snapshot(self):
        with self._lock:
            return dict(enabled=self._enabled, status=self._status, message=self._message,
                        hwnd=str(self._hwnd), region=list(self._region or ()),
                        generation=self._generation, closed=self._closed,
                        captureCapability=dict(self._capture_capability),
                        lastCaptureObservation=dict(self._last_capture_observation) if self._last_capture_observation else None,
                        captureIntent="full-client" if self._full_client else "roi")

    @property
    def generation(self):
        with self._lock:
            return self._generation

    def is_current(self, captured_context, generation=None):
        """Revalidate captured geometry without acquiring any pixels.

        ``generation`` is the provider generation sampled for acquisition;
        passing it rejects disable/re-enable and rebinding even if geometry is
        identical. Omitting it verifies the current binding for this call only.
        Native failures are unknown context and return False.
        """
        with self._lock:
            if (not self._enabled or self._closed or not self._hwnd
                    or (not self._full_client and self._region is None)):
                return False
            current_generation = self._generation
            if generation is not None and generation != current_generation:
                return False
            hwnd, region = self._hwnd, self._region
            full_client = self._full_client
            expected = self._expected_context
        try:
            if not self._native.is_window(hwnd):
                return False
            if not global_key_is_allowed(hwnd, self._native.foreground_window()):
                return False
            from client_region_capture import client_capture_context
            current = client_capture_context(hwnd, _backend=self._backend)
            if current != captured_context or (expected is not None and current != expected):
                return False
            width, height = current.full_client_size
            if not full_client and (region[0] < 0 or region[1] < 0 or region[2] > width or region[3] > height):
                return False
            # Foreground can change while the native geometry query runs.
            if (not self._native.is_window(hwnd)
                    or not global_key_is_allowed(hwnd, self._native.foreground_window())):
                return False
            with self._lock:
                return bool(self._enabled and not self._closed
                            and self._generation == current_generation
                            and self._hwnd == hwnd and self._region == region
                            and self._full_client == full_client)
        except Exception:
            return False

    def bind(self, hwnd, region, expected_context=None):
        with self._lock:
            if self._closed:
                raise CaptureUnavailable("Capture provider is shut down")
            self.disable()
            hwnd = operator.index(hwnd)
            rect = tuple(operator.index(value) for value in region)
            if hwnd <= 0 or len(rect) != 4 or rect[2] <= rect[0] or rect[3] <= rect[1]:
                raise ValueError("Explicit HWND and a positive client rectangle are required")
            if rect[0] < 0 or rect[1] < 0:
                raise ValueError("Client rectangle must begin inside the client")
            self._hwnd, self._region = hwnd, rect
            self._full_client = False
            self._expected_context = expected_context

    def bindFullClient(self, hwnd):
        """Bind a full-client capture intent; no UI/catalog geometry is retained."""
        with self._lock:
            if self._closed:
                raise CaptureUnavailable("Capture provider is shut down")
            self.disable()
            hwnd = operator.index(hwnd)
            if hwnd <= 0:
                raise ValueError("Explicit HWND is required")
            self._hwnd, self._region = hwnd, None
            self._full_client = True
            self._expected_context = None

    def enable(self):
        with self._lock:
            if self._closed:
                return False
            self._enabled = False
            self._generation += 1
            self._map_open_trial = self._frozen_generation = None
            self._capture_capability.update(clientDc="not-probed", fallbackRequired=False)
            try:
                if (not self._hwnd or (not self._full_client and self._region is None)
                        or not self._native.is_window(self._hwnd)):
                    self._status, self._message = "unknown", "An explicit valid game HWND/client region is required."
                    return False
            except Exception as error:
                self._status, self._message = "failed", str(error)
                return False
            self._enabled, self._status = True, "ready"
            self._message = "Client capture enabled; no frame has been taken."
            return True

    def disable(self):
        with self._lock:
            self._enabled = False
            self._generation += 1
            self._map_open_trial = self._frozen_generation = None
            self._status, self._message = "disabled", "Client capture is disabled."
            self._capture_capability.update(clientDc="not-probed", fallbackRequired=False)

    @staticmethod
    def _cancelled(cancelled):
        if cancelled is None:
            return False
        return bool(cancelled.is_set() if hasattr(cancelled, "is_set") else cancelled())

    def preflight(self, cancelled=None):
        """Run the same guards/metadata checks without requesting any pixels."""
        return self._capture(cancelled, preflight_only=True)

    def capture(self, cancelled=None):
        return self._capture(cancelled, preflight_only=False)

    def capture_map_open_fallback(self, cancelled=None, *, expected=None):
        """One ordinary, display-excluding capture trial for a suspected frozen DC."""
        if not callable(self._stale_capture):
            raise RuntimeError("game-client-dc-stale-safe-fallback-unavailable")
        return self._capture(cancelled, preflight_only=False, map_open_trial=True, trial_scope=expected)

    def confirm_map_open_fallback(self, frame, generation, cancelled, deadline_at):
        """Promote only a still-current trial that the original observer accepted."""
        if not self.is_current(frame.context, generation) or self._cancelled(cancelled):
            return False
        with self._lock:
            if (self._generation != generation or self._map_open_trial is None
                    or self._map_open_trial() is not frame or not time.perf_counter() < deadline_at):
                return False
            self._map_open_trial = None
            self._frozen_generation = generation
            self._capture_capability.update(clientDc="failed", fallbackRequired=True,
                safeFallback="verified-for-capture")
            return True

    def _capture(self, cancelled=None, *, preflight_only, map_open_trial=False, trial_scope=None):
        with self._lock:
            if not self._enabled or self._closed:
                raise CaptureUnavailable("Client capture requires explicit enable")
            hwnd, region, expected = self._hwnd, self._region, self._expected_context
            full_client = self._full_client
            generation = self._generation
            if map_open_trial and not full_client:
                raise CaptureUnavailable("Frozen frame trial requires full client capture")
            if not preflight_only:
                self._map_open_trial = None
        if self._cancelled(cancelled):
            raise CaptureUnavailable("Capture request cancelled")
        observation_started = time.perf_counter()
        trace = dict(provider="client-capture", backend="client-region-pipeline", phase="guard",
            foreground="unknown", captureIntent="full-client" if full_client else "roi")
        try:
            if not self._native.is_window(hwnd):
                raise CaptureUnavailable("Bound game window is unavailable; rebind explicitly")
            foreground = self._native.foreground_window()
            if not global_key_is_allowed(hwnd, foreground):
                trace["foreground"] = "not-bound-game"
                error = CaptureForegroundUnavailable("Bound game must own the foreground before capture")
                error.capture_diagnostics = dict(expectedHwnd=hwnd, foregroundRole='other')
                # Metadata only: let the runtime distinguish an unchanged,
                # still-valid prior observation from a lost/rebound context.
                from client_region_capture import client_capture_context
                error.capture_context = client_capture_context(hwnd, _backend=self._backend)
                error.capture_generation = generation
                with self._lock:
                    if (generation != self._generation or not self._enabled or self._closed
                            or self._cancelled(cancelled)):
                        raise CaptureUnavailable("Capture request was superseded or cancelled")
                raise error
            trace["foreground"] = "verified-before-capture"
            trace["phase"] = "client-context"
            from client_region_capture import capture_client_region, client_capture_context
            context = client_capture_context(hwnd, _backend=self._backend)
            if trial_scope is not None and trial_scope != (context, generation):
                raise CaptureUnavailable("Capture request was superseded or cancelled")
            trace.update(bounds=list(context.client_screen_bounds), clientSize=list(context.full_client_size), dpi=context.dpi)
            if full_client:
                # Rectangle and metadata come from this same worker/backend
                # context, not from catalog pixels sampled on another thread.
                width, height = context.full_client_size
                region = (0, 0, width, height)
            if region[2] > context.full_client_size[0] or region[3] > context.full_client_size[1]:
                raise CaptureUnavailable("Bound client rectangle exceeds the current client; rebind explicitly")
            if preflight_only:
                with self._lock:
                    if (generation != self._generation or not self._enabled or self._closed
                            or self._cancelled(cancelled)):
                        raise CaptureUnavailable("Capture preflight was superseded or cancelled")
                return
            trace["phase"] = "acquisition"
            with self._lock:
                frozen = map_open_trial or generation == self._frozen_generation
                use_fallback = bool(
                    self._full_capture is not None
                    and self._capture_capability.get("fallbackRequired") is True
                    and self._capture_capability.get("clientDc") == "failed"
                    and self._capture_capability.get("safeFallback") == "verified-for-capture"
                )
            frame = capture_client_region(hwnd, region, expected_context=expected or context,
                                          full_capture=self._stale_capture if frozen else self._full_capture,
                                          _backend=self._backend,
                                          reject_blank_full_client=full_client,
                                          prefer_fallback=use_fallback or frozen,
                                          frozen_dc=frozen)
            with self._lock:
                if (generation != self._generation or not self._enabled or self._closed
                        or self._cancelled(cancelled)):
                    raise CaptureUnavailable("Captured frame was superseded or cancelled")
            trace["phase"] = "post-capture-foreground"
            if not global_key_is_allowed(hwnd, self._native.foreground_window()):
                trace["foreground"] = "changed-during-capture"
                raise CaptureUnavailable("Foreground changed during capture; frame discarded")
            with self._lock:
                if generation != self._generation or not self._enabled or self._closed:
                    raise CaptureUnavailable("Captured frame was superseded")
                self._last_capture_observation = dict(status="captured", generation=generation, backend=frame.acquisition,
                    durationMs=(time.perf_counter() - observation_started) * 1000)
                self._status, self._message = "ready", "Client frame captured."
                fallback = frame.acquisition == "full-frame-fallback-crop"
                if map_open_trial and fallback:
                    self._map_open_trial = weakref.ref(frame)
                    self._capture_capability["safeFallback"] = "verified-for-capture"
                else:
                    self._capture_capability.update(clientDc="failed" if fallback else "captured",
                        fallbackRequired=fallback)
                    if fallback:
                        self._capture_capability["safeFallback"] = "verified-for-capture"
            return frame
        except Exception as error:
            if getattr(error, "code", None) == "capture-safe-fallback-unsupported":
                capability = dict(error.capture_capability, clientDc="captured" if map_open_trial else "failed",
                    fallbackRequired=not map_open_trial)
                # capture_client_region invokes fallback while handling the DC
                # OSError. Keep that original exception chain, but expose only
                # bounded codes in diagnostics (never its arbitrary message).
                cause = error.__context__
                trigger = dict(type=type(cause).__name__[:64],
                    reason=str(cause) if str(cause) in ("game-client-dc-returned-blank-frame",
                        "game-client-dc-repeated-non-map-frame") else "client-dc-native-error",
                    **{key: value if type(value := getattr(cause, key, None)) is int else None
                       for key in ("errno", "winerror")})
                error.capture_capability = capability
                error.capture_diagnostics.update(captureCapability=capability, fallbackTrigger=trigger)
                if "bounds" in trace:
                    error.capture_diagnostics.update(clientBounds=trace["bounds"],
                        fullClientSize=trace["clientSize"], dpi=trace["dpi"])
                trace.update(captureCapability=capability, fallbackTrigger=trigger)
            trace["durationMs"] = (time.perf_counter() - observation_started) * 1000
            error.capture_trace = trace
            with self._lock:
                if generation == self._generation and self._enabled:
                    self._last_capture_observation = dict(status="failed", generation=generation, backend=trace["backend"],
                        durationMs=trace["durationMs"], phase=trace["phase"])
                    self._status, self._message = "failed", str(error)
                    if getattr(error, "code", None) == "capture-safe-fallback-unsupported":
                        self._capture_capability = dict(error.capture_capability)
            raise

    def shutdown(self):
        with self._lock:
            self.disable()
            self._closed = True
            self._hwnd, self._region = 0, None
