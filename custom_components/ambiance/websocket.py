"""Websocket commands used by the timeline card."""

from __future__ import annotations

from datetime import date

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .engine import preview_day


@callback
def async_register(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_rooms)
    websocket_api.async_register_command(hass, ws_preview)


def _room_info(ctl) -> dict:
    return {
        "key": ctl.key,
        "name": ctl.room.name,
        "enabled": ctl.room.enabled,
        "mode": ctl.mode,
        "preset": ctl.preset,
        "lights": ctl.room.lights,
        "presets": list(ctl.room.presets),
    }


@websocket_api.websocket_command({vol.Required("type"): "ambiance/rooms"})
@callback
def ws_rooms(hass: HomeAssistant, connection, msg) -> None:
    m = hass.data[DOMAIN]
    connection.send_result(msg["id"], {
        "error": m.error,
        "rooms": [_room_info(c) for c in m.rooms.values()],
    })


@websocket_api.websocket_command({
    vol.Required("type"): "ambiance/preview",
    vol.Required("room"): str,
    vol.Optional("date"): str,
})
@websocket_api.async_response
async def ws_preview(hass: HomeAssistant, connection, msg) -> None:
    m = hass.data[DOMAIN]
    ctl = m.rooms.get(msg["room"])
    if ctl is None:
        connection.send_error(msg["id"], "not_found", f"no ambiance room {msg['room']!r}")
        return
    now = dt_util.now()
    try:
        day = date.fromisoformat(msg["date"]) if msg.get("date") else now.date()
    except ValueError:
        connection.send_error(msg["id"], "invalid_format", "date must be YYYY-MM-DD")
        return
    tz = dt_util.get_default_time_zone()
    data = await hass.async_add_executor_job(preview_day, ctl.room, day, tz, m.sun)
    data.update(_room_info(ctl))
    data["config_error"] = m.error
    data["now"] = now.hour * 60 + now.minute + now.second / 60 if day == now.date() else None
    end = ctl.wake_end()
    if end is not None and ctl.wake:
        began = dt_util.as_local(ctl.wake["began"])
        if began.date() == day:
            data["wake"] = [began.hour * 60 + began.minute,
                            began.hour * 60 + began.minute + ctl.wake["minutes"]]
    data["lamp_names"] = {
        lamp: (hass.states.get(ent).name if hass.states.get(ent) else lamp)
        for lamp, ent in ctl.room.lights.items()
    }
    connection.send_result(msg["id"], data)
