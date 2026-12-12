"""The select platform for ambiance (entities live in entities.py)."""

from homeassistant.const import Platform

from .entities import setup_entry


async def async_setup_entry(hass, entry, async_add_entities):
    await setup_entry(hass, entry, Platform.SELECT, async_add_entities)
