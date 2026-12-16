"""The ambiance editor: an admin-only sidebar panel.

The page (www/editor.html) runs in an iframe panel and talks to these
`ambiance/editor/*` websocket commands through the HA frontend's own
connection (`window.parent.hassConnection`), so it needs no token.
It edits every room's file at once; a save writes only the rooms that changed.
The page is served with `no-store`: editing it only needs a page reload.
"""

from __future__ import annotations

from datetime import date
import os
from pathlib import Path
from typing import Any

import voluptuous as vol
from aiohttp import web

from homeassistant.components import frontend, websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from . import yamlio
from .const import DOMAIN
from .engine import DEFAULT_FADE_MIN, EASINGS, ConfigError, parse_target

PANEL_URL = "ambiance"
PAGE_URL = "/ambiance_editor"
PAGE_FILE = Path(__file__).parent / "www" / "editor.html"

# Zigbee "identify" blinks and stop commands: not something an atmosphere can hold.
ONE_SHOT_EFFECTS = {"blink", "breathe", "okay", "channel_change", "finish_effect",
                    "stop_effect", "stop_colorloop", "stop_hue_effect", "none"}


class EditorPage(HomeAssistantView):
    """The editor page. No data in it (that comes over the websocket), so no auth."""

    url = PAGE_URL
    name = "ambiance:editor"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        html = await hass.async_add_executor_job(PAGE_FILE.read_text, "utf-8")
        return web.Response(text=html, content_type="text/html",
                            headers={"Cache-Control": "no-store"})


async def async_setup_editor(hass: HomeAssistant) -> None:
    hass.http.register_view(EditorPage())
    frontend.async_register_built_in_panel(
        hass,
        component_name="iframe",
        sidebar_title="Ambiance",
        sidebar_icon="mdi:lightbulb-auto-outline",
        frontend_url_path=PANEL_URL,
        config={"url": PAGE_URL},
        require_admin=True,
        update=True,
    )
    for cmd in (ws_config, ws_lights, ws_preview, ws_state_at, ws_range, ws_resolve, ws_save,
                ws_live, ws_live_end):
        websocket_api.async_register_command(hass, cmd)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _day(msg: dict) -> date:
    return date.fromisoformat(msg["date"]) if msg.get("date") else dt_util.now().date()


def _ctx(hass: HomeAssistant):
    m = hass.data[DOMAIN]
    return m, dt_util.get_default_time_zone(), m.sun


def _error(connection, msg, err: Exception) -> None:
    code = "invalid" if isinstance(err, (ConfigError, ValueError, KeyError)) else "failed"
    connection.send_error(msg["id"], code, str(err))


def _read_rooms(paths: dict[str, Path]) -> dict:
    """Every room's file, as plain data, with its mtime (to refuse stale saves)."""
    config, mtime = {}, {}
    for key, path in paths.items():
        if path.exists():
            config[key] = yamlio.to_plain(yamlio.load_doc(path))
            mtime[key] = path.stat().st_mtime
    return {"config": config, "mtime": mtime}


def _write_rooms(paths: dict[str, Path], cfg: dict, mtimes: dict) -> tuple[list[str], dict]:
    """Write the rooms whose content changed (comments kept); return them and every mtime."""
    todo = []
    for key, body in cfg.items():
        path = paths[key]
        if path.exists():
            if abs(path.stat().st_mtime - float(mtimes.get(key) or 0)) > 1e-3:
                raise ValueError(f"{path.name} changed on disk since it was loaded; reload the page")
            if yamlio.to_plain(yamlio.load_doc(path)) == body:
                continue
        todo.append(key)
    for key in todo:
        path = paths[key]
        doc = yamlio.load_doc(path) if path.exists() else yamlio.CommentedMap()
        yamlio.merge(doc, cfg[key])
        # Write a sibling temp file, then rename: a crash mid-save never truncates the file.
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(yamlio.dump(doc), encoding="utf-8")
        os.replace(tmp, path)
    return todo, {key: p.stat().st_mtime for key, p in paths.items() if p.exists()}


