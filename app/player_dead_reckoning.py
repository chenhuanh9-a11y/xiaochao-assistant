"""Single-owner, event-driven player prediction in native structure canvas coordinates.

Times are seconds from one monotonic clock. Supply events in capture-time order.
Only the lifecycle owner binds a context; workers carry the returned binding.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from math import cos, hypot, isfinite, radians, sin, sqrt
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
    weight: float | None = None
    upgrade_level: int = 3

    def __post_init__(self):
        if self.upgrade_level not in (1, 2, 3):
            raise ValueError("invalid encumbrance upgrade level")
        if self.weight is not None and not (isfinite(self.weight) and self.weight >= 0):
            raise ValueError("invalid weight")


class EncumbranceMultiplierProvider(Protocol):
    def __call__(self, state: EncumbranceState) -> float: ...


def encumbrance_multiplier(state: EncumbranceState) -> float:
    heavy, overloaded, penalty = ((55, 70, .008), (60, 70, .007), (60, 75, .006))[state.upgrade_level - 1]
    weight = state.weight
    if weight is None:
        if state.category == "medium":
            weight = (45 + heavy) / 2
        elif state.category == "heavy":
            weight = (heavy + overloaded) / 2
        elif state.category == "overloaded":
            weight = overloaded + 12.5
        else:
            return 1.0
    return 1.0 - min(.40, penalty * max(0., weight - 45))


_GROUND_SPEED = {"survivor": (25.0, 46.0), "hunter": (27.5, 50.6)}
# PC client 2.106.3165315. Horizontal and vertical physics use client units.
_AIR_INPUT = 25.0
_AIR_ADDITION = min(_AIR_INPUT, 15.0)
_AIR_DRAG = 60.0
_REVERSE_COSINE = -sqrt(.5)  # 135 degrees from the takeoff direction.
_JUMP_SPEED, _RISE_DECEL, _FALL_ACCEL, _TERMINAL = 75.0, 170.0, 260.0, 100.0
_APEX_TIME = _JUMP_SPEED / _RISE_DECEL
_APEX_HEIGHT = _JUMP_SPEED * _APEX_TIME / 2
_TERMINAL_TIME = _TERMINAL / _FALL_ACCEL
_FALL_ACCEL_TIME = min(sqrt(2*_APEX_HEIGHT/_FALL_ACCEL), _TERMINAL_TIME)
_FLIGHT_TIME = (_APEX_TIME + _FALL_ACCEL_TIME
                + max(0.0, _APEX_HEIGHT - _FALL_ACCEL*_FALL_ACCEL_TIME**2/2) / _TERMINAL)


@dataclass(frozen=True)
class SkillState:
    dash: bool = False
    pickup: bool = False
    treasure_route: bool = False
    hit_boost: bool = False


# A single physical length bridge from hall_off survivor walking; no screen units.
HALL_WIDTHS_PER_CLIENT_UNIT = 0.2730705767 / 25
HUD_HOLD_SECONDS = 1.5


@dataclass(frozen=True)
class ReckoningConfig:
    # Native packages map one canvas pixel to one map-plane unit. Seed with
    # client walking speed / measured hall widths per second until two fixes.
    structure_units_per_hall_width: float | None = 1 / HALL_WIDTHS_PER_CLIENT_UNIT
    # Operational limits for the scale estimator, configurable by the resource owner.
    scale_bounds: tuple[float, float] = (0.25, 4096.0)
    scale_learning_rate: float = 0.25
    encumbrance_multiplier: EncumbranceMultiplierProvider = encumbrance_multiplier
    faction: str = "survivor"
    cell_px: float | None = None

    def __post_init__(self):
        low, high = self.scale_bounds
        if self.cell_px is not None and not (isfinite(self.cell_px) and self.cell_px > 0):
            raise ValueError("invalid native grid spacing")
        if self.faction not in _GROUND_SPEED:
            raise ValueError("unknown faction")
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
    aroma_potency: float = 1.0
    skill_state: SkillState | None = None

    def __post_init__(self):
        if not 0 <= self.aroma_potency <= 1:
            raise ValueError("invalid aroma potency")
        if self.heading_deg is not None and not isfinite(self.heading_deg):
            raise ValueError("non-finite heading")
        if self.stacks is not None and not 0 <= self.stacks <= 100:
            raise ValueError("invalid aroma stack count")


_WALK_OFFSET = 0.0258703559
# Mean distance minus 46 * bridge * held_time for the three hall_off sprint
# trials. Refit only the settled endpoint bias with the client slope fixed.
_RUN_OFFSET = 0.02177865
_TAP_DURATION = 1.0119 / 10
_TAP_OFFSET = 0.45784456 / 10 - 25 * HALL_WIDTHS_PER_CLIENT_UNIT * _TAP_DURATION
# Allow one observation at the slowest recorded HUD cadence (3 Hz + jitter).
# Live loss of heading, input or focus ends the window sooner.
_GAIT_CONFIRM_SECONDS = .4


def aroma_multiplier(active: bool | None, stacks: int | None, faction="survivor", aroma_potency=1.0) -> float | None:
    """Client 2.105.3147964 item curve; resistance scales the bonus only."""
    if faction not in _GROUND_SPEED or not 0 <= aroma_potency <= 1:
        raise ValueError("invalid faction or potency")
    if active is False:
        return 1.0
    if active is None or stacks is None:
        return None
    if not 0 <= stacks <= 100:
        raise ValueError("invalid aroma stack count")
    high, full = (1.30, 1.35) if faction == "survivor" else (1.20, 1.25)
    knots = ((0, 1.0), (1, 1.1), (20, 1.1), (80, high), (100, full))
    for (a, lo), (b, hi) in zip(knots, knots[1:]):
        if stacks <= b:
            raw = lo + (hi - lo) * (stacks - a) / (b - a)
            return 1 + (raw - 1) * aroma_potency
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
    def __init__(self, config: ReckoningConfig | None = None):
        self._using_native_prior = config is None
        self.config = config or ReckoningConfig()
        self.end_session()

    def end_session(self) -> None:
        self.binding: ContextBinding | None = None
        self._reference: SharedStructureReference | None = None
        self.position: tuple[float, float] | None = None
        self.structure_units_per_hall_width = self.config.structure_units_per_hall_width
        self._scale_measured = not self._using_native_prior
        self.wall_collision_unknown = True
        self._anchor = None
        self._clock = None
        self._keys: set[str] = set()
        self._hud = MotionObservation()
        self._last_aroma = 1.0
        self._aroma_expires = float("-inf")
        self._blocked = False
        self._hold_s = 0.0
        self._hall_vector = (0.0, 0.0)
        self._clipped_hall_distance = 0.0
        self._calibratable = False
        self.scale_locked = False
        self.reset_skills()
        self._land()

    def reset_skills(self):
        self._forced = None
        self._pending_lunge = None
        self._pickup_until = self._hit_until = self._next_hit = self._dash_until = float("-inf")

    def _land(self):
        self._shift_edge = None
        self._stop_delta = None
        self.air_time = None
        self.z = self.vertical_speed = 0.0
        self._air_speed = 0.
        self._takeoff_direction = (0.0, 0.0)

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
            spacing = reference.cell_pixels if reference is not None else None
            if spacing is None:
                spacing = self.config.cell_px
            if spacing is not None:
                self.structure_units_per_hall_width = spacing / (60.0 * HALL_WIDTHS_PER_CLIENT_UNIT)
                self.scale_locked = True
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
        if key not in ("W", "A", "S", "D", "SHIFT", "SPACE") or not self.advance(binding, timestamp):
            return False
        if down:
            if (key == "SHIFT" and key not in self._keys and self.scale_locked
                    and self.air_time is None and self._forced is None
                    and self._hud.sprint_active is not None and not self._blocked):
                self._shift_edge = timestamp, self._hud.sprint_active, self._hall_vector
            if (key == "SPACE" and key not in self._keys and self.position is not None
                    and self.air_time is None and self._forced is None):
                direction = self._direction(*self._input_vector())
                speed = self.ground_speed()
                self._shift_edge = None
                self._stop_delta = None
                self._hold_s = 0.
                self.air_time = 0.0
                self.vertical_speed = _JUMP_SPEED
                if direction is None:
                    self._calibratable = False
                elif not self._blocked:
                    self._takeoff_direction = direction
                    self._air_speed = speed if any(direction) else 0.
            self._keys.add(key)
        else:
            self._keys.discard(key)
            if key in ("W", "A", "S", "D", "SHIFT"):
                self._shift_edge = None
        if self._input_vector() == (0, 0):
            self._hold_s = 0.0
            if self._keys & {"W", "A", "S", "D"}:
                self._stop_delta = None
        return True

    def observe(self, binding: ContextBinding, timestamp: float, sample: MotionObservation) -> bool:
        if not self.advance(binding, timestamp):
            return False
        self._confirm_gait(timestamp, sample)
        self._hud = sample
        item = aroma_multiplier(sample.aroma_active, sample.stacks, self.config.faction, sample.aroma_potency)
        if item is not None:
            self._last_aroma = item
            self._aroma_expires = timestamp + HUD_HOLD_SECONDS
        if sample.obstructed is not None:
            self._blocked = sample.obstructed
        return True

    def _confirm_gait(self, timestamp, sample):
        # The first frame after Shift can still show the old icon. Only a
        # prompt, observed transition can date the new gait back to the edge.
        if self._shift_edge is None:
            return
        start, old, (x, y) = self._shift_edge
        if (timestamp - start > _GAIT_CONFIRM_SECONDS or sample.obstructed or sample.exhausted
                or sample.sprint_active is None or sample.heading_deg is None):
            self._shift_edge = None
        elif sample.sprint_active != old:
            self._shift_edge = None
            speeds = _GROUND_SPEED[self.config.faction]
            delta = speeds[not old] / speeds[old] - 1
            if self._hall_vector != (x, y):
                self._move((self._hall_vector[0]-x)*delta, (self._hall_vector[1]-y)*delta)
        elif timestamp - start >= .1:
            # A complete HUD interval has confirmed the old gait.
            self._shift_edge = None

    def update_heading(self, binding, timestamp, heading):
        """Update only direction, without renewing the last status observations."""
        if self.advance(binding, timestamp):
            if heading is None:
                self._shift_edge = None
            self._hud = replace(self._hud, heading_deg=heading)

    def enter_map(self, binding, timestamp):
        """A dimmed, static map cannot confirm gait, wall contact or buffs."""
        if self.advance(binding, timestamp):
            self._blocked = False
            self._hud = replace(self._hud, obstructed=None, aroma_active=None, stacks=None)

    def trigger_skill(self, binding, timestamp, skill_id, *, charge=0., duration=None):
        """Timestamped confirmed action. Fixed lunges use the release bearing."""
        if not self.advance(binding, timestamp) or self.position is None:
            return False
        if skill_id == 2004:
            self._pickup_until = timestamp + 8.
        elif skill_id == 2023:
            if timestamp < self._next_hit:
                return False
            self._hit_until, self._next_hit = timestamp + 4., timestamp + 10.
        elif skill_id == 2001:
            if duration is None or not isfinite(duration) or duration <= 0:
                return False
            self._dash_until = timestamp + duration
        elif skill_id in (2042, 1302, 1303):
            direction = self._direction(0, 1)
            if direction is None or self._forced is not None or not isfinite(charge):
                return False
            windup, travel, speed = (0., .40, 180.) if skill_id == 2042 else (
                .13, .30, 40. + 195. * min(1., max(0., charge)))
            start = timestamp + windup
            self._forced = (start, start + travel, speed, direction)
            self._pending_lunge = None
            self._land()
        else:
            return False
        return True

    def await_weapon_confirmation(self, binding, timestamp, charge):
        """Keep the release anchor while the shared mouse button is disambiguated."""
        if not self.advance(binding, timestamp) or self.position is None or self._forced:
            return
        direction = self._direction(0, 1)
        if direction is not None:
            self._pending_lunge = (timestamp, charge, direction, self.position, self._hall_vector,
                                   self._clipped_hall_distance)

    def confirm_weapon(self, binding, now):
        if not self.advance(binding, now) or not self._pending_lunge:
            return False
        release, charge, direction, position, vector, clipped = self._pending_lunge
        self._pending_lunge = None
        if now > release + .13:
            return False
        # No horizontal motion was possible during this confirmed windup.
        self.position, self._hall_vector, self._clipped_hall_distance = position, vector, clipped
        self._forced = (release + .13, release + .43, 40. + 195.*min(1., max(0., charge)), direction)
        self._land()
        return True

    def suspend(self, binding: ContextBinding, *, lost_observation=False) -> None:
        """Drop held inputs without extrapolating across a capture/focus gap."""
        if binding is self.binding:
            self._keys.clear()
            self._hold_s = 0.0
            self._hud = MotionObservation()
            self._aroma_expires = float("-inf")
            self._blocked = False
            self._land()
            self._forced = None
            self._pending_lunge = None
            if lost_observation:
                self._calibratable = False

    def advance(self, binding: ContextBinding, timestamp: float) -> bool:
        if not self._accepts(binding, timestamp):
            return False
        # Integrate either side of an unreadable buff's expiry at its own speed,
        # including when the next event arrives after a long poll interval.
        if (self._clock is not None and self._clock < self._aroma_expires < timestamp
                and (self._hud.aroma_active is None or self._hud.aroma_active and self._hud.stacks is None)):
            self.advance(binding, self._aroma_expires)
        if self._clock is not None and self.position is not None:
            deadlines = [self._pickup_until, self._hit_until, self._dash_until]
            if self._forced:
                deadlines.extend(self._forced[:2])
            for end in sorted({t for t in deadlines if self._clock < t < timestamp}) + [timestamp]:
                dt = end - self._clock
                if dt > 0:
                    self._step(dt)
                self._clock = end
                if self._forced and end >= self._forced[1]:
                    self._forced = None
        self._clock = timestamp
        return True

    def _step(self, dt):
        # A stop is confirmed only after a nonzero interval without input.
        # Releasing W and pressing D in the same poll is a turn, not a tap.
        if self._stop_delta is not None:
            if not self._blocked and not self._keys.intersection(("W", "A", "S", "D")):
                self._shift_edge = None
                self._move(*self._stop_delta)
            self._stop_delta = None
        if self._forced is not None:
            start, _, speed, direction = self._forced
            if self._clock >= start and not self._blocked:
                distance = speed * dt * HALL_WIDTHS_PER_CLIENT_UNIT
                self._move(direction[0]*distance, direction[1]*distance)
            elif self._blocked:
                self._calibratable = False
            return
        right, forward = self._input_vector()
        if self.air_time is not None:
            dt = self._advance_air(dt, right, forward)
        if dt > 0 and (right or forward):
            self._integrate(dt, right, forward)

    def _direction(self, right, forward):
        if not (right or forward):
            return (0.0, 0.0)
        if self._hud.heading_deg is None:
            return None
        angle = radians(self._hud.heading_deg)
        length = hypot(right, forward)
        return ((forward*sin(angle) + right*cos(angle))/length,
                (-forward*cos(angle) + right*sin(angle))/length)

    def _sprinting(self):
        sample = self._hud
        selected = "SHIFT" in self._keys if sample.sprint_active is None else sample.sprint_active
        return any(self._input_vector()) and selected and sample.exhausted is not True

    def ground_speed(self) -> float:
        """Selected ground speed in client units/s, excluding settled endpoint bias."""
        sample = self._hud
        item = aroma_multiplier(sample.aroma_active, sample.stacks, self.config.faction, sample.aroma_potency)
        if item is None:
            item = self._last_aroma if self._clock is not None and self._clock < self._aroma_expires else 1.0
        load = self.config.encumbrance_multiplier(sample.encumbrance)
        if not isfinite(load) or load <= 0:
            raise ValueError("invalid encumbrance multiplier")
        skill = sample.skill_state or SkillState()
        now = self._clock if self._clock is not None else 0.
        pickup = skill.pickup or now < self._pickup_until
        base = _GROUND_SPEED[self.config.faction][self._sprinting()]
        speed = (80 * (item + 0.10 * pickup) if skill.dash or now < self._dash_until else
                 base * item * (1.10 if pickup else 1))
        return speed * load * (1.10 if skill.treasure_route else 1) * (1.15 if skill.hit_boost or now < self._hit_until else 1)

    def _advance_air(self, dt, right, forward):
        # Closed-form flat-ground flight, including any terminal-velocity segment.
        elapsed = min(dt, _FLIGHT_TIME - self.air_time)
        self.air_time += elapsed
        if self.air_time <= _APEX_TIME:
            self.z = self.air_time*(_JUMP_SPEED - _RISE_DECEL*self.air_time/2)
            self.vertical_speed = _JUMP_SPEED - _RISE_DECEL*self.air_time
        else:
            fall = self.air_time - _APEX_TIME
            descent = _FALL_ACCEL * min(fall, _TERMINAL_TIME)**2/2 + _TERMINAL * max(0, fall-_TERMINAL_TIME)
            self.z = max(0.0, _APEX_HEIGHT - descent)
            self.vertical_speed = -min(_TERMINAL, _FALL_ACCEL*fall)
        direction = self._direction(right, forward)
        if direction is None:
            self._calibratable = False
            dx = dy = 0.0
        else:
            dx, dy = self._air_displacement(direction, elapsed)
        if self._blocked:
            self._calibratable = False
        else:
            self._move(dx*HALL_WIDTHS_PER_CLIENT_UNIT, dy*HALL_WIDTHS_PER_CLIENT_UNIT)
        if self.air_time >= _FLIGHT_TIME:
            self._land()
            self._hold_s = 0
        return dt - elapsed

    def _air_displacement(self, direction, elapsed):
        # Only takeoff momentum decays. Opposing input also contributes its
        # own displacement, including after momentum reaches zero mid-step.
        fx, fy = self._takeoff_direction
        speed = self._air_speed
        cosine = direction[0]*fx + direction[1]*fy
        drag = 0.
        if direction == (0., 0.):
            drag = _AIR_DRAG
        elif cosine <= _REVERSE_COSINE + 1e-9:
            drag = -cosine * _AIR_DRAG
        moving = min(elapsed, speed/drag) if drag else elapsed
        momentum = moving * (speed - .5 * drag * moving)
        self._air_speed = max(0., speed - drag*elapsed)
        if speed > 0:
            momentum -= max(0., _AIR_INPUT*cosine - _AIR_ADDITION) * moving
        return (momentum*fx + _AIR_INPUT*direction[0]*elapsed,
                momentum*fy + _AIR_INPUT*direction[1]*elapsed)

    def _integrate(self, dt: float, right: int, forward: int) -> None:
        speed = self.ground_speed()
        direction = self._direction(right, forward)
        if self._blocked or direction is None:
            self._shift_edge = None
            self._calibratable = False
            self._hold_s = 0.0
            return
        sprint = self._sprinting()
        elapsed = self._hold_s + dt
        offset = _settled_offset(elapsed, sprint)
        if self.scale_locked:
            # Native steady speed is exact. Keep the measured endpoint
            # residual separate so it cannot accelerate a held key or jump.
            if (self._hud.skill_state and self._hud.skill_state.dash) or self._clock < self._dash_until:
                self._shift_edge = None
            else:
                correction = speed * offset / _GROUND_SPEED["survivor"][sprint]
                self._stop_delta = (direction[0]*correction, direction[1]*correction)
            if self._hud.exhausted:
                self._shift_edge = None
            offset = 0.
        else:
            offset -= _settled_offset(self._hold_s, sprint)
        self._hold_s = elapsed
        distance = speed * (HALL_WIDTHS_PER_CLIENT_UNIT*dt + offset/_GROUND_SPEED["survivor"][sprint])
        self._move(direction[0]*distance, direction[1]*distance)

    @property
    def input_displacement(self):
        """Native displacement since the fix, excluding corrections tied to the old position."""
        scale = self.structure_units_per_hall_width or 0.
        return self._hall_vector[0] * scale, self._hall_vector[1] * scale

    def project_motion(self, start, delta):
        return clip_motion(self._reference, start, delta)

    def _move(self, dx, dy):
        hx, hy = self._hall_vector
        self._hall_vector = (hx + dx, hy + dy)
        scale = self.structure_units_per_hall_width
        if scale is not None:
            delta = (dx * scale, dy * scale)
            target = tuple(p+d for p, d in zip(self.position, delta))
            result = self.project_motion(self.position, delta)
            if result.collided:
                self._shift_edge = None
            self.position = result.position
            self.wall_collision_unknown = result.wall_collision_unknown
            self._clipped_hall_distance += hypot(target[0]-result.position[0], target[1]-result.position[1]) / scale

    def _learn_scale(self, xy: tuple[float, float]) -> None:
        if self.scale_locked or self._anchor is None or not self._calibratable:
            return
        hx, hy = self._hall_vector
        predicted = hypot(hx, hy)
        # A brief graze need not discard a long observation. Accumulate lost
        # motion so many tiny steps into an obstacle cannot masquerade as clear.
        if self._clipped_hall_distance > min(.03, .1 * predicted):
            return
        dx, dy = xy[0] - self._anchor[0], xy[1] - self._anchor[1]
        measured = hypot(dx, dy)
        # Reject sub-tap baselines and corrections pointing away from the prediction.
        if predicted < 0.15 or measured <= 0 or hx*dx + hy*dy < 0.82 * predicted * measured:
            return
        estimate = measured / predicted
        low, high = self.config.scale_bounds
        if not low <= estimate <= high:
            return
        old = self.structure_units_per_hall_width
        if old is None:
            path = clip_motion(self._reference, self._anchor, (dx, dy))
            if not path.collided and hypot(path.position[0]-xy[0], path.position[1]-xy[1]) < 1e-6:
                self.structure_units_per_hall_width = estimate
                self._scale_measured = True
        elif not self._scale_measured:
            # The actual integrated segments have already passed collision
            # checks. A straight chord across a turn can cross an unrelated wall.
            if 0.25 * old <= estimate <= 4 * old:
                self.structure_units_per_hall_width = estimate
                self._scale_measured = True
        elif 0.5 * old <= estimate <= 2 * old:
            self.structure_units_per_hall_width = old + self.config.scale_learning_rate * (estimate - old)

    def reanchor_from_big_map(
        self, binding: ContextBinding, timestamp: float, position: tuple[float, float],
        *, continuous=False,
    ) -> bool:
        """Commit a trusted fix. Same-session corrections preserve the live input stream."""
        if len(position) != 2 or not all(isfinite(v) for v in position):
            return False
        if not self.advance(binding, timestamp):
            return False
        xy = tuple(map(float, position))
        self._learn_scale(xy)
        self._anchor = self.position = xy
        self._shift_edge = None
        self._hall_vector = (0.0, 0.0)
        self._clipped_hall_distance = 0.0
        self._calibratable = True
        self._blocked = False
        if not continuous:
            self.suspend(binding)
        self.wall_collision_unknown = clip_motion(self._reference, xy, (0.0, 0.0)).wall_collision_unknown
        return True
