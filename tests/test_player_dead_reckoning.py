"""Calibrated distances are settled endpoints, measured in hall widths."""

from dataclasses import replace
import json
from math import dist
from pathlib import Path

import numpy as np
import pytest

from app.player_dead_reckoning import (
    EncumbranceState, MotionObservation, PlayerContext, PlayerDeadReckoning,
    ReckoningConfig, SkillState, aroma_multiplier, encumbrance_multiplier,
)
from app.shared_structure_reference import SharedStructureReference
from app.player_structure_collision import clip_motion


CONTEXT = PlayerContext("difficult", "hall", "F1", "bundle-a", 7)
NORTH = MotionObservation(heading_deg=0, exhausted=False, aroma_active=False, obstructed=False)
ORIGIN = (200.0, 200.0)
CALIBRATION = Path(__file__).resolve().parents[1] / "experiments/dead_reckoning_calibration"


def room():
    walkable = np.zeros((400, 400), np.uint8)
    walkable[1:-1, 1:-1] = 1
    return SharedStructureReference(
        walkable, walkable, {}, Path("fixture"), unknown_mask=np.zeros_like(walkable)
    )


def anchored(scale=50, **kwargs):
    engine = PlayerDeadReckoning(ReckoningConfig(scale, **kwargs))
    token = engine.bind_context(CONTEXT, room())
    assert engine.reanchor_from_big_map(token, 0, ORIGIN)
    assert engine.observe(token, 0, NORTH)
    return engine, token


@pytest.mark.parametrize(("keys", "seconds", "hall_widths"), [
    (("W",), 1.00246, 0.29946), (("W",), 3.00088, 0.84517),
    (("W", "Shift"), 3.00218, 1.52163), (("S", "Shift"), 1.0057, 0.29562),
    (("W", "D"), 1.00236, 0.29303),
])
def test_measured_hall_endpoints(keys, seconds, hall_widths):
    engine, token = anchored()
    if keys == ("S", "Shift"):
        # hall_off leg 07 settled into walking despite Shift: the moving
        # captures at +0.35s and +0.68s both show the inactive sprint icon.
        engine.observe(token, 0, replace(NORTH, sprint_active=False))
    for key in keys:
        engine.key_event(token, 0, key, True)
    engine.advance(token, seconds)
    assert dist(ORIGIN, engine.position) / 50 == pytest.approx(hall_widths, abs=0.009)
    if "D" in keys:
        assert engine.position[0] - 200 == pytest.approx(200 - engine.position[1])
    if "S" in keys:
        assert engine.position[1] > 200


def test_tap_trace_stops_between_presses_and_auto_repeat_does_not_restart_hold():
    engine, token = anchored()
    for i in range(10):
        t = i * 0.202
        engine.key_event(token, t, "w", True)
        engine.key_event(token, t + 0.02, "w", True)
        engine.key_event(token, t + 0.10119, "w", False)
        stopped = engine.position
        engine.advance(token, t + 0.201)
        assert engine.position == stopped
    assert (200 - engine.position[1]) / 50 == pytest.approx(0.45784, abs=0.001)


def test_timestamped_exhaustion_and_obstruction_do_not_replay_missed_motion():
    engine, token = anchored()
    engine.key_event(token, 0, "W", True)
    engine.key_event(token, 0, "Shift", True)
    tired = replace(NORTH, exhausted=True)
    engine.observe(token, 1, tired)
    at_one = engine.position
    assert dist(ORIGIN, at_one) / 50 == pytest.approx(0.52423, abs=0.001)
    engine.observe(token, 2, replace(tired, obstructed=True))
    at_two = engine.position
    assert dist(at_two, at_one) / 50 == pytest.approx(0.2731, abs=0.001)
    engine.observe(token, 3, replace(tired, obstructed=None))
    engine.observe(token, 4, tired)
    assert engine.position == at_two
    engine.advance(token, 5)
    assert dist(at_two, engine.position) / 50 == pytest.approx(0.299, abs=0.001)