def _paths(m) -> dict[str, Path]:
    """Every room's file. Resolving reads the disk: call it in the executor."""
    out = {}
    for key in m.entries:
        try:
            out[key] = m.path(key)
        except ValueError:
            continue  # a path the integration refuses: shown as the room's error
    return out


# --------------------------------------------------------------------------- #
# commands (admin only)
# --------------------------------------------------------------------------- #

@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "ambiance/editor/config"})
@websocket_api.async_response
async def ws_config(hass: HomeAssistant, connection, msg) -> None:
    m = hass.data[DOMAIN]
    try:
        out = await hass.async_add_executor_job(lambda: _read_rooms(_paths(m)))
    except Exception as err:  # noqa: BLE001
        _error(connection, msg, err)
        return
    out.update(default_fade=DEFAULT_FADE_MIN, easings=list(EASINGS), ha_error=m.error,
               names={k: e.title for k, e in m.entries.items()})
    connection.send_result(msg["id"], out)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "ambiance/editor/lights"})
@callback
def ws_lights(hass: HomeAssistant, connection, msg) -> None:
    out = []
    for s in hass.states.async_all("light"):
        a = s.attributes
        if isinstance(a.get("entity_id"), list):
            continue  # groups
        out.append({
            "entity_id": s.entity_id,
            "name": a.get("friendly_name", s.entity_id),
            "modes": list(a.get("supported_color_modes") or []),
            "kmin": a.get("min_color_temp_kelvin"),
            "kmax": a.get("max_color_temp_kelvin"),
            "effects": [e for e in (a.get("effect_list") or []) if e and e not in ONE_SHOT_EFFECTS],
            "state": s.state,
        })
    out.sort(key=lambda x: x["name"].lower())
    connection.send_result(msg["id"], {"lights": out})


ROOM_BODY = {vol.Required("room"): str, vol.Required("body"): dict, vol.Optional("date"): vol.Any(str, None)}


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "ambiance/editor/preview", **ROOM_BODY,
                                  vol.Optional("level", default=0.0): vol.Coerce(float)})
@websocket_api.async_response
async def ws_preview(hass: HomeAssistant, connection, msg) -> None:
    _m, tz, sun = _ctx(hass)
    try:
        out = await hass.async_add_executor_job(
            yamlio.preview, msg["room"], msg["body"], _day(msg), tz, sun, msg["level"])
    except ConfigError as err:
        connection.send_result(msg["id"], {"error": str(err)})  # shown in the page, not thrown
        return
    except Exception as err:  # noqa: BLE001
        _error(connection, msg, err)
        return
    connection.send_result(msg["id"], out)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "ambiance/editor/state_at",
                                  vol.Required("minute"): vol.Coerce(float), **ROOM_BODY,
                                  vol.Optional("level", default=0.0): vol.Coerce(float)})
@websocket_api.async_response
async def ws_state_at(hass: HomeAssistant, connection, msg) -> None:
    _m, tz, sun = _ctx(hass)
    try:
        st = await hass.async_add_executor_job(
            yamlio.state_at, msg["room"], msg["body"], _day(msg), msg["minute"], tz, sun, msg["level"])
    except Exception as err:  # noqa: BLE001
        _error(connection, msg, err)
        return
    connection.send_result(msg["id"], {"state": st})


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "ambiance/editor/range",
                                  vol.Required("minute"): vol.Coerce(float), **ROOM_BODY})
@websocket_api.async_response
async def ws_range(hass: HomeAssistant, connection, msg) -> None:
    """Every dimmer position reachable at a moment (for the range strip)."""
    _m, tz, sun = _ctx(hass)
    try:
        out = await hass.async_add_executor_job(
            yamlio.dim_range, msg["room"], msg["body"], _day(msg), msg["minute"], tz, sun)
    except Exception as err:  # noqa: BLE001
        _error(connection, msg, err)
        return
    connection.send_result(msg["id"], out)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "ambiance/editor/resolve",
                                  vol.Required("at"): str, vol.Optional("date"): vol.Any(str, None)})
