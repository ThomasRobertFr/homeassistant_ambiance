"""Integration tests inside a real Home Assistant (config entries, entities, actions).

They need pytest-homeassistant-custom-component, and are skipped without it:
    uv run -p 3.14 --no-project --with pytest-homeassistant-custom-component \
        --with home-assistant-frontend --with ruamel.yaml --with pyyaml pytest -p no:cacheprovider -p pytest_homeassistant_custom_component \
        -o asyncio_mode=auto tests/ambiance -q
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

# The plugin's own testing config ships a `custom_components` package that shadows
# ours: add this repository's folder to it so Home Assistant finds ambiance.
import sys  # noqa: E402

_ROOT = Path(__file__).resolve().parents[2]
try:
    import custom_components  # noqa: E402
except ImportError:
    sys.path.insert(0, str(_ROOT))
    import custom_components  # noqa: E402

_CC = str(_ROOT / "custom_components")
if _CC not in list(custom_components.__path__):
    custom_components.__path__.append(_CC)

from homeassistant import config_entries  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from homeassistant.helpers import device_registry as dr  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from homeassistant.helpers import issue_registry as ir  # noqa: E402
from homeassistant.const import EVENT_CALL_SERVICE  # noqa: E402
from pytest_homeassistant_custom_component.common import async_capture_events  # noqa: E402

DOMAIN = "ambiance"

ROOM = """\
# A comment the editor keeps
lights:
  ceiling: light.ceiling
  bedside: light.bedside
timeline:
  - {at: "07:00", name: Day, ceiling: {b: 100}, bedside: {b: 100, k: 3000}}
  - {at: "20:00", name: Evening, ceiling: off, bedside: {b: 40, k: 2200}}
presets:
  Reading: {bedside: {b: 100, k: 3500}}
"""


@pytest.fixture(autouse=True)
def _custom(enable_custom_integrations, hass: HomeAssistant, tmp_path):
    hass.config.config_dir = str(tmp_path)  # room files go to a fresh folder per test
    yield


@pytest.fixture
def lamps(hass: HomeAssistant):
    hass.states.async_set("light.ceiling", "off",
                          {"supported_color_modes": ["brightness"], "friendly_name": "Ceiling"})
    hass.states.async_set("light.bedside", "off",
                          {"supported_color_modes": ["color_temp"], "friendly_name": "Bedside lamp",
                           "min_color_temp_kelvin": 2000, "max_color_temp_kelvin": 6500})
    hass.states.async_set("light.plug", "off",
                          {"supported_color_modes": ["onoff"], "friendly_name": "Plug"})
    # Every light action the rooms send (the real `light` integration answers them).
    return async_capture_events(hass, EVENT_CALL_SERVICE)


def _device(hass: HomeAssistant, key: str):
    """The room's device (the only device of its config entry)."""
    entry = next(e for e in hass.config_entries.async_entries(DOMAIN) if e.data["key"] == key)
    (dev,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert (DOMAIN, key) in dev.identifiers
    return dev


def _write(hass: HomeAssistant, rel: str, text: str) -> Path:
    path = Path(hass.config.path(rel))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


async def _flow(hass: HomeAssistant, **data):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    return await hass.config_entries.flow.async_configure(result["flow_id"], data)


async def _add(hass: HomeAssistant, **data):
    result = await _flow(hass, **data)
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    return result["result"]


# --- config flow ---------------------------------------------------------- #

async def test_new_room_gets_a_starter_file_and_a_device(hass, lamps):
    entry = await _add(hass, name="Living Room", lights=["light.ceiling", "light.bedside", "light.plug"])
    assert entry.data == {"key": "living_room", "file": "ambiance/living_room.yaml"}
    text = Path(hass.config.path("ambiance/living_room.yaml")).read_text()
    assert "\n  ceiling: light.ceiling\n" in text and "\n  bedside_lamp: light.bedside\n" in text
    assert "plug: on" in text  # on/off lamps get `on`

    dev = _device(hass, "living_room")
    assert dev is not None and dev.name == "Living Room"
    ents = {e.entity_id for e in er.async_entries_for_device(er.async_get(hass), dev.id)}
    assert ents == {"light.living_room", "select.living_room_ambiance",
                    "sensor.living_room_ambiance", "switch.living_room_ambiance_auto"}
    assert hass.states.get("sensor.living_room_ambiance").state == "off"
    # The room light is the device's main entity: it takes the room's name.
    assert hass.states.get("light.living_room").attributes["friendly_name"] == "Living Room"


async def test_existing_file_is_used_as_is(hass, lamps):
    from homeassistant.helpers import area_registry as ar

    area = ar.async_get(hass).async_create("Upstairs bedroom")
    path = _write(hass, "lighting/bedroom.yaml", ROOM)
    entry = await _add(hass, name="Bedroom", file="lighting/bedroom.yaml", area=area.id)
    assert entry.data == {"key": "bedroom", "file": "lighting/bedroom.yaml"}  # area applied, then dropped
    dev = _device(hass, "bedroom")
    assert dev.area_id == area.id
    assert path.read_text() == ROOM
    assert hass.states.get("select.bedroom_ambiance").attributes["options"] == [
        "Off", "Auto", "Manual", "Day", "Evening", "Reading"]


@pytest.mark.parametrize(("file", "error"), [
    ("/etc/x.yaml", "file_outside"),
    ("../x.yaml", "file_outside"),
    (".storage/x.yaml", "file_outside"),
    ("rooms/x.txt", "file_not_yaml"),
])
async def test_flow_refuses_bad_paths(hass, lamps, file, error):
    result = await _flow(hass, name="Bedroom", file=file, lights=["light.ceiling"])
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"file": error}


