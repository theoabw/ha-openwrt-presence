"""Home Assistant entity behavior tests."""

from unittest.mock import AsyncMock, patch

from homeassistant.const import STATE_HOME, STATE_NOT_HOME, STATE_UNAVAILABLE
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.openwrt_presence.config_flow import CONF_ENABLE_NEW_TRACKERS
from custom_components.openwrt_presence.const import (
    CONF_AGENT_ID,
    CONF_TOKEN,
    CONF_USE_SSL,
    CONF_VERIFY_SSL,
    DOMAIN,
)
from custom_components.openwrt_presence.device_tracker import OpenWrtClientTracker
from custom_components.openwrt_presence.models import (
    parse_client,
    parse_info,
    parse_snapshot,
)
from custom_components.openwrt_presence.store import ObserverStore

from .helpers import AGENT_ID, CLIENT_ID, TOKEN, client, info, snapshot


def make_tracker(
    hass, state: str = "present"
) -> tuple[OpenWrtClientTracker, ObserverStore]:
    """Create an enabled tracker backed by authoritative in-memory state."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=AGENT_ID,
        options={CONF_ENABLE_NEW_TRACKERS: True},
    )
    entry.add_to_hass(hass)
    store = ObserverStore()
    store.apply_snapshot(parse_snapshot(snapshot(state)), available=True)
    return OpenWrtClientTracker(entry, store, CLIENT_ID), store


async def test_literal_state_mapping_and_namespaced_identity(hass) -> None:
    """Present, absent, unknown, and unavailable remain distinguishable."""
    tracker, store = make_tracker(hass)
    tracker.hass = hass

    assert tracker.unique_id == f"{AGENT_ID}_{CLIENT_ID}"
    assert tracker.is_connected is True
    assert tracker.available
    assert tracker.mac_address == "02:00:00:00:00:01"

    store.update_client(parse_client(client("absent")), 5)
    assert tracker.is_connected is False
    store.update_client(parse_client(client("unknown")), 6)
    assert tracker.is_connected is None
    store.set_available(False)
    assert not tracker.available
    assert tracker.is_connected is None


async def test_authoritative_snapshot_omission_means_away(hass) -> None:
    """A registered client omitted after restart is away, not unavailable."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=AGENT_ID,
        title="Router",
        data={
            "host": "router.local",
            "port": 8787,
            CONF_TOKEN: TOKEN,
            CONF_USE_SSL: False,
            CONF_VERIFY_SSL: True,
            CONF_AGENT_ID: AGENT_ID,
        },
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "device_tracker",
        DOMAIN,
        f"{AGENT_ID}_{CLIENT_ID}",
        config_entry=entry,
        suggested_object_id="phone",
    )

    async def start_with_empty_snapshot(manager) -> None:
        manager._store.apply_snapshot(
            parse_snapshot(snapshot(clients=[])), available=True
        )

    with (
        patch(
            "custom_components.openwrt_presence.ObserverClient.async_get_info",
            AsyncMock(return_value=parse_info(info())),
        ),
        patch(
            "custom_components.openwrt_presence.ConnectionManager.async_start",
            autospec=True,
            side_effect=start_with_empty_snapshot,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    state = hass.states.get("device_tracker.phone")
    assert state is not None
    assert state.state == STATE_NOT_HOME


async def test_enabled_by_default(hass) -> None:
    """New source trackers are enabled by default."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=AGENT_ID)
    entry.add_to_hass(hass)
    store = ObserverStore()
    store.apply_snapshot(parse_snapshot(snapshot()), available=True)
    tracker = OpenWrtClientTracker(entry, store, CLIENT_ID)

    assert tracker.entity_registry_enabled_default


async def test_config_entry_creates_push_tracker_and_unloads(hass) -> None:
    """A real config-entry setup writes push state and unloads cleanly."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=AGENT_ID,
        title="Observer",
        data={
            "host": "router.local",
            "port": 8787,
            CONF_TOKEN: TOKEN,
            CONF_USE_SSL: False,
            CONF_VERIFY_SSL: True,
            CONF_AGENT_ID: AGENT_ID,
        },
        options={CONF_ENABLE_NEW_TRACKERS: True},
    )
    entry.add_to_hass(hass)

    async def start_with_snapshot(manager) -> None:
        manager._store.apply_snapshot(parse_snapshot(snapshot()), available=True)

    with (
        patch(
            "custom_components.openwrt_presence.ObserverClient.async_get_info",
            AsyncMock(return_value=parse_info(info())),
        ),
        patch(
            "custom_components.openwrt_presence.ConnectionManager.async_start",
            autospec=True,
            side_effect=start_with_snapshot,
        ) as start,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    states = hass.states.async_all("device_tracker")
    assert len(states) == 2
    source_registry_entry = next(
        registry_entry
        for registry_entry in er.async_get(hass).entities.values()
        if registry_entry.unique_id == f"{AGENT_ID}_{CLIENT_ID}"
    )
    source_state = hass.states.get(source_registry_entry.entity_id)
    assert source_state is not None
    assert source_state.state == STATE_HOME
    entity_id = source_state.entity_id
    global_entry = next(
        registry_entry
        for registry_entry in er.async_get(hass).entities.values()
        if registry_entry.unique_id == f"global_{CLIENT_ID}"
    )
    global_entity_id = global_entry.entity_id
    assert hass.states.get(global_entity_id).state == STATE_HOME
    device = dr.async_get(hass).async_get_device(
        connections={(dr.CONNECTION_NETWORK_MAC, "02:00:00:00:00:01")}
    )
    assert device is not None
    assert device.name == "Client 02:00:00:00:00:01"
    entity_entry = er.async_get(hass).async_get(entity_id)
    assert entity_entry is not None
    assert entity_entry.device_id == device.id
    start.assert_awaited_once()

    entry.runtime_data.store.update_client(parse_client(client("absent")), 5)
    assert hass.states.get(entity_id).state == STATE_NOT_HOME
    assert hass.states.get(global_entity_id).state == STATE_NOT_HOME

    second_id = "mac:02:00:00:00:00:02"
    entry.runtime_data.store.update_client(
        parse_client(client("present", second_id)), 6
    )
    await hass.async_block_till_done()
    await hass.async_block_till_done()
    assert len(hass.states.async_all("device_tracker")) == 4

    with patch(
        "custom_components.openwrt_presence.ConnectionManager.async_stop",
        AsyncMock(),
    ) as stop:
        assert await hass.config_entries.async_unload(entry.entry_id)
    stop.assert_awaited_once()
    assert hass.states.get(entity_id).state == STATE_UNAVAILABLE


async def test_global_tracker_survives_owner_observer_unload(hass) -> None:
    """Global entity is recreated under a surviving observer when its owner unloads."""
    first_agent_id = AGENT_ID
    second_agent_id = "11112222333344445555666677778888"

    def make_entry(agent_id: str, host: str) -> MockConfigEntry:
        return MockConfigEntry(
            domain=DOMAIN,
            unique_id=agent_id,
            title=host,
            data={
                "host": host,
                "port": 8787,
                CONF_TOKEN: TOKEN,
                CONF_USE_SSL: False,
                CONF_VERIFY_SSL: True,
                CONF_AGENT_ID: agent_id,
            },
            options={CONF_ENABLE_NEW_TRACKERS: True},
        )

    first = make_entry(first_agent_id, "router-one.local")
    second = make_entry(second_agent_id, "router-two.local")
    first.add_to_hass(hass)
    second.add_to_hass(hass)

    async def start_with_snapshot(manager) -> None:
        manager._store.apply_snapshot(
            parse_snapshot(snapshot("present")), available=True
        )

    second_info = info()
    second_info["agent_id"] = second_agent_id
    with (
        patch(
            "custom_components.openwrt_presence.ObserverClient.async_get_info",
            AsyncMock(side_effect=[parse_info(info()), parse_info(second_info)]),
        ),
        patch(
            "custom_components.openwrt_presence.ConnectionManager.async_start",
            autospec=True,
            side_effect=start_with_snapshot,
        ),
        patch(
            "custom_components.openwrt_presence.ConnectionManager.async_stop",
            AsyncMock(),
        ),
    ):
        assert await hass.config_entries.async_setup(first.entry_id)
        await hass.async_block_till_done()
        # Loading the integration sets up all existing entries in its domain.
        assert second.state.name == "LOADED"

        registry = er.async_get(hass)
        first_source = next(
            item
            for item in registry.entities.values()
            if item.unique_id == f"{first_agent_id}_{CLIENT_ID}"
        )
        second_source = next(
            item
            for item in registry.entities.values()
            if item.unique_id == f"{second_agent_id}_{CLIENT_ID}"
        )
        global_registry_entry = next(
            item
            for item in registry.entities.values()
            if item.unique_id == f"global_{CLIENT_ID}"
        )
        global_entity_id = global_registry_entry.entity_id
        assert hass.states.get(first_source.entity_id).state == STATE_HOME
        assert hass.states.get(second_source.entity_id).state == STATE_HOME
        assert hass.states.get(global_entity_id).state == STATE_HOME
        assert global_registry_entry.config_entry_id == first.entry_id
        assert (
            sum(
                item.unique_id == f"global_{CLIENT_ID}"
                for item in registry.entities.values()
            )
            == 1
        )

        # A MAC first discovered by the second observer also gets exactly one
        # source tracker for that observer and one global tracker.
        second_client_id = "mac:02:00:00:00:00:02"
        second.runtime_data.store.update_client(
            parse_client(client("present", second_client_id)), 5
        )
        await hass.async_block_till_done()
        second_only_source = next(
            item
            for item in registry.entities.values()
            if item.unique_id == f"{second_agent_id}_{second_client_id}"
        )
        second_only_global = next(
            item
            for item in registry.entities.values()
            if item.unique_id == f"global_{second_client_id}"
        )
        assert hass.states.get(second_only_source.entity_id).state == STATE_HOME
        assert hass.states.get(second_only_global.entity_id).state == STATE_HOME

        assert await hass.config_entries.async_unload(first.entry_id)
        await hass.async_block_till_done()

        global_state = hass.states.get(global_entity_id)
        assert global_state is not None
        assert global_state.state == STATE_HOME
        migrated_entry = registry.async_get(global_entity_id)
        assert migrated_entry is not None
        assert migrated_entry.config_entry_id == second.entry_id

        second.runtime_data.store.update_client(parse_client(client("absent")), 5)
        await hass.async_block_till_done()
        # The first observer is still configured but unloaded, so absence on
        # the survivor must not be treated as authoritative global absence.
        assert hass.states.get(global_entity_id).state == STATE_UNAVAILABLE

        assert await hass.config_entries.async_unload(second.entry_id)