def test_heading_rotation_opposing_keys_and_unknown_observation():
    engine, token = anchored()
    engine.observe(token, 0, replace(NORTH, heading_deg=90))
    engine.key_event(token, 0, "W", True)
    engine.key_event(token, 1, "S", True)
    x, y = engine.position
    assert x > 200 and y == pytest.approx(200)
    engine.key_event(token, 3, "S", False)
    assert engine.position == (x, y)
    engine.observe(token, 3, replace(NORTH, heading_deg=None))
    engine.advance(token, 4)
    assert engine.heading_deg is None and engine.position == (x, y)


@pytest.mark.parametrize("active", [None, True])
def test_unknown_item_moves_and_expires_last_known_multiplier(active):
    engine, token = anchored(scale=25/.2730705767)
    unknown = replace(NORTH, aroma_active=active, stacks=None)
    engine.observe(token, 0, unknown)
    engine.key_event(token, 0, "W", True)
    engine.advance(token, 1)
    assert engine.position[1] < ORIGIN[1] and engine.ground_speed() == 25
    engine.observe(token, 1, replace(NORTH, aroma_active=True, stacks=100))
    engine.observe(token, 1.1, unknown)
    assert engine.ground_speed() == pytest.approx(33.75)
    start = engine.position[1]
    engine.advance(token, 3)
    assert start - engine.position[1] == pytest.approx(1.4*33.75 + .5*25)
    assert engine.ground_speed() == 25
    engine.observe(token, 3, replace(NORTH, aroma_active=True, stacks=100))
    engine.observe(token, 3.1, NORTH)
    assert engine.ground_speed() == 25


def test_turn_around_corner_learns_scale_without_sweeping_a_diagonal_chord():
    engine, ref = PlayerDeadReckoning(), room()
    ref.clean_mask[187:191,209:214] = 0
    token = engine.bind_context(CONTEXT, ref)
    engine.reanchor_from_big_map(token, 0, ORIGIN)
    engine.observe(token, 0, NORTH)
    engine.key_event(token, 0, "W", True)
    engine.key_event(token, 1, "W", False)
    engine.key_event(token, 1, "D", True)
    engine.reanchor_from_big_map(token, 2, (225,175))
    assert engine.structure_units_per_hall_width == pytest.approx(25/.29894, rel=.001)
    learned = engine.structure_units_per_hall_width
    engine.observe(token, 2, NORTH)
    engine.key_event(token, 2, "D", True)
    engine.reanchor_from_big_map(token, 3, (253,189))
    assert learned < engine.structure_units_per_hall_width < 105


@pytest.mark.parametrize(("wall_row","learns"), [(185,True), (195,False)])
def test_scale_distinguishes_a_graze_from_sustained_clipping(wall_row, learns):
    engine, token = anchored()
    engine._reference.clean_mask[wall_row, :] = 0
    engine.key_event(token, 0, "W", True)
    for step in range(1, 101):
        engine.advance(token, step / 100)
    engine.reanchor_from_big_map(token, 1, (200, 183))
    assert (engine.structure_units_per_hall_width > 50) == learns


def test_aroma_curve_and_encumbrance_compose_for_both_gaits():
    curve = [aroma_multiplier(True, stacks) for stacks in range(101)]
    assert curve == sorted(curve)
    assert [curve[i] for i in (0, 24, 70, 80, 100)] == pytest.approx(
        [1, 1.113333, 1.266667, 1.30, 1.35], abs=0.00001)
    assert aroma_multiplier(False, 100) == 1
    assert aroma_multiplier(True, None) is None
    for sprint in (False, True):
        engine, token = anchored(encumbrance_multiplier=lambda s: {"heavy": 0.75}[s.category])
        engine.observe(token, 0, replace(NORTH, aroma_active=True, stacks=100,
                                         encumbrance=EncumbranceState("heavy")))
        engine.key_event(token, 0, "Shift", sprint)
        engine.key_event(token, 0, "W", True)
        engine.advance(token, 1)
        expected = 0.52423 if sprint else 0.29894
        assert dist(engine.position, ORIGIN) / 50 == pytest.approx(expected * 1.35 * 0.75, abs=0.001)


