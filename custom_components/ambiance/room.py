"""One room: its mode machine, its update scheduler and its lamp commands."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Collection, Optional

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_EFFECT,
    ATTR_EFFECT_LIST,
    ATTR_RGB_COLOR,
    ATTR_SUPPORTED_COLOR_MODES,
    ATTR_TRANSITION,
    ColorMode,
    LightEntityFeature,
)
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import CALLBACK_TYPE, Context, HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_ON_TRANSITION,
    ON_FROM_OFF_TRANSITION,
    DIM_TRANSITION,
    OFF_MAX_RETRIES,
    OFF_NO_FADE_BRIGHTNESS,
    OFF_RECHECK_S,
    PREVIEW_IDLE_S,
    HOLD_MAX_S,
    HOLD_RATE,
    HOLD_TICK,
    NUDGE_LSTAR,
    MODE_AUTO,
    MODE_MANUAL,
    MODE_OFF,
    MODE_PRESET,
    MODE_WAKE,
    SIGNAL_UPDATE,
)
from .engine import (
    Ease,
    Room,
    Target,
    LEVEL_SCALE,
    discrete,
    kelvin_to_rgb,
    lookahead,
    lstar_to_pct,
    next_step,
    parse_target,
    pct_to_lstar,
    significant,
)

if TYPE_CHECKING:
    from . import AmbianceManager

_LOGGER = logging.getLogger(__name__)

_COLOR_MODES = {ColorMode.RGB, ColorMode.RGBW, ColorMode.RGBWW, ColorMode.HS, ColorMode.XY}


class RoomController:
    """Drives the lamps of one room."""

    def __init__(self, hass: HomeAssistant, manager: "AmbianceManager", room: Room) -> None:
        self.hass = hass
        self.manager = manager
        self.room = room
        self.mode: str = MODE_OFF
        self.preset: Optional[str] = None
        self.wake: Optional[dict] = None  # began, minutes, start, order, ease
        self._last_sent: dict[str, Target] = {}
        self._unsub_timer: Optional[CALLBACK_TYPE] = None
        self._our_contexts: deque[str] = deque(maxlen=300)
        # Parent of every context we send with, so that an automation can tell the lamp
        # changes we caused (`context.parent_id` set) from a press at the switch (none).
        self._parent_ctx_id = Context().id
        self._warned: set[str] = set()
        self._awaiting_report = False
        self.level: float = 0.0  # dimmer ladder position (auto only)
        # Manual / preset: how far the dimmer (or the room light's slider) moved the
        # lamps, in the same rungs as `level`, so the slider keeps showing it.
        self.nudge: float = 0.0
        self._hold_task: Optional[asyncio.Task] = None
        self._off_retries: dict[str, int] = {}  # lamp -> turn_off resends (see _check_off)
        # Editor preview: lamps show what the editor sends; the real mode is kept
        # (never saved) and restored at the end. See preview() / preview_end().
        self.previewing = False
        self._pv_snapshot: dict[str, Target] = {}
        self._pv_last: dict[str, Target] = {}
        self._pv_unsub: Optional[CALLBACK_TYPE] = None
        self._pv_was_on = False
        # Set when a reload drops this room: nothing may send or arm a timer after that.
        self._stopped = False

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #

    @property
    def key(self) -> str:
        return self.room.key

    @property
    def entity_ids(self) -> list[str]:
        return list(self.room.lights.values())

    def owns_context(self, ctx: Optional[Context]) -> bool:
        if ctx is None:
            return False
        return ctx.id in self._our_contexts or (
            ctx.parent_id is not None and ctx.parent_id in self._our_contexts
        )

    def _states(self) -> list[Optional[State]]:
        return [self.hass.states.get(e) for e in self.entity_ids]

    def room_is_on(self) -> bool:
        return any(s is not None and s.state == STATE_ON for s in self._states())

    def room_is_off(self) -> bool:
        """No lamp on and at least one reporting off (unavailable doesn't count)."""
        states = self._states()
        return not any(s is not None and s.state == STATE_ON for s in states) and any(
            s is not None and s.state == STATE_OFF for s in states
        )

    def _now(self) -> datetime:
        return dt_util.now()

    def _set_mode(self, mode: str, preset: Optional[str] = None) -> None:
        changed = (mode, preset) != (self.mode, self.preset)
        if mode != self.mode:
            if mode == MODE_MANUAL and self.mode == MODE_AUTO:
                self.nudge = self.level  # the lamps stay where the dimmer put them
            elif not (mode == MODE_MANUAL and self.mode == MODE_PRESET):
                self.nudge = 0.0
        elif mode == MODE_PRESET and changed:
            self.nudge = 0.0  # another preset
        self.mode, self.preset = mode, preset
        if mode != MODE_WAKE:
            self.wake = None
        if mode != MODE_AUTO:
            self._stop_hold()
            if self.level:
                self.level = 0.0
                changed = True
        if mode not in (MODE_AUTO, MODE_WAKE):
            self._cancel_timer()
        if changed:
            _LOGGER.debug("%s: mode %s%s", self.key, mode, f" ({preset})" if preset else "")
            self.manager.save_modes()
        self.notify()

    @callback
    def notify(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATE.format(self.key))

    def _cancel_timer(self) -> None:
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None

    def _arm_timer(self, when: datetime) -> None:
        """(Re)arm the scheduler. Cancels first: a tick and a level change can both
        get here after an await, and two live handles would mean two tick chains."""
        self._cancel_timer()
        if self._stopped:
            return
        self._unsub_timer = async_track_point_in_time(self.hass, self._on_timer, when)

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    def _all_reported(self) -> bool:
        return all(s is not None and s.state in (STATE_ON, STATE_OFF) for s in self._states())

    async def async_start(self, stored: Optional[dict]) -> None:
        """Pick up after a restart or reload.

        Right after an HA restart, Z2M lamps can sit in `unknown` for minutes.
        A room with no lamp `on` but some lamps not reported yet keeps its
        stored mode and waits (no command sent) until a lamp reports: `on`
        resumes it, all reported `off` makes it off.
        """
        self._awaiting_report = False
        if not self.room_is_on():
            stored_mode = (stored or {}).get("mode", MODE_OFF)
            if self._all_reported() or stored_mode == MODE_OFF:
                self._set_mode(MODE_OFF)
                return
            self._awaiting_report = True
            self.mode = MODE_PRESET if stored_mode == MODE_PRESET else stored_mode
            self.preset = (stored or {}).get("preset") if self.mode == MODE_PRESET else None
            if self.mode == MODE_WAKE:
                self.mode = MODE_AUTO
            self.notify()
            return
        mode = (stored or {}).get("mode", MODE_MANUAL)
        preset = (stored or {}).get("preset")
        if mode == MODE_WAKE:
            mode = MODE_AUTO
        if mode == MODE_PRESET and preset not in self.room.presets:
            mode, preset = MODE_MANUAL, None
        if mode == MODE_OFF:  # lamps are on but we thought off: someone else did it
            mode = MODE_MANUAL
        self._set_mode(mode, preset if mode == MODE_PRESET else None)
        if mode == MODE_AUTO:
            self.level = float((stored or {}).get("level") or 0.0)
            self._last_sent = {}
            await self._tick(initial_transition=DEFAULT_ON_TRANSITION)

    def async_stop(self) -> None:
        """The room was removed by a reload: stop everything this controller runs."""
        self._stopped = True
        self._cancel_timer()
        self._stop_hold()
        self._clear_preview()

    def replace_room(self, room: Room) -> None:
        """Config reload: keep the mode, re-evaluate."""
        self.room = room
        if self.mode == MODE_PRESET and self.preset not in room.presets:
            self._set_mode(MODE_MANUAL)
        self._last_sent = {}
        if self.mode in (MODE_AUTO, MODE_WAKE):
            self.hass.async_create_task(self._tick(initial_transition=DEFAULT_ON_TRANSITION))
        self.notify()

    # ------------------------------------------------------------------ #
    # Actions
    # ------------------------------------------------------------------ #

    async def room_on(self, transition: Optional[float] = None, preset: Optional[str] = None,
                      skip: Collection[str] = ()) -> None:
        """Turn the room on: auto (or a preset), whatever the current mode.

        `skip`: lamps (entity ids) that get no command now. A wall relay that is also a
        lamp of the room must not be sent back the state it was just switched to: over
        a slow network that command can land after the next press, undo it, and look
        like a press itself.
        """
        if preset:
            await self.set_preset(preset, transition, skip)
            return
        was_off = self.mode == MODE_OFF
        self._set_mode(MODE_AUTO)
        self.level = 0.0
        self._stop_hold()
        self._last_sent = {}
        if transition is None:
            transition = ON_FROM_OFF_TRANSITION if was_off else DEFAULT_ON_TRANSITION
        await self._tick(initial_transition=transition, skip=skip)

    async def room_off(self, transition: Optional[float] = None,
                       skip: Collection[str] = ()) -> None:
        """Turn the room off (`skip`: see room_on)."""
        self._set_mode(MODE_OFF)
        lamps = [e for e in self.entity_ids if e not in skip]
        data = {ATTR_ENTITY_ID: lamps}
        if transition:
            data[ATTR_TRANSITION] = transition
        self._last_sent = {}
        if not lamps:
            return
        if not self.room.enabled:
            _LOGGER.info("%s (dry run): would turn off %s", self.key, lamps)
            return
        await self.hass.services.async_call(
            "light", "turn_off", data, blocking=False, context=self._context()
        )

    async def set_preset(self, name: str, transition: Optional[float] = None,
                         skip: Collection[str] = ()) -> None:
        if name not in self.room.presets:
            raise ValueError(f"{self.key}: no preset {name!r}")
        was_off = self.mode == MODE_OFF
        self._set_mode(MODE_PRESET, name)
        self._last_sent = {}
        if transition is None:
            transition = ON_FROM_OFF_TRANSITION if was_off else DEFAULT_ON_TRANSITION
        await self._send(
            self.room.presets[name],
            transition,
            force=True,
            skip=skip,
        )

    async def resume_auto(self, turn_on: bool) -> None:
        """Dashboard "Auto": resume when on; turn on only if asked to."""
        if self.room_is_on() or turn_on:
            await self.room_on()

    def set_manual(self) -> None:
        if self.mode != MODE_OFF:
            self._set_mode(MODE_MANUAL)

    async def start_wake(self, minutes: Optional[float], start: Optional[dict],
                         order: Optional[list], ease: Optional[Ease]) -> bool:
        if self.room_is_on():
            _LOGGER.info("%s: wake skipped, the room is already on (%s)", self.key, self.mode)
            return False
        w = self.room.wake
        self.wake = {
            "began": self._now(),
            "minutes": w.duration if minutes is None else minutes,
            "start": w.start if start is None else start,
            "order": w.order if order is None else order,
            "ease": w.ease if ease is None else ease,
        }
        self._set_mode(MODE_WAKE)  # keeps self.wake (cleared only for other modes)
        self._last_sent = {}
        await self._tick(initial_transition=1.0)
        return True

    def capture(self) -> dict:
        """Current lamp states as ambiance targets."""
        out = {}
        for lamp, ent in self.room.lights.items():
            st = self.hass.states.get(ent)
            if st is None or st.state != STATE_ON:
                out[lamp] = "off"
                continue
            bri = st.attributes.get(ATTR_BRIGHTNESS)
            if bri is None:
                out[lamp] = "on"
                continue
            t: dict = {"b": round(bri / 2.55)}
            mode = st.attributes.get("color_mode")
            if st.attributes.get(ATTR_EFFECT):
                t["effect"] = st.attributes[ATTR_EFFECT]
            elif mode == ColorMode.COLOR_TEMP and st.attributes.get(ATTR_COLOR_TEMP_KELVIN):
                t["k"] = int(st.attributes[ATTR_COLOR_TEMP_KELVIN])
            elif mode in _COLOR_MODES and st.attributes.get(ATTR_RGB_COLOR):
                t["rgb"] = list(st.attributes[ATTR_RGB_COLOR])
            out[lamp] = t
        return out

    # ------------------------------------------------------------------ #
    # External events
    # ------------------------------------------------------------------ #

    @callback
    def on_foreign_call(self, service: str) -> None:
        """Someone else called light.<service> on one of our lamps."""
        if self.previewing:
            return
        if self.mode in (MODE_AUTO, MODE_WAKE, MODE_PRESET):
            self._set_mode(MODE_MANUAL)
        elif self.mode == MODE_OFF and service in ("turn_on", "toggle"):
            self._set_mode(MODE_MANUAL)

    @callback
    def on_lamp_state(self, old: Optional[State], new: Optional[State]) -> None:
        if new is None:
            return
        if self.previewing:
            # Lamps follow the editor: their changes say nothing about the mode.
            self.notify()
            return
        if (
            new.state == STATE_ON
            and self.mode in (MODE_AUTO, MODE_WAKE, MODE_PRESET)
            and self.owns_context(new.context)
        ):
            lamp = self._lamp_of(new.entity_id)
            last = self._last_sent.get(lamp)
            if last is not None and not last.on:
                # We turned it off and it reports `on` in the reply to our own
                # command (a stale mid-fade report): check again shortly.
                self.hass.async_create_task(self._check_off(lamp))
        if getattr(self, "_awaiting_report", False) and new.state in (STATE_ON, STATE_OFF):
            # First reports after a restart (see async_start).
            if new.state == STATE_ON:
                self._awaiting_report = False
                stored = {"mode": self.mode, "preset": self.preset}
                self.mode = MODE_OFF  # let async_start re-run with a lamp on
                self.hass.async_create_task(self.async_start(stored))
            elif self._all_reported():
                self._awaiting_report = False
                self._set_mode(MODE_OFF)
            return
        if (
            new.state in (STATE_ON, STATE_OFF)
            and (old is None or old.state not in (STATE_ON, STATE_OFF))
            and self.mode in (MODE_AUTO, MODE_WAKE, MODE_PRESET)
        ):
            # Back online (power restored, Z2M restart...): give it its target now.
            lamp = next((k for k, e in self.room.lights.items() if e == new.entity_id), None)
            if lamp is not None:
                self._last_sent.pop(lamp, None)
                if self.mode == MODE_PRESET and self.preset in self.room.presets:
                    target = {lamp: self.room.presets[self.preset][lamp]}
                    self.hass.async_create_task(self._send(target, DEFAULT_ON_TRANSITION))
                else:
                    self.hass.async_create_task(self._tick())
            return
        # Only a real on -> off change can turn the room off: Govee lamps send
        # attribute-only updates while off, and one landing right after room_on
        # (before any lamp reports on) must not flip the room to off.
        if (
            new.state == STATE_OFF
            and old is not None
            and old.state == STATE_ON
            and self.room_is_off()
        ):
            if self.mode != MODE_OFF:
                self._set_mode(MODE_OFF)
                self._last_sent = {}
            return
        if (
            new.state == STATE_ON
            and self.mode == MODE_OFF
            and old is not None
            and old.state == STATE_OFF  # a real off -> on, not unknown -> on
            and not self.owns_context(new.context)
        ):
            # A lamp came on without a service call we saw (physical button...).
            self._set_mode(MODE_MANUAL)
        self.notify()

    # ------------------------------------------------------------------ #
    # Scheduler
    # ------------------------------------------------------------------ #

    def _state_fn(self):
        sun = self.manager.sun
        if self.mode == MODE_WAKE and self.wake:
            w = self.wake
            return lambda t: self.room.wake_state(
                w["began"], w["minutes"], t, sun, w["start"], w["order"], w["ease"]
            )
        return lambda t: self.room.state_at(t, sun, self.level)

    # ------------------------------------------------------------------ #
    # Dimmer (ladders over auto)
    # ------------------------------------------------------------------ #

    def level_label(self) -> str:
        if self.mode != MODE_AUTO or not self.level:
            return ""
        return self.room.level_label(self._now(), self.manager.sun, self.level)

    def _clamp_level(self, level: float) -> float:
        lo, hi = self.room.level_bounds(self._now(), self.manager.sun)
        return max(lo, min(hi, round(level, 3)))

    async def _apply_level(self, transition: float) -> None:
        """Show the current level now, then let the scheduler carry on."""
        self._cancel_timer()
        now = self._now()
        await self._send(self._state_fn()(now), transition)
        self._arm_timer(dt_util.as_utc(now) + timedelta(seconds=transition + 1))
        self.manager.save_modes()
        self.notify()

    async def dim(self, step: float) -> None:
        """One dimmer press: move `step` rungs (auto), or nudge lamps (manual)."""
        if self.mode == MODE_OFF:
            if step <= 0:
                return
            # Up from off: come on at the bottom of the ladder, then climb.
            self._set_mode(MODE_AUTO)
            self._last_sent = {}
            self.level = self._clamp_level(-1000)
            await self._tick(initial_transition=0.5)
            return
        if self.mode == MODE_WAKE:
            self._set_mode(MODE_AUTO)
        if self.mode == MODE_AUTO:
            new = self._clamp_level(self.level + step)
            if new != self.level:
                self.level = new
                await self._apply_level(DIM_TRANSITION)
            return
        await self._nudge(step)

    async def _nudge(self, step: float) -> None:
        """Manual or preset: shift every lit dimmable lamp by the same perceived amount."""
        await self._shift_lstar(NUDGE_LSTAR * step / 0.5)
        lo, hi = LEVEL_SCALE
        self.nudge = max(lo, min(hi, round(self.nudge + step, 3)))
        self.notify()

    async def _shift_lstar(self, delta: float) -> None:
        """Move every lit dimmable lamp by `delta` L* (preset becomes manual)."""
        if self.mode == MODE_PRESET:
            self._set_mode(MODE_MANUAL)
        for ent in self.entity_ids:
            st = self.hass.states.get(ent)
            bri = st.attributes.get(ATTR_BRIGHTNESS) if st and st.state == STATE_ON else None
            if bri is None:
                continue
            pct = lstar_to_pct(pct_to_lstar(bri / 2.55) + delta)
            data = {ATTR_ENTITY_ID: ent, ATTR_BRIGHTNESS: max(1, min(255, round(pct * 2.55)))}
            if (st.attributes.get(ATTR_SUPPORTED_FEATURES, 0) or 0) & LightEntityFeature.TRANSITION:
                data[ATTR_TRANSITION] = DIM_TRANSITION
            if self.room.enabled:
                await self.hass.services.async_call(
                    "light", "turn_on", data, blocking=False, context=self._context()
                )

    # ------------------------------------------------------------------ #
    # The room as one light (light.<room>)
    # ------------------------------------------------------------------ #

    def display_level(self) -> Optional[float]:
        """The dimmer level the room light's slider shows (None when off).

        Auto: the ladder level. Manual / preset: how far the dimmer moved the lamps.
        Wake: 0.
        """
        if self.mode == MODE_OFF and not self.room_is_on():
            return None
        if self.mode == MODE_AUTO:
            return self.level
        if self.mode in (MODE_MANUAL, MODE_PRESET):
            return self.nudge
        return 0.0

    def dimmer_text(self) -> str:
        """One line for the dashboard: what the room is doing, plus the dimmer offset.

        "Evening", "Evening → Night" (ramping), "Bright · +1", "Reading · −0.5",
        "Manual", "Wake", "Off".
        """
        def signed(x: float) -> str:
            return f"{x:+g}".replace("-", "−")

        if self.mode == MODE_OFF and not self.room_is_on():
            return "Off"
        if self.mode == MODE_WAKE:
            return "Wake"
        if self.mode == MODE_AUTO:
            if self.level:
                return f"{self.level_label() or 'Auto'} · {signed(self.level)}"
            try:
                ph = self.room.phase(self._now(), self.manager.sun)
            except Exception:  # noqa: BLE001
                return "Auto"
            kf, nxt = ph.get("keyframe") or "Auto", ph.get("next_keyframe")
            return f"{kf} → {nxt}" if ph.get("ramping") and nxt and nxt != kf else kf
        base = (self.preset or "Preset") if self.mode == MODE_PRESET else "Manual"
        return f"{base} · {signed(self.nudge)}" if self.nudge else base

    async def set_slider_level(self, level: float, transition: Optional[float] = None) -> None:
        """The room light's slider: go to dimmer `level`, as if pressing the dimmer.

        Auto: set the ladder level (clamped to what the ladder reaches now). Off: come
        on in auto at that level. Wake: leave it for auto. Manual / preset: shift the
        lit lamps by the difference, like dimmer presses do.
        """
        if self.mode == MODE_OFF:
            self._set_mode(MODE_AUTO)
            self._stop_hold()
            self._last_sent = {}
            self.level = self._clamp_level(level)
            await self._tick(initial_transition=ON_FROM_OFF_TRANSITION if transition is None else transition)
            return
        if self.mode == MODE_WAKE:
            self._set_mode(MODE_AUTO)
        if self.mode == MODE_AUTO:
            new = self._clamp_level(level)
            if new != self.level:
                self.level = new
                await self._apply_level(DIM_TRANSITION if transition is None else transition)
            else:
                self.notify()  # the slider snaps back to the reachable level
            return
        lo, hi = LEVEL_SCALE
        await self._nudge(max(lo, min(hi, level)) - self.nudge)

    async def set_colour(self, rgb: tuple[int, int, int], transition: Optional[float] = None) -> None:
        """The room light's colour picker: lit colour lamps take `rgb`; the room goes manual."""
        if self.mode == MODE_OFF and not self.room_is_on():
            await self.room_on(transition)
            return
        self._stop_hold()
        if self.mode != MODE_MANUAL:
            self._set_mode(MODE_MANUAL)
        ents = []
        for ent in self.entity_ids:
            st = self.hass.states.get(ent)
            if st is None or st.state != STATE_ON:
                continue
            if set(st.attributes.get(ATTR_SUPPORTED_COLOR_MODES) or []) & _COLOR_MODES:
                ents.append(ent)
        if not ents or not self.room.enabled:
            return
        data = {ATTR_ENTITY_ID: ents, ATTR_RGB_COLOR: list(rgb)}
        if transition is not None:
            data[ATTR_TRANSITION] = transition
        await self.hass.services.async_call(
            "light", "turn_on", data, blocking=False, context=self._context()
        )

    async def set_level(self, level: float) -> None:
        if self.mode == MODE_AUTO:
            self.level = self._clamp_level(level)
            await self._apply_level(DIM_TRANSITION)

    async def dim_start(self, direction: int) -> None:
        """Hold: climb continuously (about one rung per 2 s) until dim_stop."""
        self._stop_hold()
        if self.mode != MODE_AUTO:
            await self.dim(0.5 * direction)
            if self.mode != MODE_AUTO:
                return
        self._hold_task = self.hass.async_create_task(self._hold(direction))

    async def _hold(self, direction: int) -> None:
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            while loop.time() - started < HOLD_MAX_S and self.mode == MODE_AUTO:
                new = self._clamp_level(self.level + direction * HOLD_RATE * HOLD_TICK)
                if new == self.level:
                    break  # top or bottom of the ladder
                self.level = new
                await self._apply_level(HOLD_TICK)
                await asyncio.sleep(HOLD_TICK)
        except asyncio.CancelledError:
            pass

    def _stop_hold(self) -> None:
        if self._hold_task and not self._hold_task.done():
            self._hold_task.cancel()
        self._hold_task = None

    def dim_stop(self) -> None:
        self._stop_hold()
        self.manager.save_modes()
        self.notify()

    def wake_end(self) -> Optional[datetime]:
        if self.mode != MODE_WAKE or not self.wake:
            return None
        # In UTC: a wall-clock sum would be off by an hour across a DST change.
        end = dt_util.as_utc(self.wake["began"]) + timedelta(minutes=self.wake["minutes"])
        return dt_util.as_local(end)

    async def _tick(self, initial_transition: Optional[float] = None,
                    skip: Collection[str] = ()) -> None:
        self._cancel_timer()
        if self._stopped or self.mode not in (MODE_AUTO, MODE_WAKE) or self.previewing:
            return
        now = self._now()
        end = self.wake_end()
        if end is not None and now >= end:
            self._set_mode(MODE_AUTO)
            end = None
        fn = self._state_fn()
        try:
            if initial_transition is not None:
                await self._send(fn(now), initial_transition, force=True, skip=skip)
                now = self._now()
            cur = fn(now)
            # On/off and effect changes are never sent ahead (see `lookahead`):
            # send the ones due now, without a fade.
            due = {lamp: tg for lamp, tg in cur.items() if discrete(self._last_sent.get(lamp), tg)}
            if due:
                await self._send(due, 0)
            nxt = next_step(fn, now, horizon=end)
            await self._send(lookahead(cur, fn(nxt)),
                             (dt_util.as_utc(nxt) - dt_util.as_utc(now)).total_seconds())
        except Exception:  # noqa: BLE001 - keep the scheduler alive
            _LOGGER.exception("%s: update failed", self.key)
            nxt = dt_util.as_utc(now) + timedelta(minutes=1)
        self._arm_timer(nxt)
        self.notify()

    async def _on_timer(self, _now: datetime) -> None:
        self._unsub_timer = None
        await self._tick()

    # ------------------------------------------------------------------ #
    # Editor preview
    # ------------------------------------------------------------------ #

    def _target_of(self, st: Optional[State]) -> Target:
        """A lamp's live state as a Target (for restoring after a preview)."""
        if st is None or st.state != STATE_ON:
            return Target(False)
        bri = st.attributes.get(ATTR_BRIGHTNESS)
        b = None if bri is None else bri / 2.55
        if st.attributes.get(ATTR_EFFECT):
            return Target(True, b, effect=st.attributes[ATTR_EFFECT])
        mode = st.attributes.get("color_mode")
        if mode == ColorMode.COLOR_TEMP and st.attributes.get(ATTR_COLOR_TEMP_KELVIN):
            return Target(True, b, k=float(st.attributes[ATTR_COLOR_TEMP_KELVIN]))
        if mode in _COLOR_MODES and st.attributes.get(ATTR_RGB_COLOR):
            return Target(True, b, rgb=tuple(float(c) for c in st.attributes[ATTR_RGB_COLOR]))
        return Target(True, b)

    def _lamp_of(self, ent: str) -> str:
        return next((k for k, e in self.room.lights.items() if e == ent), ent)

    async def preview(self, lights: dict[str, object], transition: float) -> None:
        """Show editor-computed targets ({entity_id: target}) on the lamps.

        Sent even in test mode (`enabled: false`): it's an explicit request.
        The scheduler and manual detection are suspended until preview_end(),
        another room action, or PREVIEW_IDLE_S without a preview update.
        """
        targets = {ent: parse_target(raw, f"preview {ent}") for ent, raw in lights.items()}
        if not self.previewing:
            self.previewing = True
            self._pv_was_on = self.room_is_on()
            self._pv_last = {}
            self._pv_snapshot = {}
            self._stop_hold()
            self._cancel_timer()
            _LOGGER.info("%s: editor preview started (mode %s kept)", self.key, self.mode)
        for ent in list(targets) + self.entity_ids:
            if ent not in self._pv_snapshot:
                self._pv_snapshot[ent] = self._target_of(self.hass.states.get(ent))
        self._arm_preview_timeout()
        for ent, tg in targets.items():
            await self._send_entity(ent, tg, transition, self._pv_last)
        self.notify()

    def _arm_preview_timeout(self) -> None:
        if self._pv_unsub:
            self._pv_unsub()
            self._pv_unsub = None
        if self._stopped:
            return

        async def _expired(_now: datetime) -> None:
            self._pv_unsub = None
            _LOGGER.info("%s: editor preview idle for %ss, ending it", self.key, PREVIEW_IDLE_S)
            await self.preview_end()

        self._pv_unsub = async_track_point_in_time(
            self.hass, _expired, dt_util.utcnow() + timedelta(seconds=PREVIEW_IDLE_S)
        )

    def _clear_preview(self) -> None:
        if self._pv_unsub:
            self._pv_unsub()
            self._pv_unsub = None
        self.previewing = False
        self._pv_last = {}

    def preview_cancel(self) -> bool:
        """Drop the preview without restoring (a room action takes over).

        Returns whether the room was on before the preview.
        """
        was_on = self._pv_was_on
        if self.previewing:
            self._clear_preview()
            self._pv_snapshot = {}
            self._last_sent = {}
            _LOGGER.info("%s: editor preview ended by a room action", self.key)
        return was_on

    async def preview_end(self, transition: float = 1.0) -> None:
        """Put the lamps back as the real mode wants them."""
        if not self.previewing:
            return
        snap, self._pv_snapshot = self._pv_snapshot, {}
        self._clear_preview()
        self._last_sent = {}
        _LOGGER.info("%s: editor preview ended, back to %s", self.key, self.mode)
        room_ents = set(self.entity_ids)
        restore = {e: t for e, t in snap.items() if e not in room_ents}
        if self.mode in (MODE_OFF, MODE_MANUAL):
            restore = snap
        for ent, tg in restore.items():
            await self._send_entity(ent, tg, transition, {}, enabled_only=True)
        if self.mode in (MODE_AUTO, MODE_WAKE):
            await self._tick(initial_transition=transition)
        elif self.mode == MODE_PRESET and self.preset in self.room.presets:
            await self._send(self.room.presets[self.preset], transition, force=True)
        self.notify()

    async def _check_off(self, lamp: str) -> None:
        await asyncio.sleep(OFF_RECHECK_S)
        if self._stopped:
            return
        last = self._last_sent.get(lamp)
        st = self.hass.states.get(self.room.lights.get(lamp, ""))
        if (
            self.previewing
            or self.mode not in (MODE_AUTO, MODE_WAKE, MODE_PRESET)
            or last is None or last.on
            or st is None or st.state != STATE_ON
        ):
            return
        n = self._off_retries.get(lamp, 0)
        if n >= OFF_MAX_RETRIES:
            return
        self._off_retries[lamp] = n + 1
        _LOGGER.info("%s.%s: still on after turn_off, sending it again", self.key, lamp)
        if self.room.enabled:
            await self.hass.services.async_call(
                "light", "turn_off", {ATTR_ENTITY_ID: st.entity_id},
                blocking=False, context=self._context(),
            )

    async def _send_entity(self, ent: str, tg: Target, transition: float,
                           last: dict[str, Target], enabled_only: bool = False) -> None:
        if self._stopped:
            return
        if not significant(last.get(ent), tg):
            return
        st = self.hass.states.get(ent)
        if st is None or st.state == STATE_UNAVAILABLE:
            return
        prev = last.get(ent)
        service, data = self._command(self._lamp_of(ent), ent, st, tg, transition, prev)
        last[ent] = tg
        if service is None:
            return
        if enabled_only and not self.room.enabled and ent in self.entity_ids:
            return
        await self.hass.services.async_call(
            "light", service, data, blocking=False, context=self._context()
        )

    # ------------------------------------------------------------------ #
    # Commands
    # ------------------------------------------------------------------ #

    def _context(self) -> Context:
        ctx = Context(parent_id=self._parent_ctx_id)
        self._our_contexts.append(ctx.id)
        return ctx

    async def _send(self, targets: dict[str, Target], transition: float, force: bool = False,
                    skip: Collection[str] = ()) -> None:
        if self._stopped:
            return
        for lamp, tg in targets.items():
            if not force and not significant(self._last_sent.get(lamp), tg):
                continue
            ent = self.room.lights[lamp]
            if ent in skip:
                self._last_sent[lamp] = tg  # taken as done: commanded again when it changes
                continue
            st = self.hass.states.get(ent)
            if st is None or st.state == STATE_UNAVAILABLE:
                continue  # unreachable: retried when it comes back online
            # `unknown` (e.g. a Z2M lamp that hasn't reported since HA started)
            # still gets the command: waiting for a report could wait forever.
            prev = self._last_sent.get(lamp)
            if tg.on:
                self._off_retries.pop(lamp, None)
            service, data = self._command(lamp, ent, st, tg, transition, prev)
            if service is None:
                self._last_sent[lamp] = tg
                continue
            self._last_sent[lamp] = tg
            if not self.room.enabled:
                _LOGGER.debug("%s (dry run): light.%s %s", self.key, service, data)
                continue
            await self.hass.services.async_call(
                "light", service, data, blocking=False, context=self._context()
            )

    def _command(self, lamp: str, ent: str, st: State, tg: Target, transition: float,
                 prev: Optional[Target] = None):
        feats = st.attributes.get(ATTR_SUPPORTED_FEATURES, 0) or 0
        can_fade = bool(feats & LightEntityFeature.TRANSITION)
        data: dict = {ATTR_ENTITY_ID: ent}
        if can_fade and transition > 0:
            data[ATTR_TRANSITION] = round(transition, 1)
        if not tg.on:
            if st.state == STATE_OFF:
                return None, None
            # A lamp already near zero (end of a ramp) gains nothing from a fade,
            # and some bulbs (e.g. Innr RB 287 C) report a stale `on` mid-fade.
            if (st.attributes.get(ATTR_BRIGHTNESS) or 255) <= OFF_NO_FADE_BRIGHTNESS:
                data.pop(ATTR_TRANSITION, None)
            return "turn_off", data
        if tg.b is not None:
            data[ATTR_BRIGHTNESS] = max(1, min(255, round(tg.b * 2.55)))
        if tg.effect is not None:
            effects = st.attributes.get(ATTR_EFFECT_LIST) or []
            if tg.effect not in effects:
                if f"fx:{lamp}" not in self._warned:
                    self._warned.add(f"fx:{lamp}")
                    _LOGGER.warning("%s.%s: %s has no effect %r; brightness only",
                                    self.key, lamp, ent, tg.effect)
                return "turn_on", data
            # Re-sending an effect restarts its animation: send it only when it
            # changes, otherwise only the brightness moves.
            if (
                st.state != STATE_ON
                or st.attributes.get(ATTR_EFFECT) != tg.effect
                or prev is None
                or prev.effect != tg.effect
            ):
                data[ATTR_EFFECT] = tg.effect
            return "turn_on", data
        modes = set(st.attributes.get(ATTR_SUPPORTED_COLOR_MODES) or [])
        has_ct = ColorMode.COLOR_TEMP in modes
        has_col = bool(modes & _COLOR_MODES)
        if tg.k is not None:
            if has_ct:
                lo = st.attributes.get("min_color_temp_kelvin") or 1000
                hi = st.attributes.get("max_color_temp_kelvin") or 10000
                data[ATTR_COLOR_TEMP_KELVIN] = int(max(lo, min(hi, tg.k)))
            elif has_col:
                data[ATTR_RGB_COLOR] = [round(c) for c in kelvin_to_rgb(tg.k)]
        elif tg.rgb is not None:
            if has_col:
                data[ATTR_RGB_COLOR] = [round(c) for c in tg.rgb]
            elif lamp not in self._warned:
                self._warned.add(lamp)
                _LOGGER.warning("%s.%s: %s can't show colours; colour ignored", self.key, lamp, ent)
        return "turn_on", data
