"""Room files: where they may live, and the starter file of a new room.

No HA imports, so the config flow's rules can be tested without Home Assistant.
"""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path, PurePosixPath

_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
ROOM_DIR = "ambiance"


class RoomFileError(ValueError):
    """A room file path the integration refuses. `code` is a config flow error key."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def slugify(text: str, fallback: str) -> str:
    """Lowercase snake_case that starts with a letter, as room and lamp keys must."""
    s = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")
    if not s:
        return fallback
    return s if _KEY_RE.match(s) else f"{fallback}_{s}"


def room_key(name: str) -> str:
    return slugify(name, "room")


def default_file(key: str) -> str:
    return f"{ROOM_DIR}/{key}.yaml"


def resolve(config_dir: str | Path, rel: str) -> Path:
    """The absolute path of a room file given relative to the config folder.

    Room files stay inside the config folder, end in .yaml or .yml, and keep out of
    hidden folders (.storage...): the editor writes to them.
    """
    rel = rel.strip().replace("\\", "/")
    pure = PurePosixPath(rel)
    if not rel or pure.is_absolute() or ".." in pure.parts:
        raise RoomFileError("file_outside", f"{rel!r}: give a path inside the config folder")
    if pure.suffix not in (".yaml", ".yml"):
        raise RoomFileError("file_not_yaml", f"{rel!r}: a room file ends in .yaml")
    if any(part.startswith(".") for part in pure.parts):
        raise RoomFileError("file_outside", f"{rel!r}: not in a hidden folder")
    base = Path(config_dir).resolve()
    path = (base / pure).resolve()
    if base not in path.parents:
        raise RoomFileError("file_outside", f"{rel!r}: give a path inside the config folder")
    return path


def lamp_keys(names: dict[str, str]) -> dict[str, str]:
    """Short lamp names for `{entity_id: friendly name}`, unique within the room."""
    out: dict[str, str] = {}
    for ent, name in names.items():
        base = slugify(name or ent.split(".", 1)[-1], "lamp")
        short, n = base, 2
        while short in out:
            short, n = f"{base}_{n}", n + 1
        out[short] = ent
    return out


def starter_room(lamps: dict[str, str], kinds: dict[str, str]) -> dict:
    """A working two-keyframe day for a new room.

    `lamps` is `{short: entity_id}`; `kinds[entity_id]` is "colour" (colour or colour
    temperature), "dim" (brightness only) or "onoff".
    """

    def target(ent: str, b: int, k: int):
        kind = kinds.get(ent, "dim")
        if kind == "onoff":
            return "on"
        return {"b": b, "k": k} if kind == "colour" else {"b": b}

    day = {"at": "07:00", "name": "Day"}
    evening = {"at": "sunset in 17:00..22:00", "name": "Evening", "fade": "01:00"}
    for short, ent in lamps.items():
        day[short] = target(ent, 100, 4000)
        evening[short] = target(ent, 40, 2700)
    return {"lights": dict(lamps), "timeline": [day, evening]}


STARTER_HEADER = """\
# Ambiance room. Edit it from the Ambiance panel in the sidebar, or by hand
# followed by the ambiance.reload action. Format:
# https://github.com/ThomasRobertFr/homeassistant_ambiance/blob/main/custom_components/ambiance/docs/room-file.md
"""