@pytest.mark.parametrize("changes", [
    {"floor_id": "B1"}, {"map_id": "other"}, {"mode": "nightmare"},
    {"resource_identity": "bundle-b"}, {"session_generation": 8}, {"variant": "alt"},
])
def test_context_replacement_and_end_reject_late_results(changes):
    engine, old = anchored()
    token = engine.bind_context(replace(CONTEXT, **changes), room())
    assert engine.position is None and engine.heading_deg is None
    assert not engine.reanchor_from_big_map(old, 10, ORIGIN)
    assert not engine.key_event(old, 11, "W", True)
    assert engine.reanchor_from_big_map(token, 2, ORIGIN)
    assert not engine.observe(token, 1, NORTH)
    engine.end_session()
    assert engine.position is None and not engine.reanchor_from_big_map(token, 12, ORIGIN)
    current = engine.bind_context(CONTEXT, room())
    assert current is not old and not engine.reanchor_from_big_map(old, 15, ORIGIN)


def test_reanchor_corrects_and_learns_only_consistent_scale():
    engine, token = anchored()
    engine.key_event(token, 0, "W", True)
    engine.reanchor_from_big_map(token, 1, (200, 182))
    assert engine.position == (200, 182) and engine.heading_deg is None
    assert engine.structure_units_per_hall_width == pytest.approx(52.55, abs=0.1)
    stable = engine.structure_units_per_hall_width
    engine.observe(token, 1, NORTH)
    engine.key_event(token, 1, "W", True)
    engine.reanchor_from_big_map(token, 2, (202, 300))
    assert engine.position == (202, 300)
    assert engine.structure_units_per_hall_width == stable
    engine.advance(token, 3)
    assert engine.position == (202, 300)


@pytest.mark.parametrize(("actual_span", "expected_scale"), [(18, 60.21), (100, None)])
def test_two_trusted_anchors_bootstrap_missing_scale_with_bounds(actual_span, expected_scale):
    engine, token = anchored(None, scale_bounds=(1, 100))
    engine.key_event(token, 0, "W", True)
    engine.advance(token, 1)
    assert engine.position == ORIGIN and engine.structure_units_per_hall_width is None
    engine.reanchor_from_big_map(token, 1, (200, 200 - actual_span))
    if expected_scale is None:
        assert engine.structure_units_per_hall_width is None
    else:
        assert engine.structure_units_per_hall_width == pytest.approx(expected_scale, abs=0.02)


def test_missing_structure_cannot_advertise_clear_motion():
    engine = PlayerDeadReckoning(ReckoningConfig(50))
    token = engine.bind_context(CONTEXT)
    engine.reanchor_from_big_map(token, 0, ORIGIN)
    engine.observe(token, 0, NORTH)
    engine.key_event(token, 0, "D", True)
    engine.advance(token, 1)
    assert engine.wall_collision_unknown
    assert engine.position == pytest.approx((ORIGIN[0] + 50 * .29894, ORIGIN[1]), abs=.001)
    engine.observe(token, 1, replace(NORTH, obstructed=True))
    stopped = engine.position
    engine.advance(token, 2)
    assert engine.position == stopped


@pytest.mark.parametrize(("icon", "shift", "exhausted", "expected"), [
    (True, False, False, 0.52423), (True, True, True, 0.29894),
    (False, True, False, 0.29894), (None, True, False, 0.52423),
    (True, False, None, 0.52423), (None, False, None, 0.29894),
])
def test_sprint_icon_precedence(icon, shift, exhausted, expected):
    engine, token = anchored()
    engine.observe(token, 0, replace(NORTH, sprint_active=icon, exhausted=exhausted))
    if shift:
        engine.key_event(token, 0, "Shift", True)
    engine.key_event(token, 0, "W", True)
    engine.advance(token, 1)
    assert dist(ORIGIN, engine.position) / 50 == pytest.approx(expected, abs=0.001)


