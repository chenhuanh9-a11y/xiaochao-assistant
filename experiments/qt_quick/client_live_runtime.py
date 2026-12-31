"""Explicit capture -> shared identity/pose -> current core authorization.

No capture, listener, GUI or resource preparation starts during construction.
All algorithm work is synchronous and belongs to SessionService's worker.
"""
from __future__ import annotations

import copy
from contextlib import nullcontext
import hashlib
import math
from pathlib import Path
import sys
import threading
import itertools
import time
import traceback
from uuid import uuid4

from client_paths import APP_ROOT, WORK_ROOT
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))
from alignment_core_v2 import AlignmentCoreV2
from map_display_names import format_map_display_name
from season_context import normalize_season, context_key, selected_profile, season_entry
from client_engine import (EngineAdapter, clone_similarity_state, stage_similarity_rank, automatic_identity_candidates, registered_logical_family, ranked_entrance_kind, similarity_evidence_summary, initial_group_display_member, is_registered_identity_group,
                           INITIAL_IDENTITY_BUDGET_SECONDS)
from floor_observation_policy import (MANUAL_FLOOR_HOLD_SECONDS,
                                      read_floor_evidence, decide_floor_transition,
                                      game_floor_control_hit, cursor_in_floor_column)
from client_manual_map import manual_map_thumbnail_source
from g_cycle_observation import (emit as _test_evidence, copy_input as _test_input_copy,
                                 observing as _test_evidence_active)

MAP_RECOVERY_PROBES = 8
MAP_RECOVERY_INTERVAL = .2
MAP_RECOVERY_SECONDS = 2.
# S1 has no entrance shortlist; allow its exact selected-mode catalog scan.
# This cooperative ceiling is not the 500 ms latency target.
S1_STRUCTURE_CANDIDATE_BUDGET_SECONDS = 4.5


class _Cancellation:
    def __init__(self, predicate):
        self._predicate = predicate
        self._wait = threading.Event()
    def is_set(self):
        return bool(self._predicate())
    def wait(self, seconds):
        if not self.is_set():
            self._wait.wait(seconds)
        return self.is_set()


class _PreparationHost:
    """Capture/observation callbacks for the original bounded preparation loop."""
    def __init__(self, runtime, engine, obsolete, payload=None, fallback_probe=None):
        from map_open_preparation import CAPTURE_READY_PROBE_SECONDS, CAPTURE_VISUAL_DEADLINE_SECONDS
        from client_preparation_diagnostics import PreparationDiagnostics
        self.CAPTURE_READY_PROBE_SECONDS = CAPTURE_READY_PROBE_SECONDS
        self.CAPTURE_VISUAL_DEADLINE_SECONDS = CAPTURE_VISUAL_DEADLINE_SECONDS
        self.runtime, self.engine, self.obsolete = runtime, engine, obsolete
        self.payload = payload if payload is not None else {}
        self.initial_context = None
        self.last_unresolved = None
        self.last_capture = None
        self.last_stream_snapshot = None
        self.last_observation_diagnostic = None
        self.events = []
        self.diagnostics = PreparationDiagnostics(runtime, self.payload)
        self.stop_reason = None
        self.fallback_probe = fallback_probe if fallback_probe is not None else {}
    def _log(self, event, **values):
        if event == 'map-ready-full-unavailable':
            # A failed newer capture cannot be presented as a size rejection.
            self.last_observation_diagnostic = None
        self.events.append(dict(event=event, **values))
        del self.events[:-24]
        if event == "map-ready-begin":
            self.diagnostics.emit("begin", "map-open-preparation",
                deadlineSeconds=self.CAPTURE_VISUAL_DEADLINE_SECONDS,
                probePeriodSeconds=self.CAPTURE_READY_PROBE_SECONDS)
        elif event == "map-ready-stopped":
            self.stop_reason = values.get("reason")
    def observation_diagnostic(self):
        row = self.last_observation_diagnostic
        if (row is None or self.obsolete()
                or not self.runtime._capture_is_current(row[0], row[1])):
            return {}
        return dict(row[2])

    def _track_negative_dc_frame(self, captured, generation, frame, observation):
        probe = self.fallback_probe
        if probe.get("attempted"):
            return
        # Only the registered legacy and native observers provide the evidence
        # used here. A missing/unknown observation is not a negative reading.
        season = season_entry(getattr(self.runtime, "_season", None))
        if (self.last_capture is None or getattr(captured, "acquisition", None) != "client-dc-roi"
                or observation.get("detected") is not False or observation.get("mapOpen") is not False
                or not season or season["resources"].get(self.engine.pack.mode) not in ("legacy-s0", "native-s1")
                or not callable(getattr(self.runtime._capture, "capture_map_open_fallback", None))):
            probe.clear()
            return
        # Reuse the exact immutable capture's existing digest. A separate view
        # (including an injected backend with row padding) needs its own hash.
        from entry_evidence_work import FrameSnapshot
        source = getattr(captured, "frame_snapshot", None)
        if self.last_stream_snapshot is not None and self.last_stream_snapshot[0] is captured:
            source = self.last_stream_snapshot[1]
        if type(source) is FrameSnapshot and source.pixels is frame:
            signature = source.frame_key
        else:
            view = memoryview(frame)
            signature = hashlib.sha256(view if view.c_contiguous else view.tobytes()).hexdigest()
        now = time.perf_counter()
        if (probe.get("signature") != signature or probe.get("context") != captured.context
                or probe.get("generation") != generation):
            probe.update(signature=signature, context=captured.context, generation=generation,
                firstAt=now, pending=False)
        elif not probe.get("pending") and now - probe["firstAt"] >= .15:
            probe["pending"] = True
            self.diagnostics.emit("observation-result", "client-dc-stale-suspected")

    def _map_ready_context(self):
        return self.runtime._epoch
    def _map_ready_current(self, token, context, cancelled):
        return context == self.runtime._epoch and not cancelled.is_set()
    def _capture_map_open_full_probe(self, hwnd, token, context, capture_context, deadline_at,
                                     cancelled, **kwargs):
        from session_state_machine import verified_map_hotkey_frame
        from client_preparation_diagnostics import capture_metadata, exception_metadata
        if not self._map_ready_current(token, context, cancelled):
            return None, True
        self.last_observation_diagnostic = None
        self.last_stream_snapshot = None
        self.diagnostics.probes += 1
        self.last_capture = None
        capture_generation = self.runtime._capture_generation()
        started = time.perf_counter()
        self.diagnostics.emit("capture-start", "capture-requested", captureGeneration=capture_generation)
        try:
            pending = self.fallback_probe.get("pending") and not self.fallback_probe.get("attempted")
            if pending and (capture_generation != self.fallback_probe.get("generation")
                    or not self.runtime._capture_is_current(self.fallback_probe.get("context"), capture_generation)):
                self.fallback_probe.clear()
                pending = False
            trial = bool(pending and deadline_at - time.perf_counter() >= .30)
            if trial:
                self.initial_context = self.fallback_probe["context"]
                self.last_unresolved = None
                self.fallback_probe.update(pending=False, attempted=True)
                self.diagnostics.emit("capture-start", "client-dc-stale-fallback-trial")
                captured = self.runtime._capture_frame(cancelled, attempt_id=self.payload.get("_diagnosticAttemptId"),
                    map_open_fallback=(self.initial_context, capture_generation))
            else:
                captured = self.runtime._capture_frame(cancelled, attempt_id=self.payload.get("_diagnosticAttemptId"))
            raw_frame = self.runtime._full_frame(captured)
            if self.runtime._candidate_streaming_requested() and self.runtime._s1_provisional_enabled():
                from priority_admission import FrameSnapshot
                stream_snapshot = FrameSnapshot(raw_frame)
                frame = stream_snapshot.pixels
                _test_evidence("input-alias", raw_frame, frame)
                self.last_stream_snapshot = (captured, stream_snapshot)
            else:
                frame = raw_frame
        except Exception as error:
            if not self.fallback_probe.get("attempted"):
                self.fallback_probe.clear()
            self.diagnostics.capture_errors += 1
            self.diagnostics.last_outcome = "capture-exception"
            self.diagnostics.emit("capture-result", "capture-exception", capture=capture_metadata(error=error),
                exception=exception_metadata(error), elapsedMs=round((time.perf_counter()-started)*1000, 3))
            raise
        self.diagnostics.emit("capture-result", "frame-captured", capture=capture_metadata(captured),
            elapsedMs=round((time.perf_counter()-started)*1000, 3))
        if self.initial_context is None:
            self.initial_context = captured.context
        if captured.context != self.initial_context or not self._map_ready_current(token, context, cancelled):
            if not self.fallback_probe.get("attempted"):
                self.fallback_probe.clear()
            self.diagnostics.last_outcome = "capture-context-changed" if captured.context != self.initial_context else "obsolete"
            self.diagnostics.emit("observation-result", self.diagnostics.last_outcome)
            return None, True
        observed_at = time.perf_counter()
        try:
            observation, floor, floor_read = self.runtime._observe(self.engine, frame)
        except Exception as error:
            if not self.fallback_probe.get("attempted"):
                self.fallback_probe.clear()
            self.diagnostics.last_outcome = "observation-exception"
            self.diagnostics.emit("observation-result", "observation-exception", exception=exception_metadata(error),
                elapsedMs=round((time.perf_counter()-observed_at)*1000, 3))
            raise
        if (self._map_ready_current(token, context, cancelled)
                and self.runtime._capture_is_current(captured.context, capture_generation)):
            from map_interface_observation import map_preparation_diagnostic
            self.last_observation_diagnostic = (captured.context, capture_generation,
                map_preparation_diagnostic(frame, observation, floor_read, mode=self.engine.pack.mode))
            self.last_capture = (captured, capture_generation)
        map_detected = observation.get("detected") is True
        self.last_unresolved = ((captured, observation, floor, capture_generation, floor_read)
                                if not trial and map_detected and floor is None else None)
        # The shared loop supplies the original cadence/deadline. Qt requires a
        # current explicit floor before ending preparation; it never converts a
        # remembered floor into fresh display evidence during the fade.
        s1_manual = self.runtime._manual_alignment and self.runtime._s1_floor_observer_available(self.engine)
        ready = (observation.get("mapOpen") is True if self.runtime._is_package_season()
                 else verified_map_hotkey_frame(observation, floor_read))
        usable = ready and (floor is not None or s1_manual)
        if trial:
            # Never borrow a remembered/manual floor for a trial.
            usable = usable and map_detected and floor is not None
        before_deadline = time.perf_counter() < deadline_at
        outcome = ("prepared-current-frame" if before_deadline else "ready-after-deadline") if usable else (
            "current-floor-unavailable" if map_detected and floor is None else "map-not-ready")
        if trial:
            if usable and before_deadline:
                if (self.last_capture is None or not self._map_ready_current(token, context, cancelled)
                        or not self.runtime._capture.confirm_map_open_fallback(
                            captured, capture_generation, cancelled, deadline_at)):
                    self.diagnostics.last_outcome = "obsolete"
                    self.diagnostics.emit("observation-result", "obsolete")
                    return None, True
                self.diagnostics.emit("observation-result", "client-dc-stale-fallback-confirmed")
        else:
            self._track_negative_dc_frame(captured, capture_generation, frame, observation)
        self.diagnostics.last_outcome = outcome
        self.diagnostics.emit("observation-result", outcome,
            observation=self.diagnostics.observation(observation, floor, floor_read, ready),
            elapsedMs=round((time.perf_counter()-observed_at)*1000, 3), beforeDeadline=before_deadline)
        if usable and before_deadline:
            return (captured, observation, floor, capture_generation, floor_read), False
        return None, False


def _is_left_hud_gear(frame, island):
    """Recognize only the isolated 12-tooth HUD icon, never a side strip."""
    import cv2
    import numpy as np
    props = island[2]
    h, w = frame.shape[:2]
    size = props.get("width", 0)
    if not (h > 0 and 0.037*h <= size <= 0.044*h and 0.95*size <= props.get("height", 0) <= 1.18*size):
        return False
    # The counter can extend below the gear. Its center is defined by width.
    cx, cy = props["x"] + size/2, props["y"] + size/2
    if not (0.058*h <= cx <= 0.066*h and 0.287*h <= cy <= 0.296*h and cx + size/2 < w):
        return False
    angles = np.arange(24) * (np.pi / 12)
    radii = np.array([0.08, 0.33, 0.43])[:, None] * size
    x = np.rint(cx + radii*np.cos(angles)).astype(int)
    y = np.rint(cy + radii*np.sin(angles)).astype(int)
    center, rim, teeth = cv2.cvtColor(frame[y, x], cv2.COLOR_BGR2GRAY).astype(int)
    return (np.count_nonzero(rim - center >= 16) >= 21
            and np.count_nonzero(teeth[::2] - teeth[1::2] >= 14) >= 9)


class _AlignmentHost:
    """Only explicit resource/pose inputs needed by the unchanged shared solvers."""
    def __init__(self, engine, group=None, settings=None, *, steady=None, pose_priors=None,
                 collect_fit_diagnostics=False, grid_runtime=None, s1_steady=None, trusted_map=False):
        self.engine, self.pack = engine, engine.pack
        self.author_coordinate_adapters = engine.qt_adapters
        self.group = group
        self.current_alignment_candidate = None
        self.settings = dict(settings or {})
        self.events = []
        self.steady = steady
        self.s1_steady = s1_steady
        self.trusted_map = bool(trusted_map)
        self.pose_priors = dict(pose_priors or {})
        self.collect_fit_diagnostics = collect_fit_diagnostics
        self.grid_runtime = grid_runtime
        self.diagnostic_event_counts = {}
        self._observation_residual_cache = None

    def _log(self, event, **values):
        if self.collect_fit_diagnostics:
            self.diagnostic_event_counts[event] = min(1000000, self.diagnostic_event_counts.get(event, 0)+1)
        self.events.append(dict(event=event, **values))
        del self.events[:-24]

    def _shared_structure_mode_enabled(self):
        return True

    def _open_cycle_transient_motion_active(self, map_id):
        return False

    def _shared_structure_reference(self, profile, map_id, floor):
        return self.engine.qt_shared_provider(profile, map_id, floor)

    def _active_round_layer_group(self, map_id):
        return self.group if self.group is not None and self.group.map_id == map_id else None

    def _alignment_entry_locator(self):
        return self.engine.entry_identity

    def _author_route_clean_product_for_route(self, route, profile, map_id, floor):
        return self._shared_structure_reference(profile, map_id, floor)

    def _author_route_structure_reference_cached(self, route, profile, *, map_id=None, floor=None):
        reference = self._shared_structure_reference(profile, map_id, floor)
        return (reference.validation_mask, True, 0.0) if reference is not None else (None, False, 0.0)

    def _round_group_floor_view(self, map_id, floor, **kwargs):
        import numpy as np
        group = self._active_round_layer_group(map_id)
        canonical = group.canonical_pose_for_floor(str(floor)) if group else None
        basis = self.author_coordinate_adapters.matrix_profile_to_canonical("shared-structure", map_id, floor)
        if canonical is None or basis is None:
            return None
        matrix = np.asarray(canonical) @ np.asarray(basis)
        return dict(canonicalMatrixSourceToClient=canonical, recognitionMatrixSourceToClient=matrix,
                    matrixSourceToClient=matrix)

    def _canonical_geometry_current_frame_residual(self, frame, map_id, floor, profile, matrix, route, **kwargs):
        from nightmare_candidate import selected_route_current_frame_residual
        from alignment_observation import canonical_residual_evidence
        reference = self._shared_structure_reference("shared-structure", map_id, floor)
        if reference is None:
            return dict(verified=False, reason="shared-reference-unavailable"), None
        pack_id = self.author_coordinate_adapters.canonical_pack_id
        # Reuse only identical numerical work within one synchronous fit.
        # Never trust a residual supplied by a solver or retain one across
        # observations. The canonical evidence wrapper still runs below.
        import numpy as np
        cache = self._observation_residual_cache
        visible = kwargs.get("visible_override")
        transform = np.asarray(matrix)
        key = (str(map_id), str(floor), id(frame), id(reference), id(reference.validation_mask),
               transform.dtype.str, transform.shape, transform.tobytes(),
               kwargs.get("maximum_dimension", 960), id(visible))
        cached = cache.get(key) if cache is not None else None
        if cached is None:
            residual = dict(selected_route_current_frame_residual(frame, None, matrix,
                maximum_dimension=kwargs.get("maximum_dimension", 960),
                visible_override=visible, route_profile_id="wang-qingxin",
                reference_override=reference.validation_mask, shared_reference=reference))
            if cache is not None:
                # Strong references prevent identity reuse; copies isolate any
                # diagnostic additions made by individual consumers.
                if len(cache) >= 2:
                    cache.pop(next(iter(cache)))
                cache[key] = (frame, reference, visible, copy.deepcopy(residual))
        else:
            residual = copy.deepcopy(cached[3])
        # These are the existing canonical consumer's provenance fields. The
        # original residual kernel supplies the verdict; no caller flag does.
        canonical_residual_evidence(residual, basis="game-rendered-shared-structure", coordinate_pack_id=pack_id)
        return residual, dict(sharedReference=reference, basis="game-rendered-shared-structure",
                              matrixSourceToClient=matrix, coordinatePackId=pack_id, profileBridgeVerified=True)

    def _rendered_profile_current_frame_residual(self, frame, route, matrix, *, profile_id=None, **kwargs):
        # The solver is explicitly bound to one map/floor before each call.
        return self._canonical_geometry_current_frame_residual(
            frame, self.map_id, self.floor, "shared-structure", matrix, route, **kwargs)[0]

    def _alignment_v2_independent_member_fit(self, frame, route, map_id, floor, profile, **kwargs):
        from alignment_structure_dispatch import independent_member_fit
        return independent_member_fit(self, frame, route, map_id, floor, profile, **kwargs)

    def _reverify_entry(self, frame, map_id, floor, reference, candidate, cancelled, context=None):
        """Adapt the legacy bounded entry set through its existing verifiers."""
        import cv2
        from alignment_observation import rendered_profile_residual_is_verified
        if (not isinstance(candidate, dict) or candidate.get("mapId") != map_id
                or str(candidate.get("floor", floor)) != str(floor)):
            return None
        side = candidate.get("locatorKind") == "side" or candidate.get("entryKind") == "side"
        anchored = side and ("entryPoseCandidates" in candidate or candidate.get("exitAnchoredEntry") is True)
        candidates = candidate.get("entryPoseCandidates") if anchored else [candidate]
        candidates = candidates if isinstance(candidates, list) else [candidate]
        accepted = []
        for item in candidates:
            if cancelled and cancelled():
                return dict(success=False, reason="structure-work-obsolete")
            if (not isinstance(item, dict) or item.get("mapId") != map_id
                    or str(item.get("floor", floor)) != str(floor)):
                continue
            try:
                if side:
                    locator = self.engine.side_entry_identity
                    checked = locator.verify(frame, item) if locator is not None else None
                elif isinstance(item.get("hypothesis"), dict):
                    entry = self.engine.entry_identity
                    checked = entry.verify(frame, dict(mapId=map_id, hypothesis=item["hypothesis"]),
                        context=entry.geometry(frame), route=reference.clean_mask)
                else:
                    checked = None
                if isinstance(checked, dict) and checked.get("success"):
                    residual = self._rendered_profile_current_frame_residual(
                        frame, reference.clean_mask, checked["matrixSourceToClient"], profile_id="shared-structure")
                    if rendered_profile_residual_is_verified(residual):
                        accepted.append((checked, residual))
            except (ValueError, TypeError, KeyError, OSError, cv2.error) as error:
                self._log("entry-seed-reverification-unavailable", error=str(error))
        if cancelled and cancelled():
            return dict(success=False, reason="structure-work-obsolete")
        if len(accepted) == 1:
            checked, residual = accepted[0]
            return dict(success=True, reason="difficult-entry-current-frame-candidate",
                matrixSourceToClient=checked["matrixSourceToClient"],
                coordinateSpace="shared-structure-to-client", routeProfileId="shared-structure",
                selectedRouteCurrentFrameResidual=residual, strategy="verified-entry-current-frame",
                difficultEntryValidation=checked)
        if anchored:
            checked = dict(success=False, reason="side-entry-pose-ambiguous" if accepted else "side-entry-pose-unverified")
            if bool(self.settings.get("poseIndexCandidatesEnabled", self.settings.get("difficultGridEnabled", False))):
                indexed = self._alignment_v2_independent_member_fit(frame, reference.clean_mask,
                    map_id, floor, "shared-structure", cancelled=cancelled, pose_index_only=True, context=context)
                if indexed.get("reason") != "pose-index-no-candidates":
                    return dict(indexed, entryFallback="confirmed-map-floor-pose-index", difficultEntryValidation=checked)
            return dict(success=False, reason="difficult-entry-current-frame-rejected", difficultEntryValidation=checked,
                entryReverification=dict(candidateCount=len(candidates), acceptedPoseCount=len(accepted), reason=checked["reason"]))
        return None

    def prepare_structure_scan(self, frame, observation_bounds):
        """One scan owns raw observations; no cache survives into another frame.

        Each candidate gets a fresh context containing only source-independent
        fields. Projected masks, unknown filtering and verdicts remain private
        to that candidate. Geometry extraction stays lazy for budget/cancel.
        """
        _test_evidence("solver-input", frame)
        from nightmare_candidate import visible_map_components
        from single_map_structure import current_geometry, current_part, observed_corner_chains, marker_occluded_corner_proposals
        from fast_structure_alignment import sample_edges
        from season_optional_room import Observation, observation_scope
        bounds = tuple(observation_bounds)
        observations, components = {}, None
        optional_room = Observation(frame) if getattr(self.engine, 'qt_season', None) == 's1' else None

        def geometry(visible=None):
            key = None if visible is None else id(visible)
            if key not in observations:
                context = current_geometry(frame, observation_bounds=bounds,
                                           visible_override=visible)
                if context is not None:
                    for part in ("nodes", "edge", "observed", "lines"):
                        current_part(frame, context, part)
                    context["_observed_corner_chains"] = (context["nodes"], context["observed"],
                                                          observed_corner_chains(frame, context))
                    marker_occluded_corner_proposals(frame, context, context["_observed_corner_chains"][2])
                    edge = context["observed"]
                    context["_sampled_observation_edges"] = (edge, sample_edges(edge, 300), sample_edges(edge, 96))
                observations[key] = context
            context = observations[key]
            return dict(context) if context is not None else None

        def islands():
            nonlocal components
            if components is None:
                components = visible_map_components(frame, observation_bounds=bounds)
            return components

        def fit_one(candidate_frame, map_id, floor, cancelled, *, observation_bounds=None):
            if candidate_frame is not frame or tuple(observation_bounds or ()) != bounds:
                raise ValueError("structure-scan-observation-context-mismatch")
            with observation_scope(frame, enabled=optional_room is not None,
                                   observation=optional_room, cancelled=cancelled):
                return self.fit(frame, map_id, floor, cancelled,
                                observation_bounds=bounds, _scan_observation=(geometry, islands))
        return fit_one

    def fit(self, frame, map_id, floor, cancelled, entry_candidate=None, *, observation_bounds=None, _scan_observation=None):
        from season_optional_room import observation_scope
        make_scope = getattr(self.engine, 'qt_resource_read_scope', None)
        resources = make_scope(cancelled=cancelled) if make_scope is not None else nullcontext()
        with resources:
            check_current = getattr(self.engine, 'qt_assert_resource_current', None)
            if check_current is not None:
                check_current()
            scope = self.grid_runtime.fit_scope(cancelled) if self.grid_runtime is not None else nullcontext()
            with scope, observation_scope(frame, enabled=getattr(self.engine, 'qt_season', None) == 's1',
                                          cancelled=cancelled) as optional_room:
                result = self._fit_owned(frame, map_id, floor, cancelled, entry_candidate,
                    observation_bounds=observation_bounds, _scan_observation=_scan_observation)
                if optional_room is not None and optional_room.removed_pixels:
                    result = dict(result, optionalRoomPixels=optional_room.removed_pixels)
            if check_current is not None:
                check_current()
            return result

    def _fit_owned(self, frame, map_id, floor, cancelled, entry_candidate=None, *, observation_bounds=None, _scan_observation=None):
        _test_evidence("solver-input", frame)
        primary_already_tried = False
        if observation_bounds is None:
            fit = self._fit_observation(frame, map_id, floor, cancelled, entry_candidate)
            if fit.get("success") and (fit.get("markerOccludedWallProposal") or fit.get("markerOccludedWallObservation")):
                rejected = self._marker_recovery_peer_rejection(frame, map_id, floor, fit,
                    cancelled, None, None)
                if rejected is not None:
                    return rejected
            fit_reason = str(fit.get("reason", ""))
            if (fit.get("success") or entry_candidate is not None
                    or any(word in fit_reason for word in ("obsolete", "ambiguous", "budget-unresolved"))):
                return fit
            # Unified multi-island fallback for S0 cross-floor / small-stairwell
            # or bright-scenery occlusion cases when the primary fit fails.
            observation_bounds = (0, 0, frame.shape[1], frame.shape[0])
            primary_already_tried = True
        # Unified S0-grade steady fast path (idvb0059 VPSG3) before full-frame
        # contour extraction. Rejections cleanly fall back to fast/initial fit.
        if not primary_already_tried and self.s1_steady is not None and bool(self.settings.get("idvb0059Enabled", True)):
            steady_fit = self.s1_steady(self, frame, map_id, floor, cancelled)
            if steady_fit is not None:
                return steady_fit
        # Preserve the existing result whenever the largest island has usable
        # structure (including wall-only success). Only an unsupported failure
        # can trigger the wider search for map pixels behind brighter scenery.
        import numpy as np
        from nightmare_candidate import visible_map_components
        from single_map_structure import current_geometry, observed_corner_chains, marker_occluded_corner_proposals
        original = (_scan_observation[0]() if _scan_observation is not None else
                    current_geometry(frame, observation_bounds=observation_bounds))
        if primary_already_tried:
            initial = fit
            initial_reason = fit_reason
        else:
            initial = (self._fit_observation(frame, map_id, floor, cancelled, entry_candidate,
                observation_bounds=observation_bounds, _context=original) if original is not None
                else dict(success=False, reason="manual-current-geometry-unavailable"))
            initial_reason = str(initial.get("reason", ""))
            if initial.get("success") and cancelled and cancelled():
                return dict(success=False, reason="structure-work-obsolete")
            if initial.get("success") and (initial.get("markerOccludedWallProposal") or initial.get("markerOccludedWallObservation")):
                rejected = self._marker_recovery_peer_rejection(frame, map_id, floor, initial,
                    cancelled, observation_bounds, _scan_observation)
                if rejected is not None:
                    return rejected
        if (initial.get("success") or any(word in initial_reason for word in
                ("obsolete", "ambiguous", "budget-unresolved"))
                or original is not None and observed_corner_chains(frame, original)):
            return initial
        islands = (_scan_observation[1]() if _scan_observation is not None else
                   visible_map_components(frame, observation_bounds=observation_bounds))
        if len(islands) > 32:
            return dict(success=False, reason="manual-component-budget-unresolved",
                        componentCount=len(islands), componentBudget=32)
        reference = self._shared_structure_reference("shared-structure", map_id, floor)
        if reference is None:
            return dict(success=False, reason="shared-reference-unavailable")
        h, w = reference.clean_mask.shape
        extent = np.array([[0, 0, 1], [w, 0, 1], [0, h, 1], [w, h, 1]])
        accepted, diagnostics, evidence_contexts, unresolved = [], [], [], False
        # A clean secondary pose still has to explain a failed marker-bearing
        # primary. Evidence belongs to the observation, not the chosen seed.
        marker_peer_evidence = bool(original is not None
            and marker_occluded_corner_proposals(frame, original, []))
        # Primary already tried the normal resource and fast paths for this
        # map/floor. Only a non-indexed, unprepared scan can prove that a
        # secondary component with no proposal chains cannot seed a pose.
        s1 = getattr(self.engine, "qt_season", None) == "s1"
        no_other_seeds = (s1 and _scan_observation is not None
            and initial_reason == "initial-structure-supported-chains-insufficient"
            and entry_candidate is None and not self.pose_priors
            and not self.settings.get("poseIndexCandidatesEnabled", self.settings.get("difficultGridEnabled", False))
            and getattr(getattr(self.engine, "qt_fast_structure_source", None), "entries", None) == {})
        for island in islands:
            if cancelled and cancelled():
                return dict(success=False, reason="structure-work-obsolete")
            if original is not None and tuple(island[1]) == tuple(original["observationBounds"]):
                diagnostics.append(dict(bounds=list(island[1]), area=island[2]["area"],
                                        success=False, reason=initial_reason))
                continue
            if s1 and _is_left_hud_gear(frame, island):
                continue
            context = (_scan_observation[0](island) if _scan_observation is not None else
                       current_geometry(frame, observation_bounds=observation_bounds, visible_override=island))
            if context is None:
                continue
            measured_chains = observed_corner_chains(frame, context)
            if measured_chains:
                evidence_contexts.append(context)
            elif marker_occluded_corner_proposals(frame, context, measured_chains):
                marker_peer_evidence = True
            elif no_other_seeds:
                diagnostics.append(dict(bounds=list(island[1]), area=island[2]["area"],
                                        success=False, reason=initial_reason))
                continue
            fit = self._fit_observation(frame, map_id, floor, cancelled, entry_candidate,
                observation_bounds=observation_bounds, _context=context)
            reason = str(fit.get("reason", ""))
            diagnostics.append(dict(bounds=list(island[1]), area=island[2]["area"],
                                    success=bool(fit.get("success")), reason=reason))
            if "obsolete" in reason:
                return dict(success=False, reason="structure-work-obsolete")
            if "ambiguous" in reason or "budget-unresolved" in reason:
                unresolved = True
            if fit.get("success"):
                matrix = np.asarray(fit["matrixSourceToClient"])
                if not any(np.linalg.norm((extent @ (matrix - np.asarray(old["matrixSourceToClient"])).T)[:, :2], axis=1).max() <= 3
                           for old in accepted):
                    accepted.append(fit)
        if cancelled and cancelled():
            return dict(success=False, reason="structure-work-obsolete")
        if unresolved or len(accepted) > 1:
            return dict(success=False, reason="manual-component-pose-ambiguous",
                        componentFits=diagnostics, acceptedPoseCount=len(accepted), unresolved=unresolved)
        if len(accepted) == 1:
            fit = accepted[0]
            # Do not explain one convenient small island while contradicting
            # other independently observed structure. A conflict fails closed.
            for context in evidence_contexts:
                if cancelled and cancelled():
                    return dict(success=False, reason="structure-work-obsolete")
                if tuple(context["observationBounds"]) == tuple(fit.get("observationBounds") or ()):
                    continue
                consistent = self._component_pose_consistent(frame, reference, fit["matrixSourceToClient"], context)
                if cancelled and cancelled():
                    return dict(success=False, reason="structure-work-obsolete")
                if not consistent:
                    return dict(success=False, reason="manual-components-inconsistent",
                                componentFits=diagnostics, conflictingBounds=list(context["observationBounds"]))
            if cancelled and cancelled():
                return dict(success=False, reason="structure-work-obsolete")
            if marker_peer_evidence or fit.get("markerOccludedWallProposal") or fit.get("markerOccludedWallObservation"):
                rejected = self._marker_recovery_peer_rejection(frame, map_id, floor, fit,
                    cancelled, observation_bounds, _scan_observation)
                if rejected is not None:
                    return rejected
            return dict(fit, componentFits=diagnostics, acceptedPoseCount=1, manualComponentFallback=True)
        return dict(success=False, reason="manual-components-current-geometry-rejected" if diagnostics
                    else "manual-current-geometry-unavailable", componentFits=diagnostics)

    def _marker_recovery_peer_rejection(self, frame, map_id, floor, fit, cancelled, bounds, scan):
        """New marker-derived poses must explain independent peer structure.

        A few HUD fragments or unknown fog have no independent geometry and
        cannot veto a pose. Reuse the wall fitter's two separated planes on
        each axis as the evidence floor, then retain the strict validators.
        This checks the original primary too when a secondary was recovered.
        """
        from nightmare_candidate import visible_map_components
        from single_map_structure import (current_geometry, current_part,
            visible_wall_segments, _static_validation_context)
        import numpy as np
        islands = scan[1]() if scan is not None else visible_map_components(frame, observation_bounds=bounds)
        selected_bounds = fit.get("observationBounds")
        if bounds is None:
            # The implicit solver keeps its original largest-island search,
            # prior/steady order and default ROI. Do not broaden it to S1's
            # full-frame domain merely to validate a marker-derived success.
            h, w = frame.shape[:2]
            bounds = (int(w*.16), int(h*.22), int(w*.76), int(h*.80))
            if selected_bounds is None and islands:
                selected_bounds = islands[0][1]
        if len(islands) > 32:
            return dict(success=False, reason="manual-component-budget-unresolved",
                        componentCount=len(islands), componentBudget=32)
        reference = self._shared_structure_reference("shared-structure", map_id, floor)
        for island in islands:
            if cancelled and cancelled():
                return dict(success=False, reason="structure-work-obsolete")
            if tuple(island[1]) == tuple(selected_bounds or ()):
                continue
            # Enumeration adds an 8px image halo. It must not introduce walls
            # outside the caller's domain; the clipped edge remains unknown.
            x0, y0, x1, y1 = island[1]
            clipped = (max(x0, bounds[0]), max(y0, bounds[1]),
                       min(x1, bounds[2]), min(y1, bounds[3]))
            if clipped != tuple(island[1]):
                x0, y0, x1, y1 = clipped
                if x0 >= x1 or y0 >= y1:
                    continue
                visible = (frame[y0:y1, x0:x1], clipped, island[2])
                context = current_geometry(frame, observation_bounds=bounds, visible_override=visible)
            else:
                context = (scan[0](island) if scan is not None else
                           current_geometry(frame, observation_bounds=bounds, visible_override=island))
            if context is None:
                continue
            measured = _static_validation_context(frame, context, np.asarray(fit["matrixSourceToClient"]),
                getattr(reference, "unknown_mask", None))
            lines = (current_part(frame, context, "lines") if measured is context else
                     visible_wall_segments(context["query"], current_part(frame, measured, "observed"),
                                           nodes=current_part(frame, context, "nodes")))
            independent = True
            for axis in (0, 1):
                planes = []
                for line in lines:
                    if line["axis"] == axis and not any(abs(line["normal"]-old) <= 3 for old in planes):
                        planes.append(line["normal"])
                if len(planes) < 2 or max(planes)-min(planes) < 24:
                    independent = False
                    break
            if not independent:
                continue
            consistent = self._component_pose_consistent(frame, reference, fit["matrixSourceToClient"], context)
            if cancelled and cancelled():
                return dict(success=False, reason="structure-work-obsolete")
            if not consistent:
                return dict(success=False, reason="manual-components-inconsistent",
                            conflictingBounds=list(context["observationBounds"]))
        if cancelled and cancelled():
            return dict(success=False, reason="structure-work-obsolete")
        return None

    def _component_pose_consistent(self, frame, reference, matrix, context):
        from single_map_structure import projected_geometry, regional_validation, _static_validation_context
        from alignment_observation import rendered_profile_residual_is_verified
        import numpy as np
        projected = projected_geometry(frame, reference.clean_mask, np.asarray(matrix), context)["mask"]
        validation_context = _static_validation_context(frame, context, np.asarray(matrix),
            getattr(reference, "unknown_mask", None))
        if not regional_validation(frame, context["query"], projected, _context=validation_context).get("regionalEdgeVerified"):
            return False
        residual = self._rendered_profile_current_frame_residual(frame, reference.clean_mask, matrix,
            profile_id="shared-structure", visible_override=context.get("visible"))
        return rendered_profile_residual_is_verified(residual)

    def _fit_observation(self, frame, map_id, floor, cancelled, entry_candidate=None, *, observation_bounds=None, _context=None):
        previous = self._observation_residual_cache
        self._observation_residual_cache = {}
        try:
            return self._fit_observation_uncached(frame, map_id, floor, cancelled, entry_candidate,
                observation_bounds=observation_bounds, _context=_context)
        finally:
            self._observation_residual_cache = previous

    def _fit_observation_uncached(self, frame, map_id, floor, cancelled, entry_candidate=None, *, observation_bounds=None, _context=None):
        from alignment_observation import rendered_profile_residual_is_verified
        from fast_structure_alignment import try_alignment
        from single_map_structure import current_geometry, solve, solve_initial_structure
        self.map_id, self.floor = map_id, str(floor)
        reference = self._shared_structure_reference("shared-structure", map_id, floor)
        if reference is None:
            return dict(success=False, reason="shared-reference-unavailable")
        explicit_domain = observation_bounds is not None
        context = (_context if _context is not None else current_geometry(frame, observation_bounds=observation_bounds)) if explicit_domain else None
        if explicit_domain and context is None:
            return dict(success=False, reason="manual-current-geometry-unavailable")
        # Original structure-fit order: default 0059 prior before entry/fast.
        if self.steady is not None and not explicit_domain:
            adapter, context, current, signature = self.steady
            steady = adapter.try_alignment(self, frame, map_id, floor, context=context,
                is_current=current, cancelled=cancelled, display_signature=signature,
                enabled=bool(self.settings.get("idvb0059Enabled", True)))
            if steady is not None:
                return steady
        # Original caller order: current fast proposal, established relation
        # recovery (including an unverified target), bounded entry, then initial.
        context = context if explicit_domain else current_geometry(frame)
        hint = self.pose_priors.get((str(map_id), str(floor)))
        options = {"pose_prior": hint} if hint is not None else {}
        if self.trusted_map:
            options["trusted_map"] = True
        fit = try_alignment(self, frame, map_id, floor, cancelled=cancelled,
                            entry_seed=entry_candidate, context=context, **options)
        strategy = "shared-fast-alignment"
        identity_profile = (self.engine.identity_profile_for_map(map_id)
            if callable(getattr(self.engine, "identity_profile_for_map", None))
            else getattr(self.engine, "identity_profile_id", None))
        entry_first = (identity_profile == "shared-structure"
            and callable(getattr(getattr(self.engine, "side_entry_identity", None), "rank_entry", None)))
        if (not explicit_domain and fit is None and entry_first and entry_candidate is None and self.group is not None
                and self.group.map_id == map_id and str(floor) in self.group.verified_floors
                and self.group.route_profile_id == "shared-structure"):
            # Legacy confirmed same-floor recovery is translation-only, even
            # on a miss. Do not restart unknown-scale initial estimation.
            fit = solve(self, frame, map_id, floor, "shared-structure", reference.clean_mask,
                        cancelled=cancelled, _context=context)
            strategy = "shared-established-group-recovery"
        def recover_existing_group():
            if self.group is not None and self.group.verified_floors and str(floor) in self.group.relations:
                recovery = solve(self, frame, map_id, floor, "shared-structure", reference.clean_mask,
                                 cancelled=cancelled, _context=context)
                if (recovery.get("success") or recovery.get("reason") != "structure-current-geometry-failed"
                        or recovery.get("sharedProjectionGeometryInsufficient")):
                    return recovery
            return None
        if not explicit_domain and fit is None and (not entry_first or (self.group is not None and str(floor) not in self.group.verified_floors)):
            fit = recover_existing_group()
            strategy = "shared-established-group-recovery"
        if not explicit_domain and fit is None:
            fit = self._reverify_entry(frame, map_id, floor, reference, entry_candidate, cancelled, context=context)
            strategy = "verified-entry-current-frame"
        if not explicit_domain and fit is None and entry_first:
            fit = recover_existing_group()
            strategy = "shared-established-group-recovery"
        if not explicit_domain and fit is None:
            from client_known_floor_recovery import recover_registered_floor
            fit = recover_registered_floor(self, frame, map_id, floor, reference, cancelled)
            strategy = "shared-registered-floor-recovery"
        if fit is None:
            fit = self._alignment_v2_independent_member_fit(frame, reference.clean_mask, map_id, floor,
                "shared-structure", cancelled=cancelled, context=context)
            strategy = "shared-initial-structure"
        def record_fit(value):
            if self.collect_fit_diagnostics:
                try:
                    from s1_fit_diagnostics import observation_summary
                    self._log('s1-fit-observation', mapId=str(map_id), floor=str(floor),
                        **observation_summary(frame, context, value, strategy, reference))
                except Exception:
                    pass  # Optional evidence cannot change the actual fit verdict.
            return value
        if not fit.get("success"):
            return record_fit(fit)
        # Independently wrap/verify the final matrix in its actual typed canvas,
        # exactly as the production canonical consumer does after any sensor.
        # The default map-open context is current_geometry(frame), whose
        # visible island is the same one the residual kernel discovers when
        # no override is passed. Supply that island so this check reuses the
        # kernel result already computed for it. An explicit domain already
        # carries its own island. No context still lets the kernel discover one.
        observed = context.get("visible") if context is not None else None
        residual = self._rendered_profile_current_frame_residual(
            frame, reference.clean_mask, fit["matrixSourceToClient"], profile_id="shared-structure",
            visible_override=observed)
        if not rendered_profile_residual_is_verified(residual):
            return record_fit(dict(success=False, reason="canonical-current-frame-residual-unverified", residual=residual))
        from single_map_structure import observed_corner_chains, marker_occluded_corner_proposals
        marker_wall_observation = False
        if context is not None and (explicit_domain or strategy == "shared-fast-alignment"):
            if fit.get("markerOccludedWallProposal"):
                marker_wall_observation = not (fit.get("diagnostics") or {}).get("queryChains")
            elif (fit.get("diagnostics") or {}).get("queryChains") is None:
                measured = observed_corner_chains(frame, context)
                marker_wall_observation = bool(not measured
                    and marker_occluded_corner_proposals(frame, context, measured))
        return record_fit(dict(fit, selectedRouteCurrentFrameResidual=residual,
                    markerOccludedWallObservation=marker_wall_observation,
                    observationBounds=context["observationBounds"] if explicit_domain else None,
                    observationComponent=dict(context["visible"][2], bounds=context["visible"][1]) if explicit_domain else None,
                    coordinateSpace="shared-structure-to-client", routeProfileId="shared-structure",
                    strategy=strategy))


class LiveRuntime:
    """One orchestration for both modes; capture provider is explicitly injected.

    evidence_kind is fixed by the composition root, never accepted from action
    payloads. Use ``synthetic``/``recorded`` for fixture capture providers: their
    real core transactions remain offline and never expose live authority.
    """
    def __init__(self, *, engine_factories, capture_provider=None,
                 allowed_read_root=None, evidence_kind="unverified", clock=None, diagnostics=None,
                 recorded_s1_provisional_display=False, recorded_s1_streaming=False,
                 recorded_s1_scan_order="natural", recorded_s1_scan_budget=S1_STRUCTURE_CANDIDATE_BUDGET_SECONDS,
                 recorded_s1_priority_index=None, s1_candidate_purpose=None, grid_runtime=None):
        self._diagnostics = diagnostics
        self.grid_runtime = grid_runtime
        self.g_cycle_evidence = None  # Explicit process-only test mode; no normal writer.
        from s1_candidate_purpose import native_candidate_purpose_is_valid, private_native_candidate_purpose_is_valid, native_round_lock_purpose_is_valid, native_final_round_lock_purpose_is_valid
        self._native_s1_candidate_preview = bool(
            evidence_kind == "live-client-capture"
            and native_candidate_purpose_is_valid(s1_candidate_purpose)
            and callable(getattr(capture_provider, "is_current", None)))
        # Scoped cumulative evidence is independent of private trace permission.
        self._native_s1_round_lock = bool(self._native_s1_candidate_preview
            and native_round_lock_purpose_is_valid(s1_candidate_purpose))
        self._native_s1_private_experiment = bool(self._native_s1_candidate_preview
            and private_native_candidate_purpose_is_valid(s1_candidate_purpose))
        self._native_s1_final_round_lock = bool(self._native_s1_round_lock
            and native_final_round_lock_purpose_is_valid(s1_candidate_purpose))
        # Explicit research opt-in cannot grant live capture readiness.
        self._recorded_s1_provisional_display = bool(recorded_s1_provisional_display and evidence_kind == "recorded")
        import math
        self._recorded_s1_streaming = bool(recorded_s1_streaming and evidence_kind == "recorded")
        if recorded_s1_scan_order not in ("natural", "history", "index"):
            raise ValueError("invalid-recorded-scan-order")
        if recorded_s1_scan_budget is not None and (type(recorded_s1_scan_budget) not in (int, float)
                or not math.isfinite(recorded_s1_scan_budget) or recorded_s1_scan_budget <= 0):
            raise ValueError("invalid-recorded-scan-budget")
        self._recorded_s1_scan_order = recorded_s1_scan_order
        self._recorded_s1_scan_budget = recorded_s1_scan_budget
        self._recorded_s1_priority_index = copy.deepcopy(recorded_s1_priority_index)
        self._stream_priority_handles = {}
        self._stream_owner = None
        from client_failure_samples import FailureSampleRecorder
        self._failure_samples = FailureSampleRecorder()
        self._failure_capture_stamp = None
        self._failure_control_observation = None
        self._failure_notice_limits = {}
        if evidence_kind not in ("live-client-capture", "synthetic", "recorded", "unverified"):
            raise ValueError("unsupported capture evidence kind")
        self._offline = EngineAdapter(engine_factories=engine_factories,
                                      allowed_read_root=allowed_read_root or WORK_ROOT, clock=clock)
        from client_fit_reporting import FitReporting
        self._fit_reporting = FitReporting()
        self._failure_opening = None
        self._monotonic = clock or time.monotonic
        self._factories, self._capture = engine_factories, capture_provider
        self._evidence_kind = evidence_kind
        self._core = AlignmentCoreV2(clock=clock)
        self._lock, self._work = threading.RLock(), threading.RLock()
        self._epoch, self._round, self._cycle, self._frame_generation = 0, 0, 0, 0
        self._request_lifetime_generation = 0
        self._dispatch_serials = itertools.count(1)
        self._dispatch_owners = threading.local()
        self._dispatch_cutoff = 0
        self._season = "s0"
        self._mode, self._profile, self._map_id, self._floor = "nightmare", "shared-structure", "", ""
        self._frame_id = ""
        self._active, self._map_open = False, False
        self._player_opening_frame = None
        self._round_preparing = False
        self._prepared_round_ready = False
        self._last_map_input_sequence = 0
        self._map_input_observation = None
        self._map_recovery = None
        self._transient_drag = self._transient_cycle = None
        self._capture_pending = False
        self._capture_pending_owner = None
        self._probe_misses = 0
        self._aligned_visible = True
        self._event_callback = None
        self._event_delivery_error = ""
        self._group = self._render = self._engine = None
        self._render_capture_context = None
        self._reference_sheet = None
        self._reference_capture_context = None
        self._settings = {}
        self._settings_generation = 0
        self._display_generation = 0
        self._s1_solver_policy_generation = 0
        # Latest full-client frame in which the map was seen open; only the
        # floor-region editor reads it. A reference, never a copy per frame.
        self._latest_map_frame = None
        self._gate = None
        self._candidate_rows = []
        self._candidate_edit = False
        self._selection_pending = False
        self._manual_floor = None
        self._manual_alignment = False
        self._s1_floor_source = "unknown"
        self._s1_raw_floor = None
        self._s1_floor_reason = "not-observed"
        self._manual_capture_owner = None
        self._capture_activation_owner = None
        self._observed_floor = ""
        self._last_observation = None
        self._pointer_context_snapshot = None
        self._manual_map_thumbnail_cache = {}
        from client_idvb0059_adapter import Idvb0059Adapter
        self._steady = Idvb0059Adapter()
        from s1_private_experiment import LatestEvidenceQueue
        self._s1_private_jobs = LatestEvidenceQueue()
        self._s1_private_pool = None
        self._s1_structure_session = None
        self._group_intent_generation = 0
        self._private_observation_sequence = 0
        self._reset_identity()
        self._reset_floor_policy()
        self._message = "Bind a full client capture, then begin a round explicitly."

    @staticmethod
    def _cancelled(cancelled):
        return EngineAdapter._cancelled(cancelled)

    def _context(self):
        return dict(season=self._season, contextKey=context_key(self._mode, self._season), mode=self._mode, profileId=self._profile, roundId=self._round, frameId=self._frame_id)

    def _is_package_season(self, season=None):
        return (self._season if season is None else season) != "s0"

    def _uses_universal_structure_recognition(self, engine=None):
        """True when the current season/engine uses the unified pool-elimination pipeline."""
        if self._manual_alignment:
            return False
        if self._is_package_season():
            return True
        engine = self._engine if engine is None else engine
        return (
            engine is not None
            and self._effective_map_selection_mode() == "auto"
            and not self._manual_map_lock_enabled()
            and callable(getattr(engine, "qt_s1_structure_scan", None))
            and callable(getattr(engine, "qt_s1_private_coordinate_prepare", None))
        )

    def _s1_candidate_available(self, report=None, engine=None):
        """Selected-context candidate purpose; never general live readiness."""
        if not (self._evidence_kind == "recorded" or self._native_s1_candidate_preview):
            return False
        if not self._is_package_season():
            return bool(self._native_s1_candidate_preview and self._uses_universal_structure_recognition(engine=engine))
        capability = ((report or {}).get("candidateObservation") or
            getattr(getattr(engine, "qt_native_context", None), "structure_candidate_capability", {}))
        if not isinstance(capability, dict) or capability.get("candidateReady") is not True:
            return False
        if not self._native_s1_candidate_preview:
            return True
        if capability.get("contract") != "s1-recorded-structure-candidate-floor-v2":
            return False
        contract = self._floor_contract()
        expected = (-1, -2, -3, -4) if self._season == "s1" else (contract.observed_values if contract is not None else ())
        return bool(expected) and tuple(capability.get("observedFloors", ())) == tuple(expected)

    def _candidate_preview_requested(self):
        return self._recorded_s1_provisional_display or self._native_s1_candidate_preview

    def _candidate_streaming_requested(self):
        return self._recorded_s1_streaming or self._native_s1_candidate_preview

    def _effective_map_selection_mode(self):
        # This legacy preference belongs to S0. Keep its stored value intact
        # across season changes, but never strand package seasons waiting for a hidden picker.
        return "auto" if self._is_package_season() else self._settings.get("mapSelectionMode", "auto")

    def _s1_provisional_enabled(self):
        return bool(self._candidate_preview_requested() and self._uses_universal_structure_recognition()
            and not self._durable_map_id
            and not self._manual_alignment)

    def _manual_selection_unlocked(self):
        """Manual mode waits for the player's pick instead of ranking identity."""
        return self._effective_map_selection_mode() == "manual" and not self._map_id

    def _manual_map_lock_enabled(self):
        """Keep ranked candidates visible until the player explicitly locks one."""
        return (self._season == "s0" and self._effective_map_selection_mode() == "auto"
                and bool(self._settings.get("manualMapLock", False)))

    def _s1_floor_observer_available(self, engine=None, *, report=None):
        """Separate selected-context floor capability, not live/identity readiness."""
        engine = self._engine if engine is None else engine
        contract = self._floor_contract()
        expected_ids = ("-1", "-2", "-3", "-4") if self._season == "s1" else (contract.floor_ids if contract is not None else ())
        expected_vals = (-1, -2, -3, -4) if self._season == "s1" else (contract.observed_values if contract is not None else ())
        if (not self._is_package_season() or engine is None or self._mode not in ("difficulty2", "difficult", "nightmare")
                or getattr(engine.pack, "mode", None) != self._mode
                or not expected_ids
                or tuple(getattr(engine, "identity_floors", ())) != tuple(expected_ids)):
            return False
        if report is not None and "floorObservation" in report:
            if report.get("season") != self._season or report.get("mode") != self._mode:
                return False
            capability = report["floorObservation"]
        else:
            capability = getattr(getattr(engine, "qt_native_context", None), "floor_observation_capability", {})
        return (isinstance(capability, dict)
                and capability.get("contract") == "s1-floor-only-manual-map-use"
                and capability.get("manualMapObservation") is True
                and tuple(capability.get("automaticFloors", ())) == tuple(expected_vals))

    def _current_floor_source(self, *, observer_available=None):
        if self._manual_alignment and (self._s1_floor_observer_available()
                if observer_available is None else observer_available):
            return self._s1_floor_source
        return "manual" if self._manual_floor else "automatic"

    def _clear_candidates(self):
        self._reset_identity()
        self._reference_sheet = None
        self._reference_capture_context = None
        self._gate = None
        self._candidate_rows = []
        self._candidate_edit = False
        self._selection_pending = False
        self._manual_floor = None
        self._s1_floor_source = "unknown"
        self._s1_raw_floor = None
        self._s1_floor_reason = "not-observed"
        self._observed_floor = ""
        self._last_observation = None
        self._pointer_context_snapshot = None
        self._reset_floor_policy()

    def _reset_identity(self):
        self._s1_round_map_id = ""
        self._s1_assisted_preview_map_id = ""
        self._s1_round_manual_locked = False
        self._s1_manual_lock_previous_remaining = ()
        self._clear_s1_reference()
        self._s1_candidate_preference = None
        self._s1_candidate_pose_hint = None
        self._s1_steady_scales = {}
        self._clear_private_pool()
        old_structure = self._s1_structure_session
        if old_structure is not None:
            old_structure.end_round()
        self._s1_structure_session = self._s1_structure_ticket = None
        for row in self._candidate_rows:
            row["structureSupported"] = False
        self._transient_drag = self._transient_cycle = None
        self._steady.reset()
        self._steady_material_ready = False
        self._remember_proposals = {}
        self._closed_player_anchor = None
        self._pending_sibling = None
        self._manual_group_choice = None
        self._group_member_preference = None
        self._desired_group_member = None
        self._group_member_choice_status = ""
        self._automatic_candidate_rows = []
        self._group_intent_generation += 1
        self._group_choice_inflight = None
        self._group_choice_reason = ""
        self._identity_native = None
        self._provisional_reference_context = None
        self._identity_prior = self._identity_priority = None
        self._durable_map_id = ""
        self._provisional_display_map_id = ""
        self._identity_source = ""
        self._identity_rank_rows = []
        self._identity_review_last = None
        self._native_group_conflicts = None
        self._pose_attempt = dict(status="pending", reason="identity-pending")
        self._pose_result = dict(status="pending", reason="identity-pending")

    def _steady_context(self):
        return (self._epoch, self._mode, self._profile, self._round, self._cycle, self._frame_id,
                self._frame_generation, self._map_id, str(self._floor), id(self._engine), self._capture_generation())

    def _steady_is_current(self, context, captured=None):
        with self._lock:
            return bool(context == self._steady_context() and self._active and self._map_open
                and not self._transient_cycle_current()
                and (captured is None or self._capture_is_current(captured.context, context[-1])))

    @staticmethod
    def _steady_signature(captured):
        context = captured.context
        return (tuple(context.full_client_size), tuple(context.client_screen_bounds), context.dpi)

    @staticmethod
    def _s1_solver_policy(settings):
        # Only shared-solver settings own S1 identity evidence. The legacy
        # mapSelectionMode is an S0 preference, ignored by S1 auto selection.
        # Author, window, opacity, keys and labels are presentation/interaction.
        # New solver controls must join this explicit signature.
        return (bool(settings.get("poseIndexCandidatesEnabled", settings.get("difficultGridEnabled", False))),
            bool(settings.get("idvb0059Enabled", True)))

    def _s1_native_identity_scope(self, catalog, capture_context):
        return (self._round, self._season, self._mode, id(self._engine),
            catalog, self._s1_solver_policy_generation,
            self._capture_generation(), capture_context)

    def _s1_candidate_preference_scope(self, captured, catalog):
        # Stable native identity owner, independent of display preference.
        # Every new frame/floor still needs its own fit; historical identity or
        # pose proposals never license old pixels. Material owners separately
        # retain profile/settings/display-generation and current-ticket guards.
        return self._s1_native_identity_scope(catalog, captured.context)

    def _register_material_proposal(self, render, frame, fit, captured, group, *, accepted=False,
                                    candidate_only=False, player_structure=None):
        # Worker only. Capture frames are already owned immutable BGR arrays.
        token = render["token"]
        observation = self._last_observation or {}
        self._remember_proposals[token] = dict(context=self._steady_context(), frame=frame,
            fit=fit, captured=captured, group=None if candidate_only else group, playerStructure=player_structure,
            frameTime=observation.get("created_at") if observation.get("frame") is frame else None,
            mapId=render["mapId"], floor=render["floor"], accepted=accepted)
        if candidate_only and self._s1_structure_session is not None:
            session = self._s1_structure_session
            self._remember_proposals[token].update(candidateOnly=True, candidateSession=session,
                candidateTicket=self._s1_structure_ticket,
                candidateCaptureGeneration=render["captureGeneration"],
                candidateScope=self._s1_candidate_preference_scope(captured, session.catalog))
        while len(self._remember_proposals) > 3:
            self._remember_proposals.pop(next(iter(self._remember_proposals)))

    def acknowledge_render_material(self, token):
        """Accept a current material receipt; coverage work remains off the UI."""
        with self._lock:
            proposal = self._remember_proposals.get(token)
            if (proposal is None or proposal["accepted"] or self._render is None
                    or self._render["token"] != token or not self._display_current(self._render) or self._render.get("transient")
                    or self._render.get("displayGeneration") != self._display_generation
                    or proposal["context"] != self._steady_context() or proposal["group"] is not self._group):
                return dict(success=False, reason="material-token-expired-or-already-accepted", token=token)
            if proposal.get("candidateOnly"):
                session = proposal["candidateSession"]
                ticket = proposal["candidateTicket"]
                if (not self._capture_is_current(proposal["captured"].context, proposal["candidateCaptureGeneration"])
                        or self._render is None or self._render.get("token") != token
                        or not self._s1_provisional_enabled() or session is not self._s1_structure_session
                        or ticket != self._s1_structure_ticket
                        or proposal["candidateScope"] != self._s1_candidate_preference_scope(proposal["captured"], session.catalog)
                        or not session.choose_candidate(proposal["mapId"], ticket).get("success")):
                    return dict(success=False, reason="material-token-expired-or-already-accepted", token=token)
                # This ACK may retain a geometry proposal for the same owned
                # round/window. It grants no future pose, identity or group.
                self._s1_candidate_preference = (proposal["candidateScope"], proposal["mapId"])
                from s1_pose_prior import AcknowledgedPose, isotropic_matrix
                from s1_structure_selection import verified_pose
                import numpy as np
                raw_mat = proposal["fit"].get("matrixSourceToClient")
                matrix = isotropic_matrix(raw_mat)
                fit_ok = verified_pose(proposal["fit"])
                if matrix is not None and not fit_ok:
                    res = proposal["fit"].get("selectedRouteCurrentFrameResidual") or {}
                    fit_ok = bool(
                        proposal["fit"].get("success") is True
                        and res.get("verified") is True
                        and res.get("poseVerifiedAgainstSharedStructure") is True
                    )
                if matrix is None and raw_mat is not None:
                    # S0 partial_wall_geometry can return a near-isotropic refined affine
                    # matrix (e.g. sx/sy differing by ~1e-4). Project to clean isotropic
                    # scale so S0 also populates pose prior and 200ms steady-scale cache.
                    try:
                        arr = np.asarray(raw_mat, dtype=np.float64)
                        if (arr.shape == (3, 3) and np.isfinite(arr).all()
                                and arr[0, 0] > 0 and arr[1, 1] > 0
                                and np.allclose(arr[2], [0, 0, 1], rtol=0, atol=1e-6)):
                            sx, sy = float(arr[0, 0]), float(arr[1, 1])
                            scale_mean = 0.5 * (sx + sy)
                            if (abs(sx - sy) / max(sx, sy) < 0.03
                                    and abs(float(arr[0, 1])) < 0.03 * scale_mean
                                    and abs(float(arr[1, 0])) < 0.03 * scale_mean):
                                matrix = np.array([
                                    [scale_mean, 0.0, float(arr[0, 2])],
                                    [0.0, scale_mean, float(arr[1, 2])],
                                    [0.0, 0.0, 1.0],
                                ], dtype=np.float64)
                                res = proposal["fit"].get("selectedRouteCurrentFrameResidual") or {}
                                fit_ok = bool(
                                    proposal["fit"].get("success") is True
                                    and res.get("verified") is True
                                    and res.get("poseVerifiedAgainstSharedStructure") is True
                                )
                    except (TypeError, ValueError):
                        matrix = None
                self._s1_candidate_pose_hint = (AcknowledgedPose(
                    self._mode, session.catalog.resource_key, proposal["mapId"], str(proposal["floor"]),
                    proposal["candidateScope"], self._render["frameId"], tuple(map(tuple, matrix)), True, True)
                    if matrix is not None and fit_ok else None)
                if self._s1_candidate_pose_hint is not None:
                    # Keep steady-scale cache scoped only to the currently acknowledged map.
                    mid = str(proposal["mapId"])
                    for stale_key in [k for k in self._s1_steady_scales if k[0] != mid]:
                        self._s1_steady_scales.pop(stale_key, None)
                    steady_key = (mid, str(proposal["floor"]), tuple(proposal["frame"].shape[:2]),
                                  self._steady_signature(proposal["captured"]))
                    existing = self._s1_steady_scales.get(steady_key)
                    prev_coverage = (existing.get("coverage")
                                     if existing and existing.get("scope") == proposal["candidateScope"]
                                     and existing.get("resource_key") == session.catalog.resource_key else None)
                    self._s1_steady_scales[steady_key] = dict(
                        scale=float(matrix[0, 0]),
                        offset=(float(matrix[0, 2]), float(matrix[1, 2])),
                        coverage=proposal["fit"].get("idvb0059Coverage", prev_coverage),
                        scope=proposal["candidateScope"],
                        resource_key=session.catalog.resource_key,
                    )
            proposal["accepted"] = True
            self._render["requiresMaterialAck"] = False
            candidate_only = proposal.get("candidateOnly", False)
        if candidate_only:
            self._notify("candidate-material-accepted", token=token, reason="current-material-accepted")
            return dict(success=True, reason="current-material-accepted", token=token, needsWorker=False)
        self._notify("render-material-accepted", token=token, reason="current-material-accepted")
        return dict(success=True, reason="material-remember-queued", token=token, needsWorker=True)

    def _remember_render_material(self, token, payload, cancelled):
        with self._lock:
            proposal = self._remember_proposals.get(token)
            if (proposal is None or proposal.get("candidateOnly") or not proposal["accepted"] or proposal.get("consumed")
                    or proposal["group"] is not self._group
                    or not self._steady_is_current(proposal["context"], proposal["captured"])):
                return self._receipt("remember_render_material", payload, success=False, reason="material-context-expired")
            proposal["consumed"] = True
            engine, group, settings = self._engine, self._group, dict(self._settings)
        current = lambda context: not self._cancelled(cancelled) and self._steady_is_current(context, proposal["captured"])
        remembered = self._steady.remember_committed(_AlignmentHost(engine, group, settings, grid_runtime=self.grid_runtime),
            proposal["frame"], proposal["mapId"], proposal["floor"], proposal["fit"],
            context=proposal["context"], is_current=current, material_accepted=True,
            display_signature=self._steady_signature(proposal["captured"]),
            enabled=bool(settings.get("idvb0059Enabled", True)))
        with self._lock:
            if remembered and current(proposal["context"]):
                self._steady_material_ready = True
        return self._receipt("remember_render_material", payload, success=bool(remembered),
                             reason="material-prior-remembered" if remembered else "material-prior-not-remembered")

    def _consume_identity_conflict(self, fit, *, engine, epoch, captured,
                                   capture_generation, frame_id, frame_generation, cycle, map_id, floor):
        """Original failure consumer on a worker-owned NativeState clone only."""
        from types import SimpleNamespace
        from native_similarity_groups import native_similarity_strong_conflict
        with self._lock:
            if (epoch != self._epoch or engine is not self._engine or frame_id != self._frame_id
                    or frame_generation != self._frame_generation or cycle != self._cycle
                    or map_id != self._map_id or str(floor) != str(self._floor)
                    or not self._capture_is_current(captured.context, capture_generation)):
                return False
            state = self._identity_native
            if state is None or state.state != "MEMBER_VERIFIED":
                return False
            stage = clone_similarity_state(state)
            events = []
            owner = SimpleNamespace(native_similarity_state=stage, gate=self._gate,
                active_map_cycle_id=cycle, current_frame_generation=frame_generation,
                current_floor=floor, surface_visibility_generation=epoch,
                floor_required=self._floor_required, map_is_open=self._map_open,
                _native_group_conflicts=copy.deepcopy(self._native_group_conflicts),
                _log=lambda event, **values: events.append((event, values)))
            reopened = native_similarity_strong_conflict(owner, dict(mapId=map_id, floor=floor,
                cycleId=cycle, sourceFrameGeneration=frame_generation, sourceSurfaceGeneration=epoch,
                fit=fit, frontGroupDifferenceEvidence=fit.get("frontGroupDifferenceEvidence")))
            self._native_group_conflicts = owner._native_group_conflicts
            if reopened:
                self._identity_native = stage
                self._durable_map_id = ""
                self._identity_source = "native-similar-group"
                self._identity_priority = None
                self._identity_review_last = None
                self._pending_sibling = None
                self._provisional_reference_context = None
                self._revoke_render("identity-current-structure-conflict")
                self._notify("group-state", reason="repeated-current-structure-contradictions",
                             legacyEvents=[dict(event=event, **values) for event, values in events])
            return reopened

    def _map_label(self, mid):
        pack = getattr(self._engine, "pack", None)
        item = getattr(pack, "by_id", {}).get(mid)
        return format_map_display_name(mid, getattr(item, "name", mid), season=self._season, mode=self._mode)

    def _assisted_pool_key(self):
        pool = self._s1_private_pool
        return f"{pool.pool_id}.{pool.revision}" if pool else ""

    def _assisted_preview(self, pool):
        for mid in (self._s1_assisted_preview_map_id, self._provisional_display_map_id):
            if mid and mid in pool.remaining:
                return mid
        return ""

    def _assisted_request_current(self, payload, cancelled, ticket):
        return (not self._cancelled(cancelled)
                and (ticket is None or ticket == (
                    self._epoch, self._request_lifetime_generation, self._settings_generation))
                and ("candidatePool" not in payload or payload["candidatePool"] == self._assisted_pool_key()))

    def _identity_fields(self):
        native = self._identity_native
        grouped = is_registered_identity_group(native)
        held = self._manual_group_choice is not None
        phase = ("MANUAL_MEMBER_CONFIRMED" if held else "MEMBER_VERIFIED" if self._durable_map_id
                 else "GROUP_LOCKED" if grouped else "UNLOCKED")
        provisional_id = self._provisional_display_map_id
        pool = self._s1_private_pool
        formal_lock = self._s1_round_locked_map()
        universal_pool = self._uses_universal_structure_recognition()
        assisted_candidates = []
        if (self._native_s1_final_round_lock and universal_pool and not self._manual_alignment
                and self._active and not formal_lock and pool is not None
                and 2 <= len(pool.remaining) <= 3):
            assisted_candidates = [
                dict(mapId=mid, name=self._map_label(mid))
                for mid in pool.remaining
            ]
        # A reduced pool is not evidence that the player saw its first member.
        assisted_preview_id = self._assisted_preview(pool) if assisted_candidates else ""
        return dict(identityPhase="MEMBER_VERIFIED" if formal_lock else "CANDIDATE_DISPLAY" if provisional_id else phase, identitySource=self._identity_source,
            candidateFullImage=bool(provisional_id), candidateDisplayOnly=bool(provisional_id),
            identityLocked=bool(self._durable_map_id or formal_lock), durableMapId=self._durable_map_id or formal_lock,
            s1RoundLockEnabled=bool(self._native_s1_round_lock and universal_pool and not self._manual_alignment),
            s1FormalRoundLock=bool(self._native_s1_final_round_lock
                and universal_pool and not self._manual_alignment),
            usesCandidatePoolLock=bool(universal_pool and not self._manual_alignment),
            supportsSimilarGroups=bool(not universal_pool),
            s1RemainingCandidateCount=1 if formal_lock else len(pool.remaining) if pool is not None else 0,
            s1AssistedCandidates=assisted_candidates, s1AssistedPool=self._assisted_pool_key(),
            s1AssistedPreviewMapId=assisted_preview_id,
            s1ManualRoundLocked=bool(formal_lock and self._s1_round_manual_locked),
            provisionalMapId=provisional_id or ((native.provisional_member_id or self._map_id) if grouped else ""),
            provisional=not bool(formal_lock) and (bool(provisional_id) or (grouped and not bool(self._durable_map_id))), groupLocked=grouped,
            groupId=native.group_id if grouped else None,
            groupMemberIds=list(native.member_ids) if grouped else [],
            groupGeneration=native.generation if grouped else 0,
            currentGroupMemberId=self._map_id,
            groupMemberRows=[dict(mapId=mid, name=self._map_label(mid))
                for mid in native.member_ids] if grouped and self._engine is not None else [],
            manualGroupMemberHeld=held, manualGroupMemberId=self._manual_group_choice[3] if held else "",
            groupMemberSelectionPending=self._group_choice_inflight is not None,
            pendingGroupMemberId=self._group_choice_inflight[1] if self._group_choice_inflight else "",
            groupMemberSelectionReason=self._group_choice_reason,
            desiredGroupMemberId=self._desired_group_member[3] if self._desired_group_member else "",
            groupMemberChoiceStatus=self._group_member_choice_status)

    def _s1_round_locked_map(self):
        # Logical identity belongs to the round, not a capture/settings scope.
        # It never grants a current pose or pixels. Scoped pools and all their
        # resource/capture/material checks can still be discarded independently.
        return (self._s1_round_map_id if self._native_s1_final_round_lock
            and self._uses_universal_structure_recognition() and self._active and not self._manual_alignment else "")

    def _identity_context(self):
        return (self._mode, self._cycle, str(self._floor), self._frame_generation, self._epoch)

    def _attach_identity_engine(self, engine):
        from client_providers import bind_identity_context
        engine._qt_grid_runtime = self.grid_runtime
        engine._qt_settings = self._settings
        def current(field):
            with self._lock:
                return getattr(self, field) if engine is self._engine else None
        bind_identity_context(engine, priority=lambda: current("_identity_priority"),
                              context=lambda: current("_identity_prior"))

    @staticmethod
    def _current_entry_seeds(rows, floor):
        import numpy as np
        seeds = {}
        for row in rows:
            entry = row.get("difficultEntry") or {}
            checked = entry.get("verification") or {}
            if (entry.get("mapId") != row.get("mapId") or str(entry.get("floor", floor)) != str(floor)
                    or checked.get("success") is not True or entry.get("poseAmbiguous")
                    or (entry.get("entryCrossCheck") or {}).get("contradicted") is True):
                continue
            try:
                matrix = np.asarray(checked.get("matrixSourceToClient"), dtype=float)
                if matrix.shape == (3, 3) and np.isfinite(matrix).all():
                    seeds[row["mapId"]] = entry
            except (ValueError, TypeError):
                pass
        return seeds

    def _identity_observation_current(self):
        observation = self._last_observation
        return bool(observation is not None and observation["frame_id"] == self._frame_id
            and self._capture_is_current(observation["captured"].context, observation["capture_generation"]))

    def _publish_identity_stage(self, state, rows, context, *, reason):
        if context != self._identity_context() or not self._active or not self._identity_observation_current():
            return False
        self._identity_native = state
        self._identity_rank_rows = rows
        self._identity_prior = state.context_snapshot()
        self._identity_priority = (None if state.condition_reason=="registered-logical-family"
                                   else state.priority(self._mode))
        self._identity_source = "group-default" if is_registered_identity_group(state) else "native-similarity"
        return True

    def _rank_s1_structure(self, engine, frame, floor, epoch, frame_id, cancelled):
        """Current geometry proposals; never promote a map/group to identity."""
        from s1_structure_selection import StructureCatalog, StructureEvidenceSession, StructureCandidateScanner
        catalog = StructureCatalog.from_engine(engine)
        with self._lock:
            if (epoch != self._epoch or frame_id != self._frame_id or engine is not self._engine
                    or str(floor) != self._observed_floor or not self._identity_observation_current()):
                return None, None, "stale-structure-observation"
            session = self._s1_structure_session
            if session is None or session.catalog != catalog:
                if session is not None:
                    session.end_round()
                session = self._s1_structure_session = StructureEvidenceSession(catalog, str(self._round))
            locked_map = self._s1_round_locked_map()
            if locked_map and locked_map not in catalog.map_ids:
                return None, None, "locked-map-resource-unavailable"
            ticket = session.begin_observation(str(floor), locked_map_id=locked_map)
            self._s1_structure_ticket = ticket
            self._automatic_candidate_rows = []
            intent_generation = self._group_intent_generation
        obsolete = lambda: (self._cancelled(cancelled) or epoch != self._epoch
            or frame_id != self._frame_id or engine is not self._engine
            or intent_generation != self._group_intent_generation)
        report = engine.qt_s1_structure_scan(frame, floor=str(floor),
            floor_source="current-frame-verified", cancelled=obsolete,
            budget_seconds=self._recorded_s1_scan_budget if self._s1_provisional_enabled() else S1_STRUCTURE_CANDIDATE_BUDGET_SECONDS,
            **({"planned_map_ids": (locked_map,)} if locked_map else {}))
        rows = StructureCandidateScanner.rank_rows(report, engine.pack, locked_map_id=locked_map)
        with self._lock:
            if obsolete() or not self._identity_observation_current() or not session.commit(report, ticket):
                return None, None, "stale-structure-observation"
            self._identity_rank_rows = rows
            self._identity_source = "s1-structure-candidates"
            self._automatic_candidate_rows = [dict(row, key=row["mapId"], identityKind="candidate") for row in rows]
            self._update_candidates(rows, floor)
            # Cursor only. It does not confirm or authorize a map/pose.
            if rows and self._gate.selected_id not in {row["mapId"] for row in rows}:
                self._gate.select(rows[0]["mapId"])
        self._recognition_diagnostic("identity-rank", "s1-current-structure-proposals",
            inputs=dict(floor=floor, frameId=frame_id, budgetSeconds=S1_STRUCTURE_CANDIDATE_BUDGET_SECONDS),
            structureEvidence={key:value for key,value in report.items() if key != "poses"})
        reason = ("s1-current-candidate-display" if self._s1_provisional_enabled()
                  else "s1-structure-candidates-awaiting-confirmation")
        self._notify("structure-candidates", reason=reason if rows else self._unresolved_structure_reason(session, ticket),
            supportedMapIds=[row["mapId"] for row in rows], scanComplete=report["scanComplete"], identityVerified=False)
        if self._s1_provisional_enabled() and rows:
            # A fresh observation always starts at its current highest-ranked
            # supported hypothesis, never at a remembered display map.
            return rows[0]["mapId"], None, None
        return None, None, None

    def _stream_s1_observation(self, action, payload, cancelled, engine, epoch,
                               captured, frame, floor, digest, capture_generation,
                               frame_generation, frame_id, cycle, snapshot):
        """One captured ticket streams material; finalization never chooses again."""
        from s1_structure_selection import StructureCatalog, StructureEvidenceSession, StructureCandidateScanner
        from s1_stream_priority import candidate_order
        from s1_structure_selection import fourth_floor_discovery
        catalog = StructureCatalog.from_engine(engine)
        shape = tuple(frame.shape)
        dimensions = tuple(captured.context.full_client_size)
        if snapshot is None or shape[:2] != (dimensions[1], dimensions[0]):
            return self._receipt(action, payload, success=False, reason="stream-frame-shape-mismatch")
        with self._lock:
            if (epoch != self._epoch or frame_id != self._frame_id or not self._s1_provisional_enabled()
                    or not self._identity_observation_current()):
                return self._receipt(action, payload, success=False, reason="stale-stream-observation", stale=True)
            session = self._s1_structure_session
            if session is None or session.catalog != catalog:
                if session is not None:
                    session.end_round()
                session = self._s1_structure_session = StructureEvidenceSession(catalog, str(self._round))
            prior = session.priority_supported(str(floor))
            preference_scope = self._s1_candidate_preference_scope(captured, catalog)
            if self._s1_candidate_preference is not None and self._s1_candidate_preference[0] != preference_scope:
                self._s1_candidate_preference = None
                self._s1_steady_scales.clear()
                self._clear_private_pool()
            preferred = self._s1_candidate_preference[1] if self._s1_candidate_preference is not None else None
            prior_source = self._s1_candidate_pose_hint if (
                self._s1_candidate_preference is not None and payload.get("forceCatalogue") is not True
                and action not in ("reselect_map", "map_reselection")) else None
            private_prepare = getattr(engine, "qt_s1_private_coordinate_prepare", None)
            private_enabled = self._native_s1_round_lock and callable(private_prepare)
            round_map_id = self._s1_round_locked_map()
            if round_map_id and (not private_enabled or round_map_id not in catalog.map_ids):
                # A changed/missing catalogue cannot silently substitute a map.
                # Resource replacement still ends the unsafe runtime context.
                self._clear_s1_reference()
                self._clear_private_pool()
                self._revoke_render("locked-map-resource-unavailable")
                return self._receipt(action, payload, success=False,
                    reason="locked-map-resource-unavailable", posePending=True)
            pool = self._s1_private_pool
            if private_enabled and (pool is None or pool.scope != preference_scope):
                from s1_private_experiment import PrivateRoundPool
                self._s1_assisted_preview_map_id = ""
                pool = self._s1_private_pool = PrivateRoundPool(preference_scope, catalog.map_ids,
                    retain_locked_identity=self._native_s1_final_round_lock)
                if round_map_id:
                    # This is the same already-confirmed round identity, not a
                    # fresh exclusion claim about a newly captured frame.
                    pool.remaining = (round_map_id,)
                    pool.locked_id = round_map_id
                    pool.eliminated = set(catalog.map_ids) - {round_map_id}
                self._notify("s1-candidate-pool-changed", reason="s1-pool-created",
                    **pool.snapshot(), privateResourceDigest=catalog.resource_key)
            recovery_revision = pool.recovery_revision if private_enabled else None
            recovery_scan = bool(private_enabled and pool.recovery_pending and not pool.locked_id)
            if recovery_scan:
                preferred = prior_source = None
            if private_enabled:
                assisted_pick = (self._s1_assisted_preview_map_id
                                 if (not pool.locked_id and self._s1_assisted_preview_map_id in pool.remaining) else None)
                preferred = pool.locked_id or (pool.remaining[0] if len(pool.remaining) == 1 else (assisted_pick or preferred))
                if preferred not in pool.remaining:
                    preferred = None
            discover_fourth = not round_map_id and fourth_floor_discovery(catalog.season, str(floor), catalog.map_ids)
            ticket = session.begin_observation(str(floor), locked_map_id=round_map_id)
            self._s1_structure_ticket = ticket
            self._automatic_candidate_rows = []
            owner = object()
            self._stream_owner = owner
            settings_generation = self._settings_generation
            display_generation = self._display_generation
            intent_generation = self._group_intent_generation
            round_id = self._round
            priority_handles = dict(self._stream_priority_handles)
            self._private_observation_sequence += 1
            private_sequence = self._private_observation_sequence
        first_result = None
        attempted = set()
        last_material_reason = ("s1-fourth-needs-upper-floor" if discover_fourth else "no-current-supported-candidates")
        fourth_material = None
        started = time.monotonic()
        private_report = None
        private_material_ms = 0.0
        scan_plan, scan_revision = (), None
        pose_priors = {}
        prior_binding = {}
        sync_private_done = False

        def owns_ticket():
            return (self._stream_owner is owner and epoch == self._epoch
                and frame_id == self._frame_id and round_id == self._round and cycle == self._cycle
                and engine is self._engine and session is self._s1_structure_session
                and ticket == self._s1_structure_ticket)

        def current():
            return (owns_ticket() and not self._cancelled(cancelled)
                and self._active and self._map_open and self._s1_provisional_enabled()
                and settings_generation == self._settings_generation
                and display_generation == self._display_generation
                and intent_generation == self._group_intent_generation
                and floor == self._floor == self._observed_floor
                and capture_generation == self._capture_generation()
                and self._capture_is_current(captured.context, capture_generation)
                and self._identity_observation_current()
                and self._last_observation["digest"] == digest
                and tuple(self._last_observation["frame"].shape) == shape
                and tuple(self._last_observation["captured"].context.full_client_size) == dimensions)

        def obsolete():
            with self._lock:
                return not current()

        def withdraw(reason):
            with self._lock:
                # Complete old writes before notification: its consumer may
                # synchronously open/capture a successor under the RLock.
                if not owns_ticket():
                    return
                row = self._render
                revoke_pixels = (row is not None and row.get("epoch") == epoch
                    and row.get("frameId") == frame_id and row.get("candidateDisplayOnly")
                    and not self._durable_map_id
                    and not self._retained_material_current(self._refresh_render_owner()))
                session.revoke_current()
                self._s1_structure_ticket = None
                self._automatic_candidate_rows = []
                for candidate in self._candidate_rows:
                    candidate["structureSupported"] = False
                if revoke_pixels:
                    self._revoke_render(reason)  # Last mutation; notification may reenter.

        def publish(report):
            nonlocal first_result, last_material_reason, private_material_ms, fourth_material
            rows = StructureCandidateScanner.rank_rows(report, engine.pack, locked_map_id=round_map_id)
            with self._lock:
                if private_enabled:
                    if self._s1_private_pool is not pool or pool.recovery_revision != recovery_revision:
                        # A restored pool is not permission to reuse this scan's
                        # old singleton poses. Keep the owner/ticket untouched.
                        first_result = None
                        last_material_reason = "private-contradiction-recovery"
                        return True
                    rows = [row for row in rows if row["mapId"] in pool.remaining]
                    if (first_result is not None and self._render is not None
                            and self._render.get("mapId") not in pool.remaining):
                        first_result = None
                if (not current() or report.get("frameKey") != digest
                        or not session.commit(report, ticket)):
                    return False
                self._identity_rank_rows = rows
                self._identity_source = "s1-structure-candidates"
                self._automatic_candidate_rows = [dict(row, key=row["mapId"], identityKind="candidate") for row in rows]
                self._update_candidates(rows, floor)
                # A list update must not change an already materialized choice.
                if first_result is None and rows and self._gate.selected_id not in {row["mapId"] for row in rows}:
                    self._gate.select(rows[0]["mapId"])
            self._notify("structure-scan-progress", reason="current-ticket-update", streamFrameId=frame_id,
                streamEpoch=epoch, streamRoundId=round_id, streamCycleId=cycle,
                updateSeq=report["updateSeq"], status=report["status"], scanComplete=report["scanComplete"],
                checkedMapIds=report["checkedMapIds"], supportedMapIds=report["supportedMapIds"],
                firstVerifiedPoseElapsedSeconds=report.get("firstVerifiedPoseElapsedSeconds"),
                rawFrameDigest=digest, shapeSnapshotId=snapshot.sha256, frameShape=list(shape))
            for row in rows:
                mid = row["mapId"]
                with self._lock:
                    eligible = not private_enabled or (self._s1_private_pool is pool and mid in pool.remaining)
                if first_result is not None or mid in attempted or obsolete() or not eligible:
                    continue
                attempted.add(mid)
                material_started = time.monotonic()
                try:
                    result = self._solve_observation(action, payload, cancelled, engine, None, epoch,
                        captured, frame, floor, digest, capture_generation, frame_generation,
                        frame_id, cycle, mid, structure_ticket=(session, ticket),
                        structure_current=lambda: not obsolete() and (not private_enabled
                            or self._s1_private_pool is pool and mid in pool.remaining
                            and pool.recovery_revision == recovery_revision))
                except MemoryError:
                    raise
                except Exception as error:
                    if self._is_resource_error(error):
                        raise
                    last_material_reason = type(error).__name__ + ":" + str(error)
                    continue
                private_material_ms += (time.monotonic() - material_started) * 1000
                last_material_reason = result.get("reason", "material-unavailable")
                with self._lock:
                    if (current() and (not private_enabled or self._s1_private_pool is pool and mid in pool.remaining)
                            and result.get("success") and self._render is not None
                            and self._render.get("frameId") == frame_id
                            and self._render.get("mapId") == mid
                            and self._render.get("token") == result.get("renderToken")
                            and self._display_current(self._render)):
                        first_result = result
                        if discover_fourth:
                            fourth_material = mid
                        if (private_enabled and self._s1_private_pool is pool
                                and pool.accept_material(mid, coordinate_current=True)):
                            if self._native_s1_final_round_lock:
                                self._s1_round_map_id = mid
                                # Material was published just before the ledger
                                # committed. Refresh identity metadata only; its
                                # token, transform and display grant do not change.
                                self._render.update(self._identity_fields())
                            self._clear_s1_filter_cache()
                            self._notify("private-experimental-locked", reason="private-unique-pool-current-material",
                                **pool.snapshot(), privateResourceDigest=catalog.resource_key)
            return True

        def preferred_material_committed(map_id):
            with self._lock:
                row = self._render
                return bool(not recovery_scan and map_id == preferred and current() and first_result is not None
                    and row is not None and row.get("token") == first_result.get("renderToken")
                    and row.get("mapId") == map_id and row.get("frameId") == frame_id
                    and row.get("candidateDisplayOnly") and self._display_current(row))

        def first_material_committed(map_id):
            with self._lock:
                row = self._render
                return bool(current() and (not private_enabled or self._s1_private_pool is pool and map_id in pool.remaining)
                    and first_result is not None and row is not None
                    and row.get("token") == first_result.get("renderToken")
                    and row.get("mapId") == map_id and row.get("frameId") == frame_id
                    and row.get("candidateDisplayOnly") and self._display_current(row))

        try:
            if private_enabled and pool.retain_locked_identity:
                self._prepare_s1_static_reference(engine, pool, captured, floor, current)
            prior_reason = "pose-prior-source-unavailable"
            prior_provider = getattr(engine, "qt_s1_pose_prior", None)
            if prior_source is not None and callable(prior_provider):
                prior_reason = "pose-prior-unavailable"
                try:
                    hint = prior_provider(prior_source, str(floor), preference_scope)
                    if hint is not None and not obsolete():
                        matrix = hint.matrix_for(mode=catalog.mode, resource_key=catalog.resource_key,
                            map_id=prior_source.map_id, floor=str(floor), owner_scope=preference_scope)
                        if matrix is not None:
                            pose_priors[(prior_source.map_id, str(floor))] = matrix
                            prior_reason = "pose-prior-bound"
                            if self._failure_samples.automatic_enabled or _test_evidence_active():
                                prior_binding = dict(mode=catalog.mode, resourceKey=catalog.resource_key,
                                    mapId=prior_source.map_id, sourceFloor=str(prior_source.floor), targetFloor=str(floor),
                                    indexSha256=getattr(hint, 'index_sha256', None),
                                    ownerScopeDigest=hashlib.sha256(repr(preference_scope).encode()).hexdigest())
                        else:
                            prior_reason = "pose-prior-scope-rejected"
                except (ValueError, TypeError, KeyError, OSError):
                    pass  # A missing/unbound hint leaves the original full fit.
            coord_rec = getattr(engine, "qt_s1_coordinate_recognition", None)
            if (private_enabled and not pool.locked_id and not recovery_scan and not discover_fourth
                    and len(pool.remaining) > 1 and coord_rec is not None
                    and getattr(coord_rec.observer.filter, "has_warm_pool", None) is not None
                    and coord_rec.observer.filter.has_warm_pool(pool.remaining, str(floor))):
                with self._lock:
                    sync_before = tuple(pool.remaining)
                    sync_rev = pool.revision
                    sync_scale_hint = None
                    steady_sig_pre = self._steady_signature(captured)
                    for key, entry in self._s1_steady_scales.items():
                        if (key[1] == str(floor) and key[2] == tuple(frame.shape[:2])
                                and key[3] == steady_sig_pre
                                and entry.get("scope") == preference_scope
                                and entry.get("resource_key") == catalog.resource_key):
                            sync_scale_hint = entry.get("scale")
                            break
                try:
                    if getattr(private_prepare, "_accepts_scale_hint", False):
                        sync_ev = private_prepare(frame, sync_before, str(floor),
                            cancelled=obsolete, scale_hint=sync_scale_hint)
                    else:
                        sync_ev = private_prepare(frame, sync_before, str(floor),
                            cancelled=obsolete)
                except Exception:
                    sync_ev = None
                if (isinstance(sync_ev, dict) and not obsolete()
                        and (sync_ev.get("mode"), sync_ev.get("resourceKey"), sync_ev.get("floor"))
                            == (catalog.mode, catalog.resource_key, str(floor))):
                    sync_private_done = True
                    with self._lock:
                        if current() and self._s1_private_pool is pool and pool.revision == sync_rev:
                            was_locked = pool.locked_id
                            obs_reason = pool.observe(sync_ev)
                            if obs_reason == "private-contradiction-recovery":
                                self._private_contradiction_recovered(pool, was_locked, sync_ev, catalog)
                            elif obs_reason == "private-pool-updated" and tuple(pool.remaining) != sync_before:
                                self._notify("s1-candidate-pool-changed", reason=obs_reason,
                                    **pool.snapshot(), privateResourceDigest=catalog.resource_key)
                            if sync_ev.get("coordinateVerified") is True:
                                for mid in pool.remaining:
                                    mat = coord_rec.observer.filter.reference_to_client(sync_ev, mid, str(floor))
                                    if mat is not None:
                                        pose_priors.setdefault((mid, str(floor)), mat)
                            if len(pool.remaining) == 1:
                                preferred = pool.remaining[0]
                            elif preferred not in pool.remaining:
                                preferred = None
            allow_preferred_fast = (
                not recovery_scan
                and payload.get("forceCatalogue") is not True
                and action not in ("reselect_map", "map_reselection")
            )
            if private_enabled and pool.retain_locked_identity and pool.locked_id:
                # No catalogue ordering or identity competition after the round
                # lock. Reuse the guarded fit/material pipeline for this ID only.
                order, ordering = (pool.locked_id,), dict(reason="preferred-material-id-first")
            elif private_enabled and not recovery_scan and len(pool.remaining) == 1:
                order, ordering = tuple(pool.remaining), dict(reason="preferred-material-id-first")
            elif preferred is not None and allow_preferred_fast:
                # Decouple alignment from recognition: try the previously
                # delivered map first without paying candidate_order latency.
                order = (preferred,) + tuple(mid for mid in catalog.map_ids if mid != preferred)
                ordering = dict(policy=self._recorded_s1_scan_order, usedPriority=False,
                                reason="preferred-material-id-first")
            else:
                order, ordering = candidate_order(engine, catalog, str(floor), snapshot, prior,
                    self._recorded_s1_scan_order, self._recorded_s1_priority_index, priority_handles, cancelled=obsolete)
            if preferred is not None:
                order = (preferred,) + tuple(mid for mid in order if mid != preferred)
                ordering = dict(ordering, reason="preferred-material-id-first")
            if obsolete():
                withdraw("stream-order-cancelled")
                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            with self._lock:
                if current():
                    self._stream_priority_handles.update(priority_handles)
            self._notify("structure-scan-started", reason=ordering["reason"], streamFrameId=frame_id,
                streamEpoch=epoch, streamRoundId=round_id, streamCycleId=cycle,
                candidateOrder=list(order), ordering=ordering, budgetSeconds=self._recorded_s1_scan_budget,
                rawFrameDigest=digest, shapeSnapshotId=snapshot.sha256, frameShape=list(shape),
                clientDimensions=list(dimensions))
            steady_sig = self._steady_signature(captured)

            def _s1_steady_probe(host, frame_in, map_id, floor_in, cancel_fn):
                import math
                import numpy as np
                import idvb0059_runtime
                if not idvb0059_runtime.enabled():
                    return None
                steady_key = (str(map_id), str(floor_in), tuple(frame_in.shape[:2]), steady_sig)
                with self._lock:
                    entry = self._s1_steady_scales.get(steady_key)
                    if (entry is not None and entry.get("scope") == preference_scope
                            and entry.get("resource_key") == catalog.resource_key):
                        scale_val = entry["scale"]
                        offset_val = entry.get("offset")
                        if offset_val is None:
                            prior_mat = pose_priors.get((str(map_id), str(floor_in)))
                            if prior_mat is not None:
                                offset_val = (float(prior_mat[0, 2]), float(prior_mat[1, 2]))
                        coverage_val = copy.deepcopy(entry.get("coverage"))
                    else:
                        # Cross-floor entry (e.g. descending to S1 Floor -3 where only a tiny
                        # stairwell room is visible): inherit verified scale from the cross-floor
                        # pose prior or another verified floor of the same map & window, while
                        # requiring full current-frame translation search & strict verification.
                        scale_val = None
                        offset_val = None
                        coverage_val = None
                        prior_mat = pose_priors.get((str(map_id), str(floor_in)))
                        if prior_mat is not None:
                            scale_val = float(prior_mat[0, 0])
                            offset_val = (float(prior_mat[0, 2]), float(prior_mat[1, 2]))
                        else:
                            for (k_mid, _k_fl, k_shape, k_sig), k_entry in self._s1_steady_scales.items():
                                if (k_mid == str(map_id) and k_shape == tuple(frame_in.shape[:2])
                                        and k_sig == steady_sig
                                        and k_entry.get("scope") == preference_scope
                                        and k_entry.get("resource_key") == catalog.resource_key):
                                    scale_val = k_entry["scale"]
                                    break
                        if scale_val is None or not (0.2 <= float(scale_val) <= 4.0):
                            return None
                reference = host._shared_structure_reference("shared-structure", map_id, floor_in)
                if reference is None:
                    return None
                from idvb0059_steady import solve as steady_solve
                from author_display_policy import shared_route_validation_spec
                t0 = time.perf_counter()
                res = steady_solve(frame_in, reference, scale_val, cancelled=cancel_fn,
                                   coverage_state=coverage_val, prior_offset=offset_val,
                                   trusted_map=bool(host.trusted_map))
                diagnostics = dict(res.get("diagnostics") or {})
                host._log("idvb0059-steady", mapId=map_id, floor=str(floor_in),
                          accepted=res.get("accepted"), reason=res.get("reason"),
                          diagnostics=diagnostics)
                if cancel_fn and cancel_fn():
                    return dict(success=False, reason="structure-work-obsolete")
                if not res.get("accepted"):
                    return None
                matrix = np.eye(3, dtype=np.float64)
                matrix[:2] = res["matrixSourceToClient"]
                if not np.isfinite(matrix).all():
                    return None
                spec = shared_route_validation_spec(host, "shared-structure", map_id, floor_in,
                                                    matrix, reference.clean_mask)
                if (spec is None or not spec.get("profileBridgeVerified")
                        or not spec.get("coordinatePackId")
                        or spec.get("basis") != "game-rendered-shared-structure"):
                    return None
                fh, fw = frame_in.shape[:2]
                rh, rw = reference.clean_mask.shape[:2]
                corners = np.array([[0, 0, 1], [rw, 0, 1], [0, rh, 1], [rw, rh, 1]], dtype=np.float64) @ matrix.T
                x0 = max(0, min(fw - 1, int(math.floor(float(corners[:, 0].min())))))
                y0 = max(0, min(fh - 1, int(math.floor(float(corners[:, 1].min())))))
                x1 = max(x0 + 1, min(fw, int(math.ceil(float(corners[:, 0].max())))))
                y1 = max(y0 + 1, min(fh, int(math.ceil(float(corners[:, 1].max())))))
                obs_bounds = (x0, y0, x1, y1)
                obs_comp = dict(bounds=obs_bounds, center=((x0 + x1) / 2.0, (y0 + y1) / 2.0),
                                x=x0, y=y0, width=x1 - x0, height=y1 - y0, area=(x1 - x0) * (y1 - y0))
                residual = dict(
                    verified=True,
                    validationBasis="shared-canonical-geometry-current-frame",
                    validationSensorBasis="game-rendered-shared-structure",
                    verificationMethod="idvb0059-vpsg3-current-frame",
                    coordinatePackId=spec["coordinatePackId"],
                    poseVerifiedAgainstCanonicalGeometry=True,
                    profileRenderDerivedFromCanonical=True,
                    poseVerifiedAgainstSharedStructure=True,
                    poseVerifiedAgainstRenderedProfile=False,
                    routeProfileIndependent=True,
                    idvb0059=diagnostics,
                )
                return dict(
                    success=True,
                    reason="idvb0059-steady",
                    strategy="idvb0059-steady",
                    matrixSourceToClient=matrix,
                    coordinateSpace="shared-structure-to-client",
                    routeProfileId="shared-structure",
                    selectedRouteCurrentFrameResidual=residual,
                    observationBounds=obs_bounds,
                    observationComponent=obs_comp,
                    idvb0059Diagnostics=diagnostics,
                    idvb0059Coverage=res.get("coverageState"),
                    totalMs=(time.perf_counter() - t0) * 1000,
                )

            def scan_current():
                nonlocal scan_plan, scan_revision
                with self._lock:
                    # Queued historical evidence may prune again after a
                    # contradiction. The first fresh recovery observation still
                    # owes one full catalogue pass, regardless of that ledger.
                    scan_plan, scan_revision = ((tuple(catalog.map_ids) if recovery_scan or discover_fourth else tuple(pool.remaining)),
                        pool.revision) if private_enabled else ((), None)
                    options = dict(planned_map_ids=scan_plan,
                        first_material_committed=(first_material_committed
                            if not recovery_scan and payload.get("forceCatalogue") is not True
                            and action not in ("reselect_map", "map_reselection") else None)) if private_enabled else {}
                    if pose_priors:
                        options["pose_priors"] = dict(pose_priors)
                    if (private_enabled and pool.retain_locked_identity and pool.locked_id
                            and self._failure_samples.automatic_enabled):
                        options['collect_fit_diagnostics'] = True
                    if _test_evidence_active():
                        options['collect_fit_diagnostics'] = True
                    self._recognition_diagnostic("s1-scan-plan", prior_reason,
                        inputs=self._failure_diagnostic(payload),
                        plannedCount=len(scan_plan) if private_enabled else len(catalog.map_ids),
                        plannedMapIds=list(scan_plan) if private_enabled else list(catalog.map_ids),
                        posePriorAvailable=bool(pose_priors),
                        sourceFloor=str(prior_source.floor) if prior_source is not None else None,
                        targetFloor=str(floor),
                        privatePoolId=pool.pool_id if private_enabled else None,
                        privatePoolRevision=pool.revision if private_enabled else None,
                        privateExperimentalLocked=bool(private_enabled and pool.locked_id),
                        privateRecoveryPending=recovery_scan)
                engine._qt_s1_steady = _s1_steady_probe if allow_preferred_fast else None
                try:
                    report = engine.qt_s1_structure_scan(frame, floor=str(floor), floor_source="current-frame-verified",
                        cancelled=obsolete, budget_seconds=self._recorded_s1_scan_budget,
                        on_progress=publish, candidate_order=order, preferred_map_id=preferred,
                        preferred_material_committed=preferred_material_committed, **options)
                finally:
                    engine._qt_s1_steady = None
                if _test_evidence_active() and type(report.get('fitEvidence')) is dict:
                    _test_evidence('fit-evidence', frame, dict(report['fitEvidence'],
                        priorBinding=prior_binding, priorReason=prior_reason))
                return report
            report = scan_current()
            # A locked ID outlives an UNKNOWN current fit/material result, but
            # its old pixels do not. Final round locks never reopen identity;
            # legacy auto-test evidence experiments retain their own policy.
            # An unconfirmed singleton may still restore competition once on
            # this immutable frame, without acquiring a new public owner.
            if private_enabled and not discover_fourth and len(scan_plan) == 1 and first_result is None:
                retry_full = False
                with self._lock:
                    if (current() and self._s1_private_pool is pool and pool.revision == scan_revision
                            and not pool.locked_id):
                        pool.restore()
                        retry_full = True
                        preferred = None
                        attempted.clear()
                        ticket = session.begin_observation(str(floor))
                        self._s1_structure_ticket = ticket
                        self._notify("private-experimental-unlocked", reason="private-current-fit-unknown",
                            **pool.snapshot(), privateResourceDigest=catalog.resource_key)
                if retry_full and not obsolete():
                    report = scan_current()
            with self._lock:
                still_current = current()
            if report["status"] == "cancelled" or not still_current:
                withdraw("stream-scan-cancelled")
                result = self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            elif not publish(report):
                withdraw("stream-final-rejected")
                result = self._receipt(action, payload, success=False, reason="stream-final-rejected", stale=True)
            elif first_result is not None:
                result = dict(first_result, structureScanStatus=report["status"],
                    structureScanComplete=report["scanComplete"], structureScanElapsedSeconds=report["elapsedSeconds"],
                    candidateReuse=report.get("candidateReuse", "none"), scanSkipped=report.get("scanSkipped", False))
            else:
                with self._lock:
                    if current() and self._failure_opening is not None and not self._failure_opening.get("closed"):
                        self._fit_reporting.failure(
                            self._fit_reporting_scope(floor=floor),
                            last_material_reason,
                            self._monotonic(),
                            {"availability": "s1-structure-scan"},
                        )
                        self._failure_opening["lastReason"] = str(last_material_reason)
                result = self._receipt(action, payload, success=False, reason=last_material_reason,
                    posePending=True, identityUnresolved=not bool(self._s1_round_locked_map()))
                # Reuse this ticket's guarded capture and the existing bounded
                # recorder/settings. Diagnostic failure must not change the scan.
                try:
                    from recognition_diagnostics import s1_scan_failure
                    self._recognition_diagnostic("s1-scan-no-material", last_material_reason,
                        inputs=self._failure_diagnostic(payload),
                        structureScanFailure=s1_scan_failure(report, preferred))
                except Exception:
                    pass
                self._terminal_failure_sample(
                    "no-current-supported-candidates" if not report["supportedMapIds"] else "s1-no-current-material",
                    payload, captured, lambda: not obsolete(),
                    diagnostic=(dict(fitEvidence=dict(report['fitEvidence'], priorBinding=prior_binding,
                        priorReason=prior_reason)) if report.get('fitEvidence')
                        and private_enabled and pool.retain_locked_identity and pool.locked_id else None))
            with self._lock:
                if (recovery_scan and current() and self._s1_private_pool is pool
                        and pool.recovery_revision == recovery_revision
                        and ((report["status"] == "complete"
                              and set(report["checkedMapIds"]) == set(catalog.map_ids))
                             or first_result is not None)):
                    pool.recovery_pending = False
            self._notify("structure-scan-finished", reason=report["status"], streamFrameId=frame_id,
                streamEpoch=epoch, streamRoundId=round_id, streamCycleId=cycle,
                status=report["status"], scanComplete=report["scanComplete"], updateSeq=report["updateSeq"],
                checkedMapIds=report["checkedMapIds"], supportedMapIds=report["supportedMapIds"],
                candidateReuse=report.get("candidateReuse", "none"), scanSkipped=report.get("scanSkipped", False),
                privateScanMs=report["elapsedSeconds"] * 1000, privateMaterialMs=private_material_ms,
                elapsedSeconds=report["elapsedSeconds"], totalSeconds=time.monotonic()-started,
                firstVerifiedPoseElapsedSeconds=report.get("firstVerifiedPoseElapsedSeconds"))
            self._recognition_diagnostic("s1-scan-result", report["status"],
                inputs=self._failure_diagnostic(payload), checkedCount=len(report["checkedMapIds"]),
                supportedCount=len(report["supportedMapIds"]),
                elapsedMs=report["elapsedSeconds"] * 1000,
                posePriorOutcomes=report.get("posePriorOutcomes", []))
            return result
        except (MemoryError, KeyboardInterrupt, SystemExit):
            withdraw("stream-scan-exception")
            raise
        except Exception as error:
            with self._lock:
                stale_error = not owns_ticket()
            withdraw("stream-scan-exception")
            with self._lock:
                stale_error = stale_error or self._stream_owner is not owner or (
                    epoch != self._epoch or frame_id != self._frame_id or cycle != self._cycle
                    or round_id != self._round or engine is not self._engine
                    or session is not self._s1_structure_session)
            if stale_error:
                # Never hand a known old-frame error to the generic dispatch
                # cleanup, which owns only its original acquisition epoch.
                return self._receipt(action, payload, success=False,
                    reason=f"{type(error).__name__}:{error}", stale=True, error=True,
                    **self._error_fields(error, action))
            raise
        finally:
            with self._lock:
                if self._stream_owner is owner:
                    self._stream_owner = None
                immediate_scale = None
                if (first_result is not None and self._render is not None
                        and self._render.get("token") == first_result.get("renderToken")):
                    cmat = self._render.get("canonicalMatrix")
                    try:
                        if cmat is not None:
                            val = float(cmat[0][0])
                            if 0.03 <= val <= 6.0:
                                immediate_scale = val
                    except (TypeError, ValueError, IndexError):
                        immediate_scale = None
            # A valid captured frame remains historical evidence after an
            # ordinary close, even if first paint lost the race. No UI authority
            # follows it. Queue ordering is capture admission, not finish time.
            if (private_enabled and not sync_private_done and not (pool.retain_locked_identity and pool.locked_id)
                    and (not discover_fourth or fourth_material is not None)):
                self._enqueue_private_observation(pool, engine, catalog, captured, frame, str(floor),
                    digest, epoch, frame_id, round_id, cycle, payload, private_sequence,
                    initial_scale_hint=immediate_scale, fourth_material=fourth_material)

    @property
    def private_evidence_busy(self):
        return self._s1_private_jobs.busy

    def stop_private_evidence(self):
        # Stop admission first, then invalidate the running immutable task.
        # Exit drain polls busy; the UI never joins a native kernel here.
        self._s1_private_jobs.shutdown()
        with self._lock:
            self._clear_private_pool()

    def _clear_s1_filter_cache(self, engine=None):
        target = self._engine if engine is None else engine
        if target is None:
            return
        for attr in ("qt_s1_private_observer", "qt_s1_private_coordinate_prepare"):
            obj = getattr(target, attr, None)
            if obj is None:
                continue
            clear_fn = getattr(obj, "clear_cache", None)
            if callable(clear_fn):
                clear_fn()
            owner = getattr(obj, "__self__", obj)
            flt = getattr(owner, "filter", None)
            if flt is not None and hasattr(flt, "clear_cache"):
                flt.clear_cache()

    def _release_inactive_engine_caches(self, old_engine=None, *, keep_key=None):
        from client_providers import EngineFactories
        seen = set()
        if old_engine is not None:
            seen.add(id(old_engine))
            EngineFactories._release_engine_caches(old_engine)
        engines = getattr(self._factories, "_engines", None)
        if isinstance(engines, dict):
            for key, eng in list(engines.items()):
                if key == keep_key or eng is None or id(eng) in seen:
                    continue
                seen.add(id(eng))
                EngineFactories._release_engine_caches(eng)

    def _maybe_prewarm_s1_floor(self, engine, floor):
        coord_rec = getattr(engine, "qt_s1_coordinate_recognition", None)
        if coord_rec is None or not callable(getattr(coord_rec, "prepare_static_floor", None)):
            return
        flt = getattr(getattr(coord_rec, "observer", None), "filter", None)
        if flt is None or flt.has_warm_pool(coord_rec.catalog.map_ids, str(floor)):
            return
        key = (id(coord_rec), str(floor))
        if getattr(self, "_s1_prewarm_inflight", None) == key:
            return
        self._s1_prewarm_inflight = key
        def _warm():
            try:
                coord_rec.prepare_static_floor(str(floor), cancelled=lambda: self._engine is not engine)
            except Exception:
                pass
            finally:
                if getattr(self, "_s1_prewarm_inflight", None) == key:
                    self._s1_prewarm_inflight = None
        threading.Thread(target=_warm, name=f"s1-prewarm-{floor}", daemon=True).start()

    def _clear_private_pool(self):
        self._s1_assisted_preview_map_id = ""
        self._s1_private_pool = None
        self._s1_private_jobs.discard_pending()
        self._rgba_display_cache = []
        self._clear_s1_filter_cache()
        try:
            import gc
            import fast_structure_alignment as _fsa
            import idvb0059_steady as _steady
            _fsa.clear_prepared_cache()
            _steady.clear_prepared_cache()
            gc.collect()
        except Exception:
            pass

    def _private_pool_scope_current(self, pool):
        if pool is None or self._s1_private_pool is not pool:
            return False
        scope = pool.scope
        return (self._active and self._s1_provisional_enabled()
            and self._s1_native_identity_scope(scope[4], scope[-1]) == scope
            and self._capture_is_current(scope[-1], scope[-2]))

    def private_experiment_event_is_current(self, event):
        """Read-only delivery check, including capture geometry after queueing."""
        with self._lock:
            pool = self._s1_private_pool
            return bool(self._private_pool_scope_current(pool)
                and event.get("privatePoolId") == pool.pool_id
                and event.get("privatePoolRevision") == pool.revision
                and event.get("privateResourceDigest") == pool.scope[4].resource_key
                and (event.get("epoch"), event.get("season"), event.get("mode"), event.get("roundId"))
                    == (self._epoch, self._season, self._mode, self._round))

    def _private_record(self, context, event, **values):
        """Disk-only telemetry. Never enter the UI/session callback channel."""
        diagnostics = self._diagnostics
        if diagnostics is not None:
            try:
                diagnostics.record("runtime-event", eventName=event, **context, **values)
            except Exception:
                pass

    def _enqueue_private_observation(self, pool, engine, catalog, captured, frame, floor,
                                     digest, epoch, frame_id, round_id, cycle, payload, sequence,
                                     *, initial_scale_hint=None, fourth_material=None):
        import numpy as np
        # Immutable source pixels, at most one running plus one latest queued.
        owned_frame = np.frombuffer(frame.tobytes(order="C"), dtype=np.uint8).reshape(frame.shape)
        context = dict(season=catalog.season, mode=catalog.mode, floor=floor,
            frameId=frame_id, roundId=round_id, epoch=epoch, cycleId=cycle,
            privateFrameDigest=digest, privateResourceDigest=catalog.resource_key,
            attemptId=payload.get("_diagnosticAttemptId", ""),
            openingId=payload.get("_diagnosticOpeningId", ""), inputSequence=payload.get("inputSequence"))
        scope = pool.scope
        with self._lock:
            enqueued_recovery_revision = pool.recovery_revision
        def scope_current():
            return (pool.scope == scope and engine is self._engine and catalog == scope[4]
                and captured.context == scope[-1] and self._private_pool_scope_current(pool))
        def cancelled():
            with self._lock:
                return not scope_current()
        def stage(name, state, elapsed, **extra):
            self._private_record(context, "private-stage", privateStage=name,
                privateStageState=state, elapsedMs=elapsed, **extra)
        def discard():
            stage("queue", "cancelled", 0.)
        def run():
            began = time.monotonic()
            state = "cancelled"
            stage("prepare", "started", 0.)
            try:
                with self._lock:
                    if not scope_current() or (pool.retain_locked_identity and pool.locked_id):
                        return
                    # Read remaining/revision at START, not queue admission.
                    before, revision = tuple(pool.remaining), pool.revision
                    if fourth_material is not None and fourth_material not in before:
                        return
                    scale_hint = None
                    steady_sig = self._steady_signature(captured)
                    for key, entry in self._s1_steady_scales.items():
                        if (key[1] == str(floor) and key[2] == tuple(owned_frame.shape[:2])
                                and key[3] == steady_sig
                                and entry.get("scope") == scope
                                and entry.get("resource_key") == catalog.resource_key):
                            scale_hint = entry.get("scale")
                            break
                    if (scale_hint is None and self._s1_candidate_pose_hint is not None
                            and str(self._s1_candidate_pose_hint.floor) == str(floor)
                            and self._s1_candidate_pose_hint.owner_scope == scope
                            and self._s1_candidate_pose_hint.resource_key == catalog.resource_key):
                        try:
                            scale_hint = float(self._s1_candidate_pose_hint.matrix[0][0])
                        except (TypeError, ValueError, IndexError):
                            scale_hint = None
                    if scale_hint is None and initial_scale_hint is not None:
                        scale_hint = initial_scale_hint
                prepare_fn = engine.qt_s1_private_coordinate_prepare
                if getattr(prepare_fn, "_accepts_scale_hint", False):
                    evidence = prepare_fn(owned_frame, before, floor,
                        cancelled=cancelled, stage=stage, scale_hint=scale_hint)
                else:
                    evidence = prepare_fn(owned_frame, before, floor,
                        cancelled=cancelled, stage=stage)
                with self._lock:
                    if not scope_current() or pool.revision != revision:
                        self._private_record(context, "private-evidence-discarded", reason="private-owner-or-revision-changed",
                            snapshotPoolRevision=revision, currentPoolRevision=pool.revision)
                        return
                    if (evidence.get("mode"), evidence.get("resourceKey"), evidence.get("floor")) != (
                            catalog.mode, catalog.resource_key, floor):
                        state = "failed"
                        return
                    if fourth_material is not None and (evidence.get("coordinateVerified") is not True
                            or fourth_material in evidence.get("contradictedMapIds", ())
                            or evidence.get("reason") == "coordinate-or-catalogue-conflict"):
                        return
                    was_locked = pool.locked_id
                    reason = pool.observe(evidence)
                    summary = evidence.get("coordinateEvidence", {})
                    self._private_record(context, "private-pool-observed", reason=reason,
                        privatePoolBefore=list(before), privatePoolAfter=list(pool.remaining),
                        snapshotPoolRevision=revision, currentPoolRevision=pool.revision,
                        privateContradictedMapIds=evidence.get("contradictedMapIds", []),
                        privateUnknownMapIds=evidence.get("unknownMapIds", list(before)),
                        privateCoordinateReason=evidence.get("reason", ""),
                        privateCoordinateVerified=evidence.get("coordinateVerified") is True,
                        privatePoseDomainNarrow=evidence.get("poseAvailable") is True,
                        privateCoordinateBasis=summary.get("basis", ""), privateScaleRange=summary.get("scaleRange", []),
                        privateCoordinateErrorPx=summary.get("pointCoordinateErrorBoundPx", summary.get("anchorErrorPx", 0)),
                        privateHypothesisCount=summary.get("sharedHypothesisCount", 0),
                        privateGateStatus=evidence.get("gateStatus", "unknown"),
                        privateGateReason=evidence.get("gateReason", "private-coordinate-unavailable"),
                        privateGateMs=evidence.get("gateMs", 0), privateObservationMs=evidence.get("observationMs", 0),
                        privateCompareMs=evidence.get("elapsedMs", 0), privateTotalMs=evidence.get("totalMs", 0),
                        privateResourceMs=evidence.get("resourceMs", 0),
                        **pool.snapshot())
                    if reason == "private-contradiction-recovery":
                        self._private_contradiction_recovered(pool, was_locked, evidence, catalog)
                    if reason == "private-pool-updated" and tuple(pool.remaining) != before:
                        # A fresh post-recovery capture (captured AFTER the contradiction)
                        # whose verified coordinate evidence already narrowed the restored
                        # catalogue satisfies recovery; do not trap subsequent opens in an
                        # endless 20-map recovery scan that can never beat the scan budget.
                        if (pool.recovery_pending
                                and enqueued_recovery_revision == pool.recovery_revision
                                and evidence.get("coordinateVerified") is True
                                and len(pool.remaining) < len(catalog.map_ids)):
                            pool.recovery_pending = False
                        # Historical positive evidence may complete after paint.
                        # Retire a now-excluded candidate immediately, not only
                        # when a future foreground scan happens to publish.
                        row = self._render
                        if (row is not None and row.get("candidateDisplayOnly")
                                and row.get("mapId") not in pool.remaining):
                            self._s1_candidate_preference = self._s1_candidate_pose_hint = None
                            self._s1_steady_scales.clear()
                            self._revoke_render("s1-candidate-excluded")
                        self._notify("s1-candidate-pool-changed", reason=reason,
                            **pool.snapshot(), privateResourceDigest=catalog.resource_key)
                    # Formal evidence needs bounded reasons too; the optional
                    # private timing sink is deliberately disabled in production.
                    try:
                        self._recognition_diagnostic("s1-round-evidence", reason,
                            inputs={key: context[key] for key in
                                ("attemptId", "openingId", "roundId", "epoch", "cycleId", "floor")},
                            remainingCount=len(pool.remaining),
                            contradictedCount=len(evidence.get("contradictedMapIds", [])),
                            unknownCount=len(evidence.get("unknownMapIds", before)),
                            privatePoolAfter=list(pool.remaining),
                            privateCoordinateReason=evidence.get("reason", "private-coordinate-unknown"),
                            privateCoordinateVerified=evidence.get("coordinateVerified") is True,
                            privatePoseDomainNarrow=evidence.get("poseAvailable") is True,
                            candidateChecks=[{key: check[key] for key in
                                ("mapId", "unavoidableMissCount", "sampleCount", "unavoidableSpanPx", "explicitContradiction")
                                if key in check} for check in evidence.get("candidateChecks", [])[:32]],
                            privatePoolId=pool.pool_id, privatePoolRevision=pool.revision,
                            privateExperimentalLocked=bool(pool.locked_id))
                    except Exception:
                        pass  # Diagnostics cannot change the ledger result.
                    state = "finished"
            except BaseException as error:
                state = "failed"
                stage("prepare-error", state, (time.monotonic()-began)*1000, exceptionType=type(error).__name__)
            finally:
                # Records the original frame even when a later owner is active.
                stage("prepare", state, (time.monotonic()-began)*1000)
        if cancelled():
            discard()
            return
        stage("queue", "started", 0.)
        self._s1_private_jobs.submit(run, discard, sequence=sequence)

    def _private_contradiction_recovered(self, pool, previous_lock, evidence, catalog):
        """Under the lifetime lock: retire old material, then emit one transition.

        No Session refresh/dispatch, epoch change, hotkey or foreground cancel.
        The next fresh observation owns a full-catalogue recovery scan.
        """
        self._clear_s1_reference()
        self._s1_candidate_preference = self._s1_candidate_pose_hint = None
        self._s1_assisted_preview_map_id = ""
        self._s1_steady_scales.clear()
        self._remember_proposals = {token: proposal for token, proposal in self._remember_proposals.items()
            if not proposal.get("candidateOnly")}
        session, ticket = self._s1_structure_session, self._s1_structure_ticket
        if session is not None and ticket is not None:
            session.withdraw_material(ticket)
        self._automatic_candidate_rows = []
        for candidate in self._candidate_rows:
            candidate["structureSupported"] = False
        row = self._render
        token = ""
        if row is not None and row.get("candidateDisplayOnly"):
            token = row["token"]
            self._core.revoke_display(reason="private-contradiction-recovery")
            self._render = self._render_capture_context = None
            self._provisional_display_map_id = ""
        # Finish every mutation before either signal. A synchronous callback
        # may open a successor; no old cleanup may erase its owner or material.
        transition = dict(pool.snapshot(), privatePreviousLockMapId=previous_lock,
            privateCoordinateReason=evidence.get("reason", ""),
            privateResourceDigest=catalog.resource_key)
        if token:
            self._notify("render-revoked", reason="private-contradiction-recovery", token=token)
        if previous_lock:
            self._notify("private-experimental-unlocked", reason="private-contradiction-recovery", **transition)

    @staticmethod
    def _unresolved_structure_reason(session, ticket):
        from s1_structure_selection import fourth_floor_discovery
        if (session and ticket and not ticket.locked_map_id
                and fourth_floor_discovery(session.catalog.season, ticket.floor, session.catalog.map_ids)):
            return "s1-fourth-needs-upper-floor"
        return "s1-structure-candidates-unresolved"

    def _s1_structure_pending_receipt(self, action, payload):
        with self._lock:
            session, ticket = self._s1_structure_session, self._s1_structure_ticket
            evidence = session.snapshot() if session is not None else {}
            candidates = evidence.get("currentSupportedMapIds", [])
            reason = ("s1-structure-candidates-awaiting-confirmation" if candidates
                      else self._unresolved_structure_reason(session, ticket))
            return self._receipt(action, payload, success=bool(candidates), reason=reason,
                posePending=True, identityUnresolved=True, structureEvidence=evidence)

    def _rank_identity(self, engine, frame, floor, epoch, frame_id, cancelled, *, rediscover=False):
        if self._uses_universal_structure_recognition(engine=engine) and callable(getattr(engine, "qt_s1_structure_scan", None)):
            return self._rank_s1_structure(engine, frame, floor, epoch, frame_id, cancelled)
        with self._lock:
            previous, prior = self._identity_native, self._identity_prior
            context = self._identity_context()
            intent_generation = self._group_intent_generation
        review = getattr(engine, "rank_established_group", None)
        rows = (review(frame, floor, prior=prior, budget_seconds=INITIAL_IDENTITY_BUDGET_SECONDS)
                if prior and callable(review) and not rediscover else engine.rank(frame, floor=floor,
                    limit=len(engine.pack.maps), budget_seconds=INITIAL_IDENTITY_BUDGET_SECONDS))
        seeds = self._current_entry_seeds(rows, floor)
        state, proposal = stage_similarity_rank(None if rediscover else previous, rows, context,
            hashlib.sha256(frame.tobytes()).hexdigest(), seeds, group_only=True)
        group_evidence = similarity_evidence_summary(proposal, state)
        accepted = [row for row in rows if row.get("identityHardGatePassed") is True]
        top=rows[0] if rows else None
        block_member_unique=False
        unresolved_candidates=[]
        native_group=bool(len(state.member_ids)>1 and state.state=="GROUP_LOCKED")
        hard_top=bool(len(accepted)==1 and top is accepted[0] and top.get("strongSuggestion") is True)
        entrance_kind=ranked_entrance_kind(engine, rows, floor)
        if entrance_kind == "front" and (native_group or hard_top):
            family=registered_logical_family(engine,top["mapId"] if hard_top else state.provisional_member_id,floor,
                                             entrance_kind=entrance_kind,
                                             required_members=state.member_ids if native_group and not hard_top else ())
            block_member_unique=family["status"]!="none"
            if family["status"]=="group":
                declared=family["candidates"][0]
                provisional=state.provisional_member_id
                state.reset()
                state.state="GROUP_LOCKED";state.group_id=declared["groupId"]
                state.resource_key=declared["resourceKey"];state.member_ids=tuple(declared["memberIds"])
                state.provisional_member_id=provisional
                state.floor=str(floor);state.provisional_member_id=initial_group_display_member(state,seeds)
                state.condition_reason="registered-logical-family"
                proposal=dict(status="logical-group",reason=state.condition_reason)
            elif block_member_unique:
                state.reset()
                proposal=dict(status="logical-group-pending",reason="registered-family-"+family["status"])
                unresolved_candidates=[dict(key=row["groupId"],mapId="",identityKind="group",name="待确认的相似地图组",**row)
                                       for row in family.get("candidates",())]
        with self._lock:
            if (self._cancelled(cancelled) or epoch != self._epoch or frame_id != self._frame_id
                    or intent_generation != self._group_intent_generation or self._group_choice_inflight is not None):
                return None, None, "stale-context"
            if not self._identity_observation_current():
                self.invalidate("capture-context-changed")
                return None, None, "capture-context-changed"
            self._update_candidates(rows, floor)
            registered_group=is_registered_identity_group(state)
            self._automatic_candidate_rows=(unresolved_candidates if block_member_unique and not registered_group
                                            else automatic_identity_candidates(rows,state if registered_group else None))
            group_key=(self._round,self._mode,frozenset(state.member_ids))
            preference=self._group_member_preference
            previous_members = frozenset(previous.member_ids) if is_registered_identity_group(previous) else frozenset()
            same_group = bool(registered_group
                              and previous_members == frozenset(state.member_ids))
            changed_group = bool(previous_members and registered_group
                                 and previous_members != frozenset(state.member_ids))
            if changed_group:
                # A fresh, validated different family invalidates every old
                # member transaction. A mere pose failure never reaches here.
                self._discard_sibling()
                self._group_intent_generation += 1
                self._group_choice_inflight = None
                self._manual_group_choice = self._desired_group_member = None
                self._group_member_choice_status = self._group_choice_reason = ""
                self._group_member_preference = preference = None
                self._group = None
                self._core.reset_round(reason="logical-group-changed")
                self._steady.reset()
                self._steady_material_ready = False
                self._remember_proposals = {}
                self._reference_sheet = self._reference_capture_context = None
                self._provisional_reference_context = None
                self._durable_map_id = ""
            if (registered_group
                    and preference is not None and preference[:3]==group_key
                    and preference[3] in state.member_ids):
                # A remembered choice is not recognition/display authority.
                # Only a newly observed real group with the same members can
                # reuse it, including after none evidence or floor index churn.
                state.verified_member_id = state.pending_identity = None
                state.provisional_member_id = preference[3]
            grouped = registered_group
            if grouped and len(state.member_ids)>1:
                if self._desired_group_member and self._desired_group_member[:3]!=group_key:
                    self._desired_group_member=None
                    self._group_member_choice_status=""
            self._publish_identity_stage(state, rows, context, reason="ranked-current-frame")
            if same_group and self._manual_group_choice is not None:
                self._manual_group_choice = (self._round, state.group_id, state.resource_key, state.provisional_member_id)
                self._identity_source = "manual-group-member"
            if (not grouped and is_registered_identity_group(previous)
                    and (rediscover or not self._durable_map_id)):
                # A reset state no longer owns an automatic provisional choice.
                # Keep warm geometric cache separate from withdrawn identity.
                self._map_id = ""
                self._durable_map_id = ""
                self._gate.select(None)
                self._group = None
                self._discard_sibling()
                self._group_intent_generation += 1
                self._group_choice_inflight = self._manual_group_choice = None
                if self._desired_group_member:
                    self._group_member_choice_status = "awaiting-geometry"
                self._reference_sheet = self._reference_capture_context = None
                self._provisional_reference_context = None
            selected = (state.provisional_member_id if grouped and (state.context_snapshot()
                or state.condition_reason=="registered-logical-family") and state.provisional_member_id in state.member_ids else None)
            if self._manual_map_lock_enabled():
                selected = None
            top = rows[0] if rows else None
            # Tk first consumes the optional native group, then independently
            # tests the final top-row auto-lock predicate. A hard unique native
            # proposal may have no established condition bindings/member list.
            from native_similarity_groups import should_auto_lock_candidate
            if (selected is None and not self._manual_map_lock_enabled() and not block_member_unique
                    and not grouped and len(accepted) == 1 and should_auto_lock_candidate(
                    top, self._floor_required, self._gate.confirmed_id)):
                selected = top["mapId"]
                front_provisional = bool(top.get("frontDoorGroupState") == "GROUP_LOCKED"
                    and top.get("frontDoorProvisionalMemberId") == selected)
                if not front_provisional:
                    self._durable_map_id = selected
                    self._identity_source = "automatic-hard-gate"
            if selected:
                if grouped and len(state.member_ids)>1:
                    self._group_member_preference=(*group_key,selected)
                elif self._group_member_preference and selected not in self._group_member_preference[2]:
                    self._group_member_preference=None
                    self._desired_group_member=None
                    self._group_member_choice_status=self._group_choice_reason=""
                self._map_id = selected
                self._gate.select(selected)
                self._gate.confirm()
        self._recognition_diagnostic('identity-rank', proposal.get('reason', proposal.get('status', 'ranked')),
            inputs=dict(candidateCount=len(rows), acceptedCount=len(accepted), seedCount=len(seeds),
                floor=floor, frameId=frame_id, budgetSeconds=INITIAL_IDENTITY_BUDGET_SECONDS),
            selectedMapId=selected, topCandidate=top, proposal=proposal)
        self._notify("group-state", reason=proposal.get("reason", proposal.get("status", "ranked")),
            identity=self._identity_fields(), groupEvidence=group_evidence, rankVerdict=dict(
                topMapId=top.get("mapId") if top else None,
                topStrongSuggestion=top.get("strongSuggestion") if top else None,
                topIdentityHardGatePassed=top.get("identityHardGatePassed") if top else None,
                frontDoorGroupState=top.get("frontDoorGroupState") if top else None,
                frontDoorProvisionalMemberId=top.get("frontDoorProvisionalMemberId") if top else None,
                acceptedMapIds=[row.get("mapId") for row in accepted][:32],
                nativeStatus=proposal.get("status"), nativeCandidateMemberId=proposal.get("candidateMemberId"),
                establishedMemberIds=list(state.member_ids)[:32], selectedMapId=selected,
                entranceKind=entrance_kind))
        seed = seeds.get(selected)
        if seed is None and len(accepted) == 1 and accepted[0].get("mapId") == selected:
            seed = accepted[0].get("difficultEntry")
        return selected, seed, False

    def _stage_current_member_material(self, action, payload, state, *, manual_choice=None):
        with self._lock:
            if self._render is None or not self._display_current(self._render):
                return self._receipt(action, payload, success=False, reason="sibling-source-authorization-expired", stale=True)
            self._discard_sibling()
            source = self._render
            target = dict(source, token=uuid4().hex, requiresMaterialAck=True,
                sourceToken=source["token"], sourceMapId=self._map_id)
            self._group_member_choice_status="awaiting-material" if manual_choice is not None else self._group_member_choice_status
            self._pending_sibling = dict(scope=self._sibling_scope(), sourceCore=self._core,
                sourceToken=source["token"], sourceMapId=self._map_id,
                core=self._copy_pose_core(self._core), group=self._group, identity=state,
                render=target, reference=dict(self._reference_sheet), captureContext=self._render_capture_context,
                manualChoice=manual_choice)
            source_proposal = self._remember_proposals.get(source["token"])
            if source_proposal is not None:
                self._remember_proposals[target["token"]] = dict(source_proposal, accepted=False, consumed=False)
        self._notify("sibling-material-pending", reason="current-member-awaiting-material", token=target["token"],
            sourceMapId=source["mapId"], targetMapId=target["mapId"])
        return self._receipt(action, payload, success=True, reason="sibling-material-pending",
            renderToken=source["token"], pendingSiblingToken=target["token"],
            diagnosticOnly=self._evidence_kind != "live-client-capture")

    def _sibling_scope(self):
        return (self._epoch, self._mode, self._profile, self._round, self._cycle,
            self._frame_id, self._frame_generation, str(self._floor),
            self._display_generation, id(self._engine))

    @staticmethod
    def _copy_pose_core(core):
        staged = copy.copy(core)
        for key, value in vars(core).items():
            if key not in ("_clock", "_event_sink"):
                setattr(staged, key, copy.deepcopy(value))
        return staged

    def _pending_sibling_current(self, pending):
        row = pending["render"]
        staged = pending.get("stagedObservation")
        common = bool(self._active and self._map_open and not self._selection_pending
            and not self._floor_required and pending["scope"] == self._sibling_scope()
            and self._core is pending["sourceCore"] and self._map_id == pending["sourceMapId"]
            and self._capture_is_current(pending["captureContext"], row["captureGeneration"])
            and pending["core"].can_display(cycle_id=self._cycle, map_id=row["mapId"],
                floor=self._floor, frame_generation=staged["generation"] if staged else self._frame_generation)
            and (staged is None or self._transient_drag is None and self._staged_choice_current(staged)))
        if not common:
            return False
        if pending.get("projection"):
            return bool(self._transient_cycle_current() and pending["group"] is self._group)
        plan = pending.get("manualChoice")
        if plan is not None:
            from client_group_member_choice import group_member_choice_is_current
            # Pending is our own transaction, not a second external selection.
            state = self.snapshot(); state["groupMemberSelectionPending"] = False
            return bool(self._desired_group_member and self._desired_group_member[3]==plan.map_id
                        and group_member_choice_is_current(plan, state))
        return bool(self._render is not None and self._render["token"] == pending["sourceToken"]
            and self._gate.confirmed_id == pending["sourceMapId"] and self._display_current(self._render))

    def _discard_sibling(self):
        pending = self._pending_sibling
        self._pending_sibling = None
        if pending is not None and pending.get("manualChoice") is not None:
            self._group_choice_inflight = None
            if self._desired_group_member and self._group_member_choice_status!="confirmed":
                self._group_member_choice_status="awaiting-geometry"
        if pending is not None:
            # A rejected target's authorization must never be recycled.
            for name in ("_next_observation_id", "_next_authorization_id"):
                setattr(pending["sourceCore"], name, max(getattr(pending["sourceCore"], name),
                    getattr(pending["core"], name)))
        return pending

    def pending_sibling_payload(self, token):
        """Target material only; source remains the sole published pose owner."""
        import numpy as np
        with self._lock:
            pending = self._pending_sibling
            if pending is None or pending["render"]["token"] != token or not self._pending_sibling_current(pending):
                return None
            row = pending["render"]
            matrix = np.asarray(row["matrix"], dtype=float)
            if (matrix.shape != (3, 3) or not np.isfinite(matrix).all()
                    or (row["clientWidth"], row["clientHeight"]) != pending["captureContext"].full_client_size):
                return None
            return {key: value if key == "pixels" else copy.deepcopy(value) for key, value in row.items()}

    def _acknowledge_projection(self, token, accepted, reason):
        with self._lock:
            pending=self._pending_sibling
            if pending is None or not pending.get("projection") or pending["render"]["token"]!=token:
                return dict(success=False,reason="projection-token-expired",token=token)
            committed=bool(accepted is True and self._pending_sibling_current(pending))
            if committed:
                self._core.revoke_display(reason="shared-root-projection-material-accepted")
                self._core=pending["core"]
                self._render,self._reference_sheet=pending["render"],pending["reference"]
                self._render["requiresMaterialAck"]=False
                self._render_capture_context=self._reference_capture_context=pending["captureContext"]
                self._transient_cycle["current"]=pending["candidate"]
                self._pending_sibling=None
                self._remember_provisional_reference()
            else:
                self._discard_sibling()
            retained=bool(not committed and self._render is not None and self._display_current(self._render))
        outcome="shared-root-provisional-material-accepted" if committed else "shared-root-projection-material-rejected"
        self._notify("sibling-committed" if committed else "sibling-rolled-back",token=token,reason=outcome,
                     materialReason=str(reason)[:256],sourceRetained=retained)
        if committed:self._notify("render-ready",token=token,reason=outcome,unchanged=False)
        return dict(success=committed,reason=outcome,token=token,sourceRetained=retained,projectionOnly=True)

    def acknowledge_sibling(self, token, accepted, reason=""):
        """Commit original sibling identity only after Image.Ready acceptance.

        Pure bounded state work: callable on the Qt owner, with no fit/capture,
        disk IO or dependency on overlay visibility. Clone reowns the identity
        transaction on this caller without mutating the published source.
        """
        with self._lock:
            pending = self._pending_sibling
            if pending is not None and pending.get("projection") and pending["render"]["token"]==token:
                return self._acknowledge_projection(token,accepted,reason)
            if pending is None or pending["render"]["token"] != token:
                return dict(success=False, reason="sibling-token-expired", token=token)
            valid = self._pending_sibling_current(pending)
            committed = False
            failure = "sibling-context-expired" if not valid else "sibling-material-rejected"
            if valid and accepted is True:
                state = clone_similarity_state(pending["identity"])
                target = pending["render"]["mapId"]
                gate = copy.copy(self._gate)
                gate.select(target)
                committed = bool(gate.confirm() and (pending.get("manualChoice") is not None
                    or state.confirm(target, self._floor, self._identity_context())))
                if not committed:
                    failure = "sibling-identity-commit-failed"
                else:
                    staged = pending.get("stagedObservation")
                    if staged is not None:
                        self._frame_generation, self._frame_id = staged["generation"], staged["frame_id"]
                        self._last_observation = {key: value for key, value in staged.items()
                            if key not in ("sourceScope", "sourceOwner", "intent")}
                        self._transient_drag = self._transient_cycle = None
                    state.provisional_member_id = target
                    if pending.get("manualChoice") is not None:
                        state.state = "GROUP_LOCKED"
                        state.verified_member_id = state.pending_identity = None
                        state.generation += 1
                        self._manual_group_choice = (self._round, state.group_id, state.resource_key, target)
                        self._group_member_preference=(self._round,self._mode,frozenset(state.member_ids),target)
                        self._group_member_choice_status="confirmed"
                        self._identity_source = "manual-group-member"
                        self._group_choice_reason = "本局保持手动选择"
                    self._core.revoke_display(reason="native-sibling-committed")
                    self._core, self._group, self._gate = pending["core"], pending["group"], gate
                    self._map_id = self._durable_map_id = target
                    self._identity_native, self._identity_priority = state, None
                    self._render, self._reference_sheet = pending["render"], pending["reference"]
                    metadata = self._identity_fields()
                    self._render.update(metadata, requiresMaterialAck=False)
                    self._fit_reporting.success(self._fit_reporting_scope())
                    self._reference_sheet.update(metadata)
                    if pending.get("manualChoice") is not None:
                        self._provisional_reference_context = self._reference_owner_context(self._reference_sheet)
                    self._render_capture_context = self._reference_capture_context = pending["captureContext"]
                    if staged is not None:
                        self._publish_game_pointer_context_locked()
                        self._set_pose_phase("valid", "current-frame-pose-authorized", target,
                            self._floor, self._frame_id, self._frame_generation, materialAccepted=True)
                    proposal = self._remember_proposals.get(token)
                    if proposal is not None:
                        proposal["context"] = self._steady_context()
                        proposal["group"] = self._group
                    self._pending_sibling = None
                    if pending.get("manualChoice") is not None:
                        self._group_choice_inflight = None
            if not committed:
                if pending.get("manualChoice") is not None and self._desired_group_member:
                    self._group_member_choice_status="awaiting-geometry"
                    self._group_choice_reason = "已选择地图，等待显示资源就绪；当前显示尚未切换"
                self._discard_sibling()
            source_retained = bool(not committed and self._render is not None and self._display_current(self._render)
                and self._capture_is_current(self._render_capture_context, self._render.get("captureGeneration")))
            result = dict(success=committed, reason="sibling-material-and-identity-committed" if committed else failure,
                token=token, sourceRetained=source_retained)
        self._notify("sibling-committed" if committed else "sibling-rolled-back", token=token,
            reason=result["reason"], materialReason=str(reason)[:256], sourceRetained=source_retained)
        if committed:
            self.acknowledge_render_material(token)
            self._notify("identity-committed", reason=("manual-group-member-material-verified"
                if self._manual_group_choice is not None else "original-identity-and-current-material-verified"), identity=self._identity_fields())
            self._notify("render-ready", token=token, reason="sibling-material-and-identity-committed", unchanged=False)
        return result

    def _reset_provisional_floor(self, floor):
        if self._identity_native is not None and not self._durable_map_id and str(self._floor) != str(floor):
            # A floor-specific index/generation is not another logical group.
            # Retain its member; discard floor-bound work and display authority.
            self._discard_sibling()
            self._group_intent_generation += 1
            self._group_choice_inflight = None
            self._reference_sheet = self._reference_capture_context = None
            self._provisional_reference_context = None

    def _set_pose_phase(self, status, reason, map_id, floor, frame_id, generation, *, staged_observation=None, **extra):
        with self._lock:
            current = (self._staged_choice_current(staged_observation) if staged_observation is not None
                else frame_id == self._frame_id)
            if not self._active or not current:
                return
            if staged_observation is not None:
                extra.update(pendingMaterial=True, sourceFrameId=self._frame_id)
            phase = dict(status=status, reason=reason, mapId=map_id, floor=floor,
                         frameId=frame_id, generation=generation, **extra)
            if status == "pending":
                self._pose_attempt = phase
            self._pose_result = phase
        self._notify("pose-attempt" if status == "pending" else "pose-result", reason=reason, pose=phase)

    def _reset_floor_policy(self):
        self._floor_observations = []
        self._manual_override = False
        self._floor_hard_locked = False
        self._manual_hold_until = 0.0
        self._floor_required = True
        self._game_floor_intent = None
        self._floor_click_epoch_span = None
        self._last_floor_policy = ""

    def _game_floor_click_context_locked(self):
        from map_pointer_policy import normalize_drag_boundary
        observation = self._last_observation
        if (not self._active or not self._map_open or observation is None
                or observation["frame_id"] != self._frame_id or "floor_read" not in observation):
            return None
        captured = observation["captured"].context
        return dict(epoch=self._epoch, season=self._season, mode=self._mode, profileId=self._profile,
            roundId=self._round, cycleId=self._cycle, frameId=self._frame_id,
            generation=self._frame_generation, captureGeneration=observation["capture_generation"],
            clientBounds=list(captured.client_screen_bounds), fullClientSize=list(captured.full_client_size),
            dpi=captured.dpi,
            observationCreatedAt=observation.get("created_at", 0),
            dragBoundaryNormalized=normalize_drag_boundary(self._settings.get("dragBoundaryNormalized")))

    def _publish_game_pointer_context_locked(self):
        # Publish a complete private value. Never mutate its nested values or
        # combine a cached press scope with newer runtime fields on the reader.
        self._pointer_context_snapshot = self._game_floor_click_context_locked()

    def game_floor_click_context(self):
        """Nonblocking metadata; the consumer still validates the whole scope."""
        if self._lock.acquire(blocking=False):
            try:
                self._publish_game_pointer_context_locked()
                published = self._pointer_context_snapshot
            finally:
                self._lock.release()
        else:
            published = self._pointer_context_snapshot
        context = copy.deepcopy(published)
        if context is not None:
            context["createdAt"] = self._monotonic()
        return context

    def _transient_cycle_current(self):
        row = self._transient_cycle
        return bool(row and self._active and self._map_open and row["scope"] ==
                    (self._mode, self._round, self._cycle, self._map_id))

    def observe_game_drag(self, event):
        """Apply only coordinator-approved physical deltas to transient pixels.

        Original calibrated motion/hit rules run in DragMotionAccumulator.
        This fast owner receipt never captures, fits, changes a pose, or learns.
        """
        import numpy as np
        if not isinstance(event, dict):
            return dict(success=False, reason="drag-event-invalid")
        phase, gesture = event.get("phase"), event.get("gestureId")
        with self._lock:
            if phase == "cancel":
                if self._transient_drag and self._transient_drag["gestureId"] == gesture:
                    self._transient_drag = None
                    return dict(success=True, reason="drag-cancelled", probeRequired=self._transient_cycle_current())
                return dict(success=False, reason="drag-gesture-expired")
            context = event.get("context")
            current = self._game_floor_click_context_locked()
            sequence = event.get("pointerSequence")
            if (phase not in ("down", "move", "up") or not isinstance(context, dict) or current is None
                    or any(context.get(key) != value for key, value in current.items())
                    or type(sequence) is not int or sequence < 1 or not gesture):
                return dict(success=False, reason="drag-context-expired")
            observation = self._last_observation
            staged_choice = bool(self._transient_cycle_current() and
                (self._pending_sibling is not None and self._pending_sibling.get("stagedObservation") is not None
                 or self._group_choice_inflight is not None))
            if ((self._pending_sibling is not None or self._group_choice_inflight is not None) and not staged_choice
                    or self._render is None or not self._display_current(self._render)
                    or not self._capture_is_current(observation["captured"].context, observation["capture_generation"])):
                return dict(success=False, reason="drag-current-display-unavailable")
            if phase == "down":
                created = event.get("createdAt")
                if (isinstance(created, bool) or not isinstance(created, (int,float)) or not math.isfinite(created)
                        or not 0 <= self._monotonic() - created <= MANUAL_FLOOR_HOLD_SECONDS):
                    return dict(success=False, reason="drag-press-expired")
                self._transient_drag = dict(gestureId=gesture, context=dict(current), lastSequence=sequence,
                    baseMatrix=np.asarray(self._render["matrix"], dtype=np.float64).copy(),
                    baseOffset=tuple(self._transient_cycle["offset"]) if self._transient_cycle_current() else (0.,0.),
                    moved=False)
                return dict(success=True, reason="drag-started", persistentPoseUpdated=False)
            drag = self._transient_drag
            if (drag is None or drag["gestureId"] != gesture or drag["context"] != current
                    or sequence <= drag["lastSequence"]):
                return dict(success=False, reason="drag-gesture-expired")
            try:
                total = np.asarray(event.get("totalDelta"), dtype=np.float64)
                delta = np.asarray(event.get("delta"), dtype=np.float64)
            except (ValueError, TypeError):
                return dict(success=False, reason="drag-delta-invalid")
            if total.shape != (2,) or delta.shape != (2,) or not np.isfinite([*total,*delta]).all():
                return dict(success=False, reason="drag-delta-invalid")
            previous = np.asarray(drag.get("lastTotal", (0.,0.)))
            if not np.allclose(total - previous, delta, rtol=0, atol=1e-6):
                return dict(success=False, reason="drag-approved-delta-inconsistent")
            drag["lastSequence"], drag["lastTotal"] = sequence, total.tolist()
            if np.any(delta):
                if not drag["moved"]:
                    self._group_intent_generation += 1
                    if staged_choice:
                        pending = self._discard_sibling()
                        self._group_choice_inflight = None
                        if pending is not None:
                            self._notify("sibling-rolled-back", token=pending["render"]["token"],
                                reason="manual-group-pixels-moved")
                drag["moved"] = True
                matrix = drag["baseMatrix"].copy()
                matrix[:2, :] += total[:,None] * matrix[2:3, :]
                if not np.isfinite(matrix).all():
                    return dict(success=False, reason="drag-matrix-invalid")
                offset = np.asarray(drag["baseOffset"]) + total
                if not self._transient_cycle_current():
                    self._transient_cycle = dict(scope=(self._mode,self._round,self._cycle,self._map_id),
                        current=dict(mapId=self._map_id, floor=self._floor, cycleId=self._cycle,
                            accepted=not self._render.get("projectionOnly",False),
                            provisional=bool(self._render.get("projectionOnly",False)),
                            projectionSourceFloor=self._render.get("projectionSourceFloor")))
                self._transient_cycle.update(offset=offset.tolist(),gestureId=gesture,pointerSequence=sequence)
                self._render = dict(self._render, matrix=matrix.tolist(),
                    transformRevision=int(self._render.get("transformRevision",0))+1, transient=True, transientOffset=offset.tolist(), persistentPoseUpdated=False)
            moved = drag["moved"]
            if phase == "up":
                if self._transient_cycle_current():
                    self._transient_cycle.update(gestureId=gesture,pointerSequence=sequence,probePending=bool(moved))
                self._transient_drag = None
            return dict(success=True, reason="drag-transient-updated" if moved else "drag-click-ignored",
                renderToken=self._render["token"], transient=moved, persistentPoseUpdated=False,
                poseCommits=0, probeRequired=bool(phase == "up" and moved))

    def _probe_map_after_drag(self, payload, cancelled):
        """Original post-mouse-up observation only; no fit or pose write."""
        with self._lock:
            if not self._transient_cycle_current() or self._transient_drag is not None:
                return self._receipt("probe_map_after_drag", payload, success=False, reason="transient-probe-unavailable")
            cycle = dict(self._transient_cycle)
            scope = self._sibling_scope()
            engine, epoch, target = self._engine, self._epoch, self._floor
            render_owner = self._refresh_render_owner()
            input_sequence = self._last_map_input_sequence
            if (payload.get("gestureId") is not None and (payload["gestureId"] != cycle["gestureId"]
                    or payload.get("pointerSequence") != cycle["pointerSequence"])):
                return self._receipt("probe_map_after_drag", payload, success=False, reason="transient-probe-expired", stale=True)
            requested = payload.get("context")
            if requested is not None and (not isinstance(requested,dict) or any(requested.get(key) != value
                    for key,value in self._game_floor_click_context_locked().items())):
                return self._receipt("probe_map_after_drag", payload, success=False, reason="transient-probe-expired", stale=True)
        self._new_diagnostic_attempt(payload)
        capture_generation = self._capture_generation()
        obsolete = lambda: self._cancelled(cancelled) or epoch != self._epoch
        try:
            # Observation does not replace this opening's candidate geometry.
            captured = self._capture_frame(cancelled, attempt_id=payload.get("_diagnosticAttemptId"),
                                           preserve_candidate=True)
            frame = self._full_frame(captured)
            if obsolete():
                self._retire_refresh_owner(render_owner)
                return self._receipt("probe_map_after_drag", payload, success=False, reason="cancelled-or-stale", stale=True)
            observation, floor, floor_read = self._observe(engine, frame)
        except Exception as error:
            with self._lock:
                if obsolete() or render_owner != self._refresh_render_owner():
                    self._retire_refresh_owner(render_owner)
                    return self._receipt("probe_map_after_drag", payload, success=False,
                        reason="cancelled-or-stale", stale=True, errorType=type(error).__name__)
                # Consume a current failure under the ownership lock. Handing
                # it to the generic dispatcher would open a window where a new
                # drag owns these pixels before the old error revokes them.
                self._invalidate_on_runtime_error(
                    error, render_owner, f'execute:probe_map_after_drag:{type(error).__name__}')
                return self._error_receipt(
                    "probe_map_after_drag", payload, error, stale=False, include_unavailable=True)
        detected = self._map_observed(engine, observation, floor_read)
        with self._lock:
            current_scope = self._sibling_scope()
            if (obsolete() or render_owner != self._refresh_render_owner()
                    or scope[:7] + scope[8:] != current_scope[:7] + current_scope[8:]
                    or not self._capture_is_current(captured.context, capture_generation)):
                self._retire_refresh_owner(render_owner)
                return self._receipt("probe_map_after_drag", payload, success=False, reason="transient-probe-expired", stale=True)
            if not detected:
                self._probe_misses += 1
                self._retire_material_owner(render_owner, "map-not-observed")
                if self._probe_misses >= 2:
                    self.invalidate("map-closed", source="post-drag-probe")
                    payload["_mapInputVisual"] = dict(open=False, epoch=self._epoch, sequence=input_sequence,
                        captured=captured, captureGeneration=capture_generation)
                return self._receipt("probe_map_after_drag", payload, success=False, reason="map-not-observed")
            self._probe_misses = 0
            payload["_mapInputVisual"] = dict(open=True, epoch=epoch, sequence=input_sequence,
                captured=captured, captureGeneration=capture_generation)
            self._observe_floor_policy(floor_read, obsolete=obsolete)
            if (self._native_s1_candidate_preview and self._is_package_season()
                    and not self._manual_alignment and floor is None):
                self._observed_floor = ""
                self._retire_material_owner(render_owner, "current-floor-unavailable")
                return self._receipt("probe_map_after_drag", payload, success=False,
                    reason="current-floor-unavailable", fitAttempted=False)
            if self._transient_cycle is not None:
                self._transient_cycle["probePending"]=False
            projected_floor=str(self._floor)
            transition=bool(projected_floor!=str(target) and not self._floor_read_conflicts(floor_read,projected_floor))
        if transition:
            projected=self._try_transient_floor_projection(payload,cancelled,engine,captured,frame,projected_floor,
                capture_generation,advance_frame=True,floor_read=floor_read)
            if projected is not None:return projected
        with self._lock:
            if self._floor_read_conflicts(floor_read,target):
                self._revoke_render("post-drag-floor-conflict")
                self._reference_sheet = self._reference_capture_context = None
                return self._receipt("probe_map_after_drag",payload,success=False,reason="current-frame-floor-conflict",
                    observedFloor=self._observed_floor,targetFloor=target,fitAttempted=False)
        return self._receipt("probe_map_after_drag", payload, success=True, reason="post-drag-observation-current",
                             poseCommits=0, persistentPoseUpdated=False, fitAttempted=False)

    def has_pending_floor_intent(self):
        with self._lock:
            intent = self._game_floor_intent
            return bool(isinstance(intent, dict) and intent.get("awaitingObservation")
                and intent.get("cycleId") == self._cycle
                and self._monotonic() <= float(intent.get("expiresAt", 0.0)))

    def observe_game_floor_click(self, screen_x, screen_y, context):
        """UI ordered click intent; fresh highlighted pixels still own floor."""
        if not isinstance(context, dict):
            return dict(success=False, reason="floor-click-context-unavailable")
        with self._lock:
            current = self._game_floor_click_context_locked()
            if current is None:
                return dict(success=False, reason="floor-click-context-unavailable")
            supplied_epoch = context.get("epoch")
            span = self._floor_click_epoch_span
            own_click_epoch = bool(span is not None and span[1] == self._epoch
                and isinstance(supplied_epoch, int) and span[0] <= supplied_epoch <= span[1])
            observation_fields = {"frameId", "generation", "observationCreatedAt"}
            same_observation = all(context.get(key) == current.get(key) for key in observation_fields)
            # A floor-button press is UI intent, not a pose grant. A passive
            # observation can finish while this press waits in Qt's queue.
            # Keep its round/window scope and original age, but use the latest
            # localized controls; fresh matching highlight still owns display.
            before, after = context.get("generation"), current.get("generation")
            old_time, new_time = context.get("observationCreatedAt"), current.get("observationCreatedAt")
            observation_advanced = (type(before) is int and type(after) is int and 0 <= before < after
                and type(old_time) in (int, float) and type(new_time) in (int, float)
                and math.isfinite(old_time) and math.isfinite(new_time) and old_time <= new_time)
            if ((supplied_epoch != self._epoch and not own_click_epoch)
                    or any(context.get(key) != value for key, value in current.items()
                           if key not in observation_fields | {"epoch"})
                    or not (same_observation or observation_advanced)):
                return dict(success=False, reason="floor-click-context-stale")
            created = context.get("createdAt")
            now = self._monotonic()
            if (isinstance(created, bool) or not isinstance(created, (int, float))
                    or not math.isfinite(created) or not 0 <= now - created <= MANUAL_FLOOR_HOLD_SECONDS):
                return dict(success=False, reason="floor-click-expired")
            if (isinstance(screen_x, bool) or isinstance(screen_y, bool)
                    or not isinstance(screen_x, (int, float)) or not isinstance(screen_y, (int, float))
                    or not math.isfinite(screen_x) or not math.isfinite(screen_y)):
                return dict(success=False, reason="floor-click-coordinate-invalid")
            observation = self._last_observation
            if not self._capture_is_current(observation["captured"].context, observation["capture_generation"]):
                return dict(success=False, reason="capture-context-changed")
            try:
                clicked = game_floor_control_hit((screen_x, screen_y), current["clientBounds"], observation["floor_read"])
            except Exception:
                # Original native click producer treats malformed HUD geometry
                # as no hit; it must never mutate floor/pose from an exception.
                clicked = None
            if clicked is None:
                from map_close_control import map_close_control_hit
                return dict(success=False, reason="floor-click-not-a-control",
                    floorColumnHit=cursor_in_floor_column(
                        (screen_x, screen_y), current["clientBounds"], observation["floor_read"]),
                    closeControlHit=map_close_control_hit(observation["frame"],
                        (screen_x, screen_y), current["clientBounds"]))
            first_epoch = span[0] if own_click_epoch else self._epoch
            self.invalidate("game-floor-control-intent")
            self._floor_click_epoch_span = (first_epoch, self._epoch)
            self._floor_observations = []
            self._floor_required = True
            self._observe_floor_policy(observation["floor_read"], explicit_floor=clicked)
            self._game_floor_intent = dict(cycleId=self._cycle, floor=clicked,
                awaitingObservation=True, expiresAt=created + MANUAL_FLOOR_HOLD_SECONDS)
            result = dict(success=True, reason="game-floor-control-intent", clickedFloor=clicked,
                clickedFloorId=self._floor_contract().floor_id_for(clicked), captureRequired=True,
                expiresAt=self._game_floor_intent["expiresAt"])
        self._notify("game-floor-control-intent", reason="awaiting-current-highlight", clickedFloor=clicked,
            expiresAt=result["expiresAt"])
        return result

    def _observe_floor_policy(self, floor_read, *, obsolete=None, explicit_floor=None):
        """Apply the shared legacy temporal/intent decision, never pose authority."""
        with self._lock:
            if obsolete is not None and obsolete():
                return None
            contract = self._floor_contract()
            evidence = read_floor_evidence(floor_read, self._floor_observations, explicit_floor=explicit_floor, contract=contract)
            self._floor_observations = list(evidence.observations)
            self._observed_floor = (contract.floor_id_for(evidence.observed) or "") if contract else ""
            policy = decide_floor_transition(evidence, current_floor=self._floor,
                floor_required=self._floor_required, manual_override=self._manual_override,
                hard_locked=self._floor_hard_locked, hold_until=self._manual_hold_until,
                cycle_id=self._cycle if self._map_open else self._cycle + 1,
                game_intent=self._game_floor_intent, now=self._monotonic(), contract=contract)
            self._last_floor_policy = policy.reason
            if self._diagnostics is not None:
                self._diagnostics.record("floor-decision", reason=policy.reason, season=self._season, mode=self._mode,
                    floor=str(policy.target), accepted=bool(policy.apply_target),
                    frameId=self._frame_id, roundId=self._round, cycleId=self._cycle)
            if policy.clear_game_intent:
                self._game_floor_intent = None
            if policy.manual_hold_ended:
                self._manual_override = False
                self._manual_floor = None
            if policy.clear_floor_required:
                self._floor_required = False
            if policy.apply_target:
                self._reset_provisional_floor(policy.target)
                self._floor = policy.target
                self._manual_floor = None
            if policy.reason == "pending-click-mismatch":
                return None
            return self._floor if evidence.stable is not None or self._manual_override else None

    @staticmethod
    def _floor_read_conflicts(floor_read, target):
        from floor_contract import floor_contract
        contract = floor_contract(floor_read.get("mode", "nightmare"), season=floor_read.get("season", "s0"))
        observed = floor_read.get("selectedFloor")
        floor = contract.floor_id_for(observed) if contract else None
        return floor is not None and floor != str(target)

    def _floor_contract(self):
        from floor_contract import floor_contract
        return floor_contract(self._mode, season=self._season)

    def _current_frame_floor_conflicts(self, target, *, frame_id=None):
        # Exact Tk V2 boundary: only the detector bound to this cycle/frame
        # can contradict a target. Unknown/ambiguous reads grant no veto.
        observation = self._last_observation
        return bool(observation is not None
            and observation.get("frame_id") == self._frame_id
            and (frame_id is None or frame_id == self._frame_id)
            and observation.get("cycle_id") == self._cycle
            and observation.get("generation") == self._frame_generation
            and self._floor_read_conflicts(observation.get("floor_read", {}), target))

    def _available_floors(self):
        if self._engine is None:
            return []
        return list(map(str, getattr(self._engine.pack, "floors", self._engine.identity_floors)))

    def _update_candidates(self, ranked, floor):
        # The legacy unfiltered view keeps every map; scores reorder, never hide.
        scores = {row["mapId"]: row for row in ranked}
        maps = sorted(self._engine.pack.maps,
            key=lambda item: float(scores.get(item.id, {}).get("score", -999)), reverse=True)
        rows = []
        for item in maps:
            if self._s1_provisional_enabled() and item.id not in scores:
                continue
            evidence = scores.get(item.id, {})
            score = evidence.get("score")
            score = float(score) if isinstance(score, (int, float)) and math.isfinite(score) else None
            rows.append(dict(key=item.id, mapId=item.id, name=self._map_label(item.id),
                floor=str(floor), score=score,
                selectionSeason=self._season,
                structureSupported=evidence.get("identityEvidence") == "s1-current-structure-proposal",
                structureFrameId=self._frame_id, structureGeneration=self._frame_generation, structureRoundId=self._round,
                reason="当前帧支持的未锁定候选，可直接切换显示" if self._s1_provisional_enabled() else
                       "入口结构已确认" if evidence.get("identityHardGatePassed") is True else
                       "结构匹配，地图身份待确认" if evidence.get("identityEvidence") == "s1-current-structure-proposal" else
                       "请对照地图人工选择"))
        self._candidate_rows = rows

    def _group_member_action(self, action, payload, cancelled):
        from client_group_member_choice import plan_group_member_choice, group_member_choice_is_current
        with self._lock:
            if payload.get("_retryIntent") is not None and payload["_retryIntent"]!=self._group_intent_generation:
                return self._receipt(action,payload,success=False,reason="stale-group-choice-intent",stale=True)
            if self._cancelled(cancelled):
                return self._receipt(action,payload,success=False,reason="cancelled",stale=True)
            choice_state=self.snapshot()
            cancel_waiting=bool(self._manual_group_choice and self._desired_group_member
                                and self._desired_group_member[3]!=self._map_id and payload.get("mapId")==self._map_id)
            if cancel_waiting:choice_state["groupMemberSelectionPending"]=False
            plan = plan_group_member_choice(choice_state, action, payload)
            if not plan.accepted or not plan.changed:
                if plan.accepted and cancel_waiting:
                    self._discard_sibling()
                    self._group_intent_generation+=1
                    self._group_choice_inflight=None
                    self._desired_group_member=(self._round,self._mode,frozenset(self._identity_native.member_ids),self._map_id)
                    self._group_member_choice_status="confirmed"
                    self._group_choice_reason="本局保持手动选择"
                return self._receipt(action, payload, success=plan.accepted, reason=plan.reason, messageDetail=plan.message)
            if self._cancelled(cancelled):
                return self._receipt(action, payload, success=False, reason="cancelled", stale=True)
            previous_pending = self._discard_sibling()
            self._group_intent_generation += 1
            intent = self._group_intent_generation
            request_scope = self._sibling_scope()
            self._group_choice_inflight = (intent, plan.map_id)
            self._desired_group_member=(self._round,self._mode,frozenset(self._identity_native.member_ids),plan.map_id)
            self._group_member_choice_status="awaiting-geometry"
        if previous_pending is not None:
            self._notify("sibling-rolled-back", token=previous_pending["render"]["token"],
                reason="manual-group-intent-superseded-automatic-material")
        with self._work:
            with self._lock:
                current = self.snapshot(); current["groupMemberSelectionPending"] = False
                if (self._cancelled(cancelled) or intent != self._group_intent_generation
                        or request_scope != self._sibling_scope() or not group_member_choice_is_current(plan, current)):
                    if self._group_choice_inflight and self._group_choice_inflight[0] == intent:
                        self._group_choice_inflight = None
                    return self._receipt(action, payload, success=False, reason="group-choice-context-expired", stale=True)
                state = clone_similarity_state(self._identity_native)
                observation = self._last_observation
                if (not self._map_open or self._floor_required or observation is None
                        or observation["frame_id"] != self._frame_id
                        or self._current_frame_floor_conflicts(self._floor)
                        or not self._capture_is_current(observation["captured"].context, observation["capture_generation"])):
                    self._group_choice_inflight = None
                    self._group_choice_reason="已选择地图，等待当前楼层定位；当前显示尚未切换"
                    return self._receipt(action, payload, success=True, reason="group-member-awaiting-geometry",choiceApplied=False)
                self._group_choice_reason = "正在核对所选地图，成功前保持当前显示"
                if plan.map_id == self._map_id and self._render is not None and self._display_current(self._render):
                    return self._stage_current_member_material(action, payload, state, manual_choice=plan)
                engine, epoch, floor = self._engine, self._epoch, self._floor
                frame_generation, frame_id, cycle = self._frame_generation, self._frame_id, self._cycle
                fresh = self._transient_cycle_current()
            result = None
            if fresh:
                observation, result = self._capture_group_choice_observation(
                    action, payload, cancelled, engine, request_scope, intent, floor)
                if observation is not None:
                    frame_generation, frame_id = observation["generation"], observation["frame_id"]
            if result is None:
                result = self._solve_observation(action, payload, cancelled, engine, None, epoch,
                    observation["captured"], observation["frame"], floor, observation["digest"],
                    observation["capture_generation"], frame_generation, frame_id, cycle, plan.map_id,
                    identity_stage=state, manual_choice=plan, staged_observation=observation if fresh else None)
            with self._lock:
                if intent!=self._group_intent_generation:
                    return self._receipt(action,payload,success=False,reason="stale-group-choice-intent",stale=True)
            if not result.get("success"):
                with self._lock:
                    if intent!=self._group_intent_generation:
                        return self._receipt(action,payload,success=False,reason="stale-group-choice-intent",stale=True)
                    if self._group_choice_inflight and self._group_choice_inflight[0] == intent:
                        self._group_choice_inflight = None
                    if epoch == self._epoch:
                        self._group_member_choice_status="awaiting-geometry"
                        self._group_choice_reason="已选择地图，等待定位；当前显示尚未切换"
                if not result.get("stale") and not self._cancelled(cancelled):
                    return self._receipt(action,payload,success=True,reason="group-member-awaiting-geometry",
                        choiceApplied=False,poseReason=result.get("reason"))
            return result

    def _staged_choice_current(self, observation):
        return bool(observation["sourceScope"] == self._sibling_scope()
            and observation["sourceOwner"] == self._refresh_render_owner()
            and observation["intent"] == self._group_intent_generation)

    def _capture_group_choice_observation(self, action, payload, cancelled, engine, scope, intent, floor):
        """Fit a manual target on new pixels without promoting its frame yet."""
        obsolete = lambda: (self._cancelled(cancelled) or scope != self._sibling_scope()
            or intent != self._group_intent_generation)
        self._new_diagnostic_attempt(payload)
        capture_generation = self._capture_generation()
        captured = self._capture_frame(obsolete, attempt_id=payload.get("_diagnosticAttemptId"))
        frame = _test_input_copy(self._full_frame(captured))
        frame.setflags(write=False)
        observation, observed_floor, floor_read = self._observe(engine, frame)
        self._remember_control_observation(frame, engine.pack.mode, observation, floor_read, captured=captured)
        detected = self._map_observed(engine, observation, floor_read)
        with self._lock:
            if obsolete() or not self._capture_is_current(captured.context, capture_generation):
                return None, self._receipt(action, payload, success=False, reason="group-choice-context-expired", stale=True)
            if not detected:
                self._probe_misses += 1
                self._revoke_render("map-not-observed")
                if self._probe_misses >= 2:
                    self.invalidate("map-closed", source="manual-group-probe")
                return None, self._receipt(action, payload, success=False, reason="map-not-observed")
            self._probe_misses = 0
            effective_floor = self._observe_floor_policy(floor_read, obsolete=obsolete)
            if (observed_floor is None or effective_floor != floor or self._floor_read_conflicts(floor_read, floor)):
                self._revoke_render("current-frame-floor-conflict" if observed_floor else "current-floor-unavailable")
                failure_receipt = self._receipt(action, payload, success=False, reason="current-floor-unavailable")
            else:
                if obsolete():
                    return None, self._receipt(action, payload, success=False, reason="group-choice-context-expired", stale=True)
                digest = hashlib.sha256(frame.tobytes()).hexdigest()
                generation = self._frame_generation + 1
                return dict(captured=captured, frame=frame, floor=floor, digest=digest,
                    created_at=self._monotonic(), capture_generation=capture_generation,
                    frame_id=f"{self._round}:{generation}:{digest[:16]}", observed_floor=self._observed_floor,
                    cycle_id=self._cycle, generation=generation, floor_read=copy.deepcopy(floor_read),
                    sourceScope=scope, sourceOwner=self._refresh_render_owner(), intent=intent), None
        self._terminal_failure_sample("current-floor-unavailable", payload, captured, lambda: not obsolete())
        return None, failure_receipt

    def _retry_desired_group_member(self, action, payload, cancelled, result):
        with self._lock:
            desired=self._desired_group_member
            native=self._identity_native
            if (desired is None or self._group_member_choice_status=="confirmed" or native is None
                    or desired[:3]!=(self._round,self._mode,frozenset(native.member_ids))
                    or self._group_choice_inflight is not None or self._pending_sibling is not None
                    or not self._active or not self._map_open or not self._identity_observation_current()):
                return result
            current=self.snapshot()
            request={k:current[k] for k in ("groupId","groupGeneration","cycleId","floor")}
            request["mapId"]=desired[3]
            request["_retryIntent"]=self._group_intent_generation
        choice=self._group_member_action("select_group_member",request,cancelled)
        return dict(choice,action=action,choiceAction="select_group_member",
                    requestContext=copy.deepcopy(result.get("requestContext",{})))

    def _select_s1_provisional(self, action, payload, cancelled, *, birth_ticket=None, request_id=None):
        # Fail stale clicks immediately even while another capture owns work.
        with self._lock:
            if self._s1_round_locked_map():
                return self._receipt(action, payload, success=False, reason="identity-locked")
            if birth_ticket is None:
                birth_ticket = (self._epoch, self._request_lifetime_generation, self._settings_generation)
            def owns_birth():
                return (not self._cancelled(cancelled) and birth_ticket == (
                    self._epoch, self._request_lifetime_generation, self._settings_generation))
            if not owns_birth() or self._capture_pending or self._s1_structure_ticket is None or not self._identity_observation_current():
                return self._receipt(action, payload, success=False, reason="stale-structure-candidate", stale=True)
            original_session, original_ticket = self._s1_structure_session, self._s1_structure_ticket
        with self._work:
            switch_from = None
            with self._lock:
                if self._s1_round_locked_map():
                    return self._receipt(action, payload, success=False, reason="identity-locked")
                if (not owns_birth() or self._capture_pending or self._s1_structure_session is not original_session
                        or self._s1_structure_ticket != original_ticket or not self._identity_observation_current()):
                    return self._receipt(action, payload, success=False, reason="stale-structure-candidate", stale=True)
                session = self._s1_structure_session
                if (action in ("previous_candidate", "next_candidate") and session is not None
                        and session.snapshot().get("currentStatus") in ("preferred-material-committed", "first-material-committed", "subset-unresolved")):
                    # Other candidates have no pose on this frame. A deliberate
                    # switch expands through a fresh full-catalogue observation.
                    switch_from = self._provisional_display_map_id
                    self._s1_candidate_preference = None
                    self._clear_private_pool()
                    rescan_owner = (birth_ticket[0], request_id if request_id is not None else object())
                    self._capture_pending = True
                    self._capture_pending_owner = rescan_owner
            if switch_from:
                try:
                    # Keep this user's original lifetime across the handoff.
                    # A nested dispatch could adopt a later close/new round.
                    rescanned = self._capture_and_solve("capture_now", {"forceCatalogue": True}, cancelled,
                        expected_epoch=birth_ticket[0])
                finally:
                    with self._lock:
                        if self._capture_pending_owner is rescan_owner:
                            self._capture_pending = False
                            self._capture_pending_owner = None
                if not rescanned.get("success"):
                    return dict(rescanned, action=action)
            with self._lock:
                session, ticket = self._s1_structure_session, self._s1_structure_ticket
                observation = self._last_observation or {}
                if (not owns_birth() or not self._active or not self._map_open or self._capture_pending
                        or session is None or ticket is None or not self._identity_observation_current()):
                    return self._receipt(action, payload, success=False, reason="stale-structure-candidate", stale=True)
                rows = self._automatic_candidate_rows
                if action == "select_candidate":
                    # A visual row must carry its originating observation.
                    if any(payload.get(key) != value for key, value in (
                        ("structureFrameId", self._frame_id), ("structureGeneration", self._frame_generation),
                        ("structureRoundId", self._round))):
                        return self._receipt(action, payload, success=False, reason="stale-structure-candidate", stale=True)
                    mid = payload.get("mapId")
                else:
                    ids = [row["mapId"] for row in rows]
                    if not ids:
                        return self._receipt(action, payload, success=False, reason="no-current-supported-candidates")
                    previous_id = switch_from or self._provisional_display_map_id
                    index = ids.index(previous_id) if previous_id in ids else 0
                    mid = ids[(index + (-1 if action == "previous_candidate" else 1)) % len(ids)]
                choice = session.choose_candidate(mid, ticket)
                if not choice.get("success") or choice.get("frameKey") != observation.get("digest"):
                    return self._receipt(action, payload, success=False, reason="structure-candidate-not-current", stale=True)
                self._s1_candidate_preference = None
                self._clear_private_pool()
                # Revoke old material without erasing the current support ticket.
                self._clear_s1_reference()
                old_token = self._render.get("token", "") if self._render else ""
                self._core.revoke_display(reason="provisional-candidate-switch")
                self._render = self._render_capture_context = None
                self._provisional_display_map_id = ""
                self._gate.select(mid)
                epoch, engine = self._epoch, self._engine
            self._notify("render-revoked", reason="provisional-candidate-switch", token=old_token)
            return self._solve_observation(action, payload, cancelled, engine, None, epoch,
                observation["captured"], observation["frame"], observation["floor"], observation["digest"],
                observation["capture_generation"], observation["generation"], observation["frame_id"],
                observation["cycle_id"], mid)

    def _preview_s1_candidate(self, action, payload, cancelled, *, birth_ticket=None):
        with self._lock:
            if not self._active or self._s1_round_locked_map():
                return self._receipt(action, payload, success=False, reason="identity-locked")
            pool = self._s1_private_pool
            if pool is None or not (2 <= len(pool.remaining) <= 3):
                return self._receipt(action, payload, success=False, reason="assisted-candidate-pool-unavailable")
            mid = str(payload.get("mapId") or "").strip()
            if not mid or mid not in pool.remaining:
                return self._receipt(action, payload, success=False, reason="candidate-not-in-remaining-pool")
            if not self._assisted_request_current(payload, cancelled, birth_ticket):
                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            self._s1_assisted_preview_map_id = mid
            self._s1_candidate_preference = (pool.scope, mid)
            if self._gate is not None:
                self._gate.select(mid)
            can_render = bool(
                self._map_open and self._engine is not None
                and self._last_observation is not None and self._identity_observation_current()
            )
            if not can_render:
                self._notify("s1-assisted-preview-changed", reason="assisted-preview-selected", candidateMapId=mid)
                return self._receipt(action, payload, success=True, reason="assisted-preview-selected", mapId=mid)
            observation = dict(self._last_observation)
            old_token = self._render.get("token", "") if self._render else ""
            self._clear_s1_reference()
            self._core.revoke_display(reason="s1-assisted-preview-switch")
            self._render = self._render_capture_context = None
            self._provisional_display_map_id = ""
            epoch, engine = self._epoch, self._engine
        self._notify("render-revoked", reason="s1-assisted-preview-switch", token=old_token)
        self._notify("s1-assisted-preview-changed", reason="assisted-preview-selected", candidateMapId=mid)
        with self._work:
            return self._solve_observation(action, payload, cancelled, engine, None, epoch,
                observation["captured"], observation["frame"], observation["floor"], observation["digest"],
                observation["capture_generation"], observation["generation"], observation["frame_id"],
                observation["cycle_id"], mid)

    def _lock_s1_candidate(self, action, payload, cancelled, *, birth_ticket=None):
        with self._lock:
            if not self._active or self._s1_round_locked_map():
                return self._receipt(action, payload, success=False, reason="identity-locked")
            pool = self._s1_private_pool
            if pool is None or not (2 <= len(pool.remaining) <= 3):
                return self._receipt(action, payload, success=False, reason="assisted-candidate-pool-unavailable")
            preview = self._assisted_preview(pool)
            requested = payload.get("mapId")
            # The live button confirms exactly the preview from its press.
            # An older explicit command may still name one remaining member.
            mid = preview if requested in (None, "") else str(requested).strip()
            if (not self._assisted_request_current(payload, cancelled, birth_ticket)
                    or "candidatePool" in payload and (not requested or mid != preview)):
                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            if not mid or mid not in pool.remaining:
                return self._receipt(action, payload, success=False, reason="candidate-not-in-remaining-pool")
            self._s1_manual_lock_previous_remaining = tuple(pool.remaining)
            self._s1_round_map_id = mid
            self._s1_round_manual_locked = True
            self._s1_assisted_preview_map_id = ""
            self._s1_candidate_preference = (pool.scope, mid)
            pool.remaining = (mid,)
            pool.locked_id = mid
            pool.eliminated = set(pool.map_ids) - {mid}
            pool.revision += 1
            if self._gate is not None:
                self._gate.select(mid)
            pool_snap = pool.snapshot()
            already_rendered = bool(
                self._render is not None and self._render.get("mapId") == mid
                and self._display_current(self._render)
            )
            if already_rendered:
                self._render.update(self._identity_fields())
                self._clear_s1_filter_cache()
                self._notify("private-experimental-locked", reason="manual-assisted-round-lock", **pool_snap)
                return self._receipt(action, payload, success=True, reason="manual-assisted-round-lock", mapId=mid)
            can_render = bool(
                self._map_open and self._engine is not None
                and self._last_observation is not None and self._identity_observation_current()
            )
            if not can_render:
                self._notify("private-experimental-locked", reason="manual-assisted-round-lock", **pool_snap)
                return self._receipt(action, payload, success=True, reason="manual-assisted-round-lock", mapId=mid)
            observation = dict(self._last_observation)
            epoch, engine = self._epoch, self._engine
        self._notify("private-experimental-locked", reason="manual-assisted-round-lock", **pool_snap)
        with self._work:
            return self._solve_observation(action, payload, cancelled, engine, None, epoch,
                observation["captured"], observation["frame"], observation["floor"], observation["digest"],
                observation["capture_generation"], observation["generation"], observation["frame_id"],
                observation["cycle_id"], mid)

    def _unlock_s1_candidate(self, action, payload, cancelled, *, birth_ticket=None):
        with self._lock:
            if (not self._assisted_request_current(payload, cancelled, birth_ticket)
                    or "mapId" in payload and payload["mapId"] != self._s1_round_map_id):
                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            if not self._active or not self._s1_round_locked_map() or not self._s1_round_manual_locked:
                return self._receipt(action, payload, success=False, reason="not-manually-locked")
            pool = self._s1_private_pool
            if pool is not None:
                prev = tuple(m for m in self._s1_manual_lock_previous_remaining if m in pool.map_ids)
                pool.remaining = prev if len(prev) >= 2 else tuple(pool.map_ids)
                pool.locked_id = ""
                pool.eliminated = set(pool.map_ids) - set(pool.remaining)
                pool.revision += 1
            self._s1_round_map_id = ""
            self._s1_round_manual_locked = False
            self._s1_assisted_preview_map_id = ""
            self._s1_manual_lock_previous_remaining = ()
            self._s1_candidate_preference = None
            old_token = self._render.get("token", "") if self._render else ""
            self._clear_s1_reference()
            self._core.revoke_display(reason="s1-manual-lock-reopened")
            self._render = self._render_capture_context = None
            self._provisional_display_map_id = ""
        self._notify("render-revoked", reason="s1-manual-lock-reopened", token=old_token)
        self._notify("s1-assisted-unlocked", reason="s1-manual-lock-reopened")
        return self._receipt(action, payload, success=True, reason="s1-manual-lock-reopened")

    def _manual_action(self, action, payload, cancelled, *, birth_ticket=None, request_id=None):
        if self._s1_provisional_enabled() and action in ("select_candidate", "previous_candidate", "next_candidate"):
            return self._select_s1_provisional(action, payload, cancelled,
                birth_ticket=birth_ticket, request_id=request_id)

        if action in ("set_floor", "cycle_floor"):
            return self._set_floor(action, payload, cancelled)
        if action in ("reselect_map", "map_reselection"):
            with self._lock:
                if self._s1_round_locked_map():
                    return self._receipt(action, payload, success=False, reason="identity-locked")
                if self._s1_provisional_enabled():
                    # Clear before waiting for work, so an old scan/ACK cannot
                    # restore the preference after explicit re-identification.
                    self._s1_candidate_preference = None
                    self._clear_private_pool()
                    self.invalidate("s1-candidate-reselection")
            with self._work:
                with self._lock:
                    epoch, mode, season = self._epoch, self._mode, self._season
                    engine = self._engine
                engine = engine or self._get_engine(mode, season)
                with self._lock:
                    if self._s1_round_locked_map():
                        return self._receipt(action, payload, success=False, reason="identity-locked")
                    if self._cancelled(cancelled) or epoch != self._epoch or mode != self._mode or season != self._season:
                        return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                    if self._gate is None:
                        from nightmare_candidate import RouteDisplayGate
                        self._engine = engine
                        self._attach_identity_engine(engine)
                        self._gate = RouteDisplayGate(engine.pack)
                        self._update_candidates([], self._floor)
                    selected = self._gate.confirmed_id or self._gate.selected_id
                    self._desired_group_member=None
                    self._group_member_choice_status=""
                    self._group_member_preference=None
                    if self._manual_group_choice is not None:
                        self.invalidate("manual-group-reselection")
                        self._reset_identity()
                        self._map_id = ""
                        self._gate.confirmed_id = None
                        self._selection_pending = True
                        self._reference_sheet = self._reference_capture_context = None
                    self._candidate_edit = True
                    self._gate.selected_id = selected
                    return self._receipt(action, payload, success=True, reason="candidate-reselection-opened")
        with self._lock:
            if self._s1_round_locked_map():
                return self._receipt(action, payload, success=False, reason="identity-locked")
            if self._gate is None or (not self._active and not self._candidate_edit):
                return self._receipt(action, payload, success=False, reason="candidate-control-unavailable")
            if action in ("previous_candidate", "next_candidate", "select_candidate"):
                if self._map_id and self._manual_map_lock_enabled():
                    self._candidate_edit = True
                if (self._map_id and (action == "select_candidate" and not self._candidate_edit
                        or action != "select_candidate" and not (
                            self._candidate_edit and self._manual_map_lock_enabled()))):
                    return self._receipt(action, payload, success=False, reason="identity-locked")
                if action == "select_candidate" and "structureFrameId" in payload:
                    session, ticket = self._s1_structure_session, self._s1_structure_ticket
                    observation = self._last_observation or {}
                    mid = payload.get("mapId")
                    if (not self._uses_universal_structure_recognition() or self._map_id or not self._map_open or self._capture_pending
                            or session is None or ticket is None
                            or payload.get("structureFrameId") != self._frame_id
                            or payload.get("structureGeneration") != self._frame_generation
                            or payload.get("structureRoundId") != self._round
                            or not self._identity_observation_current()):
                        return self._receipt(action, payload, success=False, reason="stale-structure-candidate", stale=True)
                    choice = session.choose_candidate(mid, ticket)
                    if not choice.get("success") or choice.get("frameKey") != observation.get("digest"):
                        return self._receipt(action, payload, success=False, reason="structure-candidate-not-current", stale=True)
                    self._gate.select(mid)
                    self._selection_pending = True
                    return self._receipt(action, payload, success=True, reason="structure-candidate-selected-awaiting-confirmation",
                        candidateMapId=mid, identityVerified=False, posePending=True)
                count = len(self._candidate_rows)
                if not count:
                    return self._receipt(action, payload, success=False, reason="no-candidates")
                if action == "select_candidate":
                    requested_id = payload.get("candidateMapId")
                    if requested_id is not None:
                        if type(requested_id) is not str:
                            return self._receipt(action, payload, success=False, reason="invalid-candidate-id")
                        index = next((i for i, row in enumerate(self._candidate_rows)
                                      if row["mapId"] == requested_id), -1)
                    else:
                        index = payload.get("index")
                    if type(index) is not int or not 0 <= index < count:
                        return self._receipt(action, payload, success=False, reason="invalid-candidate-index")
                else:
                    selected = next((i for i, row in enumerate(self._candidate_rows)
                                     if row["key"] == self._gate.selected_id), None)
                    step = -1 if action == "previous_candidate" else 1
                    index = ((selected if selected is not None else (0 if step < 0 else -1)) + step) % count
                key = self._candidate_rows[index]["key"]
                if key != self._gate.confirmed_id:
                    self.invalidate("candidate-selected")
                    self._selection_pending = True
                self._gate.select(key)
                return self._receipt(action, payload, success=True, reason="candidate-selected")
            if action != "confirm_route":
                return self._receipt(action, payload, success=False, reason="unsupported-action")
            manual_map_id = payload.get("mapId")
            if manual_map_id is not None:
                # Recheck on the worker after queue admission, under the same lock
                # that protects the gate. Identical IDs can belong to a new pack.
                if ("manualCatalogToken" in payload and (self._cancelled(cancelled)
                        or not self.manual_catalog_current(payload["manualCatalogToken"]))):
                    return self._receipt(action, payload, success=False, stale=True, reason="stale-manual-catalog")
                # The picker's choice enters through this same confirm branch:
                # select it exactly as a candidate, then let confirm_route own
                # identity, floor seeding and the fitting hand-off. Reject
                # before touching gate/floor state when no round is active.
                if not self._active:
                    return self._receipt(action, payload, success=False, reason="start-round-before-confirming-map")
                pack = getattr(self._engine, "pack", None)
                if type(manual_map_id) is not str or manual_map_id not in getattr(pack, "by_id", {}):
                    return self._receipt(action, payload, success=False, reason="invalid-manual-map")
                self._candidate_edit = True
                self._gate.select(manual_map_id)
            if not self._active:
                return self._receipt(action, payload, success=False, reason="start-round-before-confirming-map")
            if self._map_id and not self._candidate_edit:
                return self._receipt(action, payload, success=False, reason="identity-locked")
            needs_floor = not self._floor and not (self._manual_alignment and self._s1_floor_observer_available())
            if needs_floor and manual_map_id is not None:
                self._floor = str(self._manual_floor or getattr(pack, "default_entry_floor", "1"))
                self._floor_required = False
            if (needs_floor and not self._floor) or not self._gate.confirm():
                return self._receipt(action, payload, success=False, reason="candidate-or-floor-missing")
            selected = self._gate.confirmed_id
            self.invalidate("manual-identity-confirmed")
            if selected != self._map_id:
                self._core.reset_round(reason="manual-map-changed")
                self._group = None
            self._reset_identity()
            self._durable_map_id = selected
            self._identity_source = "manual"
            self._map_id = selected
            self._candidate_edit = False
            self._selection_pending = False
            confirmation = (self._epoch, self._engine, self._mode, self._round,
                            selected, self._floor, self._frame_generation)
        with self._work:
            try:
                result = self._solve_retained(action, payload, cancelled, expected_epoch=confirmation[0])
            except Exception as error:
                # Legacy also records a valid human identity when pose work raises.
                # Keep the dispatcher's existing pose error/revocation behavior,
                # and retain independent learning diagnostics in its receipt.
                learning = self._learn_confirmation(confirmation, cancelled)
                with self._lock:
                    stale_confirmation = confirmation[0] != self._epoch
                    if not stale_confirmation:
                        self.invalidate("manual-action-error")
                result = self._receipt(action, payload, success=False, stale=stale_confirmation,
                    reason=f"{type(error).__name__}:{error}", error=True,
                    unavailable=bool(getattr(error, "unavailable", False)),
                    **self._error_fields(error, action))
            else:
                learning = self._learn_confirmation(confirmation, cancelled)
            result["learning"] = learning
            if learning["status"] == "error":
                warning = ("标签已存，但记忆刷新失败" if learning["saved"]
                           else "学习标签保存失败")
                result["message"] = f"{result['message']}；{warning}：{learning['error']}"
            return result

    def _learn_confirmation(self, confirmation, cancelled):
        from client_learning import persist_manual_confirmation
        # No action payload can promote saved/replayed/fixture pixels to live
        # evidence. Automatic gate.confirm calls never enter this method.
        if self._season != "s0":
            return dict(status="skipped", reason="season-manual-learning-unregistered", saved=False)
        if self._evidence_kind != "live-client-capture":
            return dict(status="skipped", reason="non-live-evidence", saved=False)
        epoch, engine, mode, round_id, map_id, floor, generation = confirmation
        with self._lock:
            observation = self._last_observation
            if (self._cancelled(cancelled) or epoch != self._epoch
                    or engine is not self._engine or mode != self._mode or round_id != self._round
                    or not self._active or not self._map_open or map_id != self._map_id
                    or floor != self._floor or self._selection_pending
                    or observation is None or observation["frame_id"] != self._frame_id
                    or self._frame_generation != generation + 1):
                return dict(status="skipped", reason="confirmation-context-obsolete", saved=False)
            captured = observation["captured"]
            if not self._capture_is_current(captured.context, observation["capture_generation"]):
                return dict(status="skipped", reason="capture-context-changed", saved=False)
            # This is the acceptance point for the human label: invalidation
            # before this check rejects it; after acceptance the original write
            # drains even if the round closes. Retain the immutable captured
            # pixels/context, never read replacement state during disk IO.
            frame = observation["frame"]
            season = self._season
            bounds = tuple(captured.context.client_screen_bounds)
        # The existing worker/_work owns this one submission. Keep filesystem IO
        # and engine cache reload outside the hot state lock so snapshot/close
        # stay responsive. No later automatic result can retry this submission,
        # including after a partial write/reload failure.
        learning = persist_manual_confirmation(engine, map_id, floor, frame, bounds)
        learning.update(season=season, mode=mode, roundId=round_id, mapId=map_id, floor=floor)
        self._notify("memory-saved" if learning["status"] == "saved" else "memory-error",
                     reason=learning.get("error", "human-confirmed"), learning=learning)
        return learning

    def _set_floor(self, action, payload, cancelled):
        with self._lock:
            floors = self._available_floors()
            if not floors or (action == "cycle_floor" and not self._map_open):
                return self._receipt(action, payload, success=False, reason="floor-control-unavailable")
            if action == "cycle_floor":
                current = self._manual_floor or self._floor
                target = floors[(floors.index(current) + 1) % len(floors)] if current in floors else floors[0]
            else:
                value = payload.get("floor")
                target = None if value in (None, "", "auto") else str(value)
                if target is not None and target not in floors:
                    return self._receipt(action, payload, success=False, reason="unsupported-floor")
            if self._manual_alignment and target is None and not self._s1_floor_observer_available():
                return self._receipt(action, payload, success=False, reason="manual-floor-required")
            self.invalidate("floor-changed")
            self._manual_floor = target
            self._manual_override = target is not None
            self._floor_hard_locked = False
            self._manual_hold_until = self._monotonic() + MANUAL_FLOOR_HOLD_SECONDS if target else 0.0
            self._floor_observations = []
            self._floor_required = target is None and not self._observed_floor
            self._reset_provisional_floor(target or self._observed_floor)
            self._floor = target or self._observed_floor
            if self._manual_alignment:
                self._s1_floor_source = "unknown"
                self._observed_floor = ""
                self._s1_raw_floor = None
                if self._s1_floor_observer_available():
                    self._floor = ""
                    self._floor_required = True
                self._group = None
                self._core.reset_round(reason="manual-floor-target-changed")
            for row in self._candidate_rows:
                row["floor"] = self._floor
            floor_epoch = self._epoch
        # As in legacy select_floor, immediately attempt the target geometry.
        # The worker acquires a current frame; the sensor is kept separately;
        # neither the manual target nor an old pose can grant authorization.
        return self._solve_retained(action, payload, cancelled, expected_epoch=floor_epoch)

    def _solve_retained(self, action, payload, cancelled, *, acquire_current=True, expected_epoch=None):
        with self._lock:
            if expected_epoch is None:
                expected_epoch = self._epoch
            if expected_epoch != self._epoch or self._cancelled(cancelled):
                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            manual_alignment = self._manual_alignment
        if manual_alignment:
            return self._capture_manual_alignment(action, payload, cancelled, expected_epoch=expected_epoch)
        with self._lock:
            if expected_epoch != self._epoch or self._cancelled(cancelled):
                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            observation = self._last_observation
            if self._selection_pending:
                return self._receipt(action, payload, success=False, reason="candidate-awaiting-confirmation")
            if (not self._map_open or observation is None
                    or observation["frame_id"] != self._frame_id or not self._floor):
                return self._receipt(action, payload, success=True,
                    reason="identity-confirmed-pose-pending" if action == "confirm_route" else "floor-target-updated",
                    posePending=True)
            scope = (self._engine, self._group, self._epoch, self._frame_generation,
                     self._frame_id, self._cycle, self._map_id, self._floor)
        with self._work:
            engine, group, epoch, generation, frame_id, cycle, selected, floor = scope
            if self._cancelled(cancelled) or epoch != self._epoch:
                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            if acquire_current:
                # Geometry/foreground rechecks cannot establish pixel freshness.
                # Manual UI actions explicitly capture once in the same worker.
                return self._capture_and_solve(action, payload, cancelled, expected_epoch=epoch)
            entry_candidate = None
            if not selected:
                if self._manual_selection_unlocked():
                    return self._receipt(action, payload, success=True,
                        reason="manual-map-selection-pending", posePending=True,
                        manualSelectionPending=True)
                if engine.pack.mode == "difficult" and str(floor) == "2":
                    return self._receipt(action, payload, success=False,
                        reason="difficult-f2-entry-recognition-disabled", posePending=True)
                selected, entry_candidate, stale = self._rank_identity(engine, observation["frame"], floor,
                    epoch, frame_id, cancelled)
                if stale:
                    return self._receipt(action, payload, success=False, reason=str(stale), stale=True)
                if not selected:
                    if self._manual_map_lock_enabled():
                        return self._receipt(action, payload, success=True, reason="manual-map-lock-awaiting-choice",
                            posePending=True, manualMapLockPending=True)
                    if self._is_package_season():
                        return self._s1_structure_pending_receipt(action, payload)
                    grouped = self._identity_fields()["groupLocked"]
                    self._terminal_failure_sample("similar-group-pending" if grouped else "identity-not-uniquely-verified",
                        payload, observation["captured"], lambda: not self._cancelled(cancelled) and epoch == self._epoch
                            and frame_id == self._frame_id)
                    return self._receipt(action, payload, success=grouped,
                        reason="similar-group-pending" if grouped else "identity-not-uniquely-verified",
                        posePending=True)
            return self._solve_observation(action, payload, cancelled, engine, group, epoch,
                observation["captured"], observation["frame"], floor, observation["digest"],
                observation["capture_generation"], generation, frame_id, cycle, selected, entry_candidate)

    def snapshot(self):
        with self._lock:
            offline = self._offline.snapshot()
            capabilities = offline["savedFrameCapabilities"]
            report = capabilities[self._mode]
            # UI metadata consumes the existing admission report. Reopening
            # native package views here blocks Qt while holding the state lock.
            # Observation/dispatch still use the guarded native capability.
            floor_observer_available = self._s1_floor_observer_available(report=report)
            saved_ready = report["available"]
            live_gaps = tuple(report.get("liveGaps", ()))
            if not report.get("liveReady", self._season == "s0") and not live_gaps:
                live_gaps = (f"season-live-contract-unavailable:{self._season}",)
            candidate_ready = self._s1_candidate_available(report)
            ready = saved_ready and (not live_gaps or candidate_ready)
            guarded = (self._evidence_kind != "live-client-capture"
                       or callable(getattr(self._capture, "is_current", None)))
            # The picker is a separate intent from the advertised confirm_route
            # command. The latter stays tied to a selected candidate so the
            # existing "确认地图" buttons keep their auto/manual behavior.
            # A pick is allowed in both selection modes and with the map shut;
            # confirm_route(mapId) seeds identity/floor and leaves pose pending
            # until a current map frame exists.
            manual_pick_available = bool(
                self._active and (ready or self._manual_alignment) and self._engine is not None and self._gate is not None
                and not self._round_preparing and not self._capture_pending
                and self._group_choice_inflight is None and self._pending_sibling is None
                and not self._s1_round_locked_map())
            commands = list(offline["availableCommands"])
            commands += ["end_round", "close_map", "toggle_sheet_visibility"]
            if ready:
                commands.append("reselect_map")
            manual_ready = bool(self._is_package_season() and saved_ready and guarded and self._capture is not None)
            if manual_ready and not self._active and not self._round_preparing:
                commands.append("prepare_manual_alignment")
            if self._manual_alignment and self._active:
                commands.append("reselect_map")
                if self._map_id and (self._manual_floor or floor_observer_available):
                    commands.append("fit_manual_frame")
                    if (self._map_open or self.map_open_recovery_status().get("pending")) and floor_observer_available:
                        commands.append("observe_manual_floor")
            if self._candidate_edit and self._gate is not None:
                commands += ["select_candidate", "previous_candidate", "next_candidate"]
            if self._engine is not None:
                commands.append("set_floor")
            if self._active and self._map_open:
                commands.append("cycle_floor")
                if self._map_id or self._manual_selection_unlocked():
                    commands.append("reselect_map")
                if self._candidate_rows and (not self._map_id or self._candidate_edit
                        or self._manual_map_lock_enabled()):
                    commands.append("select_candidate")
                    if not self._map_id or self._manual_map_lock_enabled():
                        commands += ["previous_candidate", "next_candidate"]
                    if self._gate is not None and self._gate.selected_id and self._floor:
                        commands.append("confirm_route")
            if self._active and is_registered_identity_group(self._identity_native):
                if self._map_open and not self._floor_required and self._last_observation is not None:
                    commands.append("select_group_member")
            if self._transient_cycle_current() and self._transient_drag is None:
                commands.append("probe_map_after_drag")
            selected = next((i for i, row in enumerate(self._candidate_rows)
                             if self._gate is not None and row["key"] == self._gate.selected_id), -1)
            if self._capture is not None:
                commands.append("bind_capture")
                if ready and guarded:
                    commands += ["start_round", "toggle_round"]
                if ready and guarded:
                    commands.append("capture_now")
                    if self._active or self._round_preparing:
                        commands.append("map")
                    if self._map_open:
                        commands.append("refresh_map")
                        if self._native_s1_candidate_preview and self._s1_candidate_available(report):
                            commands.append("observe_candidate_floor")
            recovery = self.map_open_recovery_status()
            if recovery.get("pending"):
                commands.append("recover_map_open")
            stream_busy = bool(self._candidate_streaming_requested() and self._s1_provisional_enabled() and self._capture_pending)
            if stream_busy:
                commands = [cmd for cmd in commands if cmd not in ("select_candidate", "previous_candidate", "next_candidate", "confirm_route")]
            capture_state = getattr(self._capture, "snapshot", {}) if self._capture is not None else {}
            if callable(capture_state):
                capture_state = capture_state()
            metadata = ({key: copy.deepcopy(value) for key, value in self._render.items()
                         if key not in ("pixels",)} if self._render is not None else {})
            identity_fields = self._identity_fields()
            if (identity_fields.get("s1AssistedCandidates") and not stream_busy
                    and not self._s1_round_locked_map()):
                commands += ["preview_s1_candidate", "lock_s1_candidate"]
            if identity_fields.get("s1ManualRoundLocked") and self._active and not stream_busy:
                commands.append("unlock_s1_candidate")
            if self._s1_round_locked_map():
                commands = [cmd for cmd in commands if cmd not in (
                    "reselect_map", "map_reselection", "select_candidate", "previous_candidate",
                    "next_candidate", "confirm_route", "select_group_member")]
            return dict(**self._context(), epoch=self._epoch, cycleId=self._cycle, mapId=identity_fields["durableMapId"], floor=self._floor,
                mapName=self._map_label(identity_fields["durableMapId"]) if identity_fields["durableMapId"] else "",
                provisionalMapName=self._map_label(self._provisional_display_map_id) if self._provisional_display_map_id else "",
                generation=self._frame_generation, preferredProfileId=self._profile,
                effectiveProfileId=metadata.get("effectiveProfileId", ""),
                displayFallback=metadata.get("fallback", False), fallbackReason=metadata.get("fallbackReason", ""),
                engineConnected=True,
                liveEngineAvailable=bool(ready and guarded and self._capture is not None
                    and (self._season == "s0" or report.get("liveReady") is True)),
                recordedStructureCandidateAvailable=candidate_ready and self._evidence_kind == "recorded",
                recordedProvisionalDisplayEnabled=self._s1_provisional_enabled() and self._evidence_kind == "recorded",
                recordedStreamingEnabled=bool(self._recorded_s1_streaming and self._s1_provisional_enabled()),
                nativeCandidatePreviewAvailable=candidate_ready and self._native_s1_candidate_preview,
                candidateStructureAvailable=candidate_ready,
                candidateSupportedFloors=list(self._floor_contract().floor_ids) if (candidate_ready and self._floor_contract() is not None) else (["-1", "-2", "-3", "-4"] if candidate_ready else []),
                candidateUnvalidatedFloors=["-3", "-4"] if self._season == "s1" else [],
                candidateProvisionalDisplayEnabled=self._s1_provisional_enabled(),
                candidateStreamingEnabled=bool(self._candidate_streaming_requested() and self._s1_provisional_enabled()),
                structureScanInProgress=stream_busy,
                candidateSwitchUnavailableReason="current-scan-in-progress" if stream_busy else "",
                liveUnavailableReason=(capabilities[self._mode]["reason"] if not saved_ready else
                                       ";".join(live_gaps) if live_gaps else
                                       "capture-context-recheck-unavailable" if not guarded else
                                       "capture-provider-unavailable" if self._capture is None else
                                       capabilities[self._mode]["reason"] if not ready else ""),
                roundActive=self._active, roundPreparing=self._round_preparing, mapOpen=self._map_open,
                **self._failure_notice_fields(),
                fitReportingWaiting=(self._fit_reporting.scope == self._fit_reporting_scope()
                    and self._fit_reporting.waiting and not self._fit_reporting.succeeded),
                mapRecoveryPending=recovery.get("pending", False), mapRecovery=recovery,
                captureInProgress=self._capture_pending,
                mapSelectionMode=self._effective_map_selection_mode(),
                manualMapLockEnabled=self._manual_map_lock_enabled(),
                manualSelectionPending=bool(self._active and self._manual_selection_unlocked()),
                manualMapPickAvailable=manual_pick_available,
                manualAlignmentSession=self._manual_alignment,
                manualAlignmentAvailable=manual_ready,
                automaticFloorObservationAvailable=bool(self._manual_alignment and floor_observer_available),
                automaticFloorSupportedFloors=list(self._floor_contract().floor_ids) if (floor_observer_available and self._floor_contract() is not None) else (["-1", "-2", "-3", "-4"] if floor_observer_available else []),
                unvalidatedFloorPositions=["-3", "-4"] if self._season == "s1" else [],
                automaticIdentityAvailable=False if self._is_package_season() else bool(ready),
                targetFloor=self._floor, rawObservedFloor=self._s1_raw_floor,
                floorObservationReason=self._s1_floor_reason,
                mapObservationSource=("s1-current-frame" if self._manual_alignment and floor_observer_available
                                      else "manual-declaration" if self._manual_alignment else "automatic"),
                alignedVisible=self._aligned_visible,
                structureEvidence=(self._s1_structure_session.snapshot() if self._s1_structure_session is not None else {}),
                automaticCandidateRows=self._candidate_summary(),
                candidateRows=copy.deepcopy(self._candidate_rows), selectedCandidateIndex=selected,
                selectedCandidate=copy.deepcopy(self._candidate_rows[selected]) if selected >= 0 else {},
                **identity_fields, candidateEditMode=self._candidate_edit,
                poseAttempt=copy.deepcopy(self._pose_attempt), poseResult=copy.deepcopy(self._pose_result),
                siblingPending=self._pending_sibling is not None,
                pendingSiblingToken=self._pending_sibling["render"]["token"] if self._pending_sibling is not None else "",
                availableFloors=self._available_floors(), manualFloor=self._manual_floor,
                observedFloor=self._observed_floor,
                floorSource=self._current_floor_source(observer_available=floor_observer_available),
                floorRequired=self._floor_required, floorPolicyReason=self._last_floor_policy,
                manualFloorHoldRemaining=max(0.0, self._manual_hold_until - self._monotonic())
                    if self._manual_override and not self._floor_hard_locked else 0.0,
                pendingRenderToken=metadata.get("token", ""), eventDeliveryError=self._event_delivery_error,
                availableCommands=sorted(set(commands)), savedFrameCapabilities=capabilities,
                capture=copy.deepcopy(capture_state), render=metadata,
                displayAuthorized=bool(metadata), liveAuthorization=bool(metadata.get("liveAuthorization")),
                privateExperiment=(dict(self._s1_private_pool.snapshot(),
                    privateExperimental=self._native_s1_private_experiment,
                    privateResourceDigest=self._s1_private_pool.scope[4].resource_key) if self._s1_private_pool
                    else dict(privateExperimental=bool(self._native_s1_private_experiment and self._is_package_season() and not self._manual_alignment),
                        privateExperimentalLocked=False, privateLockMapId="", privatePoolMapIds=[])),
                message=self._message, core=self._core.snapshot(), evidenceKind=self._evidence_kind)

    def _candidate_summary(self):
        """UI identity rows, without repeated solver evidence trees.

        Ranking retains its full evidence internally. The Qt state transport is
        read repeatedly by controls/status bindings; copying every candidate's
        nested fit diagnostics here used to stall both presentation and floor
        events even after the worker had finished. Keep order, identities and
        verdicts unchanged, and never feed this UI projection back to ranking.
        """
        fields = ("key", "mapId", "identityKind", "groupId", "memberIds", "name",
                  "score", "identityHardGatePassed", "strongSuggestion", "reason",
                  "mode", "entryKind", "direction", "inliers", "identityElapsedMs",
                  "identityBudgetExceeded")
        rows = [{key: copy.deepcopy(row[key]) for key in fields if key in row}
                for row in self._automatic_candidate_rows]
        for row in rows:
            if row.get("mapId") and not row.get("groupId"):
                row["name"] = self._map_label(row["mapId"])
        return rows

    def _fit_reporting_scope(self, map_id=None, floor=None):
        return (self._epoch, self._mode, self._round, self._cycle,
                self._map_id if map_id is None else map_id,
                str(self._floor if floor is None else floor))

    def _begin_failure_opening(self, payload, *, new=False):
        """Own one notice lifetime independently of frame retries and close epoch."""
        with self._lock:
            context = (self._season, self._mode, self._profile, self._round,
                       self._settings_generation, id(self._engine))
            row = self._failure_opening
            if new or row is None or row['closed'] or row['context'] != context:
                row = self._failure_opening = dict(openingId=uuid4().hex,
                    resourceIdentity=f'{id(self._engine)}:{self._settings_generation}',
                    context=context, closed=False, succeeded=False, succeededScope=None,
                    lastReason='', lastReasonScope=None)
            payload['_diagnosticOpeningId'] = row['openingId']

    def _failure_notice_fields(self):
        row = self._failure_opening
        return dict(openingId=row['openingId'], resourceIdentity=row['resourceIdentity']) if row else {}

    def failure_event_is_current(self, event):
        """Queued notices cannot borrow another opening, resource or round."""
        if not isinstance(event, dict):
            return False
        with self._lock:
            row = self._failure_opening
            if row is None or row['succeeded']:
                return False
            if any(event.get(key) != row[key] for key in ('openingId', 'resourceIdentity')):
                return False
            if row['context'][:5] != (self._season, self._mode, self._profile,
                                      self._round, self._settings_generation):
                return False
            if self._engine is not None and id(self._engine) != row['context'][5]:
                return False
            if event.get('event') == 'map-fit-incomplete':
                return bool(row['closed'] and event.get('reportId') == row['openingId'])
            return bool(not row['closed'] and event.get('frameId') == self._frame_id)

    def _finish_failure_opening(self, reason, report):
        row = self._failure_opening
        if row is None or row['closed']:
            return False
        self._remember_opening_success()
        current_map = self._provisional_display_map_id or self._map_id or (self._render or {}).get('mapId') or ''
        row['succeeded'] = bool(row['succeeded'] and row['succeededScope'] is not None
            and row['succeededScope'][0] == current_map
            and (not self._floor or row['succeededScope'][1] == str(self._floor)))
        row['closed'] = True
        if row['succeeded']:
            return False
        scope = row['lastReasonScope']
        if not scope or scope[0] != current_map or self._floor and scope[1] != str(self._floor):
            row['lastReason'] = ''
        from client_fit_reporting import reportable_opening_reason
        if not report and not reportable_opening_reason(row['lastReason']):
            return False
        details = dict(self._failure_notice_fields(), terminal=True,
            reportId=row['openingId'], terminationReason=reason, lastReason=row['lastReason'])
        if report is not None:
            details['fitReport'] = report
        self._notify('map-fit-incomplete', reason='map-fit-incomplete', **details)
        return True

    def _remember_opening_success(self):
        row = self._failure_opening
        render = self._render
        if row is None or row['closed'] or render is None:
            return
        # Reporting consumes the existing current-frame display grant. A legal
        # provisional fit is still a delivered fit; this never confirms identity
        # or changes any display authorization.
        if (self._display_current(render)
                and render.get('mapId') == (self._provisional_display_map_id or self._map_id)
                and str(render.get('floor')) == str(self._floor)):
            row['succeeded'] = True
            row['succeededScope'] = (render['mapId'], str(self._floor))
            row['lastReason'] = ''
            row['lastReasonScope'] = None

    def invalidate(self, reason="invalidated", *, source="", input_sequence=None):
        """Revoke immediately; return whether this close emitted a fit summary."""
        with self._lock:
            # A map close revokes aligned pixels. Hand the last verified frame
            # to the player worker once, even if UI delivery trails the close.
            if reason in ("map-closed", "escape"):
                if self._render is not None and self._reference_sheet is not None:
                    sheet = self._reference_sheet
                    anchor = self.player_anchor_source(sheet["token"], None)
                    self._closed_player_anchor = (sheet["token"], self._reference_owner_context(sheet),
                        self._render_capture_context, anchor) if anchor else None
            else:
                self._closed_player_anchor = None
            # A static reference is explicitly historical, not a retained
            # pose. Normal reopen must not blank it while acquiring fresh
            # evidence; conflict/reselection/context boundaries still revoke.
            keep_static_floor_intent = (self._native_s1_final_round_lock
                and reason in ("game-floor-control-intent", "floor-changed", "floor-unknown"))
            if keep_static_floor_intent:
                self._floor_required = True
            if not keep_static_floor_intent and reason not in ("map-closed", "escape", "foreground-lost", "map-key-open",
                              "s1-provisional-open-intent"):
                self._clear_s1_reference()
            if any(word in reason for word in ("resource", "context", "settings", "identity", "reselection", "candidate-selected", "end-round", "end_round", "reset_round", "stop_round")):
                self._s1_candidate_preference = None
                self._clear_private_pool()
            if any(word in reason for word in ("resource", "context", "end-round")):
                for handle in self._stream_priority_handles.values():
                    handle.invalidate()
                self._stream_priority_handles.clear()
            self._provisional_display_map_id = ""
            if self._candidate_preview_requested() and self._is_package_season():
                self._capture_pending = False
                self._capture_pending_owner = None
            self._map_recovery = None
            if self._s1_structure_session is not None:
                self._s1_structure_session.revoke_current()
                self._s1_structure_ticket = None
                self._automatic_candidate_rows = []
                for row in self._candidate_rows:
                    row["structureSupported"] = False
            self._failure_capture_stamp = None
            self._failure_control_observation = None
            if self._diagnostics is not None:
                self._diagnostics.record("invalidate", reason=str(reason), source=source, epoch=self._epoch,
                    season=self._season, mode=self._mode, mapId=self._map_id, floor=str(self._floor), frameId=self._frame_id,
                    roundId=self._round, cycleId=self._cycle, probeMisses=self._probe_misses)
            # Finalize only a real close. Other boundaries discard an incomplete
            # segment; they are not evidence that an opening failed.
            self._fit_reporting.select(self._fit_reporting_scope())
            terminal = reason in ("map-closed", "escape", "end_round", "input-end_round", "stop_round", "reset_round", "cancel")
            report = self._fit_reporting.close() if terminal else None
            self._fit_reporting.discard()
            reported = self._finish_failure_opening(reason, report) if terminal else False
            if report is not None and not reported and self._failure_opening is None:
                self._notify("map-fit-incomplete", reason="map-fit-incomplete", fitReport=report)
            if not terminal and any(word in str(reason) for word in
                    ('resource', 'context', 'settings', 'mode', 'floor', 'identity', 'reselection', 'candidate', 'binding')):
                self._failure_opening = None
            previous_token = self._render.get("token", "") if self._render is not None else ""
            self._transient_drag = None
            if reason in ("map-closed","escape","foreground-lost","capture-context-changed","floor-unknown") or any(
                    marker in str(reason) for marker in ("round","resource","identity","candidate","mode","reselection")):
                self._transient_cycle = None
            self._discard_sibling()
            self._group_intent_generation += 1
            self._group_choice_inflight = None
            if reason != "game-floor-control-intent":
                self._game_floor_intent = None
                self._floor_click_epoch_span = None
            if reason == "custom-gallery-changed":
                self._reference_sheet = self._reference_capture_context = None
            self._epoch += 1
            sequenced_s1_close = (self._candidate_preview_requested() and self._is_package_season()
                and reason == "map-closed" and type(input_sequence) is int
                and input_sequence == self._last_map_input_sequence)
            if reason != "s1-provisional-open-intent" and not sequenced_s1_close:
                self._request_lifetime_generation += 1
                # Requests that arrived before this hard boundary cannot take a
                # fresh birth snapshot after waiting for the state lock.
                owners = getattr(self._dispatch_owners, "arrivals", ())
                # A command fences only earlier arrivals, not newer commands
                # already waiting for its state lock. External resource/settings
                # boundaries have no command owner and fence the current queue.
                boundary = owners[-1] if owners else next(self._dispatch_serials)
                self._dispatch_cutoff = max(self._dispatch_cutoff, boundary)
            # Revocation must finish even when the admitted resources have
            # disappeared. Their capability is metadata, not a new observation.
            floor_report = (self._offline.snapshot()["savedFrameCapabilities"][self._mode]
                if self._manual_alignment else None)
            if self._manual_alignment and self._s1_floor_observer_available(report=floor_report):
                self._observed_floor = ""
                self._s1_raw_floor = None
                self._s1_floor_source = "unknown"
                self._s1_floor_reason = str(reason)
                self._floor = ""
                self._floor_required = True
            self._core.close(reason=str(reason))
            self._render = None
            self._render_capture_context = None
            if reason in ("map-closed", "escape", "foreground-lost", "capture-context-changed", "floor-unknown"):
                self._map_open = False
            if "resource" in str(reason):
                self._manual_alignment = False
                self._active = self._map_open = self._round_preparing = False
                self._prepared_round_ready = False
                self._core.reset_round(reason=str(reason))
                self._group = self._engine = None
                self._clear_candidates()
                self._map_id, self._floor = "", ""
                self._offline.invalidate_resources()
                if self._capture is not None:
                    self._capture.disable()
            self._message = str(reason)
            self._publish_game_pointer_context_locked()
            # Only an actual map-close decision reconciles the physical key
            # toggle. An unsupported floor revokes authority, not physical
            # map-open intent; display/focus/resource invalidations are not closes.
            # Build/emit while holding this lifetime lock so a newer request
            # cannot lend its sequence or context to an older close decision.
            capture = getattr(self._capture, "snapshot", {})
            capture = capture() if callable(capture) else capture
            self._notify("render-revoked", reason=str(reason), token=previous_token,
                **({'invalidationOrigin': source} if source else {}),
                mapClosed=reason in ("map-closed", "escape"),
                inputSequence=self._last_map_input_sequence,
                inputWindow=str(capture.get("hwnd", "")))
            return reported or report is not None

    def set_event_callback(self, callback):
        """Install a thread-safe emitter only; it must queue work to Qt's owner."""
        if callback is not None and not callable(callback):
            raise TypeError("event callback must be callable or None")
        with self._lock:
            self._event_callback = callback

    @staticmethod
    def _private_diagnostic_fields():
        return ("privateExperimental", "privateExperimentalLocked", "privateLockMapId",
            "privatePoolMapIds", "privateEliminatedMapIds", "privateObservationCount",
            "privatePoolBefore", "privatePoolAfter", "privateContradictedMapIds", "privateUnknownMapIds",
            "privateResourceDigest", "privateCoordinateReason", "privateCoordinateVerified", "privateCoordinateBasis",
            "privateScaleRange", "privateCoordinateErrorPx", "privateHypothesisCount", "privateGateStatus",
            "privateGateReason", "privateGateMs", "privateObservationMs", "privateCompareMs", "privateTotalMs",
            "privateFrameDigest", "privateScanMs", "privateMaterialMs", "privatePoseDomainNarrow",
            "privatePoolId", "privatePoolRevision", "privateRecoveryRevision", "privateRecoveryPending",
            "privatePreviousLockMapId")

    def _notify(self, event, *, reason="", token="", **extra):
        with self._lock:
            callback = self._event_callback
            packet = dict(event=event, reason=reason, token=token, epoch=self._epoch,
                **self._context(), mapId=self._map_id, floor=self._floor,
                cycleId=self._cycle, generation=self._frame_generation,
                alignedVisible=self._aligned_visible, **extra)
            for key, value in self._failure_notice_fields().items():
                packet.setdefault(key, value)
            if event in ('render-ready', 'identity-committed', 'sibling-committed', 'render-material-accepted'):
                self._remember_opening_success()
            if (event == 'map-fit-retry' and self._failure_opening is not None
                    and not self._failure_opening['closed']):
                self._failure_opening['lastReason'] = str(reason)
                self._failure_opening['lastReasonScope'] = (self._map_id, str(self._floor))
            if self._diagnostics is not None:
                packet["producedAt"] = time.monotonic()
                self._diagnostics.record("runtime-event", eventName=event, reason=reason, token=token,
                    producedAt=packet["producedAt"], season=self._season, mode=self._mode, mapId=self._map_id,
                    floor=str(self._floor), frameId=self._frame_id, epoch=self._epoch,
                    roundId=self._round, cycleId=self._cycle, generation=self._frame_generation,
                    **{key: extra[key] for key in ("candidateReuse", "scanSkipped", *self._private_diagnostic_fields()) if key in extra})
        if callback is not None:
            try:
                callback(packet)
                with self._lock:
                    self._event_delivery_error = ""
            except Exception as error:
                with self._lock:
                    self._event_delivery_error = f"{type(error).__name__}:{error}"[:256]

    def _revoke_s1_current_candidates(self, *, preserve_reference=False, preserve_material=False):
        """Called under the lifetime lock before acquisition and on revocation."""
        if not preserve_reference:
            self._clear_s1_reference()
        if not preserve_material:
            self._provisional_display_map_id = ""
        if self._s1_structure_session is not None:
            self._s1_structure_session.revoke_current()
            self._s1_structure_ticket = None
            self._automatic_candidate_rows = []
            for row in self._candidate_rows:
                row["structureSupported"] = False

    def _revoke_render(self, reason):
        """Revoke presentation without invalidating the current worker lifetime."""
        with self._lock:
            self._revoke_s1_current_candidates(
                preserve_reference=(reason in ("new-capture", "new-provisional-capture")
                    or self._native_s1_final_round_lock
                    and reason not in ("s1-candidate-excluded", "private-contradiction-recovery")))
            token = self._render.get("token", "") if self._render is not None else ""
            self._discard_sibling()
            self._core.revoke_display(reason=reason)
            self._render = None
            self._render_capture_context = None
        self._notify("render-revoked", reason=reason, token=token)

    def latest_map_frame(self):
        """(BGR frame, mode, fixed floor read) of the last open-map frame, or None."""
        return self._latest_map_frame

    def configure_settings(self, settings):
        """Update explicit solver preferences; mode/profile use set_context."""
        with self._lock:
            variant_changed = settings.get("zhan10CoffinVariantId", "variant-01") != self._settings.get("zhan10CoffinVariantId", "variant-01")
            numbers_changed = settings.get("routePointNumbers", False) != self._settings.get("routePointNumbers", False)
            from map_landmarks import SETTING_KEYS, LandmarkPreferences, set_preferences
            landmarks_changed = any((settings.get(key, True) is not False) != (self._settings.get(key, True) is not False)
                                    for key in SETTING_KEYS)
            # Display-only S1 room names/minecarts; set before display work is retired.
            set_preferences(LandmarkPreferences.from_settings(settings))
            numbers_display_changed = ((numbers_changed and self._profile.startswith("custom:"))
                                       or (landmarks_changed and self._season == "s1"))
            # An author preference for another context cannot retire a captured
            # frame in this one. Keep the full saved map for later context changes.
            route_fields = {'contextRouteProfiles', 'modeRouteProfiles', 'routeProfileId'}
            tracker_fields = {'playerRole', 'playerWeaponEnabled', 'playerChargeButton',
                              'playerLoadLevel', 'playerDashSeconds', 'playerTreasureRoute',
                              'playerTrackingEnabled', 'playerTrackingFaction'}
            settings_changed = (selected_profile(settings, self._mode, self._season)
                                != selected_profile(self._settings, self._mode, self._season)
                                or any(settings.get(k) != self._settings.get(k)
                                       for k in (settings.keys() | self._settings.keys()) - route_fields - tracker_fields))
            solver_changed = self._s1_solver_policy(settings) != self._s1_solver_policy(self._settings)
            self._settings = copy.deepcopy(dict(settings))
            if solver_changed:
                self._s1_solver_policy_generation += 1
            if settings_changed:
                self._settings_generation += 1
                if (solver_changed and self._candidate_preview_requested() and self._uses_universal_structure_recognition()
                        and not self._durable_map_id):
                    # Solver changes revoke identity evidence. Display-only saves
                    # retire stale presentation work through its own generation,
                    # without clearing the native round pool or pose proposals.
                    self._s1_candidate_pose_hint = None
                    self._s1_steady_scales.clear()
                    self.invalidate("s1-candidate-settings-changed")
            if variant_changed or numbers_display_changed:
                self._display_generation = self._display_generation + 1
                if (self._profile, self._map_id, str(self._floor)) == ("zhan10-coffin", "nightmare-01", "1"):
                    # Retain identity, floor and canonical pose. Only presentation
                    # authority expires; the next normal refresh revalidates it.
                    self._revoke_render("coffin-variant-changed")
            visible = bool(settings.get("sheetVisibilityEnabled", self._aligned_visible))
            changed = visible != self._aligned_visible
            self._aligned_visible = visible
            self._publish_game_pointer_context_locked()
        if changed:
            self._notify("aligned-visibility-changed", reason="settings-updated")
        if numbers_display_changed:
            # Retain the verified pose for display-only reprojection. Public
            # payloads reject the old generation immediately, including while
            # a slower worker is still preparing the replacement pixels.
            self._notify("render-revoked", reason="route-point-numbers-changed")

    def manual_catalog_current(self, token):
        """The picker may use this check without enumerating maps or touching files."""
        with self._lock:
            cache = self._manual_map_thumbnail_cache
            return bool(token and token == cache.get("token")
                        and cache.get("pack") is getattr(self._engine, "pack", None)
                        and cache.get("scope", ())[:4] == (self._season, self._mode, self._profile, self._round))

    def manual_map_catalog(self):
        """Read-only picker catalog for the current mode/profile.

        Identity ranking is deliberately not invoked. The returned identity is
        compared by the picker so a late result after a mode/resource change
        cannot present stale maps.

        Only the already-prepared engine is read. Constructing a mode factory
        here would be heavy, uncached and would serialize with capture under
        ``_work``; a pick before resources are ready reports that state.
        """
        # The engine is assigned under the state lock before a round becomes
        # active, and its pack is immutable afterwards. Copy the map sequence
        # under that lock, then build the read-only rows without holding either
        # the state lock or the capture/solver work lock.
        with self._lock:
            season, mode, profile, engine = self._season, self._mode, self._profile, self._engine
            pack = getattr(engine, "pack", None) if engine is not None else None
            if (pack is None or getattr(pack, "mode", mode) != mode
                    or not getattr(pack, "maps", None)):
                return dict(season=season, mode=mode, profileId=profile, available=False,
                            message="当前模式的地图资源未就绪，暂时不能选图")
            items = list(pack.maps)
            default_entry_floor = str(getattr(pack, "default_entry_floor", "1"))
            native = getattr(engine, "qt_native_context", None)
            round_id = self._round
            scope = (season, mode, profile, round_id, tuple((str(item.id), str(getattr(item, "name", "") or ""),
                                           str(getattr(item, "direction", "") or ""))
                                          for item in items))
            cache = self._manual_map_thumbnail_cache
            if cache.get("pack") is not pack or cache.get("scope") != scope:
                cache.clear()
                cache.update(pack=pack, scope=scope, rows={}, token=uuid4().hex)
            token = cache["token"]
            cached_thumbnails = dict(cache["rows"])
        # File checks are worker-side (this method is the picker's catalog
        # provider); the UI only receives URIs. Cache only resolved paths and
        # key them to the exact pack and catalog identity so a mode/resource
        # change can never reuse the previous pack's thumbnails.
        resolved = {}
        for item in items:
            map_id = str(item.id)
            if map_id in cached_thumbnails:
                continue
            try:
                path = manual_map_thumbnail_source(pack, item, mode, native)
            except Exception:
                path = None
            if path is not None:
                resolved[map_id] = str(path)
        if resolved:
            with self._lock:
                cache = self._manual_map_thumbnail_cache
                if self._engine is engine and self.manual_catalog_current(token):
                    cache["rows"].update(resolved)
        maps = []
        for item in items:
            map_id = str(item.id)
            path = resolved.get(map_id) or cached_thumbnails.get(map_id) or ""
            if path and not Path(path).is_file():
                path = ""
            stamp = ""
            if path:
                try:
                    stat = Path(path).stat()
                    stamp = f"{stat.st_mtime_ns}-{stat.st_size}"
                except OSError:
                    path = ""
            maps.append(dict(id=map_id, name=str(getattr(item, "name", "") or ""),
                             direction=str(getattr(item, "direction", "") or ""),
                             thumbnailPath=path, thumbnailStamp=stamp))
        identity = dict(season=season, mode=mode, profileId=profile, roundId=round_id, catalogToken=token,
                        maps=[(row["id"], row["name"], row["direction"]) for row in maps])
        return dict(season=season, mode=mode, profileId=profile, roundId=round_id, available=True, identity=identity, maps=maps,
                    defaultEntryFloor=default_entry_floor)

    def _reproject_route_display(self, action, payload, cancelled):
        """A saved author changes pixels/basis only, never runs a pose sensor."""
        import numpy as np
        from types import SimpleNamespace
        from client_route_reprojection import prepare_route_reprojection
        from round_layer_group_commit import rebase_group_display_tracking
        with self._work:
            with self._lock:
                engine, profile, map_id, floor = self._engine, self._profile, self._map_id, self._floor
                generation = self._display_generation
                scope = (self._epoch, self._round, self._cycle, self._frame_id, engine, profile, map_id, floor, generation)
                source = self._render
                sheet = self._reference_sheet
                pose_current = bool(source and self._display_current(source)
                    and self._capture_is_current(self._render_capture_context, source.get("captureGeneration")))
                candidate_proposal = None
                if (not map_id and self._s1_provisional_enabled() and pose_current
                        and source.get("candidateDisplayOnly") and not source.get("transient")
                        and source.get("mapId") == self._provisional_display_map_id):
                    proposal = self._remember_proposals.get(source["token"])
                    session = self._s1_structure_session
                    if (proposal is not None and proposal.get("candidateOnly")
                            and proposal.get("candidateSession") is session and session is not None
                            and proposal.get("candidateTicket") == self._s1_structure_ticket
                            and session.choose_candidate(source["mapId"], self._s1_structure_ticket).get("success")):
                        # Local display target only. Never write _map_id, a gate,
                        # durable identity or a fresh canonical pose from this.
                        map_id = source["mapId"]
                        candidate_proposal = proposal
                if (not map_id and sheet is not None and sheet.get("s1CandidateReference")
                        and self._s1_reference_current(sheet, check_display=False)):
                    # Closed-map author changes need no current pose and must
                    # not promote a candidate into the legacy identity owner.
                    map_id = sheet["mapId"]
                if not self._active or engine is None or not map_id or not floor:
                    return self._receipt(action, payload, success=True, reason="context-updated")
                source_context = self._render_capture_context
                sheet_context = self._reference_capture_context
                staged_group = copy.deepcopy(self._group)
                variant = self._settings.get("zhan10CoffinVariantId", "variant-01")
                canonical = source["canonicalMatrix"] if pose_current else None
            try:
                prepared = prepare_route_reprojection(engine, map_id, floor, profile, canonical, variant_id=variant)
                layer = prepared["layer"]
                if staged_group is not None:
                    owner = SimpleNamespace(
                        _effective_route_profile=lambda *args: profile,
                        _shared_display_layer=lambda pref, mid, fl: prepare_route_reprojection(
                            engine, mid, fl, pref, variant_id=variant)["layer"],
                        _shared_display_bridge=lambda pref, mid, fl: prepare_route_reprojection(
                            engine, mid, fl, pref, variant_id=variant)["layer"]["matrixDisplayToReference"])
                    rebase_group_display_tracking(owner, staged_group, map_id, layer.get("effectiveProfileId", "shared-structure"))
                pixels = self._display_rgba(layer)
            except Exception as error:
                with self._lock:
                    if scope == (self._epoch, self._round, self._cycle, self._frame_id, self._engine,
                            self._profile, self._map_id, self._floor, self._display_generation):
                        self._render = self._render_capture_context = None
                        self._reference_sheet = self._reference_capture_context = None
                return self._receipt(action, payload, success=False, reason=f"route-display-reprojection-failed:{error}")
            with self._lock:
                if (self._cancelled(cancelled) or scope != (self._epoch, self._round, self._cycle,
                        self._frame_id, self._engine, self._profile, self._map_id, self._floor,
                        self._display_generation)):
                    return self._receipt(action, payload, success=False, reason="stale-display-settings", stale=True)
                if (sheet is not None and sheet.get("s1CandidateReference")
                        and (self._reference_sheet is not sheet
                             or not self._s1_reference_current(sheet, check_display=False))):
                    return self._receipt(action, payload, success=False, reason="stale-reference-context", stale=True)
                if candidate_proposal is not None:
                    session = candidate_proposal["candidateSession"]
                    if (session is not self._s1_structure_session
                            or candidate_proposal["candidateTicket"] != self._s1_structure_ticket
                            or not session.choose_candidate(map_id, self._s1_structure_ticket).get("success")):
                        return self._receipt(action, payload, success=False, reason="stale-candidate-display", stale=True)
                metadata = dict(profileId=profile, preferredProfileId=profile,
                    effectiveProfileId=layer.get("effectiveProfileId", layer["routeProfileId"]),
                    resourceIdentity=layer["resourceIdentity"], displayKind=layer["displayKind"],
                    displayLabel=layer["displayLabel"], routeProfileId=layer["routeProfileId"],
                    authorStatus=layer.get("authorStatus", "none"), fallback=layer.get("fallback", False),
                    fallbackReason=layer.get("fallbackReason", ""), variantId=layer.get("variantId"),
                    displayGeneration=generation, referencePath=layer.get("referencePath", ""))
                if sheet is not None:
                    self._reference_sheet = dict(sheet, **metadata)
                    self._reference_sheet.update(token=uuid4().hex, pixels=pixels,
                        playerDisplayBridge=layer["matrixDisplayToReference"].tolist())
                    self._reference_capture_context = sheet_context
                render_token = ""
                if (pose_current and self._render is source and self._display_current(source)
                        and self._capture_is_current(source_context, source.get("captureGeneration"))):
                    self._render = dict(source, **metadata)
                    display_matrix = prepared["matrixSourceToClient"].copy()
                    if self._transient_cycle_current():
                        offset = self._transient_cycle["offset"]
                        display_matrix[:2,:] += np.asarray(offset)[:,None] * display_matrix[2:3,:]
                    self._render.update(token=uuid4().hex, pixels=pixels,
                        matrix=display_matrix.tolist(),
                        routeWidth=pixels.shape[1], routeHeight=pixels.shape[0])
                    self._render_capture_context = source_context
                    render_token = self._render["token"]
                    if candidate_proposal is not None:
                        # New pixels require a new ACK, bound to the already
                        # current native frame/fit. The retired token cannot ACK.
                        self._register_material_proposal(self._render,
                            candidate_proposal["frame"], candidate_proposal["fit"],
                            candidate_proposal["captured"], None, candidate_only=True,
                            player_structure=candidate_proposal.get("playerStructure"))
                else:
                    self._render = self._render_capture_context = None
                if self._group is not None and staged_group is not None:
                    self._group.tracking_by_floor = staged_group.tracking_by_floor
                    self._group.tracking = staged_group.tracking
                    self._group.render_profile_verified_floors = staged_group.render_profile_verified_floors
                    self._group.route_profile_id = staged_group.route_profile_id
                    self._group.displayed_overlay = None
            if render_token:
                self._notify("render-ready", reason="route-display-reprojected", token=render_token, unchanged=False)
            self._notify("reference-ready", reason="route-display-reprojected")
            return self._receipt(action, payload, success=True, reason="route-display-reprojected", renderToken=render_token)

    def route_preferences_metadata(self):
        from client_route_preferences import coffin_variant_metadata
        with self._lock:
            context = (self._engine, self._mode, self._profile, self._map_id, self._floor)
            season = self._season
        return coffin_variant_metadata(*context, season=season)

    def route_preferences_context(self):
        with self._lock:
            return dict(season=self._season, mode=self._mode, profileId=self._profile, mapId=self._map_id,
                        floor=str(self._floor), resourceIdentity=str(id(self._engine)))

    def configure_failure_sampling(self, *, event_path, build_fingerprint, source_commit=""):
        self._failure_samples.configure(event_path=event_path,
            build_fingerprint=build_fingerprint, source_commit=source_commit)

    def set_failure_sampling_enabled(self, enabled):
        self._failure_samples.enabled = enabled is True
        if not self._failure_samples.enabled:
            self._failure_capture_stamp = None

    def set_automatic_failure_sampling_enabled(self, enabled):
        self._failure_samples.automatic_enabled = enabled is True
        if not enabled:
            self._failure_capture_stamp = None
            self._failure_control_observation = None

    def _automatic_failure_sample(self, reason, *, captured=None, attempt_id=None, current=None, diagnostic=None):
        """Diagnostic-only reuse of the existing guarded capture; never recapture."""
        try:
            return self._record_automatic_failure_sample(reason, captured=captured, attempt_id=attempt_id, current=current, diagnostic=diagnostic)
        except Exception as error:
            result = dict(saved=False, sampling='automatic', missingReason='sample-preparation-error', error=type(error).__name__)
            try:
                self._notify('automatic-failure-sample', reason='metadata-only', failureSample=result)
            except Exception:
                pass
            return result


    def shutdown(self):
        self.stop_private_evidence()
        self.set_automatic_failure_sampling_enabled(False)
        self.set_failure_sampling_enabled(False)
        self.dispatch("end_round")
        if self._capture is not None:
            self._capture.shutdown()

    def render_payload(self, token):
        with self._lock:
            row = self._render
            if (row is None or row["token"] != token or not self._display_current(row)
                    or row.get("displayGeneration") != self._display_generation):
                return None
            if not self._capture_is_current(self._render_capture_context, row.get("captureGeneration")):
                self.invalidate("capture-context-changed")
                return None
            return {key: value if key == "pixels" else copy.deepcopy(value) for key, value in row.items()}

    def _observe_map_open(self, action, payload):
        """Bind the centre assumption to the opening observation, never a later fit."""
        if not self._map_open:
            self._cycle += 1
            opening = (action in ("map", "recover_map_open") or payload.get("s1OpenEdge")
                       or (action == "observe_manual_floor" and "recoveryId" in payload))
            self._player_opening_frame = (
                (self._round, self._cycle, self._frame_generation + 1)
                if opening and not payload.get("foregroundReturn") else None)
        self._map_open = True

    def player_reference_state(self):
        with self._lock:
            return self.reference_payload(), dict(roundActive=self._active, mapOpen=self._map_open)

    def player_anchor_source(self, sheet_token, previous_frame):
        """Hand off immutable current material. The player worker owns IO/vision."""
        with self._lock:
            row, sheet = self._render, self._reference_sheet
            if not sheet or sheet["token"] != sheet_token:
                return None
            if row is None:
                cached = self._closed_player_anchor
                self._closed_player_anchor = None
                if (not self._map_open and self._active and cached and cached[0] == sheet_token
                        and cached[1] == self._reference_owner_context(sheet)
                        and sheet["floor"] == self._floor and cached[3][0] != previous_frame
                        and self._identity_fields().get("durableMapId") == sheet["mapId"]
                        and self._capture_is_current(cached[2], sheet["captureGeneration"])):
                    return cached[3]
                return None
            if (self._player_opening_frame != (row["roundId"], row["cycleId"], row["generation"])
                    or row["frameId"] == previous_frame
                    or not row.get("liveAuthorization") or not row.get("poseFinalVerified")
                    or row.get("transient") or row.get("requiresMaterialAck")
                    or not self._display_current(row) or self._identity_fields().get("durableMapId") != row["mapId"]
                    or any(row.get(k) != sheet.get(k) for k in ("mode", "season", "roundId", "mapId", "floor",
                        "engineIdentity", "displayGeneration", "captureGeneration", "resourceIdentity"))
                    or not self._capture_is_current(self._render_capture_context, row["captureGeneration"])):
                return None
            proposal = self._remember_proposals.get(row["token"])
            if not proposal or sheet.get("playerDisplayBridge") is None:
                return None
            # Hand off the already validated display's structure. The tracker
            # never enters a package read scope or loads a mask during a fit.
            return row["frameId"], (sheet["playerDisplayBridge"], proposal["frame"],
                row["matrix"], proposal.get("playerStructure"), proposal.get("frameTime"))

    @staticmethod
    def _reference_owner_context(row):
        return tuple(row.get(key) for key in ("season", "mode", "roundId", "mapId", "floor",
            "engineIdentity", "captureGeneration"))

    def _remember_provisional_reference(self):
        row = self._reference_sheet
        if (row is not None and not self._durable_map_id and self._map_open
                and row.get("mapId") == self._map_id and row.get("floor") == self._floor
                and self._core.can_display(cycle_id=self._cycle, map_id=self._map_id,
                    floor=self._floor, frame_generation=self._frame_generation)):
            self._provisional_reference_context = self._reference_owner_context(row)

    def _clear_s1_reference(self):
        """Revoke candidate static pixels without touching S0 reference policy."""
        if (self._reference_sheet or {}).get("s1CandidateReference"):
            self._reference_sheet = self._reference_capture_context = None

    def _prepare_s1_static_reference(self, engine, pool, captured, floor, current):
        """Prepare a selected map's static floor, without requesting a pose."""
        with self._lock:
            if not current() or self._s1_private_pool is not pool:
                return
            previous = self._reference_sheet or {}
            map_id = pool.locked_id or previous.get("mapId")
            if not map_id or map_id not in pool.remaining:
                return
            if previous.get("mapId") == map_id and self._s1_reference_current(previous):
                return
            profile, generation = self._profile, self._display_generation
            variant = self._settings.get("zhan10CoffinVariantId", "variant-01")
        try:
            display = self._display_layer(engine, map_id, floor, profile, variant_id=variant)
            pixels = self._display_rgba(display)
        except (ValueError, KeyError, OSError):
            return  # Missing static resources cannot be replaced by old-floor pixels.
        with self._lock:
            if (not current() or self._s1_private_pool is not pool or map_id not in pool.remaining
                    or profile != self._profile or generation != self._display_generation):
                return
            self._reference_sheet = dict(token=uuid4().hex, pixels=pixels,
                playerDisplayBridge=display["matrixDisplayToReference"].tolist(),
                season=self._season, mode=self._mode, profileId=profile, mapId=map_id,
                floor=str(floor), roundId=self._round, engineIdentity=id(engine),
                captureGeneration=self._capture_generation(), displayGeneration=generation,
                variantId=display.get("variantId"), resourceIdentity=display["resourceIdentity"],
                referenceAuthorized=self._evidence_kind == "live-client-capture", evidenceKind=self._evidence_kind,
                preferredProfileId=profile, effectiveProfileId=display.get("effectiveProfileId", display["routeProfileId"]),
                displayKind=display["displayKind"], displayLabel=display["displayLabel"],
                routeProfileId=display["routeProfileId"], authorStatus=display.get("authorStatus", "none"),
                fallback=display.get("fallback", False), fallbackReason=display.get("fallbackReason", ""),
                s1CandidateReference=True, s1ReferencePoolIdentity=id(pool),
                s1ReferenceRecoveryRevision=pool.recovery_revision,
                referenceAuthorizationScope="current-candidate-static-reference", **self._identity_fields())
            self._reference_capture_context = captured.context
        self._notify("reference-ready", reason="reference-sheet")

    def _s1_reference_current(self, row, *, check_display=True):
        """Display-only ownership, independent of the legacy identity gate.

        A successful current candidate material may be kept across map close.
        It is never a new pose or a durable map identity. Routine recapture
        retains it until replaced; explicit reselection, conflicting floor or
        candidate evidence and hard boundaries revoke it before blocking.
        """
        pool = self._s1_private_pool
        historical_floor = bool(self._native_s1_final_round_lock
            and (self._floor_required or not self._observed_floor))
        return bool(row.get("s1CandidateReference") and self._uses_universal_structure_recognition()
            and self._candidate_preview_requested() and not self._manual_alignment
            and self._active and not self._selection_pending
            and (historical_floor or not self._floor_required
                and not self._current_frame_floor_conflicts(self._floor) and row.get("floor") == self._floor)
            and all(row.get(key) == expected for key, expected in (
                ("season", self._season), ("mode", self._mode),
                ("roundId", self._round), ("engineIdentity", id(self._engine)),
                ("captureGeneration", self._capture_generation()),
                ("s1ReferencePoolIdentity", id(pool) if pool is not None else None),
                ("s1ReferenceRecoveryRevision", pool.recovery_revision if pool is not None else None)))
            and (self._evidence_kind != "live-client-capture" or row.get("captureGeneration") is not None)
            and (not check_display or (row.get("profileId") == self._profile
                and row.get("displayGeneration") == self._display_generation))
            and (pool is None or row.get("mapId") in pool.remaining))

    def reference_payload(self):
        """Current selection/floor grants a static sheet, never an aligned pose.

        Its pixels are prepared by the capture worker. Closing the map retains
        the selected current-round sheet. Binding/resource/identity/floor changes
        revoke it. Durable static content ignores live window geometry,
        foreground, pose and material ACK. Provisional members retain the old
        current-pose / previously verified closed-context exception.
        """
        with self._lock:
            row = self._reference_sheet
            if row is not None and row.get("s1CandidateReference"):
                if not self._s1_reference_current(row):
                    return None
                # Static pixels retain their owner; formal identity metadata is
                # current and must reflect a later scoped lock without repaint.
                identity = self._identity_fields()
                locked = bool(identity["s1FormalRoundLock"] and identity["identityLocked"]
                    and identity["durableMapId"] == row["mapId"])
                return dict({key: value if key == "pixels" else copy.deepcopy(value)
                        for key, value in row.items()}, identityLocked=locked,
                    durableMapId=row["mapId"] if locked else "", provisional=not locked,
                    identityPhase="MEMBER_VERIFIED" if locked else "CANDIDATE_DISPLAY",
                    referenceFloorCurrent=bool(not self._floor_required and self._observed_floor
                        and row.get("floor") == self._floor == self._observed_floor))
            if (row is None or not self._active or self._selection_pending or self._floor_required
                    or self._current_frame_floor_conflicts(self._floor)
                    or self._gate is None or self._gate.confirmed_id != self._map_id
                    or any(row.get(key) != expected for key, expected in (
                        ("season", self._season), ("mode", self._mode), ("profileId", self._profile), ("mapId", self._map_id),
                        ("floor", self._floor), ("roundId", self._round),
                        ("displayGeneration", self._display_generation),
                        ("engineIdentity", id(self._engine))))
                    or row.get("captureGeneration") != self._capture_generation()
                    or (self._evidence_kind == "live-client-capture" and row.get("captureGeneration") is None)):
                return None
            if not self._durable_map_id:
                # Preserve the original provisional exception: an open-map
                # reference needs current core authority; a closed-map sheet
                # may reuse only its previously verified logical context.
                valid_provisional = (self._core.can_display(cycle_id=self._cycle, map_id=self._map_id,
                    floor=self._floor, frame_generation=self._frame_generation) if self._map_open
                    else self._provisional_reference_context == self._reference_owner_context(row))
                if not valid_provisional:
                    return None
            return {**{key: value if key == "pixels" else copy.deepcopy(value) for key, value in row.items()},
                    **self._identity_fields()}





    def _failure_capture_scope(self):
        # An image belongs to its originating lifetime, never the state at save time.
        return (self._epoch, self._round, self._season, self._mode, self._profile,
            id(self._engine), self._display_generation)

    @staticmethod
    def _new_diagnostic_attempt(payload):
        payload["_diagnosticAttemptId"] = uuid4().hex
        return payload["_diagnosticAttemptId"]

    def _failure_diagnostic(self, payload):
        from client_input_diagnostics import number
        return dict(attemptId=payload.get("_diagnosticAttemptId"),
            openingId=payload.get("_diagnosticOpeningId"),
            inputSequence=number(payload.get("inputSequence")),
            requestGeneration=number(payload.get("generation")),
            epoch=self._epoch, roundId=self._round, cycleId=self._cycle,
            frameId=self._frame_id, sourceFrameGeneration=self._frame_generation)

    @staticmethod
    def _map_attempt_metadata(payload):
        from client_input_diagnostics import number
        import re
        result = {}
        for source, target in (("_diagnosticAttemptId", "attemptId"),
                ("_diagnosticOpeningId", "openingId"), ("recoveryId", "recoveryId")):
            value = payload.get(source)
            if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value):
                result[target] = value
        for source, target in (("inputSequence", "inputSequence"),
                ("generation", "requestGeneration"), ("inputCreatedAt", "inputCreatedAt")):
            value = number(payload.get(source))
            if value is not None:
                result[target] = value
        return result

    def _capture_diagnostic(self, payload, phase, reason, *, action=None, captured=None, error=None, observed=None):
        if action == "refresh_map":
            return
        try:
            from client_preparation_diagnostics import capture_metadata, exception_metadata, PreparationDiagnostics
            values = {}
            if phase == "capture-result":
                values["capture"] = capture_metadata(captured=captured, error=error)
            if error is not None:
                values["exception"] = exception_metadata(error)
            if observed is not None:
                values["observation"] = PreparationDiagnostics.observation(*observed)
            self._notify("map-capture-diagnostic", phase=phase, reason=reason,
                mapAttempt=self._map_attempt_metadata(payload), **values)
        except Exception:
            pass  # Diagnostics must never change capture/observation decisions.

    def _terminal_failure_sample(self, reason, payload, captured, current, diagnostic=None):
        return self._automatic_failure_sample(reason, captured=captured,
            attempt_id=payload.get("_diagnosticAttemptId"), current=current,
            diagnostic=dict(self._failure_diagnostic(payload), **(diagnostic or {})))

    def _record_automatic_failure_sample(self, reason, *, captured=None, attempt_id=None, current=None, diagnostic=None):
        stamp = self._failure_capture_stamp
        def unavailable():
            if captured is None:
                return 'legal-captured-frame-unavailable'
            if stamp is None or len(stamp) < 6 or stamp[0] is not captured:
                return 'capture-attempt-unavailable'
            if not attempt_id or stamp[4] != attempt_id:
                return 'capture-attempt-mismatch'
            if stamp[5] != self._failure_capture_scope():
                return 'capture-scope-changed'
            if (not self._active or not self._failure_samples.automatic_enabled
                    or current is not None and not current()
                    or self._failure_capture_stamp is not stamp
                    or not self._capture_is_current(captured.context, stamp[3])):
                return 'capture-not-current'
            return ''
        def valid():
            return not unavailable()
        missing = unavailable()
        frame = None
        if not missing:
            try:
                frame = self._full_frame(captured)
            except Exception:
                missing = 'capture-frame-invalid'
        data = dict(diagnostic or {}, evidenceKind=self._evidence_kind,
                    season=self._season, mode=self._mode, contextKey=context_key(self._mode, self._season),
                    attemptId=attempt_id, frameUnavailableReason=missing,
                    frameCapturedAtUtc=stamp[1] if frame is not None else None,
                    frameCapturedMonotonicAt=stamp[2] if frame is not None else None,
                    captureGeneration=stamp[3] if frame is not None else None,
                    **self._failure_samples.metadata)
        if frame is not None:
            data.update(fullClientSize=list(captured.context.full_client_size),
                        clientBounds=list(captured.context.client_screen_bounds),
                        roiClientBounds=list(captured.roi_client_bounds), dpi=captured.context.dpi,
                        timestampBasis='capture-return')
        root = getattr(getattr(self._engine, 'memory_store', None), 'root', None)
        metadata_current = lambda: bool(self._active and self._failure_samples.automatic_enabled
            and (current is None or current()))
        result = self._failure_samples.record_automatic(root=root, reason=reason, frame=frame,
            diagnostic=dict(data, sampleRole='full-client-frame'),
            current=valid if frame is not None else metadata_current)
        saved_any = result['saved']
        key = (self._season, self._mode, reason, result.get('missingReason'))
        now = time.monotonic()
        notices = self._failure_notice_limits
        previous = notices.get(key)
        if not saved_any and previous is not None and now < previous[0]:
            notices[key] = (previous[0], min(2**31-1, previous[1]+1))
            return result
        if len(notices) >= 64 and key not in notices:
            notices.pop(next(iter(notices)))
        notices[key] = (now+60., 0)
        self._notify('automatic-failure-sample', reason='saved' if saved_any else 'metadata-only',
                     failureSample=dict(result, suppressed=previous[1] if previous else 0),
                     mapAttempt={key: data[key] for key in
                         ('attemptId', 'openingId', 'inputSequence') if data.get(key) is not None})
        return result

    def _recognition_diagnostic(self, stage, reason, **values):
        _test_evidence("diagnostic", stage, reason, values)
        try:
            from recognition_diagnostics import bounded_recognition, scale_observations
            if stage == 'floor-observation':
                observation = values.pop('observation')
                values.update(mapOpen=observation.get('mapOpen'), fixedFloor=observation.get('floor'),
                    floor=(values.get('floorRead') or {}).get('selectedFloor'),
                    scales=scale_observations(observation), thresholds=observation.get('thresholds'))
            evidence = bounded_recognition(dict(stage=stage, reason=reason, **values))
            self._notify('recognition-diagnostic', reason=reason, recognitionDiagnostics=evidence)
        except Exception:
            pass  # Diagnostics cannot replace the algorithm's result/exception.

    def _remember_control_observation(self, frame, mode, observation, floor_read, *, captured=None):
        _test_evidence("control-input", frame, mode, observation, floor_read)
        try:
            stamp = self._failure_capture_stamp
            if (self._failure_samples.automatic_enabled and stamp is not None
                    and (getattr(stamp[0], 'frame_bgr', None) is frame or stamp[0] is captured)
                    and stamp[5] == self._failure_capture_scope()):
                from recognition_diagnostics import control_band
                self._failure_control_observation = (stamp[0], control_band(frame, mode, observation, floor_read))
        except Exception:
            self._failure_control_observation = None

    def _probe_s1_candidate_floor(self, action, payload, cancelled, *, expected_epoch, request_id):
        """Observe floor/canvas only; retain this opening's list until a boundary.

        A same-floor observation neither renews the pose nor turns an old fit
        into evidence for the new pixels. A layer change starts a fresh scan.
        """
        with self._work:
            with self._lock:
                if (expected_epoch != self._epoch or self._cancelled(cancelled)
                        or not self._native_s1_candidate_preview or not self._s1_candidate_available(engine=self._engine)
                        or self._manual_alignment or not self._active or not self._map_open):
                    return self._receipt(action, payload, success=False, reason="candidate-probe-not-current", stale=True)
                engine, epoch, frame_id = self._engine, self._epoch, self._frame_id
                owner = self._capture_pending_owner = (epoch, request_id)
                self._capture_pending = True
                capture_generation = self._capture_generation()
            obsolete = lambda: (self._cancelled(cancelled) or epoch != self._epoch
                or engine is not self._engine or frame_id != self._frame_id)
            try:
                captured = self._capture_frame(cancelled, preserve_candidate=True)
                frame = self._full_frame(captured)
                with self._lock:
                    if obsolete() or not self._capture_is_current(captured.context, capture_generation):
                        return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                observation, floor, read = self._observe(engine, frame)
                check_locked_drift = None
                with self._lock:
                    if obsolete() or not self._capture_is_current(captured.context, capture_generation):
                        return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                    from session_state_machine import map_probe_transition, verified_map_hotkey_frame
                    probe_closed = (read.get("mapOpen") is False if self._is_package_season()
                                    else verified_map_hotkey_frame(observation, read) is False)
                    if probe_closed:
                        self._probe_misses, transition = map_probe_transition(self._map_open, self._probe_misses, False)
                        if transition == "close":
                            self.invalidate("map-closed")
                            return self._receipt(action, payload, success=False, reason="candidate-map-closed")
                        return self._receipt(action, payload, success=False, reason="map-not-observed",
                            probeMisses=self._probe_misses)
                    self._probe_misses = 0
                    if floor is None:
                        self._retire_material_owner(self._refresh_render_owner(), "candidate-floor-unavailable")
                        return self._receipt(action, payload, success=False, reason="candidate-floor-unavailable")
                    intent = self._game_floor_intent
                    if (isinstance(intent, dict) and intent.get("awaitingObservation")
                            and intent.get("cycleId") == self._cycle
                            and self._monotonic() <= float(intent.get("expiresAt", 0.0))):
                        if read.get("selectedFloor") != intent.get("floor"):
                            return self._receipt(action, payload, success=False, reason="floor-policy-deferred")
                    pool = self._s1_private_pool
                    singleton_confirm_needed = bool(
                        self._native_s1_final_round_lock and pool is not None
                        and not pool.locked_id and len(pool.remaining) == 1
                        and self._render is not None and self._render.get("mapId") == pool.remaining[0])
                    if str(floor) == self._floor and self._render is not None and not singleton_confirm_needed:
                        locked_id = self._s1_round_locked_map()
                        prev_obs = self._last_observation
                        prev_frame = prev_obs.get("frame") if isinstance(prev_obs, dict) else None
                        if (locked_id and not self._transient_cycle_current()
                                and self._render.get("mapId") == locked_id
                                and self._render.get("canonicalMatrix") is not None
                                and prev_frame is not None and prev_frame.shape == frame.shape):
                            check_locked_drift = (locked_id, self._render["canonicalMatrix"], prev_frame, self._group)
                        else:
                            return self._receipt(action, payload, success=True, reason="candidate-floor-current", unchanged=True)
                    elif str(floor) != self._floor:
                        self._revoke_render("candidate-floor-changed")
                    elif self._render is None:
                        self._revoke_render("candidate-pose-unavailable")
                if check_locked_drift is not None:
                    import numpy as np
                    locked_id, canonical_raw, prev_frame, drift_group = check_locked_drift
                    if np.array_equal(prev_frame, frame):
                        return self._receipt(action, payload, success=True, reason="candidate-floor-current", unchanged=True)
                    drifted = False
                    try:
                        from alignment_observation import rendered_profile_residual_is_verified
                        basis = engine.qt_adapters.matrix_profile_to_canonical("shared-structure", locked_id, floor)
                        if basis is not None:
                            host = _AlignmentHost(engine, drift_group, self._settings, grid_runtime=self.grid_runtime)
                            source_matrix = np.asarray(canonical_raw, np.float64) @ np.asarray(basis, np.float64)
                            residual, _ = host._canonical_geometry_current_frame_residual(
                                frame, locked_id, floor, "shared-structure", source_matrix, None)
                            if (residual.get("reason") != "shared-reference-unavailable"
                                    and not rendered_profile_residual_is_verified(residual)):
                                drifted = True
                    except (OSError, ValueError, TypeError, KeyError, AttributeError):
                        drifted = False
                    if obsolete():
                        return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                    if not drifted:
                        return self._receipt(action, payload, success=True, reason="candidate-floor-current", unchanged=True)
                return self._capture_and_solve("capture_now", payload, cancelled,
                    prepared=(captured, observation, floor, capture_generation, read), expected_epoch=epoch)
            except Exception as error:
                with self._lock:
                    if obsolete():
                        return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True,
                            errorType=type(error).__name__)
                    if self._capture_pending_owner is owner:
                        if self._is_resource_error(error):
                            self.invalidate("resources-unavailable", source=f'{action}:{type(error).__name__}')
                        else:
                            self._retire_material_owner(self._refresh_render_owner(), "candidate-floor-probe-failed")
                    return self._error_receipt(action, payload, error)
            finally:
                with self._lock:
                    if self._capture_pending_owner is owner:
                        self._capture_pending = False
                        self._capture_pending_owner = None

    def _capture_frame(self, cancelled, *, attempt_id=None, preserve_candidate=False, map_open_fallback=False):
        _test_evidence("capture-start")
        # A new acquisition never renews the retained material's evidence.
        with self._lock:
            if (not preserve_candidate and self._native_s1_candidate_preview
                    and self._uses_universal_structure_recognition() and not self._manual_alignment):
                # A new candidate fit supersedes manual pixels, including after
                # a failed probe withdrew them. No persistent pose is updated.
                self._transient_drag = self._transient_cycle = None
            if self._retained_material_current(self._refresh_render_owner()):
                if not preserve_candidate:
                    self._revoke_s1_current_candidates(preserve_reference=True, preserve_material=True)
            elif preserve_candidate and self._native_s1_candidate_preview and self._map_open:
                pass  # A floor-only probe cannot renew pose or candidate evidence.
            elif self._s1_provisional_enabled() and self._render is not None:
                # Notify the actual presentation consumer before pixels block.
                self._revoke_render("new-provisional-capture")
            else:
                self._revoke_s1_current_candidates(preserve_reference=True)
        # Retire prior evidence BEFORE a new acquisition, including failures.
        self._failure_capture_stamp = None
        self._failure_control_observation = None
        try:
            sample_generation = self._capture_generation()
            sample_scope = self._failure_capture_scope()
            captured = (self._capture.capture_map_open_fallback(cancelled, expected=map_open_fallback) if map_open_fallback
                        else self._capture.capture(cancelled))
            _test_evidence("capture", captured, sample_generation, sample_scope, attempt_id)
            if self._failure_samples.enabled or self._failure_samples.automatic_enabled:
                # Diagnostic validation cannot change the acquisition result or
                # exception. The original consumer still validates full frames.
                try:
                    self._full_frame(captured)
                    if not self._cancelled(cancelled) and sample_scope == self._failure_capture_scope():
                        from datetime import datetime, timezone
                        self._failure_capture_stamp = (captured, datetime.now(timezone.utc).isoformat(),
                            time.monotonic(), sample_generation, attempt_id, sample_scope)
                except Exception:
                    pass
            return captured
        except Exception as error:
            error.error_phase = "capture"
            raise

    @staticmethod
    def _is_resource_error(error):
        from client_providers import DisplayResourceChanged
        return getattr(error, "resource_failure", False) is True or isinstance(error, DisplayResourceChanged)

    def _invalidate_on_runtime_error(self, error, owner, source, *, use_resource_reason=False):
        if self._is_resource_error(error) or not self._retained_material_current(owner):
            reason = ("resources-unavailable"
                      if use_resource_reason and getattr(error, "resource_failure", False) is True
                      else "runtime-error")
            self.invalidate(reason, source=source)

    def _error_receipt(self, action, payload, error, *, stale=None, include_unavailable=False):
        extra = {}
        if stale is not None:
            extra["stale"] = stale
        if include_unavailable:
            extra["unavailable"] = bool(getattr(error, "unavailable", False))
        return self._receipt(
            action, payload, success=False, reason=f"{type(error).__name__}:{error}",
            error=True, **extra, **self._error_fields(error, action),
        )

    def _error_fields(self, error, action):
        fields = dict(traceback="".join(traceback.format_exception(
            type(error), error, error.__traceback__, limit=-12, chain=False))[-8192:])
        fields.update(exceptionType=type(error).__name__, exceptionOrigin="runtime-dispatch",
                      exceptionAction=action)
        if getattr(error, "error_phase", None) == "capture" or action == "bind_capture":
            fields["errorPhase"] = "capture"
            raw_diagnostics = getattr(error, "capture_diagnostics", {})
            allowed = {"frameShape", "frameDtype", "roiClientBounds", "requestedClientBounds",
                       "fullClientSize", "clientBounds", "dpi", "expectedHwnd", "foregroundRole", "captureCapability", "fallbackTrigger"}
            diagnostics = {key:value for key,value in raw_diagnostics.items() if key in allowed} if isinstance(raw_diagnostics, dict) else {}
            from client_preparation_diagnostics import capture_capability, fallback_trigger
            for key, cleaner in (("captureCapability", capture_capability), ("fallbackTrigger", fallback_trigger)):
                if key in diagnostics:
                    diagnostics[key] = cleaner(diagnostics[key])
            try:
                state = self._capture_snapshot()
                generation = self._capture_generation(state)
                if type(generation) is int:
                    diagnostics["providerGeneration"] = generation
                    diagnostics["providerGenerationSource"] = "current-provider-at-error"
                if isinstance(state, dict) and state.get("captureIntent") in ("full-client", "roi"):
                    diagnostics["providerIntent"] = state["captureIntent"]
            except Exception:
                pass
            fields["captureDiagnostics"] = diagnostics
        return fields

    def _capture_snapshot(self):
        state = getattr(self._capture, "snapshot", {})
        return state() if callable(state) else state

    def _capture_generation(self, state=None):
        generation = getattr(self._capture, "generation", None)
        if generation is None:
            if state is None:
                state = self._capture_snapshot()
            generation = state.get("generation") if isinstance(state, dict) else None
        return generation

    def _capture_is_current(self, context, generation):
        guard = getattr(self._capture, "is_current", None)
        if self._evidence_kind == "live-client-capture" and (not callable(guard) or generation is None):
            return False
        if callable(guard):
            try:
                return bool(guard(context, generation=generation))
            except (OSError, ValueError, RuntimeError):
                return False
        return True  # Explicit synthetic/offline capture provider only.

    def _display_current(self, row):
        pool = self._s1_private_pool
        if (row.get("candidateDisplayOnly") and pool is not None
                and (not self._private_pool_scope_current(pool) or row.get("mapId") not in pool.remaining)):
            return False
        observation = self._core.active_observation
        candidate = row.get("candidateDisplayOnly")
        return bool(self._active and self._map_open and row["epoch"] == self._epoch and observation
            and row["cycleId"] == self._cycle and row["floor"] == self._floor
            and row["roundId"] == self._round and (candidate or row["mapId"] == self._map_id)
            and observation.frame_generation == row["generation"]
            and self._core.display_authorization is not None
            and self._core.display_authorization.authorization_id == row["authorizationId"]
            and self._core.can_display(cycle_id=self._cycle, map_id=row["mapId"] if candidate else self._map_id,
                                      floor=self._floor, frame_generation=row["generation"])
            and row["mode"] == self._mode
            and row.get("season", "s0") == self._season)

    def map_input_observation_is_current(self, observation):
        """A visual receipt can synchronize intent, never revive an old epoch."""
        with self._lock:
            stored = self._map_input_observation
            return bool(isinstance(observation, dict) and stored is not None
                and observation == stored[0]
                and observation["epoch"] == self._epoch
                and observation["cycleId"] == self._cycle
                and observation["context"] == self._context()
                and observation["inputSequence"] == self._last_map_input_sequence
                and self._capture_is_current(stored[1], stored[2]))

    def _receipt(self, action, payload, *, success, reason, **extra):
        with self._lock:
            if self._diagnostics is not None:
                self._diagnostics.record("runtime-result", action=action, success=success, reason=reason,
                    season=self._season, mode=self._mode, mapId=self._map_id, floor=str(self._floor), frameId=self._frame_id,
                    epoch=self._epoch, roundId=self._round, cycleId=self._cycle, generation=self._frame_generation)
            context = self._context()
            request = {key: payload.get(key) for key in ("generation", "season", "mode", "profileId", "roundId", "frameId")}
            if not extra.get("stale"):
                from season_context import RETIRED_MODE_MESSAGE
                self._message = RETIRED_MODE_MESSAGE if reason == "retired-mode" else reason
            visual = payload.get("_mapInputVisual")
            if (visual is not None and visual["epoch"] == self._epoch
                    and visual["sequence"] == self._last_map_input_sequence
                    and self._capture_is_current(visual["captured"].context, visual["captureGeneration"])
                    and not extra.get("stale")):
                evidence = dict(mapOpen=visual["open"], inputSequence=visual["sequence"],
                    epoch=self._epoch, cycleId=self._cycle, context=context,
                    captureGeneration=visual["captureGeneration"])
                self._map_input_observation = (evidence, visual["captured"].context, visual["captureGeneration"])
                extra["mapInputObservation"] = dict(evidence)
            attempt = self._map_attempt_metadata(payload)
            if attempt:
                extra["mapAttempt"] = attempt
            row = self._failure_opening
            if (row is not None and not extra.get('stale')
                    and payload.get('_diagnosticOpeningId') == row['openingId']):
                extra.update(self._failure_notice_fields())
                from client_fit_reporting import reportable_opening_reason
                if not success and not extra.get('recoveryPending') and reportable_opening_reason(str(reason)):
                    row['lastReason'] = str(reason)
                    row['lastReasonScope'] = (self._map_id, str(self._floor))
                    if self._floor and row['succeededScope'] != row['lastReasonScope']:
                        row['succeeded'] = False
                elif success:
                    self._remember_opening_success()
            _test_evidence("receipt", action, payload, success, reason, extra)
            return dict(action=action, success=success, reason=reason, message=reason,
                        requestContext=request, resultContext=context,
                        liveAuthorization=bool(self._render and self._render.get("liveAuthorization")), **extra)

    def execute(self, action, context=None, cancel_event=None):
        return self.dispatch(action, context or {}, cancel_event)

    def dispatch(self, action, payload=None, cancelled=None):
        return self._dispatch_with_ownership(action, payload, cancelled)

    def _dispatch_with_ownership(self, action, payload=None, cancelled=None):
        # Capture the S1 operation kind before serial allocation/state waiting.
        # An intervening season change cannot turn an old switch into S0 work.
        s1_candidate_arrival = (self._uses_universal_structure_recognition()
            and str(action) in ("next_candidate", "previous_candidate", "select_candidate"))
        # Allocation is one atomic next(), before any state-lock wait. The
        # birth tuple itself is read entirely under the state lock below.
        arrival_serial = next(self._dispatch_serials)
        request_id = uuid4().hex
        action, payload = str(action), dict(payload or {})
        owners = getattr(self._dispatch_owners, "arrivals", None)
        if owners is None:
            owners = self._dispatch_owners.arrivals = []
        owners.append(arrival_serial)
        try:
            def operation():
                return self._dispatch_after_arrival(action, payload, cancelled,
                    arrival_serial=arrival_serial, s1_candidate_arrival=s1_candidate_arrival,
                    request_id=request_id)
            # Even the recorder's accepting check can wait for a lock. Register
            # arrival first so diagnostic setup cannot move an old command past
            # a close/end/settings/resource cutoff while waiting for state.
            recorder = self.g_cycle_evidence
            if action not in ("map", "close_map", "recover_map_open") or recorder is None or not recorder.accepting:
                return operation()
            from client_g_cycle_evidence import dispatch_with_evidence
            return dispatch_with_evidence(self, recorder, action, payload, operation)
        finally:
            # Covers capability/activation refusal, cancelled early returns and
            # exceptions, not just the capture call. Never clear a newer owner.
            try:
                with self._lock:
                    owner = self._capture_pending_owner
                    if owner is not None and owner[1] == request_id:
                        self._capture_pending = False
                        self._capture_pending_owner = None
            finally:
                owners.pop()

    def _dispatch_after_arrival(self, action, payload, cancelled, *, arrival_serial,
                                s1_candidate_arrival, request_id):
        with self._lock:
            # Birth fences govern work that may activate or republish, not
            # explicit termination/revocation or state-setting commands.
            # In particular an external settings/resource invalidation must
            # not eat a newer end/cancel already waiting for this lock.
            activation_request = (action in ("capture_now", "refresh_map", "recover_map_open",
                    "probe_map_after_drag", "fit_manual_frame", "observe_manual_floor",
                    "prepare_manual_alignment", "start_round", "observe_candidate_floor",
                    "preview_s1_candidate", "lock_s1_candidate", "unlock_s1_candidate")
                or s1_candidate_arrival or self._uses_universal_structure_recognition()
                    and action in ("next_candidate", "previous_candidate", "select_candidate")
                or action == "map" and payload.get("openIntent") is not False
                or action == "toggle_round" and not (self._active or self._round_preparing))
            if activation_request and arrival_serial <= self._dispatch_cutoff:
                return self._receipt(action, payload, success=False,
                    reason="cancelled-or-stale", stale=True)
            if action == "map" and not (self._active or self._round_preparing):
                from season_context import is_retired_mode
                if is_retired_mode(self._mode, self._season):
                    return self._receipt(action, payload, success=False, reason="retired-mode")
                # Observing the game's map key is not an instruction to begin
                # a round. Admit its sequence without loading resources,
                # enabling capture or changing the round/display lifetime.
                if self._cancelled(cancelled):
                    return self._receipt(action, payload, success=False,
                        reason="cancelled-or-stale", stale=True)
                sequence = payload.get("inputSequence")
                if sequence is not None and (type(sequence) is not int or sequence <= self._last_map_input_sequence):
                    return self._receipt(action, payload, success=False,
                        reason="map-input-sequence-expired", stale=True)
                if "openIntent" in payload and type(payload["openIntent"]) is not bool:
                    return self._receipt(action, payload, success=False, reason="map-input-intent-invalid")
                if sequence is not None:
                    self._last_map_input_sequence = sequence
                return self._receipt(action, payload, success=True, reason="round-not-started")
            birth_ticket = (self._epoch, self._request_lifetime_generation, self._settings_generation)
        return self._dispatch_owned(action, payload, cancelled,
            birth_ticket=birth_ticket, request_id=request_id)

    def _dispatch_owned(self, action, payload, cancelled, *, birth_ticket, request_id):
        capture_request_epoch, request_lifetime_generation, request_settings_generation = birth_ticket
        capture_request_id = request_id
        payload = dict(payload or {})
        action = str(action)
        with self._lock:
            if self._s1_round_locked_map() and (action in (
                    "reselect_map", "map_reselection", "select_candidate", "previous_candidate",
                    "next_candidate", "confirm_route", "select_group_member")
                    or action == "capture_now" and payload.get("forceCatalogue") is True):
                return self._receipt(action, payload, success=False, reason="identity-locked")
        from season_context import is_retired_mode
        if is_retired_mode(self._mode, self._season) and action not in (
                "set_game_mode", "set_season", "set_route_profile", "set_context",
                "end_round", "cancel", "stop_round", "reset_round", "bind_capture"):
            return self._receipt(action, payload, success=False, reason="retired-mode")
        if action == "preview_s1_candidate":
            return self._preview_s1_candidate(action, payload, cancelled, birth_ticket=birth_ticket)
        if action == "lock_s1_candidate":
            return self._lock_s1_candidate(action, payload, cancelled, birth_ticket=birth_ticket)
        if action == "unlock_s1_candidate":
            return self._unlock_s1_candidate(action, payload, cancelled, birth_ticket=birth_ticket)
        if action == "observe_candidate_floor":
            return self._probe_s1_candidate_floor(action, payload, cancelled,
                expected_epoch=capture_request_epoch, request_id=request_id)
        if action in ("start_round", "toggle_round", "capture_now", "map", "refresh_map", "recover_map_open", "probe_map_after_drag"):
            report = self._offline.snapshot()["savedFrameCapabilities"][self._mode]
            if not report.get("liveReady", self._season == "s0") and not self._s1_candidate_available(report):
                fallback = ("s1-live-contract-unavailable" if self._season == "s1"
                            else f"season-live-contract-unavailable:{self._season}")
                return self._receipt(action, payload, success=False,
                    reason=";".join(report.get("liveGaps", ())) or fallback,
                    unavailable=True)
        if action == "resume_group_automatic":
            return self._receipt(action, payload, success=False, reason="unsupported-action")
        if action == "select_group_member":
            try:
                return self._group_member_action(action, payload, cancelled)
            except Exception as error:
                with self._lock:
                    if self._pending_sibling is None:
                        self._group_choice_inflight = None
                        self._group_choice_reason = "所选地图处理失败，当前选择未改变"
                return self._receipt(action, payload, success=False,
                    reason=f"{type(error).__name__}:{error}", error=True, **self._error_fields(error, action))
        if action in ("previous_candidate", "next_candidate", "select_candidate", "confirm_route",
                      "reselect_map", "map_reselection", "set_floor", "cycle_floor"):
            if self._cancelled(cancelled):
                return self._receipt(action, payload, success=False, reason="cancelled", cancelled=True)
            with self._lock:
                candidate_operation = self._s1_provisional_enabled() or self._is_package_season()
                candidate_owner_epoch = capture_request_epoch if candidate_operation else self._epoch
            try:
                return self._manual_action(action, payload, cancelled,
                    birth_ticket=birth_ticket, request_id=request_id)
            except Exception as error:
                with self._lock:
                    if not candidate_operation or candidate_owner_epoch == self._epoch:
                        self.invalidate("manual-action-error")
                return self._receipt(action, payload, success=False,
                    reason=f"{type(error).__name__}:{error}", error=True,
                    unavailable=bool(getattr(error, "unavailable", False)),
                    **self._error_fields(error, action))
        if action == "toggle_sheet_visibility":
            with self._lock:
                self._aligned_visible = not self._aligned_visible
            self._notify("aligned-visibility-changed", reason="visibility-toggled")
            return self._receipt(action, payload, success=True, reason="visibility-toggled")
        if action == "capture_now" and payload.get("forceCatalogue") is True:
            with self._lock:
                if self._s1_round_locked_map():
                    return self._receipt(action, payload, success=False, reason="identity-locked")
                if self._s1_provisional_enabled():
                    if (capture_request_epoch != self._epoch or self._cancelled(cancelled)
                            or request_settings_generation != self._settings_generation):
                        return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                    self._s1_candidate_preference = None
                    self._clear_private_pool()
                    capture_request_epoch = self._epoch + 1
                    self.invalidate("s1-candidate-reselection")
                    if capture_request_epoch != self._epoch:
                        return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
        if action == "capture_now" and "inputObservationSequence" in payload:
            # A suspended binding can have accepted an edge while resources
            # blocked its worker dispatch. Synchronize the sequence only; the
            # captured pixels still decide open/closed and grant no key intent.
            with self._lock:
                sequence = payload["inputObservationSequence"]
                if type(sequence) is not int or sequence < self._last_map_input_sequence:
                    return self._receipt(action, payload, success=False,
                        reason="map-input-sequence-expired", stale=True)
                self._last_map_input_sequence = sequence
        if action == "map":
            from session_state_machine import map_hotkey_transition
            # Input sequence admission, physical intent and its lifetime ticket
            # are one atomic transaction. No older admitted open can overtake
            # a newer close/open between two state-lock sections.
            with self._lock:
                sequence = payload.get("inputSequence")
                # A newer sequenced S1 input may have been born while an older
                # open held this lock. It may supersede that input, but never a
                # unordered close/end/cancel/settings/resource boundary. A
                # sequenced close is superseded only by a larger input sequence.
                # S0 keeps
                # its original strict birth-epoch admission semantics.
                newer_s1_input = (self._candidate_preview_requested() and self._uses_universal_structure_recognition()
                    and type(sequence) is int and sequence > self._last_map_input_sequence)
                if (self._cancelled(cancelled) or request_lifetime_generation != self._request_lifetime_generation
                        or request_settings_generation != self._settings_generation
                        or capture_request_epoch != self._epoch and not newer_s1_input):
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                if sequence is not None:
                    if type(sequence) is not int or sequence <= self._last_map_input_sequence:
                        return self._receipt(action, payload, success=False, reason="map-input-sequence-expired", stale=True)
                if "openIntent" in payload:
                    if type(payload["openIntent"]) is not bool:
                        return self._receipt(action, payload, success=False, reason="map-input-intent-invalid")
                    transition = "open" if payload["openIntent"] else "close"
                else:
                    transition = map_hotkey_transition(self._map_open, self._capture_pending)
                if sequence is not None:
                    self._last_map_input_sequence = sequence
                if transition == "close":
                    self.invalidate("map-closed", source=payload.get("inputSource", "dispatch-map"), input_sequence=sequence)
                    return self._receipt(action, payload, success=True, reason="map-closed")
                if transition == "ignore":
                    return self._receipt(action, payload, success=True, reason="map-open-verification-in-progress")
                self._begin_failure_opening(payload, new=True)
                if transition == "open" and self._s1_provisional_enabled():
                    # Never adopt whatever epoch an intervening/reentrant
                    # request owns. Only our single increment is admissible.
                    capture_request_epoch = self._epoch + 1
                    self.invalidate("s1-provisional-open-intent")
                    if self._epoch != capture_request_epoch:
                        return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                    self._map_open = False
                    self._capture_pending = True
                    self._capture_pending_owner = (capture_request_epoch, capture_request_id)
        if action in ("end_round", "stop_round", "reset_round", "cancel", "close_map"):
            if action == "close_map" and type(payload.get("inputSequence")) is int:
                with self._lock:
                    self._last_map_input_sequence = max(self._last_map_input_sequence, payload["inputSequence"])
            self.invalidate("map-closed" if action == "close_map" else action,
                            source=payload.get("inputSource", "dispatch-" + action))
            with self._lock:
                if action != "close_map":
                    self._manual_alignment = False
                    self._active = self._map_open = self._round_preparing = False
                    self._prepared_round_ready = False
                    self._core.reset_round(reason=action)
                    self._group = self._engine = None
                    self._clear_candidates()
                    self._map_id, self._floor = "", ""
                    if self._capture is not None:
                        self._capture.disable()
            return self._receipt(action, payload, success=True, reason=action)
        if action in ("set_game_mode", "set_season", "set_route_profile", "set_context"):
            if self._cancelled(cancelled):
                return self._receipt(action, payload, success=False, reason="cancelled", cancelled=True)
            mode = payload.get("mode", self._mode)
            try:
                season = normalize_season(payload.get("season", self._season))
            except ValueError:
                return self._receipt(action, payload, success=False, reason="unsupported-season")
            # A convenience season change has no authority to carry another
            # season's author preference; explicit target preferences still win.
            profile = str(payload.get("profileId", self._profile if season == self._season else ""))
            from season_context import known_modes_for_season
            if mode not in known_modes_for_season(season):
                return self._receipt(action, payload, success=False, reason="unsupported-mode")
            with self._lock:
                # Cancellation may arrive while this mutator waits for state ownership.
                if self._cancelled(cancelled):
                    return self._receipt(action, payload, success=False, reason="cancelled", cancelled=True)
                changed_mode = mode != self._mode or season != self._season
                changed_profile = profile != self._profile
                if changed_mode and (self._active or self._round_preparing):
                    return self._receipt(action, payload, success=False,
                                         reason="end-round-before-changing-mode")
                if changed_mode:
                    self._manual_alignment = False
                    self.invalidate("mode-changed")
                elif changed_profile:
                    self._display_generation = self._display_generation + 1
                    self._discard_sibling()
                if changed_mode:
                    self._active = self._map_open = self._round_preparing = False
                    self._prepared_round_ready = False
                    self._core.reset_round(reason="mode-changed")
                    old_engine = self._engine
                    self._group = self._engine = None
                    self._clear_candidates()
                    self._map_id, self._floor = "", ""
                    if self._capture is not None:
                        self._capture.disable()
                    self._release_inactive_engine_caches(old_engine, keep_key=f"{season}:{mode}")
                self._season = season
                self._mode, self._profile = mode, profile
                self._publish_game_pointer_context_locked()
                self._offline.dispatch("set_context", dict(season=season, mode=mode, profileId=profile))
            if (changed_profile or payload.get("refreshDisplay") is True) and not changed_mode:
                return self._reproject_route_display(action, payload, cancelled)
            return self._receipt(action, payload, success=True, reason="context-updated")
        if self._cancelled(cancelled):
            return self._receipt(action, payload, success=False, reason="cancelled", cancelled=True)
        if action == "refresh_map":
            return self._refresh_map(payload, cancelled)
        if action in ("inspect_engine_resources", "rank_saved_frame", "load_saved_result", "saved_result", "load_saved_pose"):
            with self._work:
                result = self._offline.dispatch(action, payload, cancelled)
            return self._receipt(action, payload, success=result["success"], reason=result["reason"], offline=result)
        try:
            with self._work:
                if action == "prepare_manual_alignment":
                    if not self._is_package_season():
                        return self._receipt(action, payload, success=False, reason="manual-session-not-required")
                    prepared = self._start(payload, cancelled, manual=True, expected_epoch=capture_request_epoch)
                    if not prepared["success"]:
                        return prepared
                    activated = self._ensure_round_active(payload, cancelled, expected_epoch=capture_request_epoch)
                    if not activated["success"]:
                        with self._lock:
                            if capture_request_epoch == self._epoch:
                                self.dispatch("end_round")
                    return self._receipt(action, payload, **activated)
                if action in ("fit_manual_frame", "observe_manual_floor"):
                    return self._capture_manual_alignment(action, payload, cancelled, expected_epoch=capture_request_epoch)
                if action == "recover_map_open":
                    return self._recover_map_open(payload, cancelled)
                if action == "probe_map_after_drag":
                    return self._probe_map_after_drag(payload, cancelled)
                if action == "remember_render_material":
                    return self._remember_render_material(str(payload.get("renderToken", "")), payload, cancelled)
                if action == "bind_capture":
                    if self._capture is None:
                        raise RuntimeError("capture-provider-unavailable")
                    preparing = self._round_preparing and not self._active
                    self.dispatch("end_round", payload)
                    bind_full = getattr(self._capture, "bindFullClient", None)
                    if not callable(bind_full):
                        raise RuntimeError("full-client-capture-binding-unavailable")
                    bind_full(int(payload["hwnd"]))
                    if preparing:
                        prepared = self._start(payload, cancelled)
                        if not prepared["success"]:
                            return prepared
                    return self._receipt(action, payload, success=True, reason="capture-bound-disabled")
                if action == "toggle_round":
                    return self.dispatch("end_round" if self._active or self._round_preparing else "start_round", payload, cancelled)
                if action == "start_round":
                    return self._start(payload, cancelled)
                if action in ("capture_now", "map"):
                    with self._lock:
                        if capture_request_epoch != self._epoch or self._cancelled(cancelled):
                            return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                    self.cancel_map_open_recovery("new-capture-request")
                    # Carry the admission ticket across every blocking hand-off.
                    # Helpers must not adopt a later close/cancel/new-open epoch.
                    activated = self._ensure_round_active(payload, cancelled,
                        expected_epoch=capture_request_epoch, allow_prepare=action != "map")
                    if not activated["success"]:
                        return self._receipt(action, payload, success=False, reason=activated["reason"],
                            stale=bool(activated.get("stale")))
                    with self._lock:
                        if capture_request_epoch != self._epoch or self._cancelled(cancelled):
                            return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                        self._capture_pending = True
                        self._capture_pending_owner = (capture_request_epoch, capture_request_id)
                    return self._capture_and_solve(action, payload, cancelled, expected_epoch=capture_request_epoch)
            return self._receipt(action, payload, success=False, reason="unsupported-action", unavailable=True)
        except Exception as error:
            with self._lock:
                # The work lock does not own a newer input's lifetime. An old
                # acquisition error may report failure, never revoke its successor.
                stale_owner = action in ("map", "capture_now", "prepare_manual_alignment", "fit_manual_frame", "observe_manual_floor") and capture_request_epoch != self._epoch
                if not stale_owner:
                    self._invalidate_on_runtime_error(
                        error, self._refresh_render_owner(), f'execute:{action}:{type(error).__name__}',
                        use_resource_reason=True)
            return self._error_receipt(action, payload, error, stale=stale_owner, include_unavailable=True)

    def _get_engine(self, mode, season="s0", *, require_live=True):
        season = normalize_season(season)
        getter = getattr(self._factories, "get_engine", None)
        if season != "s0" and not callable(getter):
            from client_providers import ProviderUnavailable
            raise ProviderUnavailable(f"season-resources-unavailable:{season}")
        engine = getter(mode, season) if callable(getter) else self._factories[mode]()
        if require_live:
            from client_providers import EngineFactories, ProviderUnavailable
            report = EngineFactories._engine_capability_fields(engine, season)
            if not report['liveReady'] and not self._s1_candidate_available(report, engine):
                raise ProviderUnavailable(";".join(report['liveGaps']) or f"season-live-contract-unavailable:{season}")
        return engine

    def _start(self, payload, cancelled, *, manual=False, expected_epoch=None):
        if self._capture is None:
            raise RuntimeError("capture-provider-unavailable")
        if self._evidence_kind == "live-client-capture" and not callable(getattr(self._capture, "is_current", None)):
            raise RuntimeError("capture-context-recheck-unavailable")
        with self._lock:
            if expected_epoch is not None and expected_epoch != self._epoch:
                return self._receipt("start_round", payload, success=False, reason="cancelled-or-stale", stale=True)
            epoch, mode, season = self._epoch, self._mode, self._season
            if self._active or (self._round_preparing and self._prepared_round_ready):
                return self._receipt("start_round", payload, success=True,
                    reason="round-already-active" if self._active else "round-already-prepared")
            preselected = self._gate.selected_id if self._candidate_edit and self._gate is not None else None
            self._round_preparing = True
            self._prepared_round_ready = False
        try:
            engine = self._get_engine(mode, season, require_live=not manual)
            if manual:
                from floor_contract import floor_contract
                contract = floor_contract(mode, season=season)
                if not self._is_package_season(season) or contract is None or tuple(engine.identity_floors) != contract.floor_ids:
                    raise ValueError("manual-floor-resource-contract-mismatch")
        except Exception:
            with self._lock:
                if epoch == self._epoch:
                    self._round_preparing = False
            raise
        if self._cancelled(cancelled):
            with self._lock:
                if epoch == self._epoch:
                    self._round_preparing = False
            return self._receipt("start_round", payload, success=False, reason="cancelled", cancelled=True)
        with self._lock:
            if epoch != self._epoch or mode != self._mode or season != self._season:
                return self._receipt("start_round", payload, success=False, reason="stale-context", stale=True)
            self._core.reset_round(reason="round-prepared")
            if self._is_package_season(season):
                from floor_contract import floor_contract
                contract = floor_contract(mode, season=season)
                if contract is None or tuple(engine.identity_floors) != contract.floor_ids:
                    raise ValueError("round-floor-resource-contract-mismatch")
                self._core = AlignmentCoreV2(clock=self._monotonic, floors=contract.floor_ids)
            elif self._core.floors != ("B1", "1", "2"):
                self._core = AlignmentCoreV2(clock=self._monotonic)
            self._round += 1
            self._cycle = self._frame_generation = 0
            self._probe_misses = 0
            self._active, self._map_open = False, False
            self._round_preparing = self._prepared_round_ready = True
            self._map_id = self._floor = self._frame_id = ""
            self._group = self._render = None
            self._engine = engine
            self._manual_alignment = manual
            self._attach_identity_engine(engine)
            from nightmare_candidate import RouteDisplayGate
            self._clear_candidates()
            self._gate = RouteDisplayGate(engine.pack)
            self._update_candidates([], "")
            if manual and not self._s1_floor_observer_available(engine):
                self._manual_floor = self._floor = str(engine.pack.default_entry_floor)
                self._manual_override = True
                self._floor_required = False
            elif manual:
                self._manual_floor = None
                self._manual_override = False
                self._observed_floor = self._floor = ""
                self._floor_required = True
            if preselected and preselected in engine.pack.by_id:
                self._gate.select(preselected)
                self._candidate_edit = self._selection_pending = True
        return self._receipt("start_round", payload, success=True, reason="round-prepared")

    def _ensure_round_active(self, payload, cancelled, *, expected_epoch=None, allow_prepare=True):
        with self._lock:
            if expected_epoch is not None and expected_epoch != self._epoch:
                return dict(success=False, reason="cancelled-or-stale", stale=True)
            if self._active:
                return dict(success=True, reason="round-already-active")
            if not allow_prepare and not (self._round_preparing and self._prepared_round_ready):
                return dict(success=False, reason="round-not-started")
        if allow_prepare:
            prepared = self._start(payload, cancelled, expected_epoch=expected_epoch)
            if not prepared["success"]:
                return prepared
        with self._lock:
            if expected_epoch is not None and expected_epoch != self._epoch:
                return dict(success=False, reason="cancelled-or-stale", stale=True)
            epoch, engine = self._epoch, self._engine
            capture = self._capture
            previous = self._capture_activation_owner
            activation_owner = self._capture_activation_owner = dict(
                provider=capture, status="pending", cleanup=False)
            if previous is not None and previous["provider"] is capture:
                activation_owner["cleanup"] = previous["cleanup"]
        attempted = False
        try:
            if self._cancelled(cancelled):
                return dict(success=False, reason="cancelled-or-stale", stale=True)
            attempted = True
            if not capture.enable():
                return dict(success=False, reason="capture-enable-rejected")
            with self._lock:
                if (self._cancelled(cancelled) or epoch != self._epoch or engine is not self._engine
                        or capture is not self._capture or self._capture_activation_owner is not activation_owner
                        or not self._round_preparing or not self._prepared_round_ready):
                    return dict(success=False, reason="cancelled-or-stale", stale=True)
                self._active, self._round_preparing = True, False
                activation_owner["status"] = "committed"
        finally:
            with self._lock:
                if activation_owner["status"] != "committed":
                    activation_owner["status"] = "failed"
                    if attempted or activation_owner["cleanup"]:
                        current = self._capture_activation_owner
                        # An in-flight successor inherits cleanup responsibility.
                        # A failed successor cannot shield a late enable forever.
                        if (current is activation_owner or current["provider"] is not capture
                                or current["status"] == "failed"
                                or (current["status"] == "committed"
                                    and not (self._active and self._capture is capture))):
                            capture.disable()
                        elif current["status"] == "pending":
                            current["cleanup"] = True
        self._notify("round-started", reason="round-active")
        return dict(success=True, reason="round-active")

    def _map_recovery_scope(self):
        return (self._epoch, self._round, self._cycle, self._mode, self._profile,
            self._display_generation, self._capture_generation(), self._last_map_input_sequence)

    @staticmethod
    def _map_observed(engine, observation, floor_read):
        from session_state_machine import verified_map_hotkey_frame
        return (observation.get("mapOpen") is True if engine.pack.mode == "difficult" else
            observation.get("detected") is True or verified_map_hotkey_frame(observation, floor_read))

    def map_open_recovery_status(self):
        """Metadata only; timer and worker share one finite, scoped observation budget."""
        with self._lock:
            row = self._map_recovery
            if row is None:
                return dict(pending=False)
            now = self._monotonic()
            current = self._active and row["scope"] == self._map_recovery_scope()
            pending = current and row["remaining"] > 0 and now < row["expiresAt"]
            return dict(id=row["id"], pending=pending, due=pending and now >= row["nextAt"],
                remaining=row["remaining"], reason="waiting" if pending else
                "scope-changed" if not current else "budget-exhausted")

    def cancel_map_open_recovery(self, reason="cancelled"):
        with self._lock:
            row, self._map_recovery = self._map_recovery, None
        if row is not None:
            self._notify("map-recovery-ended", reason=reason, recoveryId=row["id"],
                mapAttempt=dict(recoveryId=row["id"], openingId=row.get("openingId"), inputSequence=row.get("inputSequence")))

    def _arm_map_open_recovery(self, cancelled, epoch, payload=None, fallback_probe=None):
        with self._lock:
            if self._cancelled(cancelled) or epoch != self._epoch:
                return False
            # No confirmed close has been observed. Withdraw pixels but retain
            # the physical open intent and a bounded opportunity to observe it.
            self.invalidate("map-preparation-unconfirmed")
            self._map_open = False
            now = self._monotonic()
            self._map_recovery = dict(id=uuid4().hex, scope=self._map_recovery_scope(),
                remaining=MAP_RECOVERY_PROBES, nextAt=now + MAP_RECOVERY_INTERVAL,
                expiresAt=now + MAP_RECOVERY_SECONDS,
                openingId=(payload or {}).get("_diagnosticOpeningId"),
                inputSequence=(payload or {}).get("inputSequence"),
                fallbackProbe=fallback_probe if fallback_probe is not None else {})
            row = self._map_recovery
        self._notify("map-recovery-pending", reason="map-preparation-unconfirmed",
            recoveryId=row["id"],
            mapAttempt=dict(recoveryId=row["id"], openingId=row["openingId"], inputSequence=row["inputSequence"]))
        return True

    def _recover_map_open(self, payload, cancelled):
        action = "recover_map_open"
        payload.pop("_recoveryRenderOwner", None)
        payload.pop("_recoveryResultScope", None)
        with self._lock:
            row = self._map_recovery
            state = self.map_open_recovery_status()
            if (self._cancelled(cancelled) or row is None or payload.get("recoveryId") != row["id"]):
                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            payload["_diagnosticOpeningId"] = row.get("openingId")
            payload["inputSequence"] = row.get("inputSequence")
            if not state["pending"]:
                self.cancel_map_open_recovery(state["reason"])
                return self._receipt(action, payload, success=False, reason="map-open-recovery-exhausted")
            if not state["due"]:
                return self._receipt(action, payload, success=False, reason="map-open-recovery-waiting", recoveryPending=True)
            row["remaining"] -= 1
            row["nextAt"] = self._monotonic() + MAP_RECOVERY_INTERVAL
            epoch, engine, expected = self._epoch, self._engine, row["scope"]
            self._capture_pending = True
        obsolete = lambda: self._cancelled(cancelled) or self._map_recovery is not row or expected != self._map_recovery_scope()
        self._new_diagnostic_attempt(payload)
        payload["_diagnosticOpeningId"] = row.get("openingId")
        payload["inputSequence"] = row.get("inputSequence")
        host = _PreparationHost(self, engine, obsolete, payload, row.get("fallbackProbe"))
        host.diagnostics.emit("begin", "map-open-recovery", recoveryId=row["id"])
        try:
            # Exactly one fresh probe; no second preparation loop or new input
            # sequence. Native/frame/floor checks remain in the original path.
            try:
                prepared, stopped = host._capture_map_open_full_probe(None, self._cycle + 1, epoch, None,
                    time.perf_counter() + max(0., row["expiresAt"] - self._monotonic()), _Cancellation(obsolete))
                prepared = prepared or host.last_unresolved
            except Exception as error:
                if obsolete():
                    host.diagnostics.finish("cancelled-or-stale")
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                if not isinstance(error, OSError):
                    raise
                prepared, stopped = None, False
            terminal_receipt = None
            with self._lock:
                if obsolete():
                    host.diagnostics.finish("cancelled-or-stale")
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                expired = self._monotonic() >= row["expiresAt"]
                if prepared is not None and not expired:
                    host.diagnostics.finish("recovery-current-frame")
                else:
                    pending = not expired and row["remaining"] > 0
                    reason = "map-open-recovery-pending" if pending else "map-open-recovery-exhausted"
                    if not pending:
                        self.cancel_map_open_recovery("budget-exhausted")
                    host.diagnostics.finish(reason)
                    terminal_receipt = self._receipt(action, payload, success=False, reason=reason, recoveryPending=pending)
            if terminal_receipt is not None:
                if not pending:
                    self._terminal_failure_sample("map-open-recovery-exhausted", payload,
                        host.last_capture[0] if host.last_capture is not None else None,
                        lambda: not self._cancelled(cancelled) and expected == self._map_recovery_scope())
                return terminal_receipt
            result = self._capture_and_solve(action, payload, cancelled, prepared=prepared, recovery_scope=expected)
            with self._lock:
                published_owner = payload.get("_recoveryRenderOwner")
                if (self._cancelled(cancelled) or payload.get("_recoveryResultScope", expected) != self._map_recovery_scope()
                        or published_owner is not None and published_owner != self._refresh_render_owner()):
                    self._retire_refresh_owner(payload.get("_recoveryRenderOwner"))
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                if result.get("stale") and self._retire_refresh_owner(payload.get("_recoveryRenderOwner")):
                    result = dict(result, liveAuthorization=False)
                # Main's floor policy can defer a current positive sample.
                # Retain this ticket's existing budget until it is accepted.
                if result.get("reason") != "floor-policy-deferred":
                    self.cancel_map_open_recovery("current-frame-recovered")
                return result
        except Exception as error:
            # A recovery may already have published before its worker finishes.
            # A later drag owns that row's new revision, even with the same token.
            with self._lock:
                published_owner = payload.get("_recoveryRenderOwner")
                if (self._cancelled(cancelled) or payload.get("_recoveryResultScope", expected) != self._map_recovery_scope()
                        or published_owner is not None and published_owner != self._refresh_render_owner()):
                    self._retire_refresh_owner(payload.get("_recoveryRenderOwner"))
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                self._invalidate_on_runtime_error(
                    error, self._refresh_render_owner(), f'map-recovery:{action}:{type(error).__name__}')
            return self._error_receipt(action, payload, error)
        finally:
            with self._lock:
                self._capture_pending = False

    def _refresh_render_owner(self):
        # A physical drag can keep token/frame/generation but advance revision.
        # Material acknowledgements alone do not transfer observation ownership.
        row = self._render
        return tuple(row.get(key) for key in ("epoch", "cycleId", "frameId", "generation",
            "token", "authorizationId", "transformRevision")) if row is not None else None

    def _retire_refresh_owner(self, owner):
        if owner is None:
            return False
        return self._retire_material_owner(owner, "refresh-cancelled-or-stale")

    def _retained_material_current(self, owner):
        """Keep a completed display's grant without authorizing newer evidence."""
        row = self._render
        if not (row is not None and row.get("poseFinalVerified") is True
                and not row.get("requiresMaterialAck")
                and owner == self._refresh_render_owner() and self._display_current(row)
                and row["profileId"] == self._profile
                and row.get("engineIdentity") == id(self._engine)
                and row.get("displayGeneration") == self._display_generation
                and self._capture_is_current(self._render_capture_context, row.get("captureGeneration"))):
            return False
        check_current = getattr(self._engine, 'qt_assert_resource_current', None)
        try:
            if callable(check_current):
                check_current()
        except (OSError, ValueError, RuntimeError):
            return False
        return True

    def _retire_material_owner(self, owner, reason):
        with self._lock:
            if owner != self._refresh_render_owner() or self._retained_material_current(owner):
                return False
            self._revoke_render(reason)
            return True

    def _refresh_map(self, payload, cancelled):
        # Passive timer requests never build an unbounded worker backlog.
        if not self._work.acquire(blocking=False):
            return self._receipt("refresh_map", payload, success=True, reason="refresh-coalesced", coalesced=True)
        owns_capture = False
        epoch = self._epoch
        owner = None
        payload.pop("_refreshRenderOwner", None)
        try:
            with self._lock:
                if (self._capture_pending or self._group_choice_inflight is not None or self._transient_drag is not None
                        or self._pending_sibling is not None and self._pending_sibling.get("projection")):
                    return self._receipt("refresh_map", payload, success=True, reason="refresh-coalesced", coalesced=True)
                if not self._active or not self._map_open:
                    return self._receipt("refresh_map", payload, success=False, reason="map-refresh-not-active")
                transient = self._transient_cycle_current()
                owner = self._refresh_render_owner()
                self._capture_pending = owns_capture = True
                capture_owner = self._capture_pending_owner = (epoch, object())
            if transient:
                receipt = self._probe_map_after_drag(payload, cancelled)
                if receipt.get("success"):
                    receipt = self._retry_desired_group_member("refresh_map", payload, cancelled, receipt)
            else:
                receipt = self._capture_and_solve("refresh_map", payload, cancelled)
            published_owner = payload.get("_refreshRenderOwner", owner)
            with self._lock:
                if (self._cancelled(cancelled)
                        or receipt.get("success") is True and published_owner is not None
                        and published_owner != self._refresh_render_owner()):
                    self._retire_refresh_owner(published_owner)
                    return self._receipt("refresh_map", payload, success=False,
                        reason="cancelled-or-stale", stale=True)
                if receipt.get("stale") and self._retire_refresh_owner(published_owner):
                    receipt = dict(receipt, liveAuthorization=False)
            return receipt
        except Exception as error:
            # Cancellation belongs to this worker. In-flight capture may raise
            # after the UI has already published a newer transient transform
            # (often with the same render token). It cannot invalidate that
            # current owner. Ordinary failures also preserve completed material.
            with self._lock:
                published_owner = payload.get("_refreshRenderOwner", owner)
                current_owner = self._refresh_render_owner()
                # This worker may have revoked its old grant before a fallback
                # failed. No current grant is not a transfer to a newer owner.
                if (self._cancelled(cancelled) or epoch != self._epoch
                        or current_owner is not None and published_owner != current_owner):
                    self._retire_refresh_owner(published_owner)
                    return self._receipt("refresh_map", payload, success=False,
                        reason="cancelled-or-stale", stale=True)
                self._invalidate_on_runtime_error(error, current_owner, f'refresh-map:{type(error).__name__}')
            return self._error_receipt("refresh_map", payload, error)
        finally:
            if owns_capture:
                with self._lock:
                    if self._capture_pending_owner is capture_owner:
                        self._capture_pending = False
                        self._capture_pending_owner = None
            self._work.release()

    def _try_refresh_current(self, payload, captured, frame, floor, digest, capture_generation,
                             engine, epoch, obsolete, *, floor_read=None):
        """Renew an unchanged measured H with fresh residual/core authority."""
        import numpy as np
        from alignment_core_v2 import AlignmentCandidate
        from alignment_observation import rendered_profile_residual_is_verified
        # Do not renew a cached pose on a newly captured contradictory floor.
        # The normal observation path below binds this frame/generation and
        # emits the common structured rejection before any fit is attempted.
        if self._floor_read_conflicts(floor_read or {}, floor):
            return None
        if self._steady_material_ready and bool(self._settings.get("idvb0059Enabled", True)):
            return None
        with self._lock:
            if obsolete():
                return self._receipt("refresh_map", payload, success=False, reason="cancelled-or-stale", stale=True)
            row = self._render
            eligible = bool(row is not None and self._display_current(row)
                and row["floor"] == floor and row["profileId"] == self._profile
                and row.get("captureGeneration") == capture_generation
                and self._render_capture_context == captured.context)
            if not eligible:
                reason = "observed-floor-changed" if row is not None and row["floor"] != floor else "refresh-current-pose-unavailable"
            else:
                row = dict(row)
                map_id = self._map_id
                current_frame = self._frame_id
                cycle = self._cycle
                group = self._group
        if not eligible:
            with self._lock:
                if obsolete():
                    return self._receipt("refresh_map", payload, success=False, reason="cancelled-or-stale", stale=True)
                self._retire_material_owner(self._refresh_render_owner(), reason)
            return None
        self._set_pose_phase("pending", "current-frame-refresh", map_id, floor, current_frame, self._frame_generation)
        host = _AlignmentHost(engine, group, self._settings, grid_runtime=self.grid_runtime)
        basis = engine.qt_adapters.matrix_profile_to_canonical("shared-structure", map_id, floor)
        if basis is None:
            with self._lock:
                if obsolete():
                    return self._receipt("refresh_map", payload, success=False, reason="cancelled-or-stale", stale=True)
                self._retire_material_owner(self._refresh_render_owner(), "refresh-reference-basis-unavailable")
            return None
        canonical = np.asarray(row["canonicalMatrix"], np.float64)
        source_matrix = canonical @ np.asarray(basis, np.float64)
        residual_options = {}
        if self._manual_alignment and self._s1_floor_observer_available(engine):
            from single_map_structure import current_geometry
            context = current_geometry(frame, observation_bounds=(0, 0, frame.shape[1], frame.shape[0]))
            if context is None or context.get("visible") is None:
                with self._lock:
                    if not obsolete():
                        self._retire_material_owner(self._refresh_render_owner(), "manual-current-geometry-unavailable")
                return None
            residual_options["visible_override"] = context["visible"]
        residual, _ = host._canonical_geometry_current_frame_residual(
            frame, map_id, floor, "shared-structure", source_matrix, None, **residual_options)
        with self._lock:
            # The cancellation check and any rejection below are one owner
            # transaction. A first drag delta must not land between them.
            if obsolete():
                return self._receipt("refresh_map", payload, success=False, reason="cancelled-or-stale", stale=True)
            if self._transient_drag is not None or self._transient_cycle_current():
                return self._receipt("refresh_map", payload, success=True, reason="refresh-coalesced", coalesced=True)
            if (obsolete() or self._render is None or self._render["token"] != row["token"]
                    or current_frame != self._frame_id or epoch != self._epoch
                    or cycle != self._cycle or self._floor != floor):
                return self._receipt("refresh_map", payload, success=False, reason="cancelled-or-stale", stale=True)
            if not rendered_profile_residual_is_verified(residual):
                self._retire_material_owner(self._refresh_render_owner(), "current-frame-residual-failed")
                return None
            if not self._capture_is_current(captured.context, capture_generation):
                self.invalidate("capture-context-changed")
                return self._receipt("refresh_map", payload, success=False, reason="capture-context-changed", stale=True)
            # Image.Ready can acknowledge this unchanged material while the
            # residual calculation runs. Preserve only that receipt, after all
            # old-scope checks and before advancing frame authority. The queued
            # remember worker must consume the fresh frame/fit/context below.
            previous = self._remember_proposals.get(row["token"])
            material_accepted = bool(previous and previous["accepted"]
                and previous["context"] == self._steady_context()
                and previous["group"] is self._group)
            generation = self._frame_generation + 1
            frame_id = f"{self._round}:{generation}:{digest[:16]}"
            core = self._copy_pose_core(self._core)
            core.begin_observation(cycle_id=cycle, map_id=map_id, floor=floor,
                frame_generation=generation, frame_signature=(digest,), reason="current-pose-refresh")
            candidate = AlignmentCandidate(map_id, floor, canonical,
                "same-floor-reopen-verified-refresh", generation, confidence=1.0, anchor_count=1,
                anchor_kind="global", current_frame_verified=True, residual_verified=True,
                global_residual_verified=True, translation_only=True,
                metadata=dict(routeProfileId="shared-structure"))
            decision = core.adjudicate(candidate)
            token = core.authorize(decision)
            if token is None or not core.commit(token, persist_pose=False):
                self._retire_material_owner(self._refresh_render_owner(), "refresh-core-commit-rejected")
                return self._receipt("refresh_map", payload, success=False, reason=decision.reason)
            self._discard_sibling()
            self._core = core
            self._frame_generation, self._frame_id = generation, frame_id
            self._last_observation = dict(captured=captured, frame=frame, floor=floor, digest=digest, created_at=self._monotonic(),
                capture_generation=capture_generation, frame_id=frame_id, observed_floor=self._observed_floor,
                cycle_id=self._cycle, generation=self._frame_generation, floor_read=copy.deepcopy(floor_read or {}))
            self._publish_game_pointer_context_locked()
            self._probe_misses = 0
            self._render = dict(row, authorizationId=token.authorization_id, frameId=frame_id,
                generation=generation, observedFloor=self._observed_floor,
                floorSource=self._current_floor_source())
            payload["_refreshRenderOwner"] = self._refresh_render_owner()
            self._render_capture_context = captured.context
            if self._reference_sheet is not None:
                self._reference_sheet.update(self._identity_fields())
            self._remember_provisional_reference()
            render_token = self._render["token"]
            self._fit_reporting.success(self._fit_reporting_scope())
            self._register_material_proposal(self._render, frame,
                dict(success=True, selectedRouteCurrentFrameResidual=residual), captured, self._group,
                accepted=material_accepted, player_structure=previous.get("playerStructure") if previous else None)
        self._set_pose_phase("valid", "current-pose-refreshed", map_id, floor, frame_id, generation)
        self._notify("render-ready", reason="current-pose-refreshed", token=render_token, unchanged=True)
        if material_accepted:
            # A refresh may have superseded a running remember job. Re-offer
            # its fresh proposal; Session deduplicates an already queued token.
            self._notify("render-material-accepted", token=render_token, reason="current-material-revalidated")
        if obsolete():
            return self._receipt("refresh_map", payload, success=False, reason="cancelled-or-stale", stale=True)
        return self._receipt("refresh_map", payload, success=True, reason="current-pose-refreshed",
                             renderToken=render_token, unchanged=True,
                             diagnosticOnly=self._evidence_kind != "live-client-capture")

    def _capture_manual_alignment(self, action, payload, cancelled, *, expected_epoch=None):
        with self._lock:
            if expected_epoch is None:
                expected_epoch = self._epoch
            if expected_epoch != self._epoch or self._cancelled(cancelled):
                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            engine = self._engine
        # The manual floor observer checks its contract on every cancellation
        # probe. Share the automatic path's read proof for this request only.
        # _solve_observation still verifies consumed resources before display.
        make_scope = getattr(engine, "qt_resource_read_scope", None)
        scope = make_scope(cancelled=cancelled) if callable(make_scope) else nullcontext()
        with self._work, scope:
            with self._lock:
                if expected_epoch != self._epoch or self._engine is not engine or self._cancelled(cancelled):
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                observed_floor = self._s1_floor_observer_available(engine)
            if observed_floor:
                return self._capture_s1_observed_floor(action, payload, cancelled, expected_epoch=expected_epoch)
            return self._capture_operator_alignment(action, payload, cancelled, expected_epoch=expected_epoch)

    def _capture_s1_observed_floor(self, action, payload, cancelled, *, expected_epoch=None):
        """Manual identity plus a fresh, independent floor observation.

        A passive tick can maintain an open cycle, or consume an existing
        opening edge's finite recovery budget. It can never open a new cycle.
        All four positions may supply current-frame private-test evidence.
        B3/B4 remain synthetic-only, independently of automatic admission.
        """
        if expected_epoch is None:
            with self._lock:
                expected_epoch = self._epoch
        with self._work:
            with self._lock:
                if expected_epoch != self._epoch or self._cancelled(cancelled):
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                if self._cancelled(cancelled):
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                if not (self._manual_alignment and self._active and self._s1_floor_observer_available()
                        and self._engine is not None and self._map_id):
                    return self._receipt(action, payload, success=False, reason="manual-map-required")
                recovery_owner = recovery_scope = None
                if action == "observe_manual_floor" and (not self._map_open or "recoveryId" in payload):
                    row = self._map_recovery
                    status = self.map_open_recovery_status()
                    if (row is None or payload.get("recoveryId") != row["id"]
                            or not status.get("pending") or not status.get("due")):
                        return self._receipt(action, payload, success=False, reason="manual-floor-observation-not-active")
                    row["remaining"] -= 1
                    row["nextAt"] = self._monotonic() + MAP_RECOVERY_INTERVAL
                    recovery_owner, recovery_scope = row, row["scope"]
                sequence = payload.get("inputSequence") if payload.get("s1OpenEdge") is True else payload.get("inputObservationSequence")
                if sequence is not None:
                    if (type(sequence) is not int or sequence < self._last_map_input_sequence
                            or payload.get("s1OpenEdge") is True and sequence == self._last_map_input_sequence):
                        return self._receipt(action, payload, success=False, reason="stale-map-input", stale=True)
                    self._last_map_input_sequence = sequence
                self._begin_failure_opening(payload)
                epoch, engine, map_id = self._epoch, self._engine, self._map_id
                manual_target, old_floor = self._manual_floor, self._floor
                owner = self._manual_capture_owner = object()
                self._capture_pending = True
                if action != "observe_manual_floor":
                    self._revoke_render("manual-current-frame-request")

            def obsolete():
                return (self._cancelled(cancelled) or epoch != self._epoch or engine is not self._engine
                        or not self._active or not self._manual_alignment or map_id != self._map_id
                        or manual_target != self._manual_floor or not self._s1_floor_observer_available(engine)
                        or recovery_owner is not None and (self._map_recovery is not recovery_owner
                            or recovery_scope != self._map_recovery_scope()
                            or self._monotonic() >= recovery_owner["expiresAt"]))

            try:
                if payload.get("s1OpenEdge") is True or payload.get("foregroundReturn") is True:
                    from map_open_preparation import prepare_map_open_frame
                    preparation = _PreparationHost(self, engine, obsolete, payload)
                    try:
                        prepared = prepare_map_open_frame(preparation, None, self._cycle + 1,
                            time.perf_counter() + preparation.CAPTURE_VISUAL_DEADLINE_SECONDS,
                            _Cancellation(obsolete), round_identity_locked=True,
                            capture_context_provider=lambda hwnd: None)
                    except Exception:
                        preparation.diagnostics.finish("preparation-exception")
                        raise
                    if prepared is None:
                        with self._lock:
                            if obsolete():
                                preparation.diagnostics.finish("cancelled-or-stale")
                                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                            self._observed_floor = self._floor = ""
                            self._s1_floor_source = "unknown"
                            self._floor_required = True
                            if not self._arm_map_open_recovery(cancelled, epoch, payload, preparation.fallback_probe):
                                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                            if payload.get("bindingResume") is True and preparation.last_capture is not None:
                                captured, capture_generation = preparation.last_capture
                                payload["_mapInputVisual"] = dict(open=None, epoch=self._epoch,
                                    sequence=self._last_map_input_sequence, captured=captured,
                                    captureGeneration=capture_generation)
                            preparation.diagnostics.finish("map-open-preparation-deadline")
                            return self._receipt(action, payload, success=False, reason="map-open-preparation-deadline", recoveryPending=True)
                    preparation.diagnostics.finish("prepared-current-frame")
                    captured, observation, observed, capture_generation, read = prepared
                    frame = _test_input_copy(self._full_frame(captured))
                else:
                    capture_generation = self._capture_generation()
                    captured = self._capture_frame(obsolete)
                    frame = _test_input_copy(self._full_frame(captured))
                    with self._lock:
                        if obsolete() or not self._capture_is_current(captured.context, capture_generation):
                            return self._receipt(action, payload, success=False, reason="stale-context", stale=True)
                    observation, observed, read = self._observe(engine, frame)
                frame.setflags(write=False)
                digest = hashlib.sha256(frame.tobytes()).hexdigest()
                with self._lock:
                    if obsolete() or not self._capture_is_current(captured.context, capture_generation):
                        return self._receipt(action, payload, success=False, reason="stale-context", stale=True)
                    opened = read.get("mapOpen")
                    raw = read.get("rawSelectedFloor")
                    supported = (type(raw) is int and raw in (-1, -2, -3, -4)
                                 and read.get("automaticFloorEligible") is True)
                    floor = str(raw) if opened is True and supported else ""
                    self._observed_floor = str(raw) if supported and opened is True else ""
                    self._s1_raw_floor = raw
                    self._s1_floor_reason = read.get("reason", "s1-floor-unknown")
                    self._s1_floor_source = "automatic-current-frame" if floor else "unknown"
                    if supported and manual_target is not None:
                        # Retire an old operator fallback when trusted current
                        # evidence contradicts it; never reuse it on a later layer.
                        self._manual_floor = manual_target = None
                    if opened is False:
                        self.invalidate("map-closed")
                        self._last_observation = None
                        payload["_mapInputVisual"] = dict(open=False, epoch=self._epoch,
                            sequence=self._last_map_input_sequence, captured=captured,
                            captureGeneration=capture_generation)
                        return self._receipt(action, payload, success=False, reason="s1-map-closed", mapOpen=False)
                    if opened is True:
                        # The current-frame proof consumes this ticket. Its
                        # deadline cannot later cancel a valid ongoing fit.
                        recovery_owner = recovery_scope = None
                        self._observe_map_open(action, payload)
                        self._map_recovery = None
                    payload["_mapInputVisual"] = dict(open=opened, epoch=self._epoch,
                        sequence=self._last_map_input_sequence, captured=captured, captureGeneration=capture_generation)
                    if not floor:
                        self._revoke_render("s1-floor-unknown")
                        self._group = None
                        self._core.reset_round(reason="s1-floor-unknown")
                        self._floor = ""
                        self._floor_required = True
                        self._frame_generation += 1
                        self._frame_id = f"{self._round}:{self._frame_generation}:{digest[:16]}"
                        self._last_observation = dict(captured=captured, frame=frame, floor=None, digest=digest,
                            created_at=self._monotonic(), capture_generation=capture_generation,
                            frame_id=self._frame_id, cycle_id=self._cycle, generation=self._frame_generation,
                            observed_floor="", floor_read=copy.deepcopy(read))
                        self._publish_game_pointer_context_locked()
                        return self._receipt(action, payload, success=False,
                            reason="s1-current-floor-unavailable")
                    intent = self._game_floor_intent
                    if (action == "observe_manual_floor"
                            and isinstance(intent, dict) and intent.get("awaitingObservation")
                            and intent.get("cycleId") == self._cycle
                            and self._monotonic() <= float(intent.get("expiresAt", 0.0))):
                        if raw != intent.get("floor"):
                            return self._receipt(action, payload, success=False, reason="floor-policy-deferred")
                        self._game_floor_intent = None
                        self._floor_click_epoch_span = None
                    elif isinstance(intent, dict):
                        self._game_floor_intent = None
                        self._floor_click_epoch_span = None
                    self._floor_required = False
                    if floor != old_floor:
                        self._revoke_render("s1-observed-floor-changed")
                        self._group = None
                        self._core.reset_round(reason="s1-observed-floor-changed")
                        self._floor = floor
                        self._reference_sheet = self._reference_capture_context = None
                if action == "observe_manual_floor" and floor == old_floor:
                    refreshed = self._try_refresh_current(payload, captured, frame, floor, digest,
                        capture_generation, engine, epoch, obsolete, floor_read=read)
                    if refreshed is not None:
                        return dict(refreshed, action=action)
                with self._lock:
                    if obsolete() or not self._capture_is_current(captured.context, capture_generation):
                        return self._receipt(action, payload, success=False, reason="stale-context", stale=True)
                    self._revoke_render("s1-current-floor-fit")
                    if floor != old_floor:
                        self._group = None
                        self._core.reset_round(reason="s1-observed-floor-changed")
                    self._floor = floor
                    self._frame_generation += 1
                    generation, cycle = self._frame_generation, self._cycle
                    self._frame_id = frame_id = f"{self._round}:{generation}:{digest[:16]}"
                    self._last_observation = dict(captured=captured, frame=frame, floor=floor, digest=digest,
                        created_at=self._monotonic(), capture_generation=capture_generation, frame_id=frame_id,
                        cycle_id=cycle, generation=generation, observed_floor=self._observed_floor,
                        floor_read=copy.deepcopy(read))
                    self._publish_game_pointer_context_locked()
                    group = self._group
                return self._solve_observation(action, payload, cancelled, engine, group, epoch,
                    captured, frame, floor, digest, capture_generation, generation, frame_id, cycle, map_id)
            except Exception as error:
                with self._lock:
                    if obsolete():
                        return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True,
                            errorType=type(error).__name__)
                    self._revoke_render("s1-floor-observation-error")
                raise
            finally:
                with self._lock:
                    if self._manual_capture_owner is owner:
                        self._manual_capture_owner = None
                        self._capture_pending = False

    def _capture_operator_alignment(self, action, payload, cancelled, *, expected_epoch=None):
        """Human map/floor intent plus a fresh frame; never detector evidence.

        The existing fitter and canonical residual must establish the pose.
        The explicit full-client search domain carries no map-open authority.
        """
        if expected_epoch is None:
            with self._lock:
                expected_epoch = self._epoch
        with self._work:
            with self._lock:
                if expected_epoch != self._epoch or self._cancelled(cancelled):
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                if not (self._is_package_season() and self._manual_alignment and self._active
                        and self._engine is not None and self._map_id and self._manual_floor):
                    return self._receipt(action, payload, success=False, reason="manual-map-floor-required")
                self._begin_failure_opening(payload)
                epoch, engine, group = self._epoch, self._engine, self._group
                map_id, floor = self._map_id, self._manual_floor
                self._revoke_render("manual-current-frame-request")
                owner = self._manual_capture_owner = object()
                self._capture_pending = True
            obsolete = lambda: self._cancelled(cancelled) or epoch != self._epoch
            try:
                capture_generation = self._capture_generation()
                captured = self._capture_frame(obsolete)
                frame = _test_input_copy(self._full_frame(captured))
                frame.setflags(write=False)
                digest = hashlib.sha256(frame.tobytes()).hexdigest()
                with self._lock:
                    if (obsolete() or not self._manual_alignment or not self._active
                            or engine is not self._engine or map_id != self._map_id
                            or floor != self._manual_floor or floor != self._floor
                            or not self._capture_is_current(captured.context, capture_generation)):
                        return self._receipt(action, payload, success=False, reason="stale-context", stale=True)
                    self._observe_map_open(action, payload)
                    self._observed_floor = ""
                    self._floor_required = False
                    self._frame_generation += 1
                    generation, cycle = self._frame_generation, self._cycle
                    self._frame_id = frame_id = f"{self._round}:{generation}:{digest[:16]}"
                    self._last_observation = dict(captured=captured, frame=frame, floor=None, digest=digest,
                        created_at=self._monotonic(), capture_generation=capture_generation, frame_id=frame_id,
                        cycle_id=cycle, generation=generation, observed_floor="",
                        floor_read=dict(selectedFloor=None, season=self._season, mode=self._mode,
                            floorSource="unavailable", reason="manual-target-not-detector-evidence"))
                return self._solve_observation(action, payload, cancelled, engine, group, epoch,
                    captured, frame, floor, digest, capture_generation, generation, frame_id, cycle, map_id)
            except Exception as error:
                with self._lock:
                    if obsolete():
                        return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True,
                            errorType=type(error).__name__)
                raise
            finally:
                with self._lock:
                    if self._manual_capture_owner is owner:
                        self._manual_capture_owner = None
                        self._capture_pending = False

    def _capture_and_solve(self, action, payload, cancelled, *, prepared=None, recovery_scope=None, expected_epoch=None):
        with self._lock:
            if self._cancelled(cancelled) or expected_epoch is not None and expected_epoch != self._epoch:
                return self._receipt(action, payload, success=False, reason='cancelled-or-stale', stale=True)
            if not self._active:
                return self._receipt(action, payload, success=False, reason='round-not-active')
            self._begin_failure_opening(payload)
            engine = self._engine
        make_scope = getattr(engine, 'qt_resource_read_scope', None)
        scope = make_scope(cancelled=cancelled) if callable(make_scope) else nullcontext()
        with scope:
            return self._capture_and_solve_owned(action, payload, cancelled, prepared=prepared,
                recovery_scope=recovery_scope, expected_epoch=expected_epoch)

    @staticmethod
    def _verify_resource_read_scope(engine):
        verify = getattr(engine, 'qt_verify_resource_read_scope', None)
        if callable(verify):
            verify()

    def _capture_and_solve_owned(self, action, payload, cancelled, *, prepared=None, recovery_scope=None, expected_epoch=None):
        if prepared is None:
            self._new_diagnostic_attempt(payload)
        with self._lock:
            if expected_epoch is not None and expected_epoch != self._epoch:
                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            if recovery_scope is not None:
                if self._cancelled(cancelled) or recovery_scope != self._map_recovery_scope() or self._map_recovery is None:
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            if not self._active:
                return self._receipt(action, payload, success=False, reason="round-not-active")
            epoch, engine, group = self._epoch, self._engine, self._group
            input_sequence = self._last_map_input_sequence
        # The previous completed material owns its original observation/grant
        # until replacement or an opening, floor, resource or capture boundary.
        foreground_return = action == "capture_now" and payload.get("foregroundReturn") is True
        if prepared is None and (action not in ("refresh_map", "capture_now") or foreground_return):
            with self._lock:
                self._game_floor_intent = None
                self._floor_click_epoch_span = None
            self._retire_material_owner(self._refresh_render_owner(), "new-capture")
        obsolete = lambda: self._cancelled(cancelled) or epoch != self._epoch
        preparing = action == "map" or foreground_return
        preparation_snapshot = None
        if prepared is not None:
            captured, observation, floor, capture_generation, floor_read = prepared
            opened = True
        elif preparing:
            from map_open_preparation import prepare_map_open_frame
            preparation = _PreparationHost(self, engine, obsolete, payload)
            round_locked = bool(self._map_id or self._s1_round_map_id
                or (self._s1_private_pool is not None and self._s1_private_pool.locked_id))
            try:
                prepared = prepare_map_open_frame(preparation, None, self._cycle + 1,
                    time.perf_counter() + preparation.CAPTURE_VISUAL_DEADLINE_SECONDS,
                    _Cancellation(obsolete), silent_hint=True, round_identity_locked=round_locked,
                    capture_context_provider=lambda hwnd: None)
            except Exception:
                preparation.diagnostics.finish("preparation-exception")
                raise
            preparation.diagnostics.stop_reason = preparation.stop_reason
            if prepared is None:
                if obsolete():
                    preparation.diagnostics.finish("cancelled-or-stale")
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                if preparation.last_unresolved is None:
                    diagnostic = preparation.observation_diagnostic()
                    self._automatic_failure_sample("map-open-preparation-deadline",
                        captured=preparation.last_capture[0] if preparation.last_capture is not None else None,
                        attempt_id=payload.get("_diagnosticAttemptId"), current=lambda: not obsolete(),
                        diagnostic=dict(self._failure_diagnostic(payload), preparationObservation=diagnostic))
                    preparation.diagnostics.finish("map-open-preparation-deadline")
                    if not self._arm_map_open_recovery(cancelled, epoch, payload, preparation.fallback_probe):
                        return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                    if payload.get("bindingResume") is True and preparation.last_capture is not None:
                        captured, capture_generation = preparation.last_capture
                        payload["_mapInputVisual"] = dict(open=None, epoch=self._epoch,
                            sequence=input_sequence, captured=captured, captureGeneration=capture_generation)
                    # Returning to the game may expose black/transition frames.
                    # No observation is not proof of a physical map close:
                    # keep display revoked without resetting the key intent.
                    return self._receipt(action, payload, success=False, reason="map-open-preparation-deadline",
                        preparationObservation=diagnostic)
                # A recognized map with unreadable floor stays available for
                # explicit manual correction; it grants no floor/pose authority.
                prepared = preparation.last_unresolved
                preparation.diagnostics.finish("current-floor-unavailable")
            else:
                preparation.diagnostics.finish("prepared-current-frame")
            captured, observation, floor, capture_generation, floor_read = prepared
            if (getattr(preparation, "last_stream_snapshot", None) is not None
                    and preparation.last_stream_snapshot[0] is captured):
                preparation_snapshot = preparation.last_stream_snapshot[1]
            opened = True
        else:
            capture_generation = self._capture_generation()
            if action == "capture_now":
                preflight = getattr(self._capture, "preflight", None)
                if callable(preflight):
                    try:
                        preflight(obsolete)
                    except Exception as error:
                        error.error_phase = "capture"
                        from client_capture import CaptureForegroundUnavailable
                        if not isinstance(error, CaptureForegroundUnavailable):
                            raise
                        with self._lock:
                            row = self._render
                            retain = bool(not obsolete() and row is not None and self._display_current(row)
                                and capture_generation == self._capture_generation()
                                and row.get("captureGeneration") == error.capture_generation
                                and self._render_capture_context == error.capture_context)
                        if not retain:
                            self._revoke_render("capture-preflight-context-invalid")
                        # Only this metadata-only refusal can retain anything.
                        # The consumer's foreground/context guard is unchanged.
                        return self._receipt(action, payload, success=False,
                            reason=f"{type(error).__name__}:{error}", error=True,
                            **self._error_fields(error, action))
                with self._lock:
                    self._game_floor_intent = None
                    self._floor_click_epoch_span = None
                self._retire_material_owner(self._refresh_render_owner(), "new-capture")
            try:
                captured = self._capture_frame(obsolete, attempt_id=payload.get("_diagnosticAttemptId"))
                captured_frame = self._full_frame(captured)
            except Exception as error:
                self._capture_diagnostic(payload, "capture-result", "capture-exception", action=action,
                    error=error)
                raise
            self._capture_diagnostic(payload, "capture-result", "frame-captured", action=action, captured=captured)
            try:
                observation, floor, floor_read = self._observe(engine, captured_frame)
            except Exception as error:
                self._capture_diagnostic(payload, "observation-result", "observation-exception", action=action,
                    error=error)
                raise
            from session_state_machine import verified_map_hotkey_frame
            opened = (observation.get("mapOpen") if self._is_package_season()
                      else verified_map_hotkey_frame(observation, floor_read))
            self._capture_diagnostic(payload, "observation-result", "current-frame-observed", action=action,
                observed=(observation, floor, floor_read, opened))
        frame = self._full_frame(captured)
        width, height = captured.context.full_client_size
        stream_snapshot = None
        if self._candidate_streaming_requested() and self._s1_provisional_enabled():
            if preparation_snapshot is not None:
                # Preparation already observed the exact immutable FrameSnapshot pixels.
                stream_snapshot = preparation_snapshot
                frame = stream_snapshot.pixels
            else:
                from priority_admission import FrameSnapshot
                stream_snapshot = FrameSnapshot(frame)
                # pixels returns a new ndarray view each time. Observe the exact
                # view actually consumed below, not an immediately discarded one.
                stream_frame = stream_snapshot.pixels
                _test_evidence("input-alias", frame, stream_frame)
                frame = stream_frame
                # Recheck floor against the exact immutable frame consumed by scan,
                # not a mutable transport buffer observed during preparation.
                observation, floor, floor_read = self._observe(engine, frame)
            from session_state_machine import verified_map_hotkey_frame
            opened = (observation.get("mapOpen") if self._is_package_season()
                      else verified_map_hotkey_frame(observation, floor_read))
        else:
            frame = _test_input_copy(frame)
            frame.setflags(write=False)
        if obsolete():
            return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
        map_detected = observation.get("detected") is True
        floor_ready = map_detected
        with self._lock:
            if (floor_ready
                    and (obsolete() or engine is not self._engine or group is not self._group
                         or not self._capture_is_current(captured.context, capture_generation)
                         or capture_generation != self._capture_generation())):
                return self._receipt(action, payload, success=False, reason="stale-context", stale=True)
        # The policy owns its lock and rechecks obsolescence. Holding the
        # caller lock across it would block new UI drag ownership/cancellation.
        policy_obsolete = lambda: (obsolete() or floor_ready and (
            engine is not self._engine or group is not self._group
            or not self._capture_is_current(captured.context, capture_generation)
            or capture_generation != self._capture_generation()))
        effective_floor = self._observe_floor_policy(floor_read, obsolete=policy_obsolete) if floor_ready else None
        with self._lock:
            if not obsolete() and self._render is not None and self._render["floor"] != self._floor:
                self._revoke_render("observed-floor-changed")
        if floor_ready:
            payload["_mapInputVisual"] = dict(open=True, epoch=epoch, sequence=input_sequence,
                captured=captured, captureGeneration=capture_generation)
        if floor is None and map_detected:
            with self._lock:
                if obsolete():
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                retained = self._retained_material_current(self._refresh_render_owner())
                self._retire_material_owner(self._refresh_render_owner(), "current-floor-unavailable")
            digest = hashlib.sha256(frame.tobytes()).hexdigest()
            with self._lock:
                if obsolete():
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                self._observe_map_open(action, payload)
                if not retained:
                    self._floor = effective_floor or ""
                if action == "recover_map_open":
                    payload["_recoveryResultScope"] = self._map_recovery_scope()
                if effective_floor is None:
                    self._floor_required = True
                self._frame_generation += 1
                self._frame_id = f"{self._round}:{self._frame_generation}:{digest[:16]}"
                self._last_observation = dict(captured=captured, frame=frame, floor=None, digest=digest, created_at=self._monotonic(),
                    capture_generation=capture_generation, frame_id=self._frame_id, observed_floor="",
                    cycle_id=self._cycle, generation=self._frame_generation, floor_read=copy.deepcopy(floor_read))
                self._publish_game_pointer_context_locked()
                for row in self._candidate_rows:
                    row["floor"] = self._floor
            if effective_floor is not None and (not retained or self._manual_override):
                return self._solve_retained(action, payload, cancelled, acquire_current=False, expected_epoch=epoch)
            self._terminal_failure_sample("current-floor-unavailable", payload, captured, lambda: not obsolete())
            return self._receipt(action, payload, success=False, reason="current-floor-unavailable", observation=observation,
                preparationObservation=preparation.observation_diagnostic() if preparing else {})
        if opened is not True:
            if action == "refresh_map" or self._retained_material_current(self._refresh_render_owner()):
                from session_state_machine import map_probe_transition, passive_probe_open
                probe_open = passive_probe_open(observation)
                with self._lock:
                    if obsolete():
                        return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                    self._probe_misses, transition = map_probe_transition(
                        self._map_open, self._probe_misses, probe_open)
                    reason = "current-floor-unavailable" if probe_open is True and floor is None else "map-not-observed"
                    self._retire_material_owner(self._refresh_render_owner(), reason)
                    # While a failed-fit segment awaits the existing two-miss
                    # close decision, don't report its first probe miss as a
                    # separate operation failure. No segment: legacy reporting.
                    deferred = bool(reason == "map-not-observed"
                        and self._fit_reporting.scope == self._fit_reporting_scope()
                        and self._fit_reporting.report and not self._fit_reporting.succeeded)
                    if transition == "close":
                        deferred = self.invalidate("map-closed", source="passive-map-probe")
                        payload["_mapInputVisual"] = dict(open=False, epoch=self._epoch, sequence=input_sequence,
                            captured=captured, captureGeneration=capture_generation)
                    return self._receipt(action, payload, success=False, reason=reason,
                        observation=observation, fitReportingDeferred=deferred)
            with self._lock:
                if obsolete():
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                deferred = self.invalidate("map-closed", source="capture-map-not-observed")
                payload["_mapInputVisual"] = dict(open=False, epoch=self._epoch, sequence=input_sequence,
                    captured=captured, captureGeneration=capture_generation)
                return self._receipt(action, payload, success=False, reason="map-not-observed",
                    observation=observation, fitReportingDeferred=deferred)
        if floor is None or str(floor) not in tuple(map(str, engine.identity_floors)):
            with self._lock:
                if obsolete():
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                self._observed_floor = ""
                self._last_observation = None
                self._pointer_context_snapshot = None
                if action == "refresh_map":
                    self._retire_material_owner(self._refresh_render_owner(), "current-floor-unavailable")
                else:
                    self.invalidate("floor-unknown")
                failure_receipt = self._receipt(action, payload, success=False,
                    reason="current-floor-unavailable", observation=observation)
                failure_epoch = self._epoch
            self._terminal_failure_sample("current-floor-unavailable", payload,
                captured if action == "refresh_map" else None,
                lambda: not self._cancelled(cancelled) and self._active and failure_epoch == self._epoch)
            return failure_receipt
        if effective_floor is None:
            with self._lock:
                if obsolete():
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                self._retire_material_owner(self._refresh_render_owner(), "floor-policy-deferred")
                return self._receipt(action, payload, success=False, reason="floor-policy-deferred")
        floor = effective_floor
        digest = hashlib.sha256(frame.tobytes()).hexdigest()
        with self._lock:
            if obsolete():
                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            pending_selection = self._selection_pending
            if pending_selection:
                self._revoke_render("candidate-awaiting-confirmation")
        if action == "refresh_map" and not pending_selection and not self._s1_provisional_enabled():
            renewed = self._try_refresh_current(payload, captured, frame, floor, digest, capture_generation,
                                                 engine, epoch, obsolete, floor_read=floor_read)
            if renewed is not None:
                return self._retry_desired_group_member(action,payload,cancelled,renewed)
        with self._lock:
            if obsolete():
                return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
            self._observe_map_open(action, payload)
            self._probe_misses = 0
            if action == "recover_map_open":
                payload["_recoveryResultScope"] = self._map_recovery_scope()
            self._reset_provisional_floor(floor)
            self._floor = floor
            if self._s1_structure_session is not None:
                self._s1_structure_session.revoke_current()
                self._s1_structure_ticket = None
                self._automatic_candidate_rows = []
                for row in self._candidate_rows:
                    row["structureSupported"] = False
            self._frame_generation += 1
            self._frame_id = f"{self._round}:{self._frame_generation}:{digest[:16]}"
            frame_generation, frame_id, cycle = self._frame_generation, self._frame_id, self._cycle
            map_id = self._map_id
            self._last_observation = dict(captured=captured, frame=frame, floor=floor, digest=digest, created_at=self._monotonic(),
                capture_generation=capture_generation, frame_id=frame_id, observed_floor=self._observed_floor,
                cycle_id=self._cycle, generation=self._frame_generation, floor_read=copy.deepcopy(floor_read or {}))
            self._publish_game_pointer_context_locked()
            for row in self._candidate_rows:
                row["floor"] = floor
        if pending_selection:
            self._terminal_failure_sample("candidate-awaiting-confirmation", payload, captured, lambda: not obsolete())
            return self._receipt(action, payload, success=False, reason="candidate-awaiting-confirmation")
        ranked = []
        entry_candidate = None
        if not map_id:
            if self._manual_selection_unlocked():
                # Capture, map-open detection and floor reading above already
                # happened; only the automatic identity request is skipped.
                return self._receipt(action, payload, success=True,
                    reason="manual-map-selection-pending", posePending=True,
                    manualSelectionPending=True, observation=observation)
            if not self._s1_provisional_enabled() and engine.pack.mode == "difficult" and str(floor) == "2":
                return self._receipt(action, payload, success=False,
                    reason="difficult-f2-entry-recognition-disabled", posePending=True)
            if self._candidate_streaming_requested() and self._s1_provisional_enabled():
                return self._stream_s1_observation(action, payload, cancelled, engine, epoch,
                    captured, frame, floor, digest, capture_generation, frame_generation,
                    frame_id, cycle, stream_snapshot)
            # Opening the map again refreshes the selected member's geometry.
            # Only an identity reset/new round starts discovery; later side
            # views must not silently replace a front-group member selection.
            map_id, entry_candidate, stale = self._rank_identity(engine, frame, floor, epoch, frame_id, cancelled)
            if stale:
                return self._receipt(action, payload, success=False, reason=str(stale), stale=True)
            if not map_id:
                if self._manual_map_lock_enabled():
                    return self._receipt(action, payload, success=True, reason="manual-map-lock-awaiting-choice",
                        posePending=True, manualMapLockPending=True, observation=observation)
                if self._is_package_season():
                    return self._s1_structure_pending_receipt(action, payload)
                grouped = self._identity_fields()["groupLocked"]
                self._terminal_failure_sample("similar-group-pending" if grouped else "identity-not-uniquely-verified",
                    payload, captured, lambda: not obsolete() and frame_id == self._frame_id)
                return self._receipt(action, payload, success=grouped,
                    reason="similar-group-pending" if grouped else "identity-not-uniquely-verified", posePending=True)
            with self._lock:
                group = self._group
        if group is not None and group.map_id != map_id:
            group = None
        result=self._solve_observation(action, payload, cancelled, engine, group, epoch, captured, frame,
            floor, digest, capture_generation, frame_generation, frame_id, cycle, map_id, entry_candidate)
        return self._retry_desired_group_member(action,payload,cancelled,result)

    @staticmethod
    def _seed_group_core(core, group):
        from types import SimpleNamespace
        from round_layer_group_commit import seed_group_pose
        owner=SimpleNamespace(alignment_core_v2=core,_active_round_layer_group=lambda mid:group
                              if group is not None and group.map_id==mid else None)
        return seed_group_pose(owner,group.map_id) if group is not None else False

    def _try_transient_floor_projection(self, payload, cancelled, engine, captured, frame, floor,
                                        capture_generation, *, advance_frame=False, floor_read=None):
        """Original reviewed F1/F2 provisional projection, staged for Image.Ready."""
        import numpy as np
        from types import SimpleNamespace
        from round_layer_group_commit import show_shared_projection, translated_source_matrix
        from client_route_reprojection import prepare_route_reprojection
        with self._lock:
            if (not self._transient_cycle_current() or self._transient_drag is not None
                    or self._pending_sibling is not None or str(floor)!=str(self._floor)
                    or self._current_frame_floor_conflicts(floor) and not advance_frame):
                return None
            cycle=self._transient_cycle
            source=dict(cycle.get("current") or {})
            previous=source.get("floor")
            if str(previous)==str(floor) and not source.get("provisional"):
                return None
            group=self._group
            if group is None or group.map_id!=self._map_id:
                return None
            epoch=self._epoch
            if advance_frame:
                if self._floor_read_conflicts(floor_read or {},floor):return None
                immutable=np.ascontiguousarray(frame).copy();_test_evidence("input-alias", frame, immutable);immutable.setflags(write=False);frame=immutable
                digest=hashlib.sha256(frame.tobytes()).hexdigest()
                self._frame_generation+=1
                self._frame_id=f"{self._round}:{self._frame_generation}:{digest[:16]}"
                self._last_observation=dict(captured=captured,frame=frame,floor=floor,digest=digest,created_at=self._monotonic(),
                    capture_generation=capture_generation,frame_id=self._frame_id,observed_floor=self._observed_floor,
                    cycle_id=self._cycle,generation=self._frame_generation,floor_read=copy.deepcopy(floor_read or {}))
                self._publish_game_pointer_context_locked()
            scope=self._sibling_scope()
            map_id,profile,variant=self._map_id,self._profile,self._settings.get("zhan10CoffinVariantId","variant-01")
            generation,frame_id=self._frame_generation,self._frame_id
            context=captured.context
            signature=self._steady_signature(captured)
            stage=self._copy_pose_core(self._core)
            self._seed_group_core(stage,group)
            stage.begin_observation(cycle_id=self._cycle,map_id=map_id,floor=floor,
                                    frame_generation=generation,frame_signature=(frame_id,),reason="transient-floor-projection")
            offset=tuple(cycle["offset"])
        base=group.canonical_pose_for_floor(str(floor))
        if base is None:return None
        prepared=prepare_route_reprojection(engine,map_id,floor,profile,base,variant_id=variant)
        layer=prepared["layer"]
        rgba=self._display_rgba(layer)
        display_matrix=translated_source_matrix(prepared["matrixSourceToClient"],*offset)
        projected=translated_source_matrix(base,*offset)
        view=dict(overlay=rgba,matrixSourceToClient=display_matrix.tolist(),
                  canonicalMatrixSourceToClient=projected.tolist())
        owner=SimpleNamespace(pack=engine.pack,engine=engine,alignment_core_v2=stage,
            current_frame=frame,current_floor=str(floor),active_map_cycle_id=self._cycle,
            current_frame_generation=generation,current_bounds=context.client_screen_bounds,
            current_alignment_candidate=source,author_coordinate_adapters=engine.qt_adapters,
            route_profile_id=layer.get("effectiveProfileId","shared-structure"),display_environment=None,
            gate=SimpleNamespace(confirmed_id=map_id),mouse_drag_prediction_pending=bool(cycle.get("probePending")),
            _active_round_layer_group=lambda mid:group if mid==group.map_id else None,
            _alignment_v2_current_frame_equivalent=lambda event:False,
            _alignment_v2_failed_input_unchanged=lambda *args:False,
            _spatial_route_surface_is_visible=lambda:False,
            _round_group_floor_view=lambda *args:view,
            _alignment_v2_show_overlay=lambda *args,**kwargs:True,
            _aligned_author_route_image=lambda *args:layer["pixels"],
            _mark_overlay_display_verified=lambda *args,**kwargs:None,
            _log_core_chain_event=lambda *args,**kwargs:None)
        if not show_shared_projection(owner,map_id,str(floor),previous,{},display_environment_signature=lambda _:signature):
            return None
        with self._lock:
            if (self._cancelled(cancelled) or epoch!=self._epoch or scope!=self._sibling_scope()
                    or group is not self._group or cycle is not self._transient_cycle
                    or not self._capture_is_current(context,capture_generation)):
                return None
            metadata=dict(season=self._season, mode=self._mode,profileId=profile,preferredProfileId=profile,
                effectiveProfileId=layer.get("effectiveProfileId","shared-structure"),mapId=map_id,floor=str(floor),
                roundId=self._round,variantId=layer.get("variantId"),displayGeneration=self._display_generation,
                resourceIdentity=layer["resourceIdentity"],engineIdentity=id(engine),captureGeneration=capture_generation,
                displayKind=layer["displayKind"],displayLabel=layer["displayLabel"],routeProfileId=layer["routeProfileId"],
                authorStatus=layer.get("authorStatus","none"),fallback=layer.get("fallback",False),
                fallbackReason=layer.get("fallbackReason",""),evidenceKind=self._evidence_kind,**self._identity_fields())
            reference=dict(metadata,token=uuid4().hex,pixels=rgba,referenceAuthorized=self._evidence_kind=="live-client-capture")
            token=uuid4().hex
            row=dict(metadata,token=token,epoch=self._epoch,authorizationId=stage.display_authorization.authorization_id,
                cycleId=self._cycle,frameId=frame_id,generation=generation,pixels=rgba,
                matrix=display_matrix.tolist(),canonicalMatrix=np.asarray(base).tolist(),projectedCanonicalMatrix=projected.tolist(),
                routeWidth=rgba.shape[1],routeHeight=rgba.shape[0],clientWidth=context.full_client_size[0],clientHeight=context.full_client_size[1],
                originX=context.client_screen_bounds[0],originY=context.client_screen_bounds[1],
                liveAuthorization=self._evidence_kind=="live-client-capture",projectionOnly=True,poseProvisional=True,
                currentFrameVerified=False,transient=True,transientOffset=list(offset),
                projectionSourceFloor=owner.current_alignment_candidate.get("projectionSourceFloor"),
                poseReason="shared-root-provisional",poseStrategy="shared-root-projection",requiresMaterialAck=True,
                sourceToken=self._render["token"] if self._render else "",sourceMapId=map_id)
            self._pending_sibling=dict(scope=scope,sourceCore=self._core,sourceToken=row["sourceToken"],sourceMapId=map_id,
                core=stage,group=group,identity=None,render=row,reference=reference,captureContext=context,
                projection=True,candidate=owner.current_alignment_candidate)
        self._set_pose_phase("pending","shared-root-provisional-geometry-pending",map_id,str(floor),frame_id,generation)
        self._notify("sibling-material-pending",token=token,reason="shared-root-projection-awaiting-material")
        return self._receipt("probe_map_after_drag",payload,success=True,reason="sibling-material-pending",
            pendingSiblingToken=token,renderToken=row["sourceToken"],projectionOnly=True,posePending=True)

    def _stage_round_group_commit(self, engine, group, map_id, floor, canonical, render_matrix,
                                  display, frame, captured, cycle, frame_generation, residual, *,
                                  component_override=None, skip_tracking_extract=False):
        """Reuse the original single-root relation and validation-pool writer."""
        from types import SimpleNamespace
        from round_layer_group_commit import commit_alignment_v2_round_pose, prime_round_layer_group_relations
        universal_mode = self._is_package_season() or self._uses_universal_structure_recognition(engine=engine)
        if universal_mode:
            bounds = (component_override or {}).get("bounds")
            if (not isinstance(bounds, (tuple, list)) or len(bounds) != 4
                    or not (0 <= bounds[0] < bounds[2] <= frame.shape[1]
                            and 0 <= bounds[1] < bounds[3] <= frame.shape[0])):
                return None
        stage = group if group is not None and group.map_id == map_id else None
        owner = SimpleNamespace(pack=engine.pack, round_layer_group=stage,
            author_coordinate_adapters=engine.qt_adapters, active_map_cycle_id=cycle,
            current_frame_generation=frame_generation, display_environment=None,
            _native_similarity_resources_ready=lambda: True,
            _open_cycle_transient_motion_active=lambda _map: False,
            _shared_structure_mode_enabled=lambda: True, _log=lambda *args, **kwargs: None)
        if universal_mode:
            owner.round_floor_ids = tuple(engine.identity_floors)
        owner._active_round_layer_group = lambda mid, profile=None: (
            owner.round_layer_group if owner.round_layer_group is not None
            and owner.round_layer_group.map_id == mid
            else None)
        owner._prime_round_layer_group_relations = (lambda mid, anchor: {}) if self._is_package_season() else (
            lambda mid, anchor: prime_round_layer_group_relations(owner, mid, anchor))
        context = captured.context
        signature = (tuple(context.full_client_size), tuple(context.client_screen_bounds), context.dpi)
        accepted = commit_alignment_v2_round_pose(owner, map_id, floor, display["pixels"], frame,
            context.client_screen_bounds, render_matrix=render_matrix, canonical_matrix=canonical,
            route_profile_id=display.get("effectiveProfileId", "shared-structure"), source="initial-structure-v2", residual=residual,
            component_override=component_override,
            skip_tracking_extract=skip_tracking_extract,
            normalize_route_profile_id=lambda profile: profile,
            display_environment_signature=lambda _: signature)
        return owner.round_layer_group if accepted else None

    def _solve_observation(self, action, payload, cancelled, engine, group, epoch, captured, frame,
                           floor, digest, capture_generation, frame_generation, frame_id, cycle,
                           map_id, entry_candidate=None, *, identity_stage=None, manual_choice=None,
                           staged_observation=None, structure_ticket=None, structure_current=None):
        import numpy as np
        from alignment_core_v2 import AlignmentCandidate
        from alignment_observation import rendered_profile_residual_is_verified
        from round_layer_group import RoundLayerGroup
        with self._lock:
            provisional_operation = self._s1_provisional_enabled()
            operation_settings_generation = self._settings_generation
        obsolete = lambda: (self._cancelled(cancelled) or epoch != self._epoch
            or structure_current is not None and not structure_current()
            or provisional_operation and operation_settings_generation != self._settings_generation
            or staged_observation is not None and not self._staged_choice_current(staged_observation))
        frame_current = lambda: (self._staged_choice_current(staged_observation)
            if staged_observation is not None else frame_id == self._frame_id)
        width, height = captured.context.full_client_size
        with self._lock:
            if obsolete() or not frame_current() or floor != self._floor:
                return self._receipt(action, payload, success=False, reason="stale-context", stale=True)
            if self._current_frame_floor_conflicts(floor, frame_id=frame_id):
                reason = "current-frame-floor-conflict"
                observed_floor = self._observed_floor
                self._revoke_render(reason)
                self._reference_sheet = self._reference_capture_context = None
                self._set_pose_phase("rejected", reason, map_id, floor, frame_id, frame_generation,
                    staged_observation=staged_observation,
                    observedFloor=observed_floor, targetFloor=str(floor), fitAttempted=False)
                return self._receipt(action, payload, success=False, reason=reason,
                    observedFloor=observed_floor, targetFloor=str(floor), fitAttempted=False)
            display_generation = self._display_generation
            group_intent_generation = self._group_intent_generation
            variant_id = self._settings.get("zhan10CoffinVariantId", "variant-01")
        # Static reference follows the independently confirmed map and floor;
        # a failed pose solve must not also remove the player's reference map.
        display = self._display_layer(engine, map_id, floor, self._profile, variant_id=variant_id)
        reference_pixels = self._display_rgba(display)
        with self._lock:
            if display_generation != self._display_generation:
                return self._receipt(action, payload, success=False, reason="stale-display-settings", stale=True)
            if (group_intent_generation != self._group_intent_generation
                    or manual_choice is None and self._group_choice_inflight is not None):
                return self._receipt(action, payload, success=False, reason="manual-group-intent-superseded-work", stale=True)
            if obsolete() or not frame_current() or floor != self._floor:
                return self._receipt(action, payload, success=False, reason="stale-context", stale=True)
            if capture_generation != self._capture_generation():
                return self._receipt(action, payload, success=False, reason="capture-context-changed", stale=True)
            reference_sheet = dict(token=uuid4().hex, pixels=reference_pixels,
                playerDisplayBridge=display["matrixDisplayToReference"].tolist(),
                season=self._season, mode=self._mode, profileId=self._profile, mapId=map_id, floor=floor, roundId=self._round,
                variantId=display.get("variantId"), displayGeneration=display_generation,
                resourceIdentity=display["resourceIdentity"], captureGeneration=capture_generation, engineIdentity=id(engine),
                referenceAuthorized=self._evidence_kind == "live-client-capture", evidenceKind=self._evidence_kind,
                preferredProfileId=self._profile, effectiveProfileId=display.get("effectiveProfileId", display["routeProfileId"]),
                displayKind=display["displayKind"], displayLabel=display["displayLabel"],
                routeProfileId=display["routeProfileId"], authorStatus=display.get("authorStatus", "none"), fallback=display.get("fallback", False),
                fallbackReason=display.get("fallbackReason", ""), **self._identity_fields())
            if (identity_stage is None and not self._transient_cycle_current() and self._gate is not None
                    and self._gate.confirmed_id == map_id and self._map_id == map_id):
                # A selected static sheet is not aligned pixels or a durable
                # identity promotion. Keep its provisional metadata explicit.
                self._reference_sheet = reference_sheet
                self._reference_capture_context = captured.context
            if not self._capture_is_current(captured.context, capture_generation):
                self.invalidate("capture-context-changed")
                return self._receipt(action, payload, success=False, reason="capture-context-changed", stale=True)
        with self._lock:
            transient=self._transient_cycle_current()
        if transient and staged_observation is None:
            projected=self._try_transient_floor_projection(payload,cancelled,engine,captured,frame,floor,capture_generation)
            if projected is not None:return projected
            with self._lock:
                if not obsolete() and frame_id==self._frame_id:
                    self._reference_sheet,self._reference_capture_context=reference_sheet,captured.context
            return self._receipt(action,payload,success=False,reason="transient-projection-unavailable",fitAttempted=False)
        self._set_pose_phase("pending", "current-frame-fit", map_id, floor, frame_id, frame_generation,
            staged_observation=staged_observation)
        with self._lock:
            steady_context = self._steady_context()
        host = _AlignmentHost(engine, group, self._settings, steady=None if staged_observation is not None else (self._steady, steady_context,
            lambda context: not obsolete() and self._steady_is_current(context, captured),
            self._steady_signature(captured)), grid_runtime=self.grid_runtime,
            trusted_map=True)
        fit_started = time.monotonic()
        if provisional_operation:
            # Reuse only the current ticket's already verified fit. All residual,
            # material, floor, generation and capture checks below still run.
            with self._lock:
                session, ticket = structure_ticket or (self._s1_structure_session, self._s1_structure_ticket)
                current_ticket = session is self._s1_structure_session and ticket == self._s1_structure_ticket
                choice = session.choose_candidate(map_id, ticket) if current_ticket and session is not None else {}
            if not choice.get("success") or choice.get("frameKey") != digest:
                return self._receipt(action, payload, success=False, reason="stale-structure-fit", stale=True)
            fit = choice["pose"]
        elif self._is_package_season():
            fit = host.fit(frame, map_id, floor, obsolete,
                observation_bounds=(0, 0, frame.shape[1], frame.shape[0]))
        else:
            fit = host.fit(frame, map_id, floor, obsolete, entry_candidate) if entry_candidate is not None else host.fit(frame, map_id, floor, obsolete)
        self._recognition_diagnostic('pose-fit', fit.get('reason', 'reason-not-provided'),
            success=fit.get('success'), fit=fit, solverEvents=host.events,
            elapsedMs=(time.monotonic()-fit_started)*1000,
            inputs=dict(mapId=map_id, floor=floor, frameId=frame_id,
                cycleId=cycle, captureGeneration=capture_generation, sourceFrameGeneration=frame_generation))
        if obsolete():
            return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
        if not fit.get("success"):
            reason = str(fit.get("reason", "pose-fit-failed"))
            if reason in ('structure-current-geometry-failed', 'initial-structure-current-geometry-failed', 'current-geometry-failed'):
                self._automatic_failure_sample(reason, captured=captured, attempt_id=payload.get("_diagnosticAttemptId"),
                    current=lambda: not obsolete() and frame_current() and self._capture_is_current(captured.context, capture_generation),
                    diagnostic=dict(self._failure_diagnostic(payload), mapId=map_id, floor=floor,
                                    captureGeneration=capture_generation))
            try:
                stamp = self._failure_capture_stamp
                if (self._failure_samples.enabled and not self._failure_samples.automatic_enabled
                        and stamp is not None and stamp[0] is captured
                        and self._failure_samples.can_record(frame, (self._mode, map_id, self._profile, floor, reason))):
                    def sample_current():
                        with self._lock:
                            return bool(not obsolete() and self._active and self._map_open
                                and frame_current() and floor == self._floor
                                and cycle == self._cycle and engine is self._engine
                                and self._capture_is_current(captured.context, capture_generation))
                    reference = host._shared_structure_reference("shared-structure", map_id, floor)
                    resource = dict(metadata=reference.metadata,
                        cleanMaskSha256=hashlib.sha256(reference.clean_mask.tobytes()).hexdigest(),
                        validationMaskSha256=hashlib.sha256(reference.validation_mask.tobytes()).hexdigest()) if reference is not None else None
                    diagnostic = dict(season=self._season, mode=self._mode, profileId=self._profile, evidenceKind=self._evidence_kind,
                        frameId=frame_id, sourceFrameGeneration=frame_generation,
                        captureGeneration=capture_generation, requestGeneration=payload.get("generation"),
                        roundId=self._round, cycleId=cycle, epoch=epoch,
                        frameCapturedAtUtc=stamp[1], frameCapturedMonotonicAt=stamp[2],
                        timestampBasis="capture-return", fullClientSize=list(captured.context.full_client_size),
                        clientBounds=list(captured.context.client_screen_bounds), dpi=captured.context.dpi,
                        roiClientBounds=list(captured.roi_client_bounds), sharedResource=resource,
                        displayResourceIdentity=display.get("resourceIdentity"),
                        floorRead=copy.deepcopy((staged_observation or self._last_observation or {}).get("floor_read", {})))
                    saved = self._failure_samples.record(getattr(engine, "memory_store", None),
                        map_id=map_id, floor=floor, reason=reason, fit=fit, frame=frame,
                        client_bounds=captured.context.client_screen_bounds, cycle_id=cycle,
                        diagnostic=diagnostic, current=sample_current)
                    self._notify("failure-sample", reason="saved" if saved else "not-saved",
                        failureSample=dict(savedCount=self._failure_samples.saved_count,
                            error=self._failure_samples.last_error, frameCapturedAtUtc=stamp[1]))
            except Exception as error:
                # Optional sample preparation must not replace the fit verdict.
                self._failure_samples.last_error = type(error).__name__
                self._notify("failure-sample", reason="not-saved", failureSample=dict(
                    savedCount=self._failure_samples.saved_count, error=self._failure_samples.last_error))
            reopened = False if staged_observation is not None else self._consume_identity_conflict(fit, engine=engine, epoch=epoch, captured=captured,
                capture_generation=capture_generation, frame_id=frame_id, frame_generation=frame_generation,
                cycle=cycle, map_id=map_id, floor=floor)
            with self._lock:
                # Recheck the originating lifetime before touching reporting state.
                if not reopened and (obsolete() or not frame_current()
                                     or cycle != self._cycle or floor != self._floor):
                    return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
                from client_fit_reporting import RETRY_REASONS
                deferred = reason in RETRY_REASONS and not reopened and staged_observation is None
                if deferred:
                    # Only actual solver fields are retained; absent diagnostics
                    # are explicitly unavailable, never inferred from a later frame.
                    diagnostics = {key: copy.deepcopy(fit[key]) for key in
                        ("strategy", "elapsedMs", "selectedRouteCurrentFrameResidual") if key in fit}
                    if not diagnostics:
                        diagnostics = {"availability": "not-provided-by-solver"}
                    report, waiting = self._fit_reporting.failure(
                        self._fit_reporting_scope(map_id, floor), reason, self._monotonic(), diagnostics)
                    self._notify("map-fit-retry", reason=reason, fitReport=report)
                    if waiting:
                        self._notify("map-fit-waiting", reason=reason)
                self._set_pose_phase("rejected", reason, map_id, floor, frame_id, frame_generation,
                    staged_observation=staged_observation)
                return self._receipt(action, payload, success=False, reason=reason,
                    identityReopened=reopened, fitReportingDeferred=deferred)
        residual = fit.get("selectedRouteCurrentFrameResidual")
        if not rendered_profile_residual_is_verified(residual):
            raise ValueError("current-frame-canonical-verification-required")
        source_matrix = np.asarray(fit["matrixSourceToClient"], np.float64)
        basis = engine.qt_adapters.matrix_profile_to_canonical("shared-structure", map_id, floor)
        if basis is None:
            raise ValueError("shared-reference-canonical-basis-unavailable")
        canonical = source_matrix @ np.linalg.inv(np.asarray(basis))
        render_matrix = source_matrix @ display["matrixDisplayToReference"]
        with self._lock:
            previous_group = copy.deepcopy(group) if group is not None else None
        target_group = self._stage_round_group_commit(engine, previous_group, map_id, floor, canonical,
            render_matrix, display, frame, captured, cycle, frame_generation, residual,
            component_override=fit.get("observationComponent") if (self._is_package_season() or provisional_operation) else None,
            skip_tracking_extract=bool(provisional_operation and identity_stage is None))
        if target_group is None:
            reason = "round-group-pose-commit-rejected"
            self._set_pose_phase("rejected", reason, map_id, floor, frame_id, frame_generation,
                staged_observation=staged_observation)
            return self._receipt(action, payload, success=False, reason=reason)
        self._verify_resource_read_scope(engine)
        with self._lock:
            if display_generation != self._display_generation:
                return self._receipt(action, payload, success=False, reason="stale-display-settings", stale=True)
            if (group_intent_generation != self._group_intent_generation
                    or manual_choice is None and self._group_choice_inflight is not None):
                return self._receipt(action, payload, success=False, reason="manual-group-intent-superseded-work", stale=True)
            if obsolete() or not frame_current() or cycle != self._cycle or floor != self._floor:
                return self._receipt(action, payload, success=False, reason="stale-context", stale=True)
            if not self._capture_is_current(captured.context, capture_generation):
                self.invalidate("capture-context-changed")
                return self._receipt(action, payload, success=False, reason="capture-context-changed", stale=True)
            core = self._copy_pose_core(self._core)
            self._seed_group_core(core,group)
            core.begin_observation(cycle_id=cycle, map_id=map_id, floor=floor,
                                         frame_generation=frame_generation, frame_signature=(digest,))
            # This is the full shared-structure sensor result, as in the Tk
            # consumer. Existing pose presence cannot relabel it as a bounded
            # translation recovery; the separate refresh path owns that source.
            candidate = AlignmentCandidate(map_id, floor, canonical,
                "initial-structure-v2", frame_generation,
                confidence=1.0, anchor_count=1, anchor_kind="global", current_frame_verified=True,
                residual_verified=True, global_residual_verified=True,
                translation_only=False,
                metadata=dict(routeProfileId="shared-structure", independentFloorAnchor=True))
            decision = core.adjudicate(candidate)
            if not decision.accepted:
                self._set_pose_phase("rejected", decision.reason, map_id, floor, frame_id, frame_generation,
                    staged_observation=staged_observation)
                return self._receipt(action, payload, success=False, reason=decision.reason)
            token = core.authorize(decision)
            if token is None or not core.commit(token):
                return self._receipt(action, payload, success=False, reason="core-commit-rejected")
            self._seed_group_core(core,target_group)
            rgba = reference_pixels
            live = self._evidence_kind == "live-client-capture"
            target_render = dict(token=uuid4().hex, epoch=epoch, authorizationId=token.authorization_id,
                season=self._season, mode=self._mode, profileId=self._profile, mapId=map_id, floor=floor,
                roundId=self._round, cycleId=cycle, frameId=frame_id, generation=frame_generation,
                matrix=render_matrix.tolist(), canonicalMatrix=canonical.tolist(), pixels=rgba,
                routeWidth=rgba.shape[1], routeHeight=rgba.shape[0], clientWidth=width, clientHeight=height,
                originX=captured.context.client_screen_bounds[0], originY=captured.context.client_screen_bounds[1],
                captureGeneration=capture_generation,
                poseReason=fit.get("reason"), poseStrategy=fit.get("strategy", "not-recorded"),
                floorSource=self._current_floor_source(), observedFloor=self._observed_floor,
                resourceIdentity=display["resourceIdentity"], displayKind=display["displayKind"],
                referencePath=display.get("referencePath", ""),
                displayLabel=display["displayLabel"], routeProfileId=display["routeProfileId"],
                preferredProfileId=self._profile, effectiveProfileId=display.get("effectiveProfileId", display["routeProfileId"]),
                authorStatus=display.get("authorStatus", "none"), fallback=display.get("fallback", False),
                fallbackReason=display.get("fallbackReason", ""),
                variantId=display.get("variantId"), displayGeneration=display_generation,
                engineIdentity=id(engine), poseFinalVerified=True, reviewStatus="complete",
                liveAuthorization=live, evidenceKind=self._evidence_kind, **self._identity_fields())
            render_token = target_render["token"]
            self._register_material_proposal(target_render, frame, fit, captured, target_group,
                candidate_only=provisional_operation, player_structure=display.get("playerStructure"))
            if identity_stage is not None:
                if manual_choice is None and (self._render is None or not self._display_current(self._render)):
                    return self._receipt(action, payload, success=False, reason="sibling-source-authorization-expired", stale=True)
                self._discard_sibling()
                source_token = self._render["token"] if self._render is not None else ""
                target_render.update(requiresMaterialAck=True, sourceToken=source_token, sourceMapId=self._map_id,
                    manualGroupChoice=manual_choice is not None,
                    provisionalMapId=map_id, provisional=True, identityLocked=False, durableMapId="")
                if manual_choice is not None:self._group_member_choice_status="awaiting-material"
                self._pending_sibling = dict(scope=self._sibling_scope(), sourceCore=self._core,
                    sourceToken=source_token, sourceMapId=self._map_id, core=core,
                    group=target_group, identity=identity_stage, render=target_render,
                    reference=reference_sheet, captureContext=captured.context, manualChoice=manual_choice,
                    stagedObservation=staged_observation)
            else:
                self._core = core
                if provisional_operation:
                    self._provisional_display_map_id = map_id
                    self._identity_source = "s1-current-structure-hypothesis"
                    self._gate.select(map_id)
                    # Neither _map_id nor confirmed_id acquires candidate state.
                    target_render.update(self._identity_fields())
                    target_render.update(identitySource="s1-current-structure-hypothesis",
                        identityVerified=False, requiresManualConfirmation=False,
                        displayAuthorizationScope="current-native-frame-candidate" if live else "current-recorded-frame-candidate",
                        candidatePurpose="native-s1-preview" if self._native_s1_candidate_preview else "recorded-s1-preview")
                    self._group, self._render = None, target_render
                else:
                    self._map_id = map_id
                    self._gate.select(map_id)
                    self._gate.confirm()
                    self._group, self._render = target_group, target_render
                if action == "refresh_map":
                    payload["_refreshRenderOwner"] = self._refresh_render_owner()
                self._fit_reporting.success(self._fit_reporting_scope())
                if action == "recover_map_open":
                    payload["_recoveryRenderOwner"] = self._refresh_render_owner()
                    payload["_recoveryResultScope"] = self._map_recovery_scope()
                self._render_capture_context = captured.context
                if provisional_operation:
                    pool = self._s1_private_pool
                    reference_sheet.update(self._identity_fields(), s1CandidateReference=True,
                        s1ReferencePoolIdentity=id(pool) if pool is not None else None,
                        s1ReferenceRecoveryRevision=pool.recovery_revision if pool is not None else None,
                        referenceAuthorizationScope="current-candidate-static-reference")
                self._reference_sheet = reference_sheet
                self._reference_capture_context = captured.context
                self._remember_provisional_reference()
        self._set_pose_phase("valid", "current-frame-pose-authorized", map_id, floor, frame_id, frame_generation,
            staged_observation=staged_observation)
        if identity_stage is not None:
            self._notify("sibling-material-pending", reason="target-current-pose-awaiting-material", token=render_token,
                sourceMapId=self._map_id, targetMapId=map_id)
            return self._receipt(action, payload, success=True, reason="sibling-material-pending",
                renderToken=source_token, pendingSiblingToken=render_token, diagnosticOnly=not live)
        self._notify("render-ready", reason="current-frame-pose-authorized", token=render_token, unchanged=False)
        if obsolete():
            return self._receipt(action, payload, success=False, reason="cancelled-or-stale", stale=True)
        return self._receipt(action, payload, success=True, reason="current-frame-pose-authorized",
                             renderToken=render_token, diagnosticOnly=not live,
                             poseReason=fit.get("reason"), poseStrategy=fit.get("strategy", "not-recorded"))

    @staticmethod
    def _full_frame(captured):
        import numpy as np
        frame = np.asarray(captured.frame_bgr)
        width, height = captured.context.full_client_size
        if (frame.dtype != np.uint8 or frame.shape != (height, width, 3)
                or tuple(captured.roi_client_bounds) != (0, 0, width, height)):
            error = ValueError("live-runtime-requires-full-client-capture")
            def bounds(value, size):
                try:
                    return [int(item) for item in tuple(value)[:size]]
                except (TypeError, ValueError, OverflowError):
                    return None
            error.error_phase = "capture"
            dpi = bounds((getattr(captured.context, "dpi", None),), 1)
            error.capture_diagnostics = dict(frameShape=list(frame.shape[:4]), frameDtype=str(frame.dtype)[:64],
                roiClientBounds=bounds(captured.roi_client_bounds, 4),
                requestedClientBounds=bounds(getattr(captured, "requested_client_bounds", None), 4),
                fullClientSize=bounds(captured.context.full_client_size, 2),
                clientBounds=bounds(getattr(captured.context, "client_screen_bounds", None), 4),
                dpi=dpi[0] if dpi else None)
            raise error
        _test_evidence("full-input", captured, frame)
        return frame

    def _observe(self, engine, frame):
        started = time.monotonic()
        settings = dict(self._settings, gameSeason=self._season)
        if self._manual_alignment and self._s1_floor_observer_available(engine):
            from s1_floor_observation import detect_signed_column_floor, bind_s1_control_geometry
            read = detect_signed_column_floor(frame, season=self._season, mode=self._mode,
                controls=getattr(engine, 'qt_controls_profile', None))
            read = dict(read, rawSelectedFloor=read.get("selectedFloor"), floorSource="current-frame")
            if read.get("automaticFloorEligible") is not True:
                read["selectedFloor"] = None
            opened = read.get("mapOpen")
            read = bind_s1_control_geometry(read, self._mode, (frame.shape[1], frame.shape[0]),
                map_open=opened is True, season=self._season)
            contract = self._floor_contract()
            floor = contract.floor_id_for(read.get("selectedFloor")) if contract else None
            observation = dict(read.get("mapObservation") or {}, detected=opened is True,
                mapOpen=opened, floor=floor, layoutFamily="s1-vertical")
            self._remember_control_observation(frame, engine.pack.mode, observation, read)
            self._recognition_diagnostic("map-floor-observation", read["reason"], observation=observation,
                floorRead=read, elapsedMs=(time.monotonic()-started)*1000)
            return observation, floor, read
        if self._is_package_season() and self._s1_candidate_available(engine=engine):
            from s1_floor_observation import detect_signed_column_floor, bind_s1_control_geometry
            floor_read = detect_signed_column_floor(frame, season=self._season, mode=engine.pack.mode,
                controls=getattr(engine, 'qt_controls_profile', None))
            contract = self._floor_contract()
            allowed_vals = contract.observed_values if contract is not None else (-1, -2, -3, -4)
            selected = floor_read.get("selectedFloor")
            if selected is not None and (type(selected) is not int or selected not in allowed_vals
                    or floor_read.get("observedFloorValidated") is not True
                    or floor_read.get("automaticFloorEligible") is not True
                    or floor_read.get("mapOpen") is not True):
                floor_read = dict(floor_read, selectedFloor=None, reason="s1-floor-current-evidence-unvalidated")
            opened = floor_read.get("mapOpen") is True
            floor_read = bind_s1_control_geometry(floor_read, engine.pack.mode,
                (frame.shape[1], frame.shape[0]), map_open=opened, season=self._season)
            floor_read["floorSource"] = "current-frame-structure-candidate"
            floor = contract.floor_id_for(floor_read.get("selectedFloor")) if contract else None
            result = dict(floor_read.get("mapObservation") or {}, detected=opened, mapOpen=opened,
                          floor=floor, layoutFamily="s1-vertical", controlAxis="vertical")
            if opened:
                self._latest_map_frame = (frame, engine.pack.mode, floor_read)
            warm_floor = floor or (contract.floor_id_for(selected) if (contract and type(selected) is int and selected in allowed_vals) else None)
            if warm_floor in ("-1", "-2", "-3"):
                self._maybe_prewarm_s1_floor(engine, warm_floor)
            self._remember_control_observation(frame, engine.pack.mode, result, floor_read)
            self._recognition_diagnostic("map-floor-observation", floor_read["reason"],
                observation=result, floorRead=floor_read, elapsedMs=(time.monotonic()-started)*1000)
            return result, floor, floor_read
        if self._is_package_season():
            unavailable = dict(selectedFloor=None, reason="s1-floor-control-detector-unvalidated",
                confidence=0., season=self._season, mode=engine.pack.mode, controlAxis="vertical",
                controlGeometryVerified=False, floorSource="unavailable")
            return dict(detected=False, mapOpen=None, reason=unavailable["reason"]), None, unavailable
        from s0_vertical_controls import observe_s0_map
        result, floor_read = observe_s0_map(frame, engine.pack.mode, settings=settings, season=self._season,
            controls=getattr(engine, 'qt_controls_profile', None))
        floor = result.get("floor")
        if result.get("detected") is True:
            self._latest_map_frame = (frame, engine.pack.mode, floor_read)
        if self._diagnostics is not None:
            self._diagnostics.record("observation", mode=engine.pack.mode, floor=floor,
                mapDetected=result.get("detected"), combinedSensor=False,
                floorSource=floor_read.get("floorSource"),
                elapsedMs=(time.monotonic()-started)*1000, roundId=self._round, cycleId=self._cycle)
        self._remember_control_observation(frame, engine.pack.mode, result, floor_read)
        self._recognition_diagnostic("map-floor-observation", result.get("reason", "reason-not-provided"),
            observation=result, floorRead=floor_read, elapsedMs=(time.monotonic()-started)*1000)
        return result, floor, floor_read

    def _rgba_pixels_for_display(self, display):
        import cv2
        import numpy as np
        pixels = display["pixels"]
        key = id(pixels)
        cache = getattr(self, "_rgba_display_cache", None)
        if cache is None:
            cache = self._rgba_display_cache = []
        for cached_key, cached_src, cached_rgba in cache:
            if cached_key == key and cached_src is pixels:
                return cached_rgba
        if pixels.ndim == 3 and pixels.shape[2] == 4 and pixels.dtype == np.uint8:
            rgba = cv2.cvtColor(np.ascontiguousarray(pixels), cv2.COLOR_BGRA2RGBA)
        else:
            rgba = np.ascontiguousarray(pixels[:, :, [2, 1, 0, 3]])
        rgba.setflags(write=False)
        cache.append((key, pixels, rgba))
        if len(cache) > 2:
            del cache[:-2]
        return rgba

    @staticmethod
    def _display_rgba(display):
        from shared_structure_display import readonly_display_rgba
        return readonly_display_rgba(display)

    @staticmethod
    def _display_layer(engine, map_id, floor, profile, *, variant_id="variant-01"):
        from client_route_preferences import prepare_display_layer
        layer = prepare_display_layer(engine, map_id, floor, profile, variant_id=variant_id, include_structure=True)
        LiveRuntime._verify_resource_read_scope(engine)
        return layer


SharedLiveRuntime = LiveRuntime