async def test_flow_needs_lamps_for_a_new_file(hass, lamps):
    result = await _flow(hass, name="Bedroom")
    assert result["errors"] == {"lights": "lights_required"}


async def test_flow_refuses_an_invalid_existing_file(hass, lamps):
    _write(hass, "ambiance/bedroom.yaml", "lights: {a: light.ceiling}\ntimeline: []\n")
    result = await _flow(hass, name="Bedroom")
    assert result["errors"] == {"base": "invalid_room"}


async def test_flow_refuses_a_lamp_of_another_room_and_a_used_file(hass, lamps):
    await _add(hass, name="Bedroom", lights=["light.ceiling", "light.bedside"])
    result = await _flow(hass, name="Office", lights=["light.ceiling"])
    assert result["errors"] == {"base": "invalid_room"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "Office", "file": "ambiance/bedroom.yaml"})
    assert result["errors"] == {"file": "file_in_use"}
    result = await _flow(hass, name="Bedroom", lights=["light.plug"])
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


# --- rooms at run time ---------------------------------------------------- #

async def test_room_on_by_device_entity_or_key(hass, lamps):
    calls = lamps
    _write(hass, "ambiance/bedroom.yaml", ROOM)
    await _add(hass, name="Bedroom")
    dev = _device(hass, "bedroom")

    await hass.services.async_call(DOMAIN, "room_on", {"device_id": dev.id}, blocking=True)
    await hass.async_block_till_done()
    sent = {c.data["service_data"]["entity_id"] for c in calls if c.data["domain"] == "light"}
    # The bedside lamp is on all day; the ceiling only by day, and is already off.
    assert "light.bedside" in sent and sent <= {"light.ceiling", "light.bedside"}
    assert hass.states.get("sensor.bedroom_ambiance").state == "auto"

    await hass.services.async_call(DOMAIN, "set_preset", {"entity_id": "light.bedroom",
                                                         "preset": "Reading"}, blocking=True)
    assert hass.states.get("select.bedroom_ambiance").state == "Reading"
    await hass.services.async_call(DOMAIN, "set_preset", {"room": "bedroom", "preset": "Day"},
                                   blocking=True)
    assert hass.states.get("select.bedroom_ambiance").state == "Day"


async def test_room_on_by_area(hass, lamps):
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.helpers import area_registry as ar

    areas = ar.async_get(hass)
    bedroom, cellar = areas.async_create("Bedroom"), areas.async_create("Cellar")
    _write(hass, "ambiance/bedroom.yaml", ROOM)
    await _add(hass, name="Bedroom", area=bedroom.id)
    await hass.services.async_call(DOMAIN, "room_on", {"area_id": bedroom.id}, blocking=True)
    assert hass.states.get("sensor.bedroom_ambiance").state == "auto"
    with pytest.raises(ServiceValidationError):  # no room there
        await hass.services.async_call(DOMAIN, "room_on", {"area_id": cellar.id}, blocking=True)
    with pytest.raises(ServiceValidationError):  # a device that isn't a room
        await hass.services.async_call(DOMAIN, "room_on", {"device_id": "nope"}, blocking=True)


