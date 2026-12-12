"""Entities per room: a mode select, an auto switch, a status sensor and the room light."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_EFFECT,
    ATTR_RGB_COLOR,
    ATTR_SUPPORTED_COLOR_MODES,
    ATTR_TRANSITION,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.event import async_track_state_change_event

from .const import ATTR_AMBIANCE_ROOM, CONF_KEY, DOMAIN, MODE_AUTO, MODE_OFF, MODE_PRESET, MODE_WAKE, SIGNAL_UPDATE
from .engine import WARM_WHITE_K, average_colour, brightness_to_level, kelvin_to_rgb, level_to_brightness

if TYPE_CHECKING:
    from . import AmbianceManager
    from .room import RoomController

OPT_OFF = "Off"
OPT_AUTO = "Auto"
OPT_MANUAL = "Manual"


async def setup_entry(hass: HomeAssistant, entry: ConfigEntry, platform: Platform,
                      async_add_entities) -> None:
    cls = {Platform.SELECT: AmbianceSelect, Platform.SWITCH: AmbianceAutoSwitch,
           Platform.SENSOR: AmbianceSensor, Platform.LIGHT: AmbianceLight}[platform]
    async_add_entities([cls(hass.data[DOMAIN], entry)])


class _Base(Entity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _suffix = ""

    def __init__(self, manager: "AmbianceManager", entry: ConfigEntry) -> None:
        self._manager = manager
        self._key = entry.data[CONF_KEY]
        self._attr_unique_id = f"{DOMAIN}_{self._key}_{self._suffix}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._key)},
            name=entry.title,
            manufacturer="Ambiance",
            model="Room",
        )

    @property
    def ctl(self) -> "RoomController | None":
        return self._manager.rooms.get(self._key)

    @property
    def available(self) -> bool:
        return self.ctl is not None

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_UPDATE.format(self._key), self._update)
        )

    @callback
    def _update(self) -> None:
        self.async_write_ha_state()


class AmbianceSelect(_Base, SelectEntity):
    _suffix = "select"
    _attr_icon = "mdi:palette-outline"
    _attr_translation_key = "mode"

    @property
    def options(self) -> list[str]:
        ctl = self.ctl
        presets = list(ctl.room.presets) if ctl else []
        return [OPT_OFF, OPT_AUTO, OPT_MANUAL, *presets]

    @property
    def current_option(self) -> str | None:
        ctl = self.ctl
        if ctl is None:
            return None
        if ctl.mode == MODE_OFF:
            return OPT_OFF
        if ctl.mode in (MODE_AUTO, MODE_WAKE):
            return OPT_AUTO
        if ctl.mode == MODE_PRESET and ctl.preset in ctl.room.presets:
            return ctl.preset
        return OPT_MANUAL

    async def async_select_option(self, option: str) -> None:
        ctl = self.ctl
        if ctl is None:
            return
        if option == OPT_OFF:
            await ctl.room_off()
        elif option == OPT_AUTO:
            await ctl.room_on()
        elif option == OPT_MANUAL:
            ctl.set_manual()
        else:
            await ctl.set_preset(option)
        self.async_write_ha_state()


class AmbianceAutoSwitch(_Base, SwitchEntity):
    _suffix = "auto"
    _attr_icon = "mdi:auto-mode"
    _attr_translation_key = "auto"

    @property
    def is_on(self) -> bool:
        ctl = self.ctl
        return ctl is not None and ctl.mode in (MODE_AUTO, MODE_WAKE)

    async def async_turn_on(self, **kwargs) -> None:
        if self.ctl:
            await self.ctl.resume_auto(turn_on=False)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        if self.ctl:
            self.ctl.set_manual()
        self.async_write_ha_state()


class AmbianceSensor(_Base, SensorEntity):
    _suffix = "status"
    _attr_icon = "mdi:theme-light-dark"
    _attr_translation_key = "status"

    @property
    def native_value(self) -> str | None:
        ctl = self.ctl
        return ctl.mode if ctl else None

    @property
    def extra_state_attributes(self) -> dict:
        ctl = self.ctl
        if ctl is None:
            return {}
        now = ctl._now()
        attrs = {
            "room": ctl.key,
            "enabled": ctl.room.enabled,
            "preset": ctl.preset,
            "presets": list(ctl.room.presets),
            "lights": ctl.room.lights,
            "preview": ctl.previewing,
        }
        try:
            ph = ctl.room.phase(now, self._manager.sun)
            attrs.update(
                keyframe=ph["keyframe"],
                next_keyframe=ph["next_keyframe"],
                next_at=ph["next_at"].isoformat(),
                ramping=ph["ramping"],
            )
        except Exception:  # noqa: BLE001
            pass
        if ctl.mode == MODE_AUTO:
            attrs["level"] = ctl.level
            attrs["level_label"] = ctl.level_label()
            try:
                lo, hi = ctl.room.level_bounds(now, self._manager.sun)
                attrs["level_range"] = [lo, hi]
            except Exception:  # noqa: BLE001
                pass
        if (end := ctl.wake_end()) is not None:
            attrs["wake_end"] = end.isoformat()
        return attrs


_COLOUR_MODES = {ColorMode.RGB, ColorMode.RGBW, ColorMode.RGBWW, ColorMode.HS, ColorMode.XY,
                 ColorMode.COLOR_TEMP}
_DIM_MODES = _COLOUR_MODES | {ColorMode.BRIGHTNESS, ColorMode.WHITE}


class AmbianceLight(_Base, LightEntity):
    """The whole room as one light: on = any lamp on, brightness = the dimmer level.

    Brightness maps the dimmer level onto a fixed -3 .. +3 scale (0 = middle); the
    slider sets it like dimmer presses. Colour is the average of the lit lamps.
    On / off / toggle go through room_on / room_off; the colour picker puts the room
    in manual.
    The room device's main entity: named after the room (entity id `light.<room>`).
    """

    _suffix = "light"
    _attr_icon = "mdi:lightbulb-group"
    _attr_supported_features = LightEntityFeature.TRANSITION

    _attr_name = None  # the device's main entity: it shows under the room's name

    def __init__(self, manager, entry):
        super().__init__(manager, entry)
        self._tracked: tuple[str, ...] = ()
        self._unsub_lamps = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._track()
        self.async_on_remove(self._untrack)

    def _untrack(self) -> None:
        if self._unsub_lamps:
            self._unsub_lamps()
            self._unsub_lamps = None

    def _track(self) -> None:
        """Follow the lamps' states directly (a reload can change the list)."""
        ctl = self.ctl
        ents = tuple(ctl.entity_ids) if ctl else ()
        if ents == self._tracked and self._unsub_lamps:
            return
        self._untrack()
        self._tracked = ents
        if ents:
            self._unsub_lamps = async_track_state_change_event(
                self.hass, list(ents), self._on_lamp
            )

    @callback
    def _on_lamp(self, _event) -> None:
        self.async_write_ha_state()

    @callback
    def _update(self) -> None:
        self._track()
        self.async_write_ha_state()

    # -- what the lamps look like ------------------------------------------- #

    def _lamp_states(self):
        ctl = self.ctl
        return [s for s in (ctl._states() if ctl else []) if s is not None]

    def _lamp_modes(self) -> set:
        modes: set = set()
        for st in self._lamp_states():
            modes.update(st.attributes.get(ATTR_SUPPORTED_COLOR_MODES) or [])
        return modes

    @property
    def supported_color_modes(self) -> set[ColorMode]:
        modes = self._lamp_modes()
        if modes & _COLOUR_MODES:
            return {ColorMode.RGB}
        if modes & _DIM_MODES:
            return {ColorMode.BRIGHTNESS}
        return {ColorMode.ONOFF}

    @property
    def color_mode(self) -> ColorMode | None:
        if not self.is_on:
            return None
        return next(iter(self.supported_color_modes))

    @property
    def is_on(self) -> bool:
        ctl = self.ctl
        return bool(ctl and ctl.room_is_on())

    @property
    def brightness(self) -> int | None:
        """The room's dimmer level on a fixed -3 .. +3 scale (0 in the middle)."""
        ctl = self.ctl
        if not ctl or ColorMode.ONOFF in self.supported_color_modes or not self.is_on:
            return None
        lvl = ctl.display_level()
        return None if lvl is None else level_to_brightness(lvl)

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        if ColorMode.RGB not in self.supported_color_modes or not self.is_on:
            return None
        items = []
        for st in self._lamp_states():
            a = st.attributes
            if st.state != "on" or a.get(ATTR_EFFECT) not in (None, "", "None", "off"):
                continue  # some lamps (Govee) keep a stale rgb_color while an effect runs
            if a.get("color_mode") not in _COLOUR_MODES or not a.get(ATTR_RGB_COLOR):
                continue
            bri = a.get(ATTR_BRIGHTNESS)
            items.append((tuple(a[ATTR_RGB_COLOR]), 100.0 if bri is None else bri / 2.55))
        rgb = average_colour(items)
        if rgb is None:
            rgb = tuple(int(round(c)) for c in kelvin_to_rgb(WARM_WHITE_K))
        return rgb

    @property
    def extra_state_attributes(self) -> dict:
        ctl = self.ctl
        return {
            ATTR_ENTITY_ID: list(ctl.entity_ids) if ctl else [],
            ATTR_AMBIANCE_ROOM: self._key,
            "level": ctl.display_level() if ctl else None,
            "dimmer": ctl.dimmer_text() if ctl else None,
        }

    # -- commands ------------------------------------------------------------ #

    async def async_turn_on(self, **kwargs) -> None:
        ctl = self._manager.act(self._key)
        transition = kwargs.get(ATTR_TRANSITION)
        if ATTR_RGB_COLOR in kwargs:
            await ctl.set_colour(tuple(kwargs[ATTR_RGB_COLOR]), transition)
        elif ATTR_BRIGHTNESS in kwargs:
            await ctl.set_slider_level(brightness_to_level(kwargs[ATTR_BRIGHTNESS]), transition)
        elif not ctl.room_is_on():
            await ctl.room_on(transition)

    async def async_turn_off(self, **kwargs) -> None:
        await self._manager.act(self._key).room_off(kwargs.get(ATTR_TRANSITION))
