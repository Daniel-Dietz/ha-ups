"""Tests for UPS device triggers."""

from unittest.mock import AsyncMock

from custom_components.ups.const import DOMAIN
from custom_components.ups.device_trigger import (
    TRIGGER_EVENTS,
    async_attach_trigger,
    async_get_triggers,
)


async def test_get_triggers_returns_all_four(hass):
    triggers = await async_get_triggers(hass, "device123")
    types = {t["type"] for t in triggers}
    assert types == {
        "parcel_registered",
        "parcel_status_changed",
        "parcel_delivered",
        "parcel_delivery_time_changed",
    }
    for trigger in triggers:
        assert trigger["domain"] == DOMAIN
        assert trigger["device_id"] == "device123"


def test_trigger_events_map_to_domain_prefix():
    assert TRIGGER_EVENTS["parcel_registered"] == f"{DOMAIN}_parcel_registered"


async def test_device_trigger_filters_events_and_detaches(hass):
    """Only the configured hub may invoke the automation action."""
    action = AsyncMock()
    remove = await async_attach_trigger(
        hass,
        {"type": "parcel_registered", "device_id": "synthetic-ups-device"},
        action,
        {
            "trigger_data": {"id": "0", "idx": "0"},
            "variables": {},
            "domain": "automation",
            "name": "UPS synthetic trigger test",
            "home_assistant_start": False,
        },
    )
    try:
        hass.bus.async_fire("ups_parcel_registered", {"device_id": "unrelated-device"})
        await hass.async_block_till_done()
        action.assert_not_called()
        hass.bus.async_fire(
            "ups_parcel_registered", {"device_id": "synthetic-ups-device"}
        )
        await hass.async_block_till_done()
        action.assert_awaited_once()
        assert action.call_args.args[0]["trigger"]["platform"] == "device"
    finally:
        remove()
    hass.bus.async_fire("ups_parcel_registered", {"device_id": "synthetic-ups-device"})
    await hass.async_block_till_done()
    action.assert_awaited_once()
