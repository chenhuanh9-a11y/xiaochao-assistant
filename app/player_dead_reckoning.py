"""Single-owner, event-driven player prediction in native structure canvas coordinates.

Times are seconds from one monotonic clock. Supply events in capture-time order.
Only the lifecycle owner binds a context; workers carry the returned binding.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import cos, hypot, isfinite, radians, sin
from typing import Protocol

if __package__:
    from .player_structure_collision import clip_motion
    from .shared_structure_reference import SharedStructureReference
else:  # The desktop runtime places app/ directly on sys.path.
    from player_structure_collision import clip_motion
    from shared_structure_reference import SharedStructureReference


@dataclass(frozen=True)
class PlayerContext:
    mode: str
    map_id: str
    floor_id: str
    resource_identity: str
    session_generation: int
    variant: str = ""


@dataclass(frozen=True, eq=False)
class ContextBinding:
    """Identity token also distinguishes leaving a floor and returning to it."""

    context: PlayerContext


@dataclass(frozen=True)
class EncumbranceState:
    category: str | None = None


class EncumbranceMultiplierProvider(Protocol):
    def __call__(self, state: EncumbranceState) -> float: ...


def _unweighted(state: EncumbranceState) -> float:
    return 1.0


@dataclass(frozen=True)
class ReckoningConfig:
    structure_units_per_hall_width: float | None = None
    # Operational limits for the scale estimator, configurable by the resource owner.
    scale_bounds: tuple[float, float] = (0.25, 4096.0)
    scale_learning_rate: float = 0.25
    encumbrance_multiplier: EncumbranceMultiplierProvider = _unweighted

    def __post_init__(self):
        low, high = self.scale_bounds
        if not (0 < low <= high and isfinite(high) and 0 < self.scale_learning_rate <= 1):
            raise ValueError("invalid scale estimator configuration")
        if self.structure_units_per_hall_width is not None and not (
            low <= self.structure_units_per_hall_width <= high
        ):
            raise ValueError("initial scale outside scale_bounds")


@dataclass(frozen=True)
class MotionObservation:
    """Snapshot in effect from its timestamp. None denotes unavailable evidence."""

    heading_deg: float | None = None
    exhausted: bool | None = None
    aroma_active: bool | None = None
    stacks: int | None = None
    obstructed: bool | None = None
    encumbrance: EncumbranceState = EncumbranceState()
    sprint_active: bool | None = None

    def __post_init__(self):
        if self.heading_deg is not None and not isfinite(self.heading_deg):
            raise ValueError("non-finite heading")
        if self.stacks is not None and not 0 <= self.stacks <= 100:
            raise ValueError("invalid aroma stack count")


# Phase 1 hall_off slopes and settled endpoint intercepts, in red hall widths.
_WALK = 0.2730705767
_SPRINT = 0.4876101977
_WALK_OFFSET = 0.0258703559
_RUN_OFFSET = 0.0514904366
_TAP_DURATION = 1.0119 / 10
_TAP_OFFSET = 0.45784456 / 10 - _WALK * _TAP_DURATION


def aroma_multiplier(active: bool | None, stacks: int | None) -> float | None:
    """Continuous interpolation between observed bins; identical for both gaits."""
    if active is False:
        return 1.0
    if active is None or stacks is None:
        return None
    if not 0 <= stacks <= 100:
        raise ValueError("invalid aroma stack count")
    knots = ((0, 1.0), (23.71, 1.10238), (70, 1.28544), (79.54, 1.31386), (100, 1.32378))
    for (a, lo), (b, hi) in zip(knots, knots[1:]):
        if stacks <= b:
            return lo + (hi - lo) * (stacks - a) / (b - a)
    raise ValueError("invalid aroma stack count")


def _settled_offset(hold_s: float, sprint: bool) -> float:
    # Interpolate the combined start/stop displacement through zero, the measured
    # 10-tap endpoint, and the 1s fit. Do not award a full intercept per key edge.
    if hold_s <= _TAP_DURATION:
        offset = _TAP_OFFSET * hold_s / _TAP_DURATION
    else:
        fraction = min(1.0, (hold_s - _TAP_DURATION) / (1.0 - _TAP_DURATION))
        offset = _TAP_OFFSET + fraction * (_WALK_OFFSET - _TAP_OFFSET)
    return offset * (_RUN_OFFSET / _WALK_OFFSET) if sprint else offset


class PlayerDeadReckoning:
    def __init__(self, config: ReckoningConfig = ReckoningConfig()):
        self.config = config
        self.end_session()

    def end_session(self) -> None:
        self.binding: ContextBinding | None = None
        self._reference: SharedStructureReference | None = None
        self.position: tuple[float, float] | None = None
        self.structure_units_per_hall_width = self.config.structure_units_per_hall_width
        self.wall_collision_unknown = True
        self._anchor = None
        self._clock = None
        self._keys: set[str] = set()
        self._hud = MotionObservation()
        self._blocked = False
        self._hold_s = 0.0
        self._hall_vector = (0.0, 0.0)
        self._calibratable = False

    def bind_context(
        self, context: PlayerContext, reference: SharedStructureReference | None = None
    ) -> ContextBinding:
        if self.binding is not None and context == self.binding.context and reference is self._reference:
            return self.binding
        self.end_session()
        self.binding = ContextBinding(context)
        # Resource identity is supplied by the owner that resolved the reference.
        # Reject explicit foreign map/floor metadata even if that owner errs.
        binding = reference.metadata.get("binding", {}) if reference is not None else {}
        if all(not binding.get(k) or not expected or binding[k] == expected for k, expected in (
            ("mapId", context.map_id), ("floor", context.floor_id), ("variant", context.variant),
        )):
            self._reference = reference
        return self.binding

    @property
    def heading_deg(self) -> float | None:
        return self._hud.heading_deg

    def _accepts(self, binding: ContextBinding, timestamp: float) -> bool:
        return (self.binding is not None and binding is self.binding and isfinite(timestamp)
                and (self._clock is None or timestamp >= self._clock))

    def _input_vector(self) -> tuple[int, int]:
        return (int("D" in self._keys) - int("A" in self._keys),
                int("W" in self._keys) - int("S" in self._keys))

    def key_event(self, binding: ContextBinding, timestamp: float, key: str, down: bool) -> bool:
        key = key.upper()
        if key not in ("W", "A", "S", "D", "SHIFT") or not self.advance(binding, timestamp):
            return False
        if down:
            self._keys.add(key)
        else:
            self._keys.discard(key)
        if self._input_vector() == (0, 0):
            self._hold_s = 0.0
        return True

    def observe(self, binding: ContextBinding, timestamp: float, sample: MotionObservation) -> bool:
        if not self.advance(binding, timestamp):
            return False
        self._hud = sample
        if sample.obstructed is not None:
            self._blocked = sample.obstructed
        return True

    def suspend(self, binding: ContextBinding, *, lost_observation=False) -> None:
        """Drop held inputs without extrapolating across a capture/focus gap."""
        if binding is self.binding:
            self._keys.clear()
            self._hold_s = 0.0
            self._hud = MotionObservation()
            self._blocked = False
            if lost_observation:
                self._calibratable = False

    def advance(self, binding: ContextBinding, timestamp: float) -> bool:
        if not self._accepts(binding, timestamp):
            return False
        dt = 0.0 if self._clock is None else timestamp - self._clock
        right, forward = self._input_vector()
        if dt > 0 and self.position is not None and (right or forward):
            self._integrate(dt, right, forward)
        self._clock = timestamp
        return True

    def _integrate(self, dt: float, right: int, forward: int) -> None:
        sample = self._hud
        selected = "SHIFT" in self._keys if sample.sprint_active is None else sample.sprint_active
        aroma = aroma_multiplier(sample.aroma_active, sample.stacks)
        if self._blocked or sample.heading_deg is None or aroma is None:
            self._calibratable = False
            self._hold_s = 0.0
            return
        sprint = forward > 0 and selected and sample.exhausted is not True
        load = self.config.encumbrance_multiplier(sample.encumbrance)
        if not isfinite(load) or load <= 0:
            raise ValueError("invalid encumbrance multiplier")
        elapsed = self._hold_s + dt
        offset = _settled_offset(elapsed, sprint) - _settled_offset(self._hold_s, sprint)
        self._hold_s = elapsed
        distance = (((_SPRINT if sprint else _WALK) * dt + offset)
                    * aroma * load / hypot(right, forward))
        angle = radians(sample.heading_deg)
        dx = distance * (forward * sin(angle) + right * cos(angle))
        dy = distance * (-forward * cos(angle) + right * sin(angle))
        hx, hy = self._hall_vector
        self._hall_vector = (hx + dx, hy + dy)
        scale = self.structure_units_per_hall_width
        if scale is not None:
            result = clip_motion(self._reference, self.position, (dx * scale, dy * scale))
            self.position = result.position
            self.wall_collision_unknown = result.wall_collision_unknown
            if result.collided or result.wall_collision_unknown:
                self._calibratable = False

    def _learn_scale(self, xy: tuple[float, float]) -> None:
        if self._anchor is None or not self._calibratable:
            return
        hx, hy = self._hall_vector
        predicted = hypot(hx, hy)
        dx, dy = xy[0] - self._anchor[0], xy[1] - self._anchor[1]
        measured = hypot(dx, dy)
        # Reject sub-tap baselines and corrections pointing away from the prediction.
        if predicted < 0.15 or measured <= 0 or hx*dx + hy*dy < 0.94 * predicted * measured:
            return
        estimate = measured / predicted
        low, high = self.config.scale_bounds
        if not low <= estimate <= high:
            return
        old = self.structure_units_per_hall_width
        if old is None:
            # Without a previously registered scale we couldn't clip the prediction.
            path = clip_motion(self._reference, self._anchor, (dx, dy))
            if not path.collided and not path.wall_collision_unknown:
                self.structure_units_per_hall_width = estimate
        elif 0.5 * old <= estimate <= 2 * old:
            self.structure_units_per_hall_width = old + self.config.scale_learning_rate * (estimate - old)

    def reanchor_from_big_map(
        self, binding: ContextBinding, timestamp: float, position: tuple[float, float]
    ) -> bool:
        """Commit a trusted alignment at capture time and reset pending input/observations."""
        if len(position) != 2 or not all(isfinite(v) for v in position):
            return False
        if not self.advance(binding, timestamp):
            return False
        xy = tuple(map(float, position))
        self._learn_scale(xy)
        self._anchor = self.position = xy
        self._hall_vector = (0.0, 0.0)
        self._calibratable = True
        self._keys.clear()
        self._hold_s = 0.0
        self._blocked = False
        self._hud = MotionObservation()
        self.wall_collision_unknown = clip_motion(self._reference, xy, (0.0, 0.0)).wall_collision_unknown
        return True
