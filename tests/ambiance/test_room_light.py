"""Tests for the room-as-a-light helpers (light.<room>) in the engine.

Run from the repo root:
    uv run --no-project --with pytest --with pyyaml pytest -p no:cacheprovider tests/ambiance -q
"""

import importlib.util
import sys
from pathlib import Path

import pytest
import yaml

_ENGINE = Path(__file__).resolve().parents[2] / "custom_components" / "ambiance" / "engine.py"
if "ambiance_engine" in sys.modules:
    E = sys.modules["ambiance_engine"]
else:
    _spec = importlib.util.spec_from_file_location("ambiance_engine", _ENGINE)
    E = importlib.util.module_from_spec(_spec)
    sys.modules["ambiance_engine"] = E
    _spec.loader.exec_module(E)


# --- dimmer level <-> slider brightness ------------------------------------- #

def test_level_scale_ends_and_middle():
    assert E.level_to_brightness(-3) == 1
    assert E.level_to_brightness(0) == 128
    assert E.level_to_brightness(3) == 255


def test_level_scale_pins_out_of_range():
    assert E.level_to_brightness(-5) == 1
    assert E.level_to_brightness(7) == 255


@pytest.mark.parametrize("level", [-3, -2.5, -1.5, -0.5, 0, 0.5, 1, 2, 3])
def test_level_round_trip(level):
    assert E.brightness_to_level(E.level_to_brightness(level)) == level


def test_slider_snaps_to_half_presses():
    # 113 was a release just left of the middle: it read as -0.35 and lit the
    # lamps of the first step below auto. Near the middle must be exactly 0.
    assert E.brightness_to_level(113) == 0.0
    assert E.brightness_to_level(143) == 0.0
    assert E.brightness_to_level(1 + 254 * 3.45 / 6) == 0.5   # level +0.45 -> +0.5
    assert E.brightness_to_level(1 + 254 * 2.4 / 6) == -0.5  # level -0.6 -> -0.5
    for b in range(1, 256):
        assert (E.brightness_to_level(b) / 0.5).is_integer()


def test_brightness_to_level_rounds_and_clamps():
    assert E.brightness_to_level(128) == 0.0
    assert E.brightness_to_level(0) == -3.0
    assert E.brightness_to_level(999) == 3.0
    lvl = E.brightness_to_level(170)
    assert abs(lvl / E.LEVEL_SLIDER_STEP - round(lvl / E.LEVEL_SLIDER_STEP)) < 1e-9


_ROOT = Path(__file__).resolve().parents[2]
# Room files: this config's own (ambiance/*.yaml) when the tests run in a Home Assistant
# config, and the example room.
_CONFIGS = sorted((_ROOT / "ambiance").glob("*.yaml")) + [
    p for p in (_ROOT / "ambiance.example.yaml",) if p.exists()]


@pytest.mark.skipif(not _CONFIGS, reason="no room file next to tests/")
@pytest.mark.parametrize("path", _CONFIGS, ids=lambda p: p.name)
def test_level_scale_covers_every_ladder(path):
    # The fixed slider scale must reach every room's ladder ends.
    room = E.parse_room(path.stem.replace(".", "_").replace("-", "_"), yaml.safe_load(path.read_text()))
    lo, hi = E.LEVEL_SCALE
    for lad in room.ladders.values():
        assert lad.reach("down") <= -lo, (path.name, "down")
        assert lad.reach("up") <= hi, (path.name, "up")


# --- average_colour --------------------------------------------------------- #

def test_average_colour_empty():
    assert E.average_colour([]) is None


def test_average_colour_single_keeps_hue():
    r, g, b = E.average_colour([((255, 0, 0), 50.0)])
    assert r == 255 and g < 60 and b < 60


def test_average_colour_weighted_by_brightness():
    red, blue = (255, 0, 0), (0, 0, 255)
    mostly_red = E.average_colour([(red, 100.0), (blue, 2.0)])
    mostly_blue = E.average_colour([(red, 2.0), (blue, 100.0)])
    assert mostly_red[0] > mostly_red[2]
    assert mostly_blue[2] > mostly_blue[0]
    assert max(mostly_red) == 255  # full brightness