@pytest.mark.parametrize("spacing", [None, 60, 120])
def test_offline_real_tap_event_clock(spacing):
    path = CALIBRATION / "formal/hall_off/timing.json"
    if not path.is_file():
        pytest.skip("phase 1 hall input clock unavailable")
    engine, token = anchored(cell_px=spacing)
    edges = [(name, t) for name, t in json.loads(path.read_text())["events"]
             if name.startswith(("12_down", "12_up"))]
    assert len(edges) == 20
    for name, t in edges:
        assert engine.key_event(token, t, "W", name.startswith("12_down"))
    engine.advance(token, edges[-1][1] + .16)
    assert dist(engine.position, ORIGIN) / engine.structure_units_per_hall_width == pytest.approx(.45784, abs=.001)


def test_native_stop_is_settled_once_and_never_on_same_tick_turn():
    engine, token = anchored(cell_px=60)
    engine.key_event(token, 0, "W", True)
    engine.key_event(token, .1, "W", False)
    engine.key_event(token, .1, "D", True)
    engine.key_event(token, .2, "D", False)
    engine.advance(token, .35)
    # Approximate endpoint per tap from the ten-tap hall trial.
    assert engine.position == pytest.approx((204.19, 197.5), abs=.07)
    stopped = engine.position
    engine.advance(token, 1)
    assert engine.position == stopped


@pytest.mark.parametrize("group,leg", [
    ("hall_aroma_recheck", "02"), ("hall_aroma_recheck", "03"),
    ("hall_aroma_low_run", "00"), ("hall_aroma_low_run", "01"),
    ("hall_off", "14"), ("hall_off", "15"),
])
def test_held_out_native_endpoints_against_map_landmarks(group, leg):
    import cv2
    from app import player_hud_sensors as hud

    params = CALIBRATION / "calibration_params.json"
    if not params.is_file():
        pytest.skip("phase 1 measured endpoints unavailable")
    data = json.loads(params.read_bytes())
    trial = next(t for t in data["hall_trials"][group] if t["id"] == leg)
    directory = CALIBRATION / "formal" / group
    engine, token = anchored(cell_px=60)
    for name, t in json.loads((directory / "timing.json").read_bytes())["events"]:
        if not name.startswith(leg + "_"):
            continue
        if "_down" in name or "_up" in name:
            for key in trial["keys"].split("+"):
                engine.key_event(token, t, key, "_down" in name)
        elif "_moving" in name or "_hud" in name:
            frame = cv2.imread(str(directory / (name + ".jpg")))
            angle, _ = hud.read_heading(hud.crop_roi(frame, hud.HEADING_ROI))
            sprint, _ = hud.read_sprint_icon(hud.crop_roi(frame, hud.SPRINT_ICON_ROI))
            active, stacks, _ = hud.read_aroma(hud.crop_roi(frame, hud.AROMA_BAR_ROI))
            engine.observe(token, t, MotionObservation(angle, False, active, stacks, sprint_active=sprint))
    width = data["movement_input"]["width_px_at_sample_zoom"]
    predicted = (np.array(engine.position) - ORIGIN) * width / engine.structure_units_per_hall_width
    assert dist(predicted, trial["delta_xy_px"]) < 1.


@pytest.mark.parametrize("keys", ["WS", "WDSA"])
def test_unobstructed_long_run_closes_with_no_drift_at_turns(keys):
    engine = PlayerDeadReckoning(ReckoningConfig(cell_px=60))
    token = engine.bind_context(CONTEXT)
    engine.reanchor_from_big_map(token, 0, ORIGIN)
    engine.observe(token, 0, replace(NORTH, sprint_active=True))
    for i, key in enumerate(keys):
        start = i * 31
        assert engine.key_event(token, start, key, True)
        for step in range(1, 301):
            assert engine.advance(token, start + step/10)
        assert engine.key_event(token, start + 30, key, False)
        if i == 0:
            assert engine.position == pytest.approx((200, 200 - 46*30))
        assert engine.advance(token, start + 30.2)
    assert engine.position == pytest.approx(ORIGIN)


