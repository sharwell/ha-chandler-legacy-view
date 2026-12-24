"""Home Assistant generates entity IDs from the valve and reading labels."""

import pytest
from homeassistant.const import EntityCategory
from homeassistant.helpers import entity_registry as er

from custom_components.chandler_legacy_view.const import DOMAIN
from packets import MODERN_422


async def test_new_filter_entities_use_the_device_name_once(
    hass, runtime_factory, bluetooth_io,
):
    await runtime_factory()
    bluetooth_io.advertise(name="CS_BW_Filter", payload=MODERN_422)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    for domain, suffix, label, object_id in (
        ("binary_sensor", "", "Bluetooth reachability", "bluetooth_reachability"),
        ("binary_sensor", "_bypass", "Bypass", "bypass"),
        ("binary_sensor", "_valve_moving", "Valve moving", "valve_moving"),
        ("sensor", "_battery", "Battery", "battery"),
        ("sensor", "_days_until_regeneration", "Days until backwash", "days_until_backwash"),
        ("number", "_persistent_poll_interval", "Persistent poll interval", "persistent_poll_interval"),
        ("switch", "_persistent_connection", "Persistent connection", "persistent_connection"),
        ("switch", "_authentication_lockout", "Authentication lockout", "authentication_lockout"),
        ("switch", "_display_off", "Display off", "display_off"),
    ):
        entity_id = registry.async_get_entity_id(domain, DOMAIN, f"valve-a{suffix}")
        assert entity_id == f"{domain}.backwashing_filter_{object_id}"
        assert registry.async_get(entity_id).original_name == label

    diagnostic = registry.async_get("binary_sensor.backwashing_filter_bluetooth_reachability")
    assert diagnostic.entity_category is EntityCategory.DIAGNOSTIC
    assert diagnostic.original_device_class is None
    assert "device_class" not in hass.states.get(diagnostic.entity_id).attributes


@pytest.mark.parametrize("disabled_by", [None, er.RegistryEntryDisabler.USER])
async def test_presence_upgrade_keeps_registry_identity_and_user_choices(
    hass, entry_factory, runtime_factory, bluetooth_io, disabled_by,
):
    entry = entry_factory()
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "binary_sensor", DOMAIN, "valve-a",
        config_entry=entry,
        suggested_object_id="metered_softener_presence",
        original_name="Presence",
        original_device_class="presence",
        has_entity_name=True,
        disabled_by=disabled_by,
    )
    registry.async_update_entity(old.entity_id, name="Utility room radio")
    await runtime_factory(entry=entry)
    bluetooth_io.advertise()
    await hass.async_block_till_done()
    bypass = registry.async_get_entity_id("binary_sensor", DOMAIN, "valve-a_bypass")
    bluetooth_io.expire()
    await hass.async_block_till_done()
    # A disabled diagnostic must not interrupt updates to the other sensors.
    assert hass.states.get(bypass).state == "unavailable"
    bluetooth_io.advertise(rssi=-42)
    await hass.async_block_till_done()

    assert registry.async_get_entity_id("binary_sensor", DOMAIN, "valve-a") == old.entity_id
    assert registry.async_get("binary_sensor.metered_softener_bluetooth_reachability") is None
    saved = registry.async_get(old.entity_id)
    assert saved.id == old.id
    assert saved.name == "Utility room radio"
    assert saved.disabled_by is disabled_by
    assert saved.original_name == "Bluetooth reachability"
    assert saved.entity_category is EntityCategory.DIAGNOSTIC
    assert saved.original_device_class is None
    state = hass.states.get(old.entity_id)
    if disabled_by is None:
        assert state.state == "on"
        assert "device_class" not in state.attributes
        assert state.attributes["rssi"] == -42
    else:
        assert state is None
    assert hass.states.get(bypass).state == "off"


async def test_time_clock_softener_uses_the_regeneration_countdown_label(
    hass, runtime_factory, bluetooth_io,
):
    await runtime_factory()
    advertisement = bytearray(MODERN_422)
    advertisement[11] = 2  # Evb019 time clock softener program.
    bluetooth_io.advertise(name="CS_TC_Soft", payload=bytes(advertisement))
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, "valve-a_days_until_regeneration")
    assert entity_id == "sensor.treatment_valve_days_until_regeneration"
    assert registry.async_get(entity_id).original_name == "Days until regeneration"


async def test_existing_battery_id_survives_the_label_change(
    hass, entry_factory, runtime_factory, bluetooth_io,
):
    entry = entry_factory()
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "sensor", DOMAIN, "valve-a_battery",
        config_entry=entry,
        suggested_object_id="backwashing_filter_backwashing_filter_battery",
        original_name="Backwashing Filter Battery",
        has_entity_name=True,
    )
    await runtime_factory(entry=entry)
    bluetooth_io.advertise(name="CS_BW_Filter", payload=MODERN_422)
    await hass.async_block_till_done()

    entity_id = registry.async_get_entity_id("sensor", DOMAIN, "valve-a_battery")
    # Dashboards and automations can keep referring to the same registry ID.
    assert entity_id == old.entity_id
    assert registry.async_get(entity_id).original_name == "Battery"
    assert hass.states.get(entity_id).attributes["friendly_name"] == "Backwashing Filter Battery"