@callback
def ws_resolve(hass: HomeAssistant, connection, msg) -> None:
    _m, _tz, sun = _ctx(hass)
    try:
        connection.send_result(msg["id"], {"minute": yamlio.resolve_at(msg["at"], _day(msg), sun)})
    except Exception as err:  # noqa: BLE001
        _error(connection, msg, err)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "ambiance/editor/save",
                                  vol.Required("config"): dict, vol.Required("mtime"): dict})
@websocket_api.async_response
async def ws_save(hass: HomeAssistant, connection, msg) -> None:
    """Validate, write the changed rooms (comments kept), then reload them."""
    m, _tz, sun = _ctx(hass)
    paths = await hass.async_add_executor_job(_paths, m)  # Path.resolve() reads the disk
    unknown = set(msg["config"]) - set(paths)
    if unknown:
        connection.send_error(msg["id"], "invalid",
                              f"unknown rooms {sorted(unknown)}: add rooms in Settings > Integrations")
        return
    errors = await hass.async_add_executor_job(yamlio.validate_all, msg["config"], sun)
    if errors:
        connection.send_error(msg["id"], "invalid",
                              "\n".join(f"{k}: {v}" for k, v in errors.items()))
        return
    try:
        written, mtime = await hass.async_add_executor_job(
            _write_rooms, paths, msg["config"], msg["mtime"])
    except Exception as err:  # noqa: BLE001
        _error(connection, msg, err)
        return
    reload_error = None
    if written:
        try:
            await m.async_reload(written)
        except Exception as err:  # noqa: BLE001 - saved anyway; say why HA kept the old config
            reload_error = str(err)
    connection.send_result(msg["id"], {"mtime": mtime, "reload_error": reload_error or m.error})


LIVE = {vol.Required("room"): str, vol.Optional("transition", default=1.0): vol.Coerce(float)}


@websocket_api.require_admin
@websocket_api.websocket_command({
    vol.Required("type"): "ambiance/editor/live", **LIVE,
    vol.Required("body"): dict, vol.Optional("date"): vol.Any(str, None),
    vol.Exclusive("minute", "src"): vol.Coerce(float), vol.Exclusive("preset", "src"): str,
    vol.Exclusive("state", "src"): dict, vol.Optional("level", default=0.0): vol.Coerce(float),
})
@websocket_api.async_response
async def ws_live(hass: HomeAssistant, connection, msg) -> None:
    """Show a moment (or a preset) of the unsaved room on its real lamps."""
    m, tz, sun = _ctx(hass)
    ctl = m.rooms.get(msg["room"])
    if ctl is None:
        connection.send_error(msg["id"], "not_found",
                              f"room {msg['room']!r} isn't running in HA yet: save first")
        return
    try:
        lights: dict[str, Any] = await hass.async_add_executor_job(
            lambda: yamlio.live_targets(msg["room"], msg["body"], _day(msg), tz, sun,
                                        msg.get("minute"), msg.get("preset"),
                                        msg["level"], msg.get("state")))
        for raw in lights.values():
            parse_target(raw, "preview")
        await ctl.preview(lights, msg["transition"])
    except Exception as err:  # noqa: BLE001
        _error(connection, msg, err)
        return
    connection.send_result(msg["id"], {"ok": True})


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "ambiance/editor/live_end", **LIVE})
@websocket_api.async_response
async def ws_live_end(hass: HomeAssistant, connection, msg) -> None:
    ctl = hass.data[DOMAIN].rooms.get(msg["room"])
    if ctl is not None:
        await ctl.preview_end(msg["transition"])
    connection.send_result(msg["id"], {"ok": True})