@pytest.mark.parametrize("key", ["W", "A", "S", "D"])
@pytest.mark.parametrize("initial", [False, True])
def test_shift_edge_is_timed_by_input_only_after_icon_confirms(key, initial):
    engine, token = anchored(cell_px=60)
    engine.observe(token, 0, replace(NORTH, sprint_active=initial))
    engine.key_event(token, .1, key, True)
    engine.key_event(token, .1, "SHIFT", True)
    engine.observe(token, .11, replace(NORTH, sprint_active=initial))
    engine.advance(token, .18)
    assert dist(ORIGIN, engine.position) == pytest.approx(.08 * (46 if initial else 25))
    engine.observe(token, .215, replace(NORTH, sprint_active=not initial))
    engine.advance(token, .4)
    assert dist(ORIGIN, engine.position) == pytest.approx(.3 * (25 if initial else 46))


@pytest.mark.parametrize("interrupt", ["focus", "wall", "late", "release", "stamina"])
def test_shift_edge_cannot_rewrite_interrupted_motion(interrupt):
    engine, token = anchored(cell_px=60)
    engine.observe(token, 0, replace(NORTH, sprint_active=False))
    engine.key_event(token, 0, "W", True)
    engine.key_event(token, 0, "SHIFT", True)
    engine.advance(token, .06)
    if interrupt == "focus":
        engine.suspend(token)
    elif interrupt == "wall":
        engine.observe(token, .06, replace(NORTH, obstructed=True))
    elif interrupt == "release":
        engine.key_event(token, .06, "W", False)
    now = .6 if interrupt == "late" else .12
    engine.advance(token, now)
    point = engine.position
    engine.observe(token, now, replace(NORTH, sprint_active=True, exhausted=interrupt == "stamina"))
    assert engine.position == point


def test_reverse_in_air_brakes_takeoff_velocity_even_after_input_changes():
    engine, token = anchored(cell_px=60)
    for key in ("W", "SHIFT", "SPACE"):
        engine.key_event(token, 0, key, True)
    engine.key_event(token, .1, "W", False)
    engine.key_event(token, .1, "S", True)
    engine.advance(token, .4)
    # 46 -> 28 over .3 s, plus a constant 25 units/s of opposing input.
    assert engine.position == pytest.approx((200, 200 - 6.1 - (37-25)*.3))
    engine.key_event(token, .4, "S", False)
    engine.key_event(token, .4, "D", True)
    engine.advance(token, .5)
    assert engine.position == pytest.approx((202.5, 200 - 6.1 - 3.6 - 2.8))


def test_air_input_has_full_speed_after_takeoff_momentum_runs_out():
    engine, token = anchored(cell_px=60)
    for key in ("W", "SPACE"):
        engine.key_event(token, 0, key, True)
    engine.key_event(token, 0, "W", False)
    engine.key_event(token, 0, "S", True)
    engine.advance(token, .5)
    assert engine.position == pytest.approx((200, 200 + 25*.5 - 25**2/120))
    engine.key_event(token, .5, "S", False)
    engine.key_event(token, .5, "W", True)
    before = engine.position
    engine.advance(token, .6)
    assert engine.position == pytest.approx((before[0], before[1] - 2.5))


@pytest.mark.parametrize(("faction","walk","run","high","full"), [
    ("survivor",25,46,1.30,1.35), ("hunter",27.5,50.6,1.20,1.25),
])
def test_client_units_and_item_nodes(faction,walk,run,high,full):
    engine, token = anchored(faction=faction)
    engine.key_event(token,0,"W",True)
    assert engine.ground_speed() == walk
    engine.key_event(token,0,"Shift",True)
    assert engine.ground_speed() == run
    engine.advance(token,1)
    p = engine.position
    engine.advance(token,2)
    assert dist(p,engine.position) == pytest.approx(run * (.2730705767/25) * 50)
    assert [aroma_multiplier(True,k,faction) for k in (0,1,20,50,80,100)] == pytest.approx(
        [1,1.1,1.1,(1.1+high)/2,high,full])
    assert aroma_multiplier(True,100,faction,.8) == pytest.approx(1+(full-1)*.8)


