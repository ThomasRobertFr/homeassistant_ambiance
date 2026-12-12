# /// script
# requires-python = ">=3.12"
# dependencies = ["ruamel.yaml>=0.18", "astral>=3.2"]
# ///
"""Validate Ambiance room files without Home Assistant: syntax, rules, keyframe order on
every day of the year, and no lamp in two rooms. Warns about dimmer steps out of order.

    cd tools && uv run ambiance_check.py                    # every room of ../ (from its config entries)
    uv run ambiance_check.py --config /path/to/config      # every room of another config folder
    uv run ambiance_check.py rooms/office.yaml x.yaml      # these files only
    uv run ambiance_check.py --lat 48.85 --lon 2.35 --tz Europe/Paris x.yaml

Without files, it checks the rooms listed in the config folder's
`.storage/core.config_entries` (a room's file is set when the room is added).
It uses the integration's own engine.py and yamlio.py (../custom_components/ambiance), so it
checks exactly what Home Assistant will load. Sun times need the home's location and time
zone: they're read from `.storage/core.config`, or given with --lat, --lon and --tz.
Exit code 1 on errors (not on warnings).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from datetime import date
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from astral import Observer
from astral.sun import sunrise, sunset

CONFIG_DIR = Path(__file__).resolve().parents[1]  # this script sits in <config>/tools/
PKG = CONFIG_DIR / "custom_components" / "ambiance"


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, PKG / file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


engine = _load("ambiance_engine", "engine.py")
yamlio = _load("ambiance_yamlio", "yamlio.py")
rooms = _load("ambiance_rooms", "rooms.py")


def location(args) -> tuple[ZoneInfo, Observer]:
    if args.lat is not None or args.lon is not None:
        if args.lat is None or args.lon is None or not args.tz:
            sys.exit("--lat, --lon and --tz go together")
        return ZoneInfo(args.tz), Observer(args.lat, args.lon, args.elevation)
    core_config = args.core_config or args.config / ".storage" / "core.config"
    if not core_config.exists():
        sys.exit(f"{core_config} not found: pass --config <HA config folder>, --core-config "
                 "<HA config>/.storage/core.config, or --lat, --lon and --tz")
    core = json.loads(core_config.read_text())["data"]
    return ZoneInfo(args.tz or core["time_zone"]), Observer(core["latitude"], core["longitude"], core.get("elevation") or 0)


def room_files(args) -> dict[str, tuple[str, Path]]:
    """{key: (label, path)} of the rooms to check."""
    if args.files:
        return {rooms.slugify(f.stem, "room"): (str(f), f) for f in args.files}
    entries = args.config / ".storage" / "core.config_entries"
    if not entries.exists():
        sys.exit(f"{entries} not found: pass room files, or --config <HA config folder>")
    data = json.loads(entries.read_text())["data"]["entries"]
    out = {}
    for e in data:
        if e["domain"] == "ambiance" and "file" in e.get("data", {}):
            out[e["data"]["key"]] = (e["data"]["file"], rooms.resolve(args.config, e["data"]["file"]))
    if not out:
        sys.exit(f"no Ambiance room in {entries}")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="*", type=Path, help="room files (default: every room of --config)")
    ap.add_argument("--config", type=Path, default=CONFIG_DIR, help="Home Assistant's config folder")
    ap.add_argument("--core-config", type=Path,
                    help="Home Assistant's .storage/core.config, for the location and time zone")
    ap.add_argument("--lat", type=float)
    ap.add_argument("--lon", type=float)
    ap.add_argument("--elevation", type=float, default=0)
    ap.add_argument("--tz", help="IANA time zone, e.g. Europe/Paris")
    args = ap.parse_args()
    tz, observer = location(args)

    @lru_cache(maxsize=1024)
    def sun(day: date):
        def ev(fn):
            try:
                return fn(observer, day).astimezone(tz)
            except ValueError:  # no sunrise / sunset that day (polar)
                return None
        return ev(sunrise), ev(sunset)

    files = room_files(args)
    cfg, errors = {}, {}
    for key, (_label, path) in files.items():
        try:
            cfg[key] = yamlio.to_plain(yamlio.load_doc(path))
        except Exception as err:  # noqa: BLE001 - missing file, YAML syntax
            errors[key] = str(err)
    errors.update(yamlio.validate_all(cfg, sun) if cfg else {})
    width = max(len(label) for label, _ in files.values())
    for key, (label, _path) in files.items():
        if key in errors:
            print(f"{label:{width}}  ERROR: {errors[key]}")
            continue
        warns = engine.climb_warnings(engine.parse_room(key, cfg[key]))
        print(f"{label:{width}}  " + ("ok" if not warns else "WARNING: " + "; ".join(warns)))
    if "*" in errors:
        print(f"ERROR: {errors['*']}")
    raise SystemExit(1 if errors else 0)


if __name__ == "__main__":
    main()