async def test_actions_need_a_known_room(hass, lamps):
    from homeassistant.exceptions import ServiceValidationError

    _write(hass, "ambiance/bedroom.yaml", ROOM)
    await _add(hass, name="Bedroom")
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "room_on", {}, blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "room_on", {"room": "nope"}, blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "room_on", {"entity_id": "light.ceiling"},
                                       blocking=True)


async def test_broken_file_is_a_repair_until_fixed(hass, lamps):
    path = _write(hass, "ambiance/bedroom.yaml", ROOM)
    entry = await _add(hass, name="Bedroom")
    # Broken while HA is down: the room comes up unavailable, with a Repairs issue.
    await hass.config_entries.async_unload(entry.entry_id)
    path.write_text(ROOM.replace('"20:00"', '"07:05"'))
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("light.bedroom").state == "unavailable"
    assert ir.async_get(hass).async_get_issue(DOMAIN, "room_config_bedroom") is not None

    path.write_text(ROOM)
    await hass.services.async_call(DOMAIN, "reload", {}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("light.bedroom").state == "off"
    assert ir.async_get(hass).async_get_issue(DOMAIN, "room_config_bedroom") is None


async def test_reload_keeps_the_previous_config_on_error(hass, lamps):
    from homeassistant.exceptions import HomeAssistantError

    path = _write(hass, "ambiance/bedroom.yaml", ROOM)
    await _add(hass, name="Bedroom")
    path.write_text("lights: [oops]\n")
    with pytest.raises(HomeAssistantError, match="keeping the previous config"):
        await hass.services.async_call(DOMAIN, "reload", {"room": "bedroom"}, blocking=True)
    assert hass.states.get("light.bedroom").state == "off"  # still running
    assert ir.async_get(hass).async_get_issue(DOMAIN, "room_config_bedroom") is not None


async def test_reload_is_for_admins_only(hass, lamps, hass_read_only_user):
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    _write(hass, "ambiance/bedroom.yaml", ROOM)
    await _add(hass, name="Bedroom")
    with pytest.raises(Unauthorized):
        await hass.services.async_call(DOMAIN, "reload", {}, blocking=True,
                                       context=Context(user_id=hass_read_only_user.id))


async def test_second_room_with_a_shared_lamp_is_refused(hass, lamps):
    _write(hass, "ambiance/bedroom.yaml", ROOM)
    await _add(hass, name="Bedroom")
    # Written by hand after the flow, so the flow's own check didn't see it.
    office = await _add(hass, name="Office", lights=["light.plug"])
    _write(hass, "ambiance/office.yaml", ROOM)
    await hass.config_entries.async_reload(office.entry_id)
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "room_config_office")
    assert issue is not None and "already a lamp of room 'bedroom'" in issue.translation_placeholders["error"]


async def test_existing_entity_ids_are_kept(hass, lamps):
    # Entities registered before rooms had config entries keep their ids.
    reg = er.async_get(hass)
    reg.async_get_or_create("light", DOMAIN, "ambiance_bedroom_light",
                            suggested_object_id="bedroom_lamps")
    _write(hass, "ambiance/bedroom.yaml", ROOM)
    entry = await _add(hass, name="Bedroom")
    ent = reg.async_get("light.bedroom_lamps")
    assert ent is not None and ent.config_entry_id == entry.entry_id
    assert hass.states.get("light.bedroom_lamps") is not None


async def test_deleting_a_room_removes_its_entities_and_keeps_its_file(hass, lamps):
    path = _write(hass, "ambiance/bedroom.yaml", ROOM)
    entry = await _add(hass, name="Bedroom")
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get("light.bedroom") is None
    assert path.exists()


# --- editor --------------------------------------------------------------- #

