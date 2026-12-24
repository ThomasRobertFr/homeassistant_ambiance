"""Ambiance: per-room lighting that follows a keyframed timeline.

One config entry (and one device) per room, created from Settings > Integrations.
Each room lives in its own YAML file (the entry's `file`, relative to the config
folder); the editor panel writes it and `ambiance.reload` re-reads it in place.
"""

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path
from typing import Optional

import voluptuous as vol

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_DEVICE_ID,
    ATTR_ENTITY_ID,
    EVENT_CALL_SERVICE,
    EVENT_HOMEASSISTANT_STARTED,
    Platform,
)
from homeassistant.core import (
    CoreState,
    Event,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import target as target_helper
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store
from homeassistant.helpers.sun import get_astral_event_date
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import load_yaml

from . import rooms as R
from . import websocket
from .editor import async_setup_editor
from .const import (
    ATTR_AMBIANCE_ROOM,
    CARD_FILE,
    CONF_AREA,
    CONF_FILE,
    CONF_KEY,
    DOMAIN,
    SIGNAL_UPDATE,
    STATIC_URL,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .engine import ConfigError, Room, check_shared_lamps, parse_room, parse_wake
from .room import RoomController

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS = [Platform.SELECT, Platform.SWITCH, Platform.SENSOR, Platform.LIGHT]
CARD_VERSION = "4"

# Every room action takes the room by key (`room`), or by its device or one of its
# entities (the action's target).
# Rooms by key, or any HA target (room entity, room device, area, floor, label)
_TARGET = {vol.Optional("room"): vol.All(cv.ensure_list, [cv.string]), **cv.TARGET_SERVICE_FIELDS}
# Renamed from TargetSelectorData in HA 2026.10
_Selection = getattr(target_helper, "TargetSelection", None) or target_helper.TargetSelectorData
_T = vol.Optional("transition")
_SKIP = {vol.Optional("skip", default=list): cv.entity_ids}
SCHEMA_ON = vol.Schema({**_TARGET, **_SKIP, _T: vol.Coerce(float),
                        vol.Optional("preset"): cv.string})
SCHEMA_OFF = vol.Schema({**_TARGET, **_SKIP, _T: vol.Coerce(float)})
SCHEMA_TOGGLE = vol.Schema({**_TARGET, _T: vol.Coerce(float),
                            vol.Optional("transition_off"): vol.Coerce(float)})
SCHEMA_DIM = vol.Schema({**_TARGET, vol.Optional("step", default=0.5): vol.Coerce(float)})
SCHEMA_DIM_START = vol.Schema({**_TARGET, vol.Required("direction"): vol.In(["up", "down"])})
SCHEMA_LEVEL = vol.Schema({**_TARGET, vol.Required("level"): vol.Coerce(float)})
SCHEMA_PRESET = vol.Schema({**_TARGET, vol.Required("preset"): cv.string, _T: vol.Coerce(float)})
SCHEMA_ROOM = vol.Schema(_TARGET)
SCHEMA_PREVIEW = vol.Schema({**_TARGET, vol.Required("lights"): dict,
                             vol.Optional("transition", default=1.0): vol.Coerce(float)})
SCHEMA_PREVIEW_END = vol.Schema({**_TARGET,
                                 vol.Optional("transition", default=1.0): vol.Coerce(float)})
SCHEMA_WAKE = vol.Schema({
    **_TARGET,
    vol.Optional("duration"): vol.Any(cv.string, vol.Coerce(float)),
    vol.Optional("start"): dict,
    vol.Optional("order"): [cv.string],
    vol.Optional("ease"): vol.Any(cv.string, list),
})


class AmbianceManager:
    """Owns the rooms (one per config entry) and the listeners they share."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.entries: dict[str, ConfigEntry] = {}     # every room, valid or not
        self.rooms: dict[str, RoomController] = {}    # the rooms that loaded
        self.errors: dict[str, str] = {}              # key -> why the room's file is refused
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._stored: dict = {}
        self._sun_cache: dict[date, tuple] = {}
        self._unsub_state = None
        self._by_entity: dict[str, RoomController] = {}

    @property
    def error(self) -> Optional[str]:
        """Every room's config error, one per line (None when all rooms load)."""
        return "\n".join(f"{k}: {v}" for k, v in self.errors.items()) or None

    # -- sun ------------------------------------------------------------ #

    def sun(self, day: date):
        hit = self._sun_cache.get(day)
        if hit is None:
            rise = get_astral_event_date(self.hass, "sunrise", day)
            set_ = get_astral_event_date(self.hass, "sunset", day)
            hit = (
                dt_util.as_local(rise) if rise else None,
                dt_util.as_local(set_) if set_ else None,
            )
            if len(self._sun_cache) > 800:
                self._sun_cache.clear()
            self._sun_cache[day] = hit
        return hit

    # -- rooms ---------------------------------------------------------- #

    def path(self, key: str) -> Path:
        return R.resolve(self.hass.config.config_dir, self.entries[key].data[CONF_FILE])

    def _load_room_sync(self, key: str) -> Room:
        try:
            path = self.path(key)
        except R.RoomFileError as err:
            raise ConfigError(str(err)) from err
        if not path.exists():
            raise ConfigError(f"{self.entries[key].data[CONF_FILE]} does not exist")
        try:
            raw = load_yaml(str(path))
        except HomeAssistantError as err:  # YAML syntax
            raise ConfigError(str(err)) from err
        room = parse_room(key, raw, name=self.entries[key].title)
        room.check_year(dt_util.now().date(), self.sun)
        return room

    async def async_load_room(self, key: str) -> Room:
        """Read and check a room's file; record (and show in Repairs) why it's refused."""
        try:
            room = await self.hass.async_add_executor_job(self._load_room_sync, key)
            others = {k: c.room for k, c in self.rooms.items() if k != key}
            check_shared_lamps({**others, key: room})
            ent_reg = er.async_get(self.hass)
            for ent in room.lights.values():
                reg = ent_reg.async_get(ent)
                if reg is not None and reg.platform == DOMAIN:
                    raise ConfigError(f"{key}: {ent} is an Ambiance room light, not a lamp")
        except ConfigError as err:
            self.errors[key] = str(err)
            ir.async_create_issue(
                self.hass, DOMAIN, f"room_config_{key}", is_fixable=False,
                severity=ir.IssueSeverity.ERROR, translation_key="room_config",
                translation_placeholders={"room": self.entries[key].title,
                                          "file": self.entries[key].data[CONF_FILE],
                                          "error": str(err)},
            )
            raise
        self.errors.pop(key, None)
        ir.async_delete_issue(self.hass, DOMAIN, f"room_config_{key}")
        return room

    async def async_setup(self) -> None:
        self._stored = await self._store.async_load() or {}

    async def async_add_entry(self, entry: ConfigEntry) -> None:
        """A room's entry is being set up. A refused file leaves the room unavailable
        (its entities exist, nothing is sent) until a reload fixes it."""
        key = entry.data[CONF_KEY]
        self.entries[key] = entry
        try:
            room = await self.async_load_room(key)
        except ConfigError as err:
            _LOGGER.error("ambiance: room %s not loaded: %s", key, err)
            return
        self.rooms[key] = RoomController(self.hass, self, room)
        self._listen()

    async def async_start_room(self, key: str) -> None:
        if (ctl := self.rooms.get(key)) is not None:
            await ctl.async_start(self._stored.get(key))

    async def async_remove_entry(self, key: str) -> None:
        """A room's entry is unloaded: stop it and save its mode now."""
        ctl = self.rooms.pop(key, None)
        if ctl is not None:
            ctl.async_stop()
            self._stored[key] = self._mode_of(ctl)
            await self._store.async_save(self._stored)
        self.entries.pop(key, None)
        self.errors.pop(key, None)
        ir.async_delete_issue(self.hass, DOMAIN, f"room_config_{key}")
        self._listen()

    async def async_forget(self, key: str) -> None:
        """A room's entry was deleted: drop its saved mode (its file stays)."""
        if self._stored.pop(key, None) is not None:
            await self._store.async_save(self._stored)

    async def async_reload_room(self, key: str) -> None:
        """Re-read one room's file in place: the mode is kept. A refused file keeps the
        room running on its previous config."""
        try:
            room = await self.async_load_room(key)
        except ConfigError as err:
            raise HomeAssistantError(
                f"{self.entries[key].data[CONF_FILE]} is invalid, keeping the previous config: {err}"
            ) from err
        if (ctl := self.rooms.get(key)) is not None:
            ctl.replace_room(room)
        else:
            ctl = self.rooms[key] = RoomController(self.hass, self, room)
            await ctl.async_start(self._stored.get(key))
            async_dispatcher_send(self.hass, SIGNAL_UPDATE.format(key))
        self._listen()

    async def async_reload(self, keys: Optional[list[str]] = None) -> None:
        """Re-read the rooms' files (all of them by default)."""
        failed = []
        for key in keys or list(self.entries):
            try:
                await self.async_reload_room(key)
            except HomeAssistantError as err:
                failed.append(str(err))
        if failed:
            raise HomeAssistantError("\n".join(failed))
        _LOGGER.info("ambiance: reloaded %d rooms", len(keys or self.entries))

    # -- modes persistence -------------------------------------------------- #

    @staticmethod
    def _mode_of(ctl: RoomController) -> dict:
        return {"mode": ctl.mode, "preset": ctl.preset, "level": ctl.level}

    @callback
    def save_modes(self) -> None:
        def data() -> dict:
            self._stored.update({k: self._mode_of(c) for k, c in self.rooms.items()})
            return self._stored

        self._store.async_delay_save(data, 2)

    # -- listeners ----------------------------------------------------------- #

    def _listen(self) -> None:
        if self._unsub_state:
            self._unsub_state()
        entity_ids = [e for ctl in self.rooms.values() for e in ctl.entity_ids]
        self._by_entity = {e: ctl for ctl in self.rooms.values() for e in ctl.entity_ids}
        self._unsub_state = async_track_state_change_event(
            self.hass, entity_ids, self._on_state
        ) if entity_ids else None

    @callback
    def _on_state(self, event: Event) -> None:
        ctl = self._by_entity.get(event.data["entity_id"])
        if ctl:
            ctl.on_lamp_state(event.data.get("old_state"), event.data.get("new_state"))

    @callback
    def on_call_service(self, event: Event) -> None:
        if event.data.get("domain") != "light":
            return
        service = event.data.get("service")
        if service not in ("turn_on", "turn_off", "toggle"):
            return
        targets = self._targets(event.data.get("service_data") or {})
        touched = {self._by_entity[e] for e in targets if e in self._by_entity}
        for ctl in touched:
            if not ctl.owns_context(event.context):
                ctl.on_foreign_call(service)

    def _targets(self, data: dict) -> set[str]:
        """Light entity ids a service call reaches (entity, device, area, floor and label
        targets), groups expanded."""
        out: set[str] = set()
        ents = data.get(ATTR_ENTITY_ID)
        if ents == "all":
            return set(self.hass.states.async_entity_ids("light"))
        out.update(cv.ensure_list(ents) if ents else [])
        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)
        area_reg = ar.async_get(self.hass)
        device_ids = set(cv.ensure_list(data.get("device_id") or []))
        area_ids = set(cv.ensure_list(data.get("area_id") or []))
        for floor_id in cv.ensure_list(data.get("floor_id") or []):
            area_ids.update(a.id for a in ar.async_entries_for_floor(area_reg, floor_id))
        for label_id in cv.ensure_list(data.get("label_id") or []):
            out.update(e.entity_id for e in er.async_entries_for_label(ent_reg, label_id))
            device_ids.update(d.id for d in dr.async_entries_for_label(dev_reg, label_id))
            area_ids.update(a.id for a in ar.async_entries_for_label(area_reg, label_id))
        for dev_id in device_ids:
            out.update(e.entity_id for e in er.async_entries_for_device(ent_reg, dev_id))
        for area_id in area_ids:
            out.update(e.entity_id for e in er.async_entries_for_area(ent_reg, area_id))
            for dev in dr.async_entries_for_area(dev_reg, area_id):
                out.update(
                    e.entity_id for e in er.async_entries_for_device(ent_reg, dev.id)
                    if e.area_id is None
                )
        # Expand light groups (one level is enough here; HA groups re-call members anyway).
        for ent in list(out):
            st = self.hass.states.get(ent)
            if st is None or st.attributes.get(ATTR_AMBIANCE_ROOM):
                continue  # our own room light: its commands are room actions, not foreign
            if isinstance(st.attributes.get(ATTR_ENTITY_ID), list):
                out.update(st.attributes[ATTR_ENTITY_ID])
        return out

    def act(self, key: str) -> RoomController:
        """The room, with any editor preview dropped: a room action takes over."""
        ctl = self.get(key)
        ctl.preview_cancel()
        return ctl

    def get(self, key: str) -> RoomController:
        ctl = self.rooms.get(key)
        if ctl is None:
            if key in self.errors:
                raise ServiceValidationError(f"Ambiance room {key!r} isn't loaded: {self.errors[key]}")
            raise ServiceValidationError(
                f"Unknown ambiance room {key!r}; known: {', '.join(self.entries) or 'none'}"
            )
        return ctl

    def keys(self, data: dict) -> list[str]:
        """The rooms an action targets.

        `room` keys, plus HA targets: a room entity or device must be Ambiance's;
        an area, floor or label targets the rooms whose entities it holds.
        """
        keys: list[str] = list(data.get("room") or [])
        by_entry = {e.entry_id: k for k, e in self.entries.items()}
        ent_reg = er.async_get(self.hass)

        def room_of(ent: str) -> Optional[str]:
            reg = ent_reg.async_get(ent)
            if reg is None or reg.platform != DOMAIN:
                return None
            return by_entry.get(reg.config_entry_id)

        dev_reg = dr.async_get(self.hass)
        for dev_id in cv.ensure_list(data.get(ATTR_DEVICE_ID) or []):
            dev = dev_reg.async_get(dev_id)
            if dev is None or not any(i[0] == DOMAIN for i in dev.identifiers):
                raise ServiceValidationError(f"device {dev_id} isn't an Ambiance room")
        sel = target_helper.async_extract_referenced_entity_ids(
            self.hass, _Selection(data), expand_group=False)  # a room light lists its lamps like a group
        for ent in sorted(sel.referenced):
            room = room_of(ent)
            if room is None:
                raise ServiceValidationError(f"{ent} isn't an Ambiance room entity")
            keys.append(room)
        keys += [r for r in map(room_of, sorted(sel.indirectly_referenced)) if r]
        keys = list(dict.fromkeys(keys))
        if not keys:
            raise ServiceValidationError("Pick a room: `room`, or a room's device, entity or area")
        return keys

    def one(self, data: dict) -> str:
        """The single room of an action that returns a response."""
        keys = self.keys(data)
        if len(keys) != 1:
            raise ServiceValidationError("This action takes exactly one room")
        return keys[0]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    manager = AmbianceManager(hass)
    hass.data[DOMAIN] = manager
    await manager.async_setup()

    hass.bus.async_listen(EVENT_CALL_SERVICE, manager.on_call_service)
    _register_services(hass, manager)
    websocket.async_register(hass)
    await async_setup_editor(hass)

    await hass.http.async_register_static_paths(
        [StaticPathConfig(STATIC_URL, str(Path(__file__).parent / "www"), False)]
    )
    add_extra_js_url(hass, f"{STATIC_URL}/{CARD_FILE}?v={CARD_VERSION}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    manager: AmbianceManager = hass.data[DOMAIN]
    key = entry.data[CONF_KEY]
    await manager.async_add_entry(entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    if area := entry.data.get(CONF_AREA):  # the area picked in the config flow, once
        dev_reg = dr.async_get(hass)
        devices = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)  # the room's device
        dev = devices[0] if devices else None
        if dev is not None and dev.area_id is None and ar.async_get(hass).async_get_area(area):
            dev_reg.async_update_device(dev.id, area_id=area)
        hass.config_entries.async_update_entry(
            entry, data={k: v for k, v in entry.data.items() if k != CONF_AREA})

    if hass.state is CoreState.running:
        await manager.async_start_room(key)
    else:
        async def _start(_event: Event) -> None:
            await manager.async_start_room(key)

        entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _start))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        await hass.data[DOMAIN].async_remove_entry(entry.data[CONF_KEY])
    return ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if (manager := hass.data.get(DOMAIN)) is not None:
        await manager.async_forget(entry.data[CONF_KEY])


