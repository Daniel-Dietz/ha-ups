"""Tests for UPS setup and unload."""

from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ups.api import UPSApiClient, UPSApiError
from custom_components.ups.const import (
    CONF_PARCELS,
    CONF_TRACKING_CODE,
    DOMAIN,
    STORAGE_KEY,
    STORAGE_VERSION,
)

from .payloads import ACTIVE_CODE, active_sample as _sample

OTHER_CODE = "EXAMPLE222222"


async def test_setup_and_unload(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        options={CONF_PARCELS: [{CONF_TRACKING_CODE: ACTIVE_CODE}]},
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.ups.api.UPSApiClient.async_get_parcel",
        new=AsyncMock(return_value=_sample()),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED

    # The active parcel produced a per-parcel sensor and the summary sensor.
    incoming = hass.states.get("sensor.ups_incoming_parcels")
    assert incoming is not None
    assert incoming.state == "1"

    # Services registered on setup...
    assert hass.services.has_service(DOMAIN, "track_parcel")

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED

    # ...and removed on unload (single-instance integration).
    assert not hass.services.has_service(DOMAIN, "track_parcel")


async def test_setup_succeeds_even_when_the_carrier_is_unreachable(hass):
    """Setup issues no HTTP at all, so it cannot fail on the carrier.

    It used to: the first refresh ran inline before platforms were forwarded,
    every tracked code burned its full timeout in sequence, and the resulting
    ConfigEntryNotReady put HA on its own far more aggressive retry schedule —
    each retry firing more requests into a cooldown only rest clears. Parcels
    are seeded from cache or as placeholders instead, and the first real
    request waits for the budget.
    """
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        options={CONF_PARCELS: [{CONF_TRACKING_CODE: ACTIVE_CODE}]},
    )
    entry.add_to_hass(hass)

    fetch = AsyncMock(side_effect=UPSApiError("UPS unreachable"))
    with patch("custom_components.ups.api.UPSApiClient.async_get_parcel", new=fetch):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    fetch.assert_not_called()


async def test_a_failed_platform_forward_closes_the_session(hass):
    """This entry owns its session, so every failing setup path has to close
    it — otherwise each of HA's retries leaks one, and with it the cookie jar
    a bootstrap had already paid for."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        options={CONF_PARCELS: [{CONF_TRACKING_CODE: ACTIVE_CODE}]},
    )
    entry.add_to_hass(hass)

    with patch(
        "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
        side_effect=RuntimeError("boom"),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.runtime_data.session.closed


async def test_cache_load_failure_closes_owned_session(hass):
    """A failure before runtime_data exists must still release its session."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN)
    entry.add_to_hass(hass)
    saved_state = {
        "last_fetch_utc": 123.0,
        "raw_cache": {},
        "budget": {"tokens": 1, "updated_utc": 123.0},
    }
    key = f"{STORAGE_KEY}.{entry.entry_id}"
    await Store(hass, STORAGE_VERSION, key).async_save(saved_state)
    sessions = []

    def capture_client(session):
        sessions.append(session)
        return UPSApiClient(session)

    with (
        patch("custom_components.ups.UPSApiClient", side_effect=capture_client),
        patch(
            "custom_components.ups.coordinator.UPSCoordinator.async_load_cache",
            side_effect=RuntimeError("synthetic cache failure"),
        ),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert len(sessions) == 1
    assert sessions[0].closed
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert await Store(hass, STORAGE_VERSION, key).async_load() == saved_state


async def test_setup_without_parcels_still_loads(hass):
    """Nothing tracked means nothing to seed — and still no HTTP."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, options={CONF_PARCELS: []})
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize("disable_summary", [False, True])
async def test_per_parcel_sensor_spawn_and_remove(hass, disable_summary):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        options={CONF_PARCELS: [{CONF_TRACKING_CODE: ACTIVE_CODE}]},
    )
    entry.add_to_hass(hass)

    registry = er.async_get(hass)
    if disable_summary:
        summary = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{entry.entry_id}_incoming_parcels",
            config_entry=entry,
            disabled_by=er.RegistryEntryDisabler.USER,
        )
    mock = AsyncMock(return_value=_sample())
    with patch("custom_components.ups.api.UPSApiClient.async_get_parcel", new=mock):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_{ACTIVE_CODE}"
        )
        if disable_summary:
            assert hass.states.get(summary.entity_id) is None

        # A different tracking code adds its entity and removes the stale one.
        mock.return_value = _sample(OTHER_CODE)
        await entry.runtime_data.coordinator.async_request_refresh()
        await hass.async_block_till_done()

        assert registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_{OTHER_CODE}"
        )
        assert (
            registry.async_get_entity_id(
                "sensor", DOMAIN, f"{entry.entry_id}_{ACTIVE_CODE}"
            )
            is None
        )
        for suffix in ("awaiting_pickup", "en_route_to_pickup_point"):
            assert registry.async_get_entity_id(
                "sensor", DOMAIN, f"{entry.entry_id}_{suffix}"
            )


async def test_options_update_applies_live_without_reload(hass):
    """Adding a parcel via options refreshes the coordinator immediately."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        options={CONF_PARCELS: [{CONF_TRACKING_CODE: ACTIVE_CODE}]},
    )
    entry.add_to_hass(hass)

    mock = AsyncMock(return_value=_sample())
    with patch("custom_components.ups.api.UPSApiClient.async_get_parcel", new=mock):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        mock.side_effect = lambda code, **kwargs: _sample(code)
        hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                CONF_PARCELS: [
                    {CONF_TRACKING_CODE: ACTIVE_CODE},
                    {CONF_TRACKING_CODE: OTHER_CODE},
                ],
            },
        )
        await hass.async_block_till_done()

    incoming = hass.states.get("sensor.ups_incoming_parcels")
    assert incoming.state == "2"