async def test_editor_saves_only_the_changed_room(hass, lamps, hass_ws_client):
    bed = _write(hass, "ambiance/bedroom.yaml", ROOM)
    office_text = ROOM.replace("light.ceiling", "light.plug").replace("light.bedside", "light.desk")
    office = _write(hass, "rooms/office.yaml", office_text)
    await _add(hass, name="Bedroom")
    await _add(hass, name="Office", file="rooms/office.yaml")
    office_mtime = office.stat().st_mtime

    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "ambiance/editor/config"})
    cfg = (await ws.receive_json())["result"]
    assert cfg["names"] == {"bedroom": "Bedroom", "office": "Office"}
    assert set(cfg["config"]) == set(cfg["mtime"]) == {"bedroom", "office"}

    cfg["config"]["bedroom"]["presets"]["Night"] = {"bedside": {"b": 5, "k": 2000}}
    await ws.send_json({"id": 2, "type": "ambiance/editor/save",
                        "config": cfg["config"], "mtime": cfg["mtime"]})
    res = await ws.receive_json()
    assert res["success"], res
    assert res["result"]["reload_error"] is None
    text = bed.read_text()
    assert text.startswith("# A comment the editor keeps") and "Night:" in text
    assert office.stat().st_mtime == office_mtime  # untouched
    await hass.async_block_till_done()
    assert "Night" in hass.states.get("select.bedroom_ambiance").attributes["options"]

    # A lamp moved into a second room is refused before anything is written.
    cfg["config"]["office"]["lights"]["bedside"] = "light.bedside"
    await ws.send_json({"id": 3, "type": "ambiance/editor/save",
                        "config": cfg["config"], "mtime": res["result"]["mtime"]})
    res = await ws.receive_json()
    assert not res["success"] and "already a lamp" in res["error"]["message"]
    assert office.read_text() == office_text


# --- wall relay that is also a lamp of the room --------------------------- #

RELAY_ROOM = """\
lights:
  relay: light.plug
  ceiling: light.ceiling
timeline:
  - {at: "07:00", name: Day, relay: on, ceiling: {b: 100}}
  - {at: "20:00", name: Evening, relay: on, ceiling: {b: 40}}
presets:
  Reading: {relay: on, ceiling: {b: 60}}
"""


def _sent_to(calls, entity_id):
    out = []
    for c in calls:
        ents = c.data["service_data"].get("entity_id")
        ents = [ents] if isinstance(ents, str) else ents or []
        if c.data["domain"] == "light" and entity_id in ents:
            out.append(c)
    return out


async def test_skip_sends_nothing_to_that_lamp(hass, lamps):
    from homeassistant.exceptions import ServiceValidationError

    _write(hass, "ambiance/kitchen.yaml", RELAY_ROOM)
    await _add(hass, name="Kitchen")
    for action, extra in (("room_on", {}), ("room_on", {"preset": "Reading"}), ("room_off", {})):
        lamps.clear()
        await hass.services.async_call(
            DOMAIN, action, {"room": "kitchen", "skip": "light.plug", **extra}, blocking=True)
        await hass.async_block_till_done()
        assert _sent_to(lamps, "light.ceiling") and not _sent_to(lamps, "light.plug")
    lamps.clear()
    await hass.services.async_call(DOMAIN, "room_on", {"room": "kitchen"}, blocking=True)
    await hass.async_block_till_done()
    assert _sent_to(lamps, "light.plug")
    # An automation can tell our commands from a press at the switch.
    assert all(c.context.parent_id for c in _sent_to(lamps, "light.plug"))
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "room_off", {"room": "kitchen", "skip": "light.bedside"}, blocking=True)


@pytest.mark.parametrize("skip", [False, True])
async def test_quick_off_on_at_a_wall_relay_does_not_loop(hass, lamps, skip):
    """Relay commands that land one press late: with `skip` there are none to land."""
    from homeassistant.setup import async_setup_component

    _write(hass, "ambiance/kitchen.yaml", RELAY_ROOM)
    await _add(hass, name="Kitchen")
    data = {"room": "kitchen", **({"skip": "light.plug"} if skip else {})}
    assert await async_setup_component(hass, "automation", {"automation": {
        "mode": "queued",
        "triggers": [{"trigger": "state", "entity_id": "light.plug", "to": s, "id": s}
                     for s in ("on", "off")],
        "actions": [{"action": "ambiance.room_{{ trigger.id }}", "data": data}],
    }})
    attrs = {"supported_color_modes": ["onoff"]}
    hass.states.async_set("light.plug", "on", attrs)
    await hass.async_block_till_done()

    def queued():
        return [c.data["service"][5:] for c in _sent_to(lamps, "light.plug")]

    lamps.clear()
    for state in ("off", "on"):  # the two presses, before any command lands
        hass.states.async_set("light.plug", state, attrs)
        await hass.async_block_till_done()
    landed = 0
    while landed < len(queued()) and landed < 20:
        hass.states.async_set("light.plug", queued()[landed], attrs)
        await hass.async_block_till_done()
        landed += 1
    assert landed == (0 if skip else 20)  # without `skip`, it never ends
    if skip:
        assert hass.states.get("light.plug").state == "on"
        assert hass.states.get("sensor.kitchen_ambiance").state == "auto"
