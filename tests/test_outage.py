"""Outages are named, logged once and reported as a repair issue."""

from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.helpers import entity_registry as er, issue_registry as ir
import pytest

from custom_components.balcony_battery_manager import const as C, logic
from custom_components.balcony_battery_manager.coordinator import outage_issue_id

from .conftest import FULL_DATA, Actuators, set_sensors

GRID = FULL_DATA[C.CONF_P_GRID]


def _issue(hass, entry):
    return ir.async_get(hass).async_get_issue(C.DOMAIN, outage_issue_id(entry.entry_id))


async def _setup(hass, entry):
    set_sensors(hass)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry.runtime_data


@pytest.mark.parametrize(("language", "word"), [("en", "unavailable"), ("de", "nicht verfügbar")])
async def test_failsafe_names_the_sensor(hass, actuators, config_entry, language, word) -> None:
    hass.config.language = language
    coordinator = await _setup(hass, config_entry)
    hass.states.async_set(GRID, "unavailable")
    await coordinator.async_refresh()
    # The entity id depends on the language, the unique id does not.
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", C.DOMAIN, f"{config_entry.entry_id}_{C.KEY_MODE}"
    )
    state = hass.states.get(entity_id)
    assert state.state == logic.MODE_FAILSAFE
    assert state.attributes["reason"] == f"Fail-safe (0 W): {word}: {GRID}"
    assert state.attributes["unavailable_entities"] == [GRID]


async def test_logged_once_and_issue_after_ten_minutes(
    hass, actuators, config_entry, freezer, caplog
) -> None:
    coordinator = await _setup(hass, config_entry)
    hass.states.async_remove(GRID)
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            await coordinator.async_refresh()
            freezer.tick(timedelta(minutes=4))
        assert _issue(hass, config_entry) is None
        await coordinator.async_refresh()
        issue = _issue(hass, config_entry)
        assert issue.translation_placeholders["entities"] == f"- `{GRID}`"
        assert caplog.text.count("unusable") == 1

        set_sensors(hass)
        await coordinator.async_refresh()
    assert _issue(hass, config_entry) is None
    assert "available again" in caplog.text
    assert coordinator.data["unavailable_entities"] == []


async def test_missing_actuator_is_reported(hass, actuators, config_entry, freezer) -> None:
    """Sensors fine, but no setpoint can be sent: used to be visible in the log only."""
    coordinator = await _setup(hass, config_entry)
    hass.states.async_set(Actuators.NUMBER, "unavailable")
    await coordinator.async_refresh()
    assert coordinator.data[C.KEY_MODE] != logic.MODE_FAILSAFE
    freezer.tick(timedelta(minutes=11))
    await coordinator.async_refresh()
    assert Actuators.NUMBER in _issue(hass, config_entry).translation_placeholders["entities"]


@pytest.mark.parametrize("how", ["disable", "unload"])
async def test_issue_is_cleared(hass, actuators, config_entry, freezer, how) -> None:
    coordinator = await _setup(hass, config_entry)
    hass.states.async_remove(GRID)
    await coordinator.async_refresh()
    freezer.tick(timedelta(minutes=11))
    await coordinator.async_refresh()
    assert _issue(hass, config_entry)
    if how == "disable":
        await coordinator.async_disable()
    else:
        assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert _issue(hass, config_entry) is None


async def test_reason_language_does_not_change_the_setpoint(hass, actuators, config_entry) -> None:
    coordinator = await _setup(hass, config_entry)
    english = coordinator.data
    hass.config.language = "de"
    await coordinator.async_refresh()
    assert english["reason"] != coordinator.data["reason"]
    assert english[C.KEY_TARGET_POWER] == coordinator.data[C.KEY_TARGET_POWER]