async def test_empty_setup_emits_event_for_first_added_parcel(hass):
    """An empty initialized hub must announce a newly added parcel."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN, options={CONF_PARCELS: []})
    entry.add_to_hass(hass)
    events = []
    hass.bus.async_listen("ups_parcel_registered", events.append)
    with patch(
        "custom_components.ups.api.UPSApiClient.async_get_parcel",
        new=AsyncMock(return_value=_sample(OTHER_CODE)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert not events
        await hass.services.async_call(
            DOMAIN, "track_parcel", {CONF_TRACKING_CODE: OTHER_CODE}, blocking=True
        )
        await hass.async_block_till_done()
        assert len(events) == 1
        assert events[0].data["barcode"] == OTHER_CODE


async def test_duplicate_legacy_options_publish_one_parcel(hass):
    """Previously duplicated options do not produce duplicate summary records."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        options={CONF_PARCELS: [{CONF_TRACKING_CODE: ACTIVE_CODE}] * 2},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    incoming = hass.states.get("sensor.ups_incoming_parcels")
    assert incoming is not None
    assert incoming.state == "1"
    assert len(incoming.attributes["parcels"]) == 1


async def test_native_reload_preserves_request_guard(hass, freezer, real_budget):
    """Reload before the delayed save must retain budget and the request floor."""
    freezer.move_to("2026-06-30T12:00:00+00:00")
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        options={CONF_PARCELS: [{CONF_TRACKING_CODE: ACTIVE_CODE}]},
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.ups.api.UPSApiClient.async_get_parcel",
        new=AsyncMock(return_value=_sample()),
    ) as fetch:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        original = entry.runtime_data.coordinator
        await original.async_refresh()
        attempted = original._last_fetch_utc
        remaining = original._budget.available()
        fetch.assert_awaited_once()
        try:
            assert await hass.config_entries.async_reload(entry.entry_id)
            restored = entry.runtime_data.coordinator
            assert restored is not original
            assert restored._last_fetch_utc == attempted
            assert restored._budget.available() == remaining
            await restored.async_request_refresh()
            fetch.assert_awaited_once()
        finally:
            assert await hass.config_entries.async_unload(entry.entry_id)