@pytest.mark.parametrize(("weight","multipliers"),[
    (None,[1,1,1]),(45,[1,1,1]),(60,[.88,.895,.91]),(70,[.8,.825,.85]),
    (95,[.60,.65,.70]), (150,[.60,.60,.60]),
])
def test_load_penalties(weight,multipliers):
    assert [encumbrance_multiplier(EncumbranceState(weight=weight,upgrade_level=n))
            for n in (1,2,3)] == pytest.approx(multipliers)


@pytest.mark.parametrize("category,expected", [
    (None, (1., 1., 1.)), ("light", (1., 1., 1.)), ("medium", (.960, .9475, .955)),
    ("heavy", (.860, .860, .865)), ("overloaded", (.700, .7375, .745)),
])
def test_load_tier_estimates_and_measured_weight_precedence(category, expected):
    for level, estimate, exact in zip((1, 2, 3), expected, (.8, .825, .85)):
        assert encumbrance_multiplier(EncumbranceState(category, None, level)) == pytest.approx(estimate)
        assert encumbrance_multiplier(EncumbranceState(category, 70, level)) == pytest.approx(exact)
        assert encumbrance_multiplier(EncumbranceState(category, 200, level)) == .60


@pytest.mark.parametrize(("skill","speed"),[
    (SkillState(dash=True,pickup=True),116), (SkillState(pickup=True),25*1.35*1.1),
    (SkillState(treasure_route=True),25*1.35*1.10), (SkillState(hit_boost=True),25*1.35*1.15),
])
def test_skill_speed_with_full_item(skill,speed):
    engine,token = anchored()
    engine.observe(token,0,replace(NORTH,aroma_active=True,stacks=100,skill_state=skill))
    assert engine.ground_speed() == pytest.approx(speed)
    engine.observe(token,0,replace(NORTH,aroma_active=True,stacks=100,aroma_potency=.8,
                                    encumbrance=EncumbranceState(weight=70)))
    assert engine.ground_speed() == pytest.approx(25*1.28*.85)


def test_jump_forward_steer_release_and_land_without_retrigger():
    # Choose scale so one client unit maps to one structure unit.
    engine,token = anchored(scale=25/.2730705767)
    for key in ("W","Shift","Space"):
        engine.key_event(token,0,key,True)
    engine.advance(token,.1)
    x,y = engine.position
    assert y == pytest.approx(200-61*.1)
    assert engine.z == pytest.approx(75*.1-85*.1**2)
    engine.key_event(token,.1,"W",False)
    engine.key_event(token,.1,"D",True)
    engine.advance(token,.2)
    assert engine.position == pytest.approx((x+2.5,y-4.6))
    engine.key_event(token,.2,"D",False)
    p = engine.position
    engine.advance(token,.4)
    assert dist(p,engine.position) == pytest.approx(46*.2-30*.2**2)
    engine.advance(token,.5)
    assert engine.vertical_speed == pytest.approx(-260*(.5-75/170))
    assert engine.z == pytest.approx(75**2/340-130*(.5-75/170)**2)
    engine.key_event(token,1,"SPACE",True)
    assert engine.z == 0 and engine.air_time is None
    engine.key_event(token,1,"SPACE",False)
    engine.key_event(token,1,"SPACE",True)
    assert engine.vertical_speed == 75
    engine.suspend(token)
    assert engine.air_time is None and engine.z == 0


def test_cross_landing_in_one_tick_matches_fine_steps():
    def finish(times):
        engine,token = anchored()
        for key in ("W","SHIFT","SPACE"):
            engine.key_event(token,0,key,True)
        for t in times:
            engine.advance(token,t)
        return engine.position,engine.z
    whole,z = finish([1.2])
    fine,_ = finish(np.linspace(.01,1.2,120))
    assert z == 0 and whole == pytest.approx(fine)


