"""Unit tests for the pure engine.

Run from the repo root:
    uv run --no-project --with pytest --with pyyaml pytest -p no:cacheprovider tests/ambiance -q
"""

import importlib.util
import math
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import yaml

_ENGINE = Path(__file__).resolve().parents[2] / "custom_components" / "ambiance" / "engine.py"
_spec = importlib.util.spec_from_file_location("ambiance_engine", _ENGINE)
E = importlib.util.module_from_spec(_spec)
sys.modules["ambiance_engine"] = E
_spec.loader.exec_module(E)

TZ = ZoneInfo("Europe/Paris")


def fake_sun(day: date):
    """Sunset swinging between ~17:00 (Dec 21) and ~22:00 (Jun 21); sunrise mirrored."""
    doy = day.timetuple().tm_yday
    swing = math.cos(2 * math.pi * (doy - 172) / 365)  # 1 at Jun 21, -1 at Dec 21
    sunset = 19.5 * 60 + 150 * swing
    sunrise = 7 * 60 - 120 * swing
    mk = lambda m: datetime.combine(day, time(int(m // 60), int(m % 60)), tzinfo=TZ)
    return mk(sunrise), mk(sunset)


BEDROOM = yaml.safe_load("""
bedroom:
  lights:
    ceiling: light.p
    bedside: light.c
    dome: light.d
  timeline:
    - {at: "07:00", name: Wake-up, fade: "00:30",
       ceiling: {b: 1}, bedside: {b: 67, k: 2000}, dome: {b: 20, rgb: [255,127,0]}}
    - {at: "09:30", name: Day, fade: "01:00", ease: ease-out,
       ceiling: {b: 100}, bedside: {b: 100, k: 3424}, dome: {b: 100, rgb: [255,127,0]}}
    - {at: "sunset-01:00 in 17:00..20:00", name: Evening, fade: full, ease: {b: ease-in, colour: ease-out},
       ceiling: {b: 60}, bedside: {b: 100, k: 2314}, dome: {b: 100, rgb: [255,127,0]}}
    - {at: "20:30", name: Night,
       ceiling: off, bedside: {b: 35, k: 2000}, dome: {b: 13, rgb: [255,127,0]}}
    - {at: "22:30", name: Sleep, fade: "00:30",
       ceiling: off, bedside: {b: 1, rgb: [255,28,1]}, dome: {b: 1, k: 4219}}
  presets:
    Reading: {bedside: {b: 100, k: 3000}}
  wake:
    duration: "00:30"
    start: {bedside: {b: 1, rgb: [255,40,0]}}
    order: [bedside, dome, ceiling]
""")


def room():
    return E.parse_config(BEDROOM)["bedroom"]


def at(d, hh, mm, ss=0):
    return datetime.combine(d, time(hh, mm, ss), tzinfo=TZ)


D = date(2026, 11, 14)


# --- parsing ---------------------------------------------------------------- #

def test_parse_basic():
    r = room()
    assert list(r.lights) == ["ceiling", "bedside", "dome"]
    assert r.timeline[3].targets["ceiling"] == E.OFF  # YAML `off` -> False
    assert r.presets["Reading"]["dome"] == E.OFF  # unlisted lamps off in presets
    assert list(r.presets) == ["Wake-up", "Day", "Evening", "Night", "Sleep", "Reading"]
    assert r.presets["Night"] == r.timeline[3].targets
    assert r.timeline[2].fade == E.FULL
    assert r.wake.order == ["bedside", "dome", "ceiling"]


@pytest.mark.parametrize("raw,ok", [
    ("07:00", True), ("sunset", True), ("sunset-01:00", True), ("sunrise+00:30", True),
    ("sunset-01:00 in 17:00..20:00", True), ("7h", False), ("sunset-1", False),
    ("24:00", False), ("sunset in 20:00..17:00", False),
])
def test_parse_time(raw, ok):
    if ok:
        E.parse_time(raw, "x")
    else:
        with pytest.raises(E.ConfigError):
            E.parse_time(raw, "x")


def test_time_must_be_string():
    # Unquoted 07:00 in YAML 1.1 is the integer 420; refuse it explicitly.
    with pytest.raises(E.ConfigError, match="quoted"):
        E.parse_time(420, "x")


def test_reject_all_off_keyframe():
    cfg = yaml.safe_load("""
r:
  lights: {a: light.a}
  timeline:
    - {at: "07:00", a: {b: 50}}
    - {at: "22:00", a: off}
""")
    with pytest.raises(E.ConfigError, match="every lamp is off"):
        E.parse_config(cfg)


def test_reject_missing_lamp_and_unknown_lamp():
    base = {"lights": {"a": "light.a", "b": "light.b"},
            "timeline": [{"at": "07:00", "a": {"b": 50}}, {"at": "20:00", "a": {"b": 5}, "b": "off"}]}
    with pytest.raises(E.ConfigError, match="no target for lamp `b`"):
        E.parse_config({"r": base})
    base["timeline"][0]["b"] = "off"
    base["timeline"][0]["zz"] = "off"
    with pytest.raises(E.ConfigError, match="unknown lamps"):
        E.parse_config({"r": base})


def test_reject_lamp_in_two_rooms():
    room = {"lights": {"a": "light.a"},
            "timeline": [{"at": "07:00", "a": {"b": 50}}, {"at": "20:00", "a": {"b": 5}}]}
    with pytest.raises(E.ConfigError, match="already a lamp of room 'r1'"):
        E.parse_config({"r1": room, "r2": room})


def test_room_name_comes_from_the_caller():
    room = {"lights": {"a": "light.a"},
            "timeline": [{"at": "07:00", "a": {"b": 50}}, {"at": "20:00", "a": {"b": 5}}]}
    assert E.parse_room("living_room", room).name == "Living Room"
    assert E.parse_room("living_room", room, name="Lounge").name == "Lounge"
    with pytest.raises(E.ConfigError, match="unknown keys"):
        E.parse_room("r", {**room, "name": "R"})


def test_reject_k_and_rgb():
    with pytest.raises(E.ConfigError, match="only one of k, rgb or effect"):
        E.parse_target({"b": 10, "k": 3000, "rgb": [1, 2, 3]}, "x")


# --- year check --------------------------------------------------------------- #

def test_year_check_passes_with_clamp():
    room().check_year(date(2026, 1, 1), fake_sun)


def test_year_check_rejects_crossing_without_clamp():
    cfg = yaml.safe_load(yaml.safe_dump(BEDROOM))
    cfg["bedroom"]["timeline"][2]["at"] = "sunset-01:00"
    r = E.parse_config(cfg)["bedroom"]
    with pytest.raises(E.ConfigError, match="cross") as ei:
        r.check_year(date(2026, 1, 1), fake_sun)
    assert "-06-" in str(ei.value) or "-05-" in str(ei.value) or "-07-" in str(ei.value)


# --- timeline state ------------------------------------------------------------ #

def test_hold_then_reach():
    r = room()
    # 08:00: Day ramp (1 h) starts 08:30, so Wake-up holds.
    s = r.state_at(at(D, 8, 0), fake_sun)
    assert s["bedside"] == r.timeline[0].targets["bedside"]
    # Exactly at the keyframe the target is reached.
    s = r.state_at(at(D, 9, 30), fake_sun)
    assert s == r.timeline[1].targets


def test_default_fade_is_45_min():
    r = room()
    # Night at 20:30 has no fade: ramp starts 19:45. Evening resolves to <= 20:00 in Nov.
    pm, _, nm, nkf, _ = r._bracket(at(D, 20, 10), fake_sun)
    assert nkf.name == "Night"
    assert r.ramp_start(pm, nm, nkf) == max(pm, nm - 45)


def test_midway_brightness_is_perceptual():
    r = room()
    # Day -> Evening is `fade: full` with ease-in on brightness: early on, the
    # ceiling is still near 100 %.
    s = r.state_at(at(D, 10, 0), fake_sun)
    assert s["ceiling"].b > 97


def test_lamp_going_off_fades_then_turns_off():
    r = room()
    pm, _, nm, nkf, _ = r._bracket(at(D, 20, 29), fake_sun)
    s = r.state_at(at(D, 20, 29, 30), fake_sun)
    assert s["ceiling"].on and s["ceiling"].b < 5
    assert r.state_at(at(D, 20, 30), fake_sun)["ceiling"] == E.OFF


def test_wraps_past_midnight():
    r = room()
    s = r.state_at(at(D, 3, 0), fake_sun)
    assert s == r.timeline[4].targets  # Sleep holds all night
    s = r.state_at(at(D, 6, 45), fake_sun)  # Wake-up ramp 06:30-07:00
    assert s["ceiling"].on  # coming on from off


def test_kelvin_mix_in_mired():
    a, z = E.Target(True, 50, 2000), E.Target(True, 50, 4000)
    mid = E.mix(a, z, 0.5, 0.5)
    assert mid.k == pytest.approx(1e6 / ((500 + 250) / 2))


def test_kelvin_to_rgb_mix_goes_through_oklab():
    a, z = E.Target(True, 50, 3000), E.Target(True, 50, None, (160, 97, 254))
    mid = E.mix(a, z, 0.5, 0.5)
    assert mid.k is None and mid.rgb is not None
    assert E.mix(a, z, 0, 0).k == 3000  # no jump at the start


def test_lstar_roundtrip():
    for pct in (1, 5, 20, 50, 100):
        assert E.lstar_to_pct(E.pct_to_lstar(pct)) == pytest.approx(pct, rel=1e-6)


def test_bezier_matches_css_endpoints_and_monotonic():
    e = E.EASINGS["ease-in-out"]
    xs = [i / 50 for i in range(51)]
    ys = [e(x) for x in xs]
    assert ys[0] == 0 and ys[-1] == 1
    assert all(b >= a for a, b in zip(ys, ys[1:]))
    assert e(0.5) == pytest.approx(0.5, abs=1e-6)
    assert E.parse_ease("bezier(0.1, 0.9, 0.2, 1)", "x")(0.5) > 0.8


def test_onoff_lamp_switches_at_keyframe():
    cfg = {"r": {"lights": {"a": "light.a", "s": "light.s"},
                 "timeline": [{"at": "08:00", "a": {"b": 100}, "s": "on"},
                              {"at": "20:00", "a": {"b": 20}, "s": "off"}]}}
    r = E.parse_config(cfg)["r"]
    assert r.state_at(at(D, 19, 59), fake_sun)["s"].on
    assert not r.state_at(at(D, 20, 0), fake_sun)["s"].on
    # Coming on: on as soon as the ramp starts (07:15 with the 45 min default).
    assert not r.state_at(at(D, 7, 14), fake_sun)["s"].on
    assert r.state_at(at(D, 7, 16), fake_sun)["s"].on


# --- wake ----------------------------------------------------------------------- #

def test_wake_staggers_and_reaches_timeline():
    r = room()
    began = at(D, 7, 0)
    s0 = r.wake_state(began, 30, began, fake_sun)
    assert s0["bedside"].on and s0["bedside"].b == pytest.approx(1)
    assert not s0["dome"].on and not s0["ceiling"].on
    # dome comes in after 1/3 * 2/3 of the ramp, ceiling after 2/3 * 2/3
    s = r.wake_state(began, 30, began + timedelta(minutes=8), fake_sun)
    assert s["dome"].on and not s["ceiling"].on
    end = r.wake_state(began, 30, began + timedelta(minutes=30), fake_sun)
    assert end == r.state_at(began + timedelta(minutes=30), fake_sun)


def test_wake_is_slow_at_first():
    r = room()
    began = at(D, 7, 0)
    s = r.wake_state(began, 30, began + timedelta(minutes=5), fake_sun)
    assert s["bedside"].b < 10


# --- scheduling ------------------------------------------------------------------- #

def test_next_step_waits_during_hold_and_steps_during_ramp():
    r = room()
    fn = lambda t: r.state_at(t, fake_sun)
    now = at(D, 13, 0)  # Day -> Evening, full fade: slow drift
    nxt = E.next_step(fn, now)
    assert timedelta(seconds=20) <= nxt - now <= timedelta(seconds=600)
    hold = at(D, 2, 0)
    assert E.next_step(fn, hold) - hold == timedelta(seconds=600)
    ramp = at(D, 22, 10)  # Sleep ramp 22:00-22:30, steep
    assert E.next_step(fn, ramp) - ramp <= timedelta(seconds=60)


def test_preview_shape():
    r = room()
    p = E.preview_day(r, D, TZ, fake_sun)
    assert len(p["lanes"]["bedside"]) == 1440 // 5 + 1
    assert [k["name"] for k in p["keyframes"]] == ["Wake-up", "Day", "Evening", "Night", "Sleep"]
    assert p["lanes"]["ceiling"][12 * 3] is None  # 03:00 off
    ramps = {k["name"]: k["ramp_start"] for k in p["keyframes"]}
    assert ramps["Wake-up"] == 390  # fade 00:30
    assert ramps["Night"] == 1230 - 45  # default fade
    assert ramps["Evening"] == 570  # fade: full -> from Day


def test_wall_to_datetime_dst():
    # 2026-03-29: clocks jump 02:00 -> 03:00 in Europe/Paris; 07:00 must stay 07:00.
    mid = datetime(2026, 3, 29, tzinfo=TZ)
    assert E.wall_to_datetime(mid, 420).hour == 7
    assert E.wall_to_datetime(mid, 1440 + 60).date() == date(2026, 3, 30)


# --- effects ------------------------------------------------------------------------ #

def test_parse_effect_and_exclusive():
    t = E.parse_target({"b": 40, "effect": "Night"}, "x")
    assert t.effect == "Night" and t.k is None and t.rgb is None
    assert t.to_json() == {"b": 40.0, "effect": "Night"}
    with pytest.raises(E.ConfigError, match="only one of"):
        E.parse_target({"b": 40, "effect": "Night", "k": 3000}, "x")
    with pytest.raises(E.ConfigError, match="effect must be"):
        E.parse_target({"b": 40, "effect": ""}, "x")


def test_same_effect_fades_brightness_only():
    a, z = E.Target(True, 80, effect="Night"), E.Target(True, 10, effect="Night")
    mid = E.mix(a, z, 0.5, 0.5)
    assert mid.effect == "Night" and 10 < mid.b < 80
    assert not E.significant(a, E.Target(True, 80.1, effect="Night"))


def test_effect_switches_at_keyframe_while_brightness_fades():
    cfg = {"r": {"lights": {"d": "light.d"},
                 "timeline": [{"at": "08:00", "d": {"b": 100, "rgb": [255, 127, 0]}},
                              {"at": "20:00", "d": {"b": 20, "effect": "Night"}}]}}
    r = E.parse_config(cfg)["r"]
    mid = r.state_at(at(D, 19, 40), fake_sun)  # inside the 45 min ramp
    assert mid.get("d").effect is None and mid["d"].rgb == (255, 127, 0)
    assert mid["d"].b < 100
    end = r.state_at(at(D, 20, 0), fake_sun)
    assert end["d"].effect == "Night" and end["d"].b == 20
    assert E.significant(mid["d"], end["d"])


def test_effect_lamp_coming_on_starts_with_its_effect():
    a, z = E.OFF, E.Target(True, 50, effect="Sunset")
    assert E.mix(a, z, 0.3, 0.3).effect == "Sunset"


def test_preview_carries_effect_name():
    cfg = {"r": {"lights": {"d": "light.d"},
                 "timeline": [{"at": "08:00", "d": {"b": 100, "effect": "Sunset"}},
                              {"at": "20:00", "d": {"b": 20, "k": 2700}}]}}
    p = E.preview_day(E.parse_config(cfg)["r"], D, TZ, fake_sun)
    assert p["lanes"]["d"][12 * 12][2] == "Sunset"  # 12:00
    assert len(p["lanes"]["d"][12 * 21]) == 2  # 21:00, white: no effect


# --- dimmer ladders ------------------------------------------------------------------ #

LADDER_ROOM = yaml.safe_load("""
r:
  lights: {ceil: light.p, bed: light.c}
  ladders:
    night:
      up:
        - {name: Nightlight, bed: {b: 25, k: 2000}}
        - {name: Reading, bed: {b: 70, k: 2700}}
        - Full
      down: [dim]
  presets:
    Full: {ceil: {b: 100}, bed: {b: 100, k: 4000}}
  timeline:
    - {at: "08:00", name: Day, ceil: {b: 100}, bed: {b: 100, k: 3500}}
    - {at: "22:00", name: Sleep, ladder: night, fade: "00:30", ceil: off, bed: {b: 1, rgb: [255, 28, 1]}}
""")


def lroom():
    return E.parse_config(yaml.safe_load(yaml.safe_dump(LADDER_ROOM)))["r"]


def test_level_zero_is_auto():
    r = lroom()
    assert r.state_at(at(D, 23, 0), fake_sun, 0) == r.state_at(at(D, 23, 0), fake_sun)


def test_night_ladder_changes_hue_and_keeps_ceiling_for_last_rung():
    r = lroom()
    t = at(D, 23, 0)  # Sleep, night ladder
    half = r.state_at(t, fake_sun, 0.5)  # red 1 % -> amber 25 %
    assert half["bed"].rgb is not None and 1 < half["bed"].b < 25
    assert not half["ceil"].on
    one = r.state_at(t, fake_sun, 1.0)
    assert one["bed"].k == 2000 and one["bed"].b == 25 and not one["ceil"].on
    two = r.state_at(t, fake_sun, 2.0)
    assert not two["ceil"].on  # still no ceiling at "Reading"
    two_half = r.state_at(t, fake_sun, 2.5)
    assert two_half["ceil"].on and two_half["ceil"].b < 100  # ceiling comes in
    assert r.state_at(t, fake_sun, 3.0)["ceil"].b == 100
    assert r.state_at(t, fake_sun, 9.0) == r.state_at(t, fake_sun, 3.0)  # clamped
    assert list(r.state_at(t, fake_sun, 3.0)) == list(r.lights)  # room lamp order


def test_default_ladder_bright_and_dim_keep_colours():
    r = lroom()
    t = at(D, 12, 0)  # Day, built-in default ladder: up [bright], down [dim over 2 presses]
    assert r.level_bounds(t, fake_sun) == (-2, 1)
    up = r.state_at(t, fake_sun, 1.0)
    assert up["bed"].b == 100 and up["bed"].k == 3500
    down = r.state_at(t, fake_sun, -2.0)
    assert down["bed"].b == E.MIN_BRIGHTNESS and down["bed"].k == 3500
    half = r.state_at(t, fake_sun, -1.0)  # half way to dim, in perceived brightness
    assert E.MIN_BRIGHTNESS < half["bed"].b < 100


def test_ladder_bounds_and_labels_follow_keyframe():
    r = lroom()
    assert r.level_bounds(at(D, 23, 0), fake_sun) == (-1, 3)
    assert r.level_label(at(D, 23, 0), fake_sun, 0.5) == "↑ Nightlight"
    assert r.level_label(at(D, 23, 0), fake_sun, 2.5) == "↑ Full"
    assert r.level_label(at(D, 23, 0), fake_sun, -0.5) == "↓ dim"


def test_ladder_blend_during_ramp_does_not_jump():
    r = lroom()
    # Sleep ramp 21:30-22:00 switches from the default ladder to "night"
    before = r.state_at(at(D, 21, 29), fake_sun, 1.0)
    early = r.state_at(at(D, 21, 31), fake_sun, 1.0)
    assert abs(E.pct_to_lstar(before["bed"].b) - E.pct_to_lstar(early["bed"].b)) < 3


def test_unknown_ladder_and_rung_rejected():
    bad = yaml.safe_load(yaml.safe_dump(LADDER_ROOM))
    bad["r"]["timeline"][0]["ladder"] = "nope"
    with pytest.raises(E.ConfigError, match="no ladder 'nope'"):
        E.parse_config(bad)
    bad = yaml.safe_load(yaml.safe_dump(LADDER_ROOM))
    bad["r"]["ladders"]["night"]["up"].append("Unknown")
    with pytest.raises(E.ConfigError, match="neither a preset"):
        E.parse_config(bad)


def test_ladder_steps_out_of_order_warn_but_load():
    bad = yaml.safe_load(yaml.safe_dump(LADDER_ROOM))
    up = bad["r"]["ladders"]["night"]["up"]
    up[0], up[1] = up[1], up[0]  # Reading, then Nightlight: the second step only dims
    (w,) = E.climb_warnings(E.parse_config(bad)["r"])  # loads anyway
    assert w.startswith("ladder night, at keyframe Sleep: going up from Reading to Nightlight only dims")
    bad = yaml.safe_load(yaml.safe_dump(LADDER_ROOM))
    bad["r"]["ladders"]["night"]["down"] = [{"name": "Glow", "bed": {"b": 1, "k": 2000}}, {"name": "Dim", "bed": {"b": 20}}]
    (w,) = E.climb_warnings(E.parse_config(bad)["r"])  # down listed upwards
    assert "from Dim to Glow only dims" in w


def test_ladder_steps_may_swap_lamps_or_stay_equal():
    room = yaml.safe_load(yaml.safe_dump(LADDER_ROOM))
    # Day is already at full: `bright` adds nothing; a step swapping the ceiling for the bedside passes
    room["r"]["ladders"]["default"] = {"up": ["bright"], "down": [{"name": "Bedside", "ceil": "off", "bed": {"b": 100}}]}
    assert E.climb_warnings(E.parse_config(room)["r"]) == []
    assert E.climb_warnings(lroom()) == []


def test_step_span_spreads_a_step_over_several_presses():
    room = yaml.safe_load(yaml.safe_dump(LADDER_ROOM))
    room["r"]["ladders"]["night"]["up"] = [{"name": "Nightlight", "span": 2, "bed": {"b": 25, "k": 2000}},
                                          {"step": "Full", "span": 3}]
    room["r"]["ladders"]["night"]["down"] = [{"step": "dim", "span": 2}]
    r = E.parse_config(room)["r"]
    t = at(D, 23, 0)
    assert r.level_bounds(t, fake_sun) == (-2, 5)
    assert r.state_at(t, fake_sun, 2.0)["bed"].b == 25          # Nightlight after 2 presses
    one = r.state_at(t, fake_sun, 1.0)["bed"]
    assert 1 < one.b < 25                                         # half way there
    assert r.state_at(t, fake_sun, 5.0)["ceil"].b == 100          # Full after 2 + 3
    assert r.level_label(t, fake_sun, 2.0) == "↑ Nightlight"
    assert r.level_label(t, fake_sun, 2.5) == "↑ Full"
    assert r.ladders["night"].anchors("up") == [(2.0, "Nightlight"), (5.0, "Full")]


def test_bad_span_rejected():
    room = yaml.safe_load(yaml.safe_dump(LADDER_ROOM))
    room["r"]["ladders"]["night"]["down"] = [{"step": "dim", "span": 0}]
    with pytest.raises(E.ConfigError, match="span"):
        E.parse_config(room)
    room["r"]["ladders"]["night"]["down"] = [{"step": "dim", "span": 2, "bed": "off"}]
    with pytest.raises(E.ConfigError, match="no other keys"):
        E.parse_config(room)


def test_onoff_lamps_switch_only_when_a_dimmer_step_is_reached():
    room = yaml.safe_load(yaml.safe_dump(LADDER_ROOM))
    room["r"]["lights"]["spot"] = "light.s"
    for kf in room["r"]["timeline"]:
        kf["spot"] = "off"
    room["r"]["presets"]["Full"]["spot"] = "on"
    room["r"]["ladders"]["default"] = {"up": [{"step": "Full", "span": 3}], "down": []}
    r = E.parse_config(room)["r"]
    t = at(D, 12, 0)
    assert not r.state_at(t, fake_sun, 0.5)["spot"].on    # heading for Full: still off
    assert not r.state_at(t, fake_sun, 2.5)["spot"].on
    assert r.state_at(t, fake_sun, 3.0)["spot"].on        # on once Full is reached
    assert 1 < r.state_at(t, fake_sun, 0.5)["ceil"].b     # dimmable lamps still blend


def test_next_step_counts_real_time_across_dst():
    # 2026-10-25: Europe/Paris goes from CEST to CET at 03:00 (clocks back to 02:00).
    tz = ZoneInfo("Europe/Paris")
    now = datetime(2026, 10, 25, 2, 58, tzinfo=tz)  # fold=0: the CEST 02:58
    nxt = E.next_step(lambda t: {"l": E.Target(True, 50.0)}, now)  # never changes
    real = nxt.astimezone(ZoneInfo("UTC")) - now.astimezone(ZoneInfo("UTC"))
    assert real == timedelta(seconds=E.STEP_MAX_S)


# --- scheduler look-ahead ----------------------------------------------------- #

NIGHT_ROOM = yaml.safe_load("""
bedroom:
  lights:
    ceiling: light.p
    bedside: light.c
    dome: light.d
  timeline:
    - {at: "00:00", name: Deep night, fade: "00:10",
       ceiling: off, bedside: {b: 1, rgb: [255, 28, 1]}, dome: off}
    - {at: "07:00", name: Wake-up, fade: "00:30",
       ceiling: off, bedside: {b: 67, k: 2000}, dome: off}
    - {at: "09:30", name: Day, fade: "01:00",
       ceiling: {b: 100}, bedside: {b: 100, k: 3424}, dome: {b: 100, effect: Aurora}}
    - {at: "22:30", name: Sleep, fade: full, ease: "bezier(0.78, 0, 1, 1)",
       ceiling: off, bedside: {b: 1, rgb: [255, 28, 1]}, dome: {b: 1, effect: Night}}
""")


def _night_room():
    return E.parse_config(NIGHT_ROOM)["bedroom"]


def _tick_plan(r, now):
    """What _tick sends at `now` (look-ahead part), and when it runs next."""
    fn = lambda t: r.state_at(t, fake_sun)  # noqa: E731
    nxt = E.next_step(fn, now)
    return E.lookahead(fn(now), fn(nxt)), nxt


def test_lookahead_holds_off_and_effect_changes():
    on1 = E.Target(True, 1, effect="Night")
    on50 = E.Target(True, 50, effect="Night")
    other = E.Target(True, 50, effect="Ocean")
    out = E.lookahead({"a": on1, "b": on1, "c": E.OFF, "d": on1},
                      {"a": E.OFF, "b": on50, "c": on1, "d": other})
    assert out == {"a": on1, "b": on50, "c": E.OFF, "d": on1}
    assert E.discrete(on1, E.OFF) and E.discrete(E.OFF, on1) and E.discrete(on1, other)
    assert not E.discrete(on1, on50) and not E.discrete(None, on1) and not E.discrete(E.OFF, E.OFF)


def test_room_on_at_2350_keeps_dome_until_midnight():
    """Regression: room_on during the Sleep -> Deep night ramp sent the dome's
    00:00 `off` ahead, and it went off 4 s after coming on."""
    r = _night_room()
    now = datetime(2026, 11, 24, 23, 50, 25, tzinfo=TZ)
    assert r.state_at(now, fake_sun)["dome"].on
    sent, nxt = _tick_plan(r, now)
    assert sent["dome"].on and sent["dome"].effect == "Night"
    assert datetime(2026, 11, 25, 0, 0, tzinfo=TZ) <= nxt <= datetime(2026, 11, 25, 0, 0, 20, tzinfo=TZ)
    # At that next tick the off is due (and sent without a fade by _tick).
    assert E.discrete(sent["dome"], r.state_at(nxt, fake_sun)["dome"])
