"""Config flow: one config entry, and one device, per room.

The form asks for the room's name, its YAML file (relative to the config folder,
`ambiance/<room>.yaml` when left empty) and, for a new file, its lamps. A file
that already exists must be a valid room; a missing one is created with a
starter day (two keyframes) that the editor panel then refines.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.components.light import ATTR_SUPPORTED_COLOR_MODES, ColorMode
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_NAME
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector as sel
from homeassistant.util.yaml import load_yaml

from . import rooms as R
from . import yamlio
from .const import CONF_AREA, CONF_FILE, CONF_KEY, CONF_LIGHTS, DOMAIN
from .engine import ConfigError, check_shared_lamps, parse_room

_COLOUR = {ColorMode.RGB, ColorMode.RGBW, ColorMode.RGBWW, ColorMode.HS, ColorMode.XY,
           ColorMode.COLOR_TEMP}


def _schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, vol.UNDEFINED)): sel.TextSelector(),
        vol.Optional(CONF_LIGHTS, default=defaults.get(CONF_LIGHTS, [])): sel.EntitySelector(
            sel.EntitySelectorConfig(domain="light", multiple=True)),
        vol.Optional(CONF_AREA, default=defaults.get(CONF_AREA, vol.UNDEFINED)): sel.AreaSelector(),
        vol.Optional(CONF_FILE, default=defaults.get(CONF_FILE, vol.UNDEFINED)): sel.TextSelector(),
    })


def _write_new_room(path, body: dict) -> None:
    doc = yamlio.CommentedMap()
    yamlio.merge(doc, body)
    doc["lights"].fa.set_block_style()  # one lamp per line, like the docs' examples
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as f:  # never overwrite
        f.write(R.STARTER_HEADER + yamlio.dump(doc))


def _resolve_unused(config_dir: str, rel: str, files: dict[str, str]) -> Path:
    """The room file's path, refused if another room (title -> file) already uses it."""
    path = R.resolve(config_dir, rel)
    for title, other in files.items():
        if R.resolve(config_dir, other) == path:
            raise R.RoomFileError("file_in_use", f"{rel!r} is already the file of {title}")
    return path


class AmbianceConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders = {"error": "", "default_file": R.default_file("<room>")}
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            key = R.room_key(name)
            await self.async_set_unique_id(key)
            self._abort_if_unique_id_configured()
            rel = (user_input.get(CONF_FILE) or "").strip() or R.default_file(key)
            lights: list[str] = user_input.get(CONF_LIGHTS) or []
            try:
                body = await self._room_body(key, name, rel, lights)
            except R.RoomFileError as err:
                errors[CONF_FILE if err.code.startswith("file") else CONF_LIGHTS] = err.code
                placeholders["error"] = f"\n\n**{err}**"
            except ConfigError as err:
                errors["base"] = "invalid_room"
                placeholders["error"] = f"\n\n**{err}**"
            else:
                if body is not None:
                    path = await self.hass.async_add_executor_job(
                        R.resolve, self.hass.config.config_dir, rel)
                    try:
                        await self.hass.async_add_executor_job(_write_new_room, path, body)
                    except OSError as err:
                        errors["base"] = "write_failed"
                        placeholders["error"] = f"\n\n**{err}**"
                if not errors:
                    data = {CONF_KEY: key, CONF_FILE: rel}
                    if user_input.get(CONF_AREA):
                        data[CONF_AREA] = user_input[CONF_AREA]
                    return self.async_create_entry(title=name, data=data)
        return self.async_show_form(
            step_id="user", data_schema=_schema(user_input or {}), errors=errors,
            description_placeholders=placeholders,
        )

    async def _room_body(self, key: str, name: str, rel: str, lights: list[str]) -> dict | None:
        """Check the room; return the starter file to write, or None to keep an existing file."""
        # Resolving reads the disk (symlinks): do it, and the clash check, in the executor.
        files = {e.title: e.data[CONF_FILE] for e in self._async_current_entries(include_ignore=False)
                 if e.data.get(CONF_FILE)}
        path = await self.hass.async_add_executor_job(_resolve_unused, self.hass.config.config_dir, rel, files)
        others = {k: ctl.room for k, ctl in self.hass.data.get(DOMAIN).rooms.items()} \
            if self.hass.data.get(DOMAIN) else {}

        if await self.hass.async_add_executor_job(path.exists):
            try:
                raw = await self.hass.async_add_executor_job(load_yaml, str(path))
            except HomeAssistantError as err:
                raise ConfigError(str(err)) from err
            room = parse_room(key, raw, name=name)
            check_shared_lamps({**others, key: room})
            return None

        if not lights:
            raise R.RoomFileError("lights_required", "a new room needs its lamps")
        names, kinds = {}, {}
        for ent in lights:
            st = self.hass.states.get(ent)
            names[ent] = st.name if st else ent
            modes = set(st.attributes.get(ATTR_SUPPORTED_COLOR_MODES) or []) if st else set()
            kinds[ent] = ("colour" if modes & _COLOUR else
                          "onoff" if modes and modes <= {ColorMode.ONOFF} else "dim")
            if st is not None and st.attributes.get("ambiance_room"):
                raise R.RoomFileError("light_is_room", f"{ent} is an Ambiance room light")
        body = R.starter_room(R.lamp_keys(names), kinds)
        room = parse_room(key, body, name=name)
        check_shared_lamps({**others, key: room})
        return body
