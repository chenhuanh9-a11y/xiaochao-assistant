"""Small-ROI visual sensors for player stamina and local motion.

Inputs are already-cropped OpenCV images.  These functions do not capture
screens, keep global state, or infer native map coordinates.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

import cv2
import numpy as np


class StaminaState(str, Enum):
    UNKNOWN = "unknown"
    NORMAL = "normal"
    LOW = "low"
    NEAR_EMPTY = "near_empty"


class ContactState(str, Enum):
    UNKNOWN = "unknown"
    MOVING = "moving"
    WALL = "wall"


@dataclass(frozen=True)
class StaminaObservation:
    state: StaminaState
    red_fraction: float | None = None
    fill_fraction: float | None = None


@dataclass(frozen=True)
class FlowObservation:
    speed_px_s: float | None
    tracked_points: int

    @property
    def known(self) -> bool:
        return self.speed_px_s is not None


@dataclass(frozen=True)
class ContactObservation:
    state: ContactState
    flow: FlowObservation
    low_flow_duration_s: float = 0.0


def analyze_stamina_roi(roi: np.ndarray) -> StaminaObservation:
    """Classify the red stamina arc in a tight BGR ROI (一期 ROI: 47x137).

    The red track marks low stamina; sparse pale fill while that track is red
    is treated as near-empty. Borderline/no-color inputs remain unknown.
    """
    if not isinstance(roi, np.ndarray) or roi.ndim != 3 or roi.shape[2] != 3:
        return StaminaObservation(StaminaState.UNKNOWN)
    if roi.shape[0] < 24 or roi.shape[1] < 16 or roi.dtype != np.uint8:
        return StaminaObservation(StaminaState.UNKNOWN)

    roi = cv2.resize(roi, (47, 137), interpolation=cv2.INTER_AREA)
    _, green, red_channel = cv2.split(roi.astype(np.float32))
    excess = red_channel - green
    # In hall_stamina even the carpet behind the *white* arc is red.
    # Look for a thin track standing out against its local background.
    red = (excess > 43) & (excess - cv2.GaussianBlur(excess, (0, 0), 5) > 13)
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY).astype(np.float32)
    pale = (excess < 35) & (gray - cv2.GaussianBlur(gray, (0, 0), 5) > 18)
    red_fraction = float(np.count_nonzero(red) / red.size)
    fill_fraction = float(np.count_nonzero(pale) / pale.size)

    # Calibrated as visual cues, not as a claim of exact stamina or zero.
    if np.count_nonzero(red.any(axis=1)) < 45:
        state = StaminaState.NORMAL if fill_fraction >= 0.018 else StaminaState.UNKNOWN
    else:
        bright_fill = red & (red_channel > 150) & (green > 70)
        filled = bright_fill.mean() > 0.007 or (pale & (gray > 160)).mean() > 0.018
        state = StaminaState.LOW if filled else StaminaState.NEAR_EMPTY
    return StaminaObservation(state, red_fraction, fill_fraction)


class StaminaDebouncer:
    """Require repeated visual evidence before changing the published state."""

    def __init__(self, confirmations: int = 3) -> None:
        if confirmations < 1:
            raise ValueError("confirmations must be >= 1")
        self.confirmations = confirmations
        self.state = StaminaState.UNKNOWN
        self._candidate = StaminaState.UNKNOWN
        self._candidate_count = 0
        self._unknown_count = 0

    def update(self, observation: StaminaObservation | StaminaState) -> StaminaState:
        raw = observation.state if isinstance(observation, StaminaObservation) else observation
        raw = StaminaState(raw)
        if raw is StaminaState.UNKNOWN:
            self._candidate = StaminaState.UNKNOWN
            self._candidate_count = 0
            self._unknown_count += 1
            if self._unknown_count >= self.confirmations:
                self.state = StaminaState.UNKNOWN
            return self.state

        self._unknown_count = 0
        if raw is self.state:
            self._candidate = raw
            self._candidate_count = 0
            return self.state
        if raw is self._candidate:
            self._candidate_count += 1
        else:
            self._candidate = raw
            self._candidate_count = 1
        if self._candidate_count >= self.confirmations:
            self.state = raw
            self._candidate_count = 0
        return self.state


def _gray_roi(image: np.ndarray) -> np.ndarray | None:
    if not isinstance(image, np.ndarray) or image.ndim not in (2, 3):
        return None
    if image.ndim == 3 and image.shape[2] != 3:
        return None
    if image.dtype != np.uint8 or image.shape[0] < 12 or image.shape[1] < 12:
        return None
    return image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)


def estimate_local_flow(
    previous_roi: np.ndarray,
    current_roi: np.ndarray,
    dt_s: float,
    *,
    min_points: int = 4,
) -> FlowObservation:
    """Return median local optical-flow speed, or unknown when evidence is weak."""
    before = _gray_roi(previous_roi)
    after = _gray_roi(current_roi)
    if (before is None or after is None or before.shape != after.shape
            or not np.isfinite(dt_s) or dt_s <= 0 or min_points < 1):
        return FlowObservation(None, 0)

    height, width = before.shape
    mask = np.full(before.shape, 255, np.uint8)
    cv2.circle(mask, (width // 2, height // 2), round(74 * height / 221), 0, -1)
    mask[:round(48 * height / 221), :round(48 * width / 230)] = 0
    points = cv2.goodFeaturesToTrack(
        before, maxCorners=100, qualityLevel=0.013, minDistance=5,
        blockSize=3, mask=mask,
    )
    if points is None or len(points) < min_points:
        return FlowObservation(None, 0 if points is None else len(points))
    end, status, error = cv2.calcOpticalFlowPyrLK(
        before, after, points, None, winSize=(17, 17), maxLevel=2,
    )
    if end is None or status is None or error is None:
        return FlowObservation(None, 0)
    back, back_status, _ = cv2.calcOpticalFlowPyrLK(
        after, before, end, None, winSize=(17, 17), maxLevel=2,
    )
    if back is None or back_status is None:
        return FlowObservation(None, 0)

    forward_backward = np.linalg.norm(back - points, axis=2).ravel()
    valid = ((status.ravel() > 0) & (back_status.ravel() > 0)
             & (forward_backward < 1.0) & (error.ravel() < 22.0))
    vectors = (end - points).reshape(-1, 2)[valid]
    count = int(len(vectors))
    if count < min_points:
        return FlowObservation(None, count)
    speed = float(np.median(np.linalg.norm(vectors, axis=1)) / dt_s)
    return FlowObservation(speed, count)


class WallContactDetector:
    """Confirm persistent near-zero flow only during stable, directed input.

    The 0.35 px/s cutoff separates the一期 wall sample (0.0) from its lowest
    measured retreat interval (0.598); this conservative gap leaves slower
    movement unresolved. Four valid intervals and 0.6 s are both required.
    """

    def __init__(
        self,
        *,
        stationary_threshold_px_s: float = 0.35,
        min_intervals: int = 4,
        min_duration_s: float = 0.6,
    ) -> None:
        if stationary_threshold_px_s < 0 or min_intervals < 1 or min_duration_s < 0:
            raise ValueError("invalid wall-contact thresholds")
        self.stationary_threshold_px_s = stationary_threshold_px_s
        self.min_intervals = min_intervals
        self.min_duration_s = min_duration_s
        self._low_intervals = 0
        self._low_duration_s = 0.0

    def reset(self) -> None:
        self._low_intervals = 0
        self._low_duration_s = 0.0

    def update(
        self,
        previous_roi: np.ndarray,
        current_roi: np.ndarray,
        dt_s: float,
        *,
        movement_input: bool,
        view_stable: bool,
    ) -> ContactObservation:
        flow = estimate_local_flow(previous_roi, current_roi, dt_s)
        if not movement_input or not view_stable or not flow.known:
            self.reset()
            return ContactObservation(ContactState.UNKNOWN, flow)
        if flow.speed_px_s > self.stationary_threshold_px_s:
            self.reset()
            return ContactObservation(ContactState.MOVING, flow)
        self._low_intervals += 1
        self._low_duration_s += dt_s
        state = (ContactState.WALL
                 if self._low_intervals >= self.min_intervals
                 and self._low_duration_s >= self.min_duration_s
                 else ContactState.UNKNOWN)
        return ContactObservation(state, flow, self._low_duration_s)
