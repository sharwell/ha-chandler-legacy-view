"""Home Assistant generates entity IDs from the valve and reading labels."""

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
        ("binary_sensor", "", "Presence", "presence"),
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