def _register_services(hass: HomeAssistant, m: AmbianceManager) -> None:
    def check_skip(keys: list[str], skip: list[str]) -> None:
        lamps = {e for key in keys for e in m.get(key).entity_ids}
        if unknown := sorted(set(skip) - lamps):
            raise ServiceValidationError(f"skip: not a lamp of the room: {', '.join(unknown)}")

    async def room_on(call: ServiceCall) -> None:
        keys = m.keys(call.data)
        check_skip(keys, call.data["skip"])
        for key in keys:
            ctl = m.act(key)
            preset = call.data.get("preset")
            if preset and preset not in ctl.room.presets:
                raise ServiceValidationError(f"{ctl.key}: no preset {preset!r}")
            await ctl.room_on(call.data.get("transition"), preset, call.data["skip"])

    async def room_off(call: ServiceCall) -> None:
        keys = m.keys(call.data)
        check_skip(keys, call.data["skip"])
        for key in keys:
            await m.act(key).room_off(call.data.get("transition"), call.data["skip"])

    async def room_toggle(call: ServiceCall) -> ServiceResponse:
        now = {}
        for key in m.keys(call.data):
            ctl = m.get(key)
            was_previewing = ctl.previewing
            was_on = ctl.preview_cancel()
            if (was_on if was_previewing else ctl.room_is_on()):
                await ctl.room_off(call.data.get("transition_off"))
                now[key] = "off"
            else:
                await ctl.room_on(call.data.get("transition"))
                now[key] = "on"
        if len(now) == 1:
            key, state = next(iter(now.items()))
            return {"room": key, "now": state}
        return {"rooms": now}

    async def set_preset(call: ServiceCall) -> None:
        for key in m.keys(call.data):
            ctl = m.act(key)
            if call.data["preset"] not in ctl.room.presets:
                raise ServiceValidationError(f"{ctl.key}: no preset {call.data['preset']!r}")
            await ctl.set_preset(call.data["preset"], call.data.get("transition"))

    async def set_auto(call: ServiceCall) -> None:
        for key in m.keys(call.data):
            await m.act(key).resume_auto(turn_on=False)

    async def wake(call: ServiceCall) -> ServiceResponse:
        ctl = m.act(m.one(call.data))
        try:
            w = parse_wake(
                {k: call.data.get(k) for k in ("duration", "start", "order", "ease")},
                ctl.room.lights, "ambiance.wake", base=ctl.room.wake,
            )
        except ConfigError as err:
            raise ServiceValidationError(str(err)) from err
        started = await ctl.start_wake(w.duration, w.start, w.order, w.ease)
        return {"started": started, "mode": ctl.mode}

    async def dim(call: ServiceCall) -> None:
        for key in m.keys(call.data):
            await m.act(key).dim(call.data["step"])

    async def dim_start(call: ServiceCall) -> None:
        for key in m.keys(call.data):
            await m.act(key).dim_start(1 if call.data["direction"] == "up" else -1)

    async def dim_stop(call: ServiceCall) -> None:
        for key in m.keys(call.data):
            m.get(key).dim_stop()

    async def set_level(call: ServiceCall) -> None:
        for key in m.keys(call.data):
            await m.act(key).set_level(call.data["level"])

    async def capture(call: ServiceCall) -> ServiceResponse:
        key = m.one(call.data)
        return {"room": key, "lamps": m.get(key).capture()}

    async def preview(call: ServiceCall) -> None:
        ctl = m.get(m.one(call.data))
        try:
            await ctl.preview(call.data["lights"], call.data["transition"])
        except ConfigError as err:
            raise ServiceValidationError(str(err)) from err

    async def preview_end(call: ServiceCall) -> None:
        await m.get(m.one(call.data)).preview_end(call.data["transition"])

    async def reload(call: ServiceCall) -> None:
        keys = m.keys(call.data) if any(call.data.get(k) for k in _TARGET_KEYS) else None
        await m.async_reload(keys)

    hass.services.async_register(DOMAIN, "room_on", room_on, SCHEMA_ON)
    hass.services.async_register(DOMAIN, "room_off", room_off, SCHEMA_OFF)
    hass.services.async_register(DOMAIN, "room_toggle", room_toggle, SCHEMA_TOGGLE,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "set_preset", set_preset, SCHEMA_PRESET)
    hass.services.async_register(DOMAIN, "set_auto", set_auto, SCHEMA_ROOM)
    hass.services.async_register(DOMAIN, "wake", wake, SCHEMA_WAKE,
                                 supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register(DOMAIN, "capture", capture, SCHEMA_ROOM,
                                 supports_response=SupportsResponse.ONLY)
    # Admin only, like core's reload services: it re-reads the room files.
    async_register_admin_service(hass, DOMAIN, "reload", reload, SCHEMA_ROOM)
    hass.services.async_register(DOMAIN, "preview", preview, SCHEMA_PREVIEW)
    hass.services.async_register(DOMAIN, "preview_end", preview_end, SCHEMA_PREVIEW_END)
    hass.services.async_register(DOMAIN, "dim", dim, SCHEMA_DIM)
    hass.services.async_register(DOMAIN, "dim_start", dim_start, SCHEMA_DIM_START)
    hass.services.async_register(DOMAIN, "dim_stop", dim_stop, SCHEMA_ROOM)
    hass.services.async_register(DOMAIN, "set_level", set_level, SCHEMA_LEVEL)


_TARGET_KEYS = ("room", *cv.TARGET_SERVICE_FIELDS)