def test_air_release_reaches_zero_before_landing():
    engine,token = anchored(scale=25/.2730705767)
    engine.key_event(token,0,"W",True)
    engine.key_event(token,0,"Space",True)
    engine.key_event(token,0,"W",False)
    engine.advance(token,.5)
    assert engine.position == pytest.approx((200,200-25**2/(2*60)))
    stopped = engine.position
    engine.advance(token,.7)
    assert engine.z > 0 and engine.position == stopped


@pytest.mark.parametrize("metadata, ratio", [
    ({"sourceGeometry": {"cellPixels": 60}}, 1),
    ({"sourceGeometry": {"cellPixels": 60, "matrixRendererPixelToProduct": [[2,0,5],[0,2,7],[0,0,1]]}}, 2),
    ({"canvas":{"coordinateSpace":"game-native-pixels:map:1"},
      "sourceGeometry":{"imageToMapPlaneXZ":[[1,0,540],[0,-1,1920],[0,0,1]]}}, 1),
])
def test_resource_grid_locks_physical_scale_across_bad_alignment(metadata, ratio):
    e = PlayerDeadReckoning()
    token = e.bind_context(CONTEXT, replace(room(), metadata=metadata))
    for t, sprint, speed in [(0,False,25), (1,True,46)]:
        e.reanchor_from_big_map(token, t, ORIGIN)
        e.observe(token, t, NORTH)
        e.key_event(token, t, "W", True)
        e.key_event(token, t, "SHIFT", sprint)
        e.advance(token, t + 1)
        assert dist(e.position, ORIGIN) == pytest.approx(speed*ratio)
    initial = e.structure_units_per_hall_width
    e.reanchor_from_big_map(token, 2, (200, 180))
    assert e.scale_locked and e.structure_units_per_hall_width == initial


def rendered_hall():
    footprint = np.zeros((400, 400), np.uint8)
    footprint[60:300, 170:230] = 1
    footprint[60:300, 240:300] = 1  # parallel, disconnected lane
    footprint[240:300, 80:170] = 1
    return SharedStructureReference(footprint, footprint, {
        "sourceKind": "game-rendered-shared-structure",
        "roles": {"clean": "shared_mask", "validation": "shared_mask"},
        "canvas": {"cellPixels": 60}}, Path("rendered"))


def test_rendered_floor_guides_drift_without_claiming_known_walls():
    ref = rendered_hall()
    engine = PlayerDeadReckoning()
    token = engine.bind_context(CONTEXT, ref)
    engine.reanchor_from_big_map(token, 0, (225, 190))
    engine.observe(token, 0, replace(NORTH, heading_deg=45))
    engine.key_event(token, 0, "W", True)
    for n in range(1, 61):
        engine.advance(token, n/30)
    x, y = engine.position
    assert 220 <= x < 229.5 and y == pytest.approx(190 - 50/2**.5)
    assert engine.wall_collision_unknown
    engine.update_heading(token, 2, 270)
    engine.advance(token, 2.5)
    assert engine.position[0] == pytest.approx(x - 12.5)


def test_structure_turn_at_connected_opening():
    engine = PlayerDeadReckoning()
    token = engine.bind_context(CONTEXT, rendered_hall())
    engine.reanchor_from_big_map(token, 0, (172, 234))
    engine.observe(token, 0, replace(NORTH, heading_deg=270))
    engine.key_event(token, 0, "W", True)
    for n in range(1, 61):
        engine.advance(token, n/30)
    x, y = engine.position
    assert 120 <= x < 135 and 240 <= y < 255
    assert engine.wall_collision_unknown


def test_early_turn_keeps_forward_progress_at_the_only_connected_exit():
    # B1 replay: turn east 44 pixels before a 60-pixel corridor.
    ref = rendered_hall()
    ref.clean_mask.fill(0)
    ref.clean_mask[40:300, 100:160] = 1
    ref.clean_mask[240:300, 160:350] = 1
    x, y = clip_motion(ref, (158, 196), (100, -2)).position
    assert x == pytest.approx(258)
    assert 240 <= y < 300
    ref.clean_mask[100:160, 160:350] = 1
    x, y = clip_motion(ref, (158, 196), (100, 0)).position
    assert x < 160 and y == 196  # two plausible exits
    ref.clean_mask[100:160, 160:350] = 0
    ref.clean_mask[220, :] = 0
    x, y = clip_motion(ref, (158, 196), (100, 0)).position
    assert x < 160 and y == 196  # no continuous connection


def test_exact_air_distance_and_diagonal_input():
    engine, token = anchored(cell_px=60)
    for key in ("W","SHIFT","SPACE"):
        engine.key_event(token,0,key,True)
    flight = 75/170 + (2*(75**2/340)/260)**.5
    engine.advance(token,flight)
    assert dist(engine.position, ORIGIN) == pytest.approx(61*flight)
    assert dist(engine.position, ORIGIN)/60 == pytest.approx(.81,abs=.003)
    engine.key_event(token,flight,"SPACE",False)
    engine.key_event(token,flight,"SPACE",True)
    engine.key_event(token,flight,"D",True)
    x,y = engine.position
    engine.advance(token,flight+.1)
    assert engine.position == pytest.approx((x+2.5/2**.5,y-6.1))


@pytest.mark.parametrize("skill,charge,travel,end", [(2042,0,72,.4),(1302,.5,41.25,.43),
                                                     (1303,1,70.5,.43),(1303,3,70.5,.43)])
def test_forced_travel_replaces_walking_then_resumes(skill,charge,travel,end):
    for ticks in ([.1, .6], [.13,.2,.3,end,.6]):
        e,b = anchored(cell_px=60)
        e.key_event(b,0,"W",True)
        assert e.trigger_skill(b,0,skill,charge=charge)
        for t in ticks:
            e.advance(b,t)
            if skill != 2042 and t <= .13:
                assert e.position == ORIGIN
        assert dist(e.position, ORIGIN) == pytest.approx(travel + 25*(.6-end))
    e,b = anchored(cell_px=60)
    e._reference.clean_mask[185,:] = 0
    e.trigger_skill(b,0,skill,charge=charge)
    e.advance(b,1)
    assert e.position[1] == pytest.approx(185.5)


def test_timed_character_bonuses_and_cooldown():
    e,b = anchored(cell_px=60)
    e.key_event(b,0,"W",True)
    e.observe(b,0,replace(NORTH, aroma_active=True, stacks=100))
    assert e.trigger_skill(b,0,2004) and e.trigger_skill(b,0,2001,duration=.5)
    assert e.ground_speed() == pytest.approx(116)
    e.advance(b,1)
    assert dist(e.position,ORIGIN) == pytest.approx(58+25*1.35*1.1*.5)
    e.trigger_skill(b,7,2004)
    e.advance(b,14.99)
    assert e.ground_speed() == pytest.approx(25*1.35*1.1)
    e.advance(b,15)
    assert e.ground_speed() == pytest.approx(25*1.35)
    assert e.trigger_skill(b,15,2023)
    assert e.ground_speed() == pytest.approx(25*1.35*1.15)
    assert not e.trigger_skill(b,19,2023)
    assert e.ground_speed() == pytest.approx(25*1.35)
    assert not e.trigger_skill(b,24.99,2023) and e.trigger_skill(b,25,2023)
    assert encumbrance_multiplier(EncumbranceState(weight=70)) == .85


@pytest.mark.parametrize("native", [False, True])
def test_sweep_slides_along_thin_wall_and_stops_at_unknown(native):
    ref = room()
    if native:
        ref = replace(ref, native_wall_segments=[dict(axis=0, normal=205, lo=150, hi=250, sign=1)])
    else:
        ref.clean_mask[:, 205] = 0
    result = clip_motion(ref, ORIGIN, (30, 15))
    assert result.collided and not result.wall_collision_unknown
    assert 204.49 < result.position[0] < 205
    assert result.position[1] == pytest.approx(215)
    ref.unknown_mask[210, :] = 1
    result = clip_motion(ref, ORIGIN, (30, 15))
    assert result.collided and result.wall_collision_unknown
    assert 209.49 < result.position[1] < 209.5
