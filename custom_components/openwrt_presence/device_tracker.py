"""Push device trackers for observed network clients."""

from __future__ import annotations

from homeassistant.components.device_tracker.entity import ScannerEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import OpenWrtPresenceConfigEntry
from .config_flow import CONF_ENABLE_NEW_TRACKERS
from .global_presence import GlobalPresenceCoordinator, get_global_presence
from .store import ObserverStore

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OpenWrtPresenceConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up all known clients and retain dynamic discovery."""
    store = entry.runtime_data.store
    _async_migrate_legacy_entity_ids(hass, entry)
    _async_enable_registered_source_trackers(hass, entry)
    known = set(store.clients) | _registered_client_ids(hass, entry)

    def entity(client_id: str) -> OpenWrtClientTracker:
        return OpenWrtClientTracker(entry, store, client_id)

    async_add_entities(entity(client_id) for client_id in sorted(known))

    @callback
    def async_client_added(client_id: str) -> None:
        if client_id in known:
            return
        known.add(client_id)
        async_add_entities([entity(client_id)])

    entry.async_on_unload(store.subscribe_new_clients(async_client_added))

    coordinator = get_global_presence(hass)
    global_known: set[str] = set()

    @callback
    def async_global_clients_added(client_ids: set[str]) -> None:
        new_ids = client_ids - global_known
        if not new_ids:
            return
        global_known.update(new_ids)
        async_add_entities(
            OpenWrtGlobalClientTracker(coordinator, client_id)
            for client_id in sorted(new_ids)
        )

    coordinator.register(entry.entry_id, store, async_global_clients_added)


@callback
def _registered_client_ids(
    hass: HomeAssistant, entry: OpenWrtPresenceConfigEntry
) -> set[str]:
    """Return clients retained in the entity registry across restarts."""
    registry = er.async_get(hass)
    unique_id_prefix = f"{entry.unique_id}_mac:"
    return {
        registry_entry.unique_id.removeprefix(f"{entry.unique_id}_")
        for registry_entry in registry.entities.values()
        if registry_entry.domain == "device_tracker"
        and registry_entry.platform == "openwrt_presence"
        and registry_entry.config_entry_id == entry.entry_id
        and registry_entry.unique_id.startswith(unique_id_prefix)
    }


@callback
def _async_enable_registered_source_trackers(
    hass: HomeAssistant, entry: OpenWrtPresenceConfigEntry
) -> None:
    """Enable source trackers previously disabled by the old default."""
    registry = er.async_get(hass)
    unique_id_prefix = f"{entry.unique_id}_mac:"

    for registry_entry in registry.entities.values():
        if (
            registry_entry.domain != "device_tracker"
            or registry_entry.platform != "openwrt_presence"
            or registry_entry.config_entry_id != entry.entry_id
            or not registry_entry.unique_id.startswith(unique_id_prefix)
            or registry_entry.disabled_by != er.RegistryEntryDisabler.INTEGRATION
        ):
            continue
        registry.async_update_entity(registry_entry.entity_id, disabled_by=None)


@callback
def _async_migrate_legacy_entity_ids(
    hass: HomeAssistant, entry: OpenWrtPresenceConfigEntry
) -> None:
    """Replace the initial, implementation-heavy generated entity IDs.

    Entity unique IDs remain namespaced by observer and MAC address.  Only the
    Home Assistant-facing entity ID is shortened, and only when it still has
    the exact generated form used by the first integration release.
    """
    registry = er.async_get(hass)
    legacy_prefix = f"device_tracker.openwrt_presence_{entry.unique_id}_mac_"
    unique_id_prefix = f"{entry.unique_id}_mac:"

    for registry_entry in registry.entities.values():
        if (
            registry_entry.domain != "device_tracker"
            or registry_entry.platform != "openwrt_presence"
            or registry_entry.config_entry_id != entry.entry_id
            or not registry_entry.entity_id.startswith(legacy_prefix)
            or not registry_entry.unique_id.startswith(unique_id_prefix)
        ):
            continue
        mac = registry_entry.unique_id.removeprefix(unique_id_prefix)
        registry.async_update_entity(
            registry_entry.entity_id,
            new_entity_id=f"device_tracker.client_{mac.replace(':', '_')}",
        )


class OpenWrtClientTracker(ScannerEntity):
    """One observer-specific network client tracker."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = False

    def __init__(
        self,
        entry: OpenWrtPresenceConfigEntry,
        store: ObserverStore,
        client_id: str,
    ) -> None:
        self._entry = entry
        self._store = store
        self._client_id = client_id
        self._mac = client_id.removeprefix("mac:").upper()
        self._attr_mac_address = self._mac

    @property  # type: ignore[misc]
    def device_info(self) -> DeviceInfo:
        """Attach the observer tracker to the MAC-address device."""
        return DeviceInfo(
            connections={(CONNECTION_NETWORK_MAC, self._mac)},
            name=f"Client {self._mac}",
        )

    @property
    def unique_id(self) -> str:
        """Namespace registry identity by observer and client."""
        return f"{self._entry.unique_id}_{self._client_id}"

    @property
    def available(self) -> bool:
        """Return whether observer state is authoritative."""
        return self._store.available

    @property
    def is_connected(self) -> bool | None:
        """Project observer state literally."""
        client = self._store.clients.get(self._client_id)
        if client is None:
            return False
        if client.state == "unknown":
            return None
        return client.state == "present"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Enable observer-specific trackers by default."""
        return bool(self._entry.options.get(CONF_ENABLE_NEW_TRACKERS, True))

    async def async_added_to_hass(self) -> None:
        """Subscribe only while the entity is enabled and loaded."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self._store.subscribe_client(self._client_id, self._async_write)
        )
        self.async_on_remove(self._store.subscribe_availability(self._async_write))

    @callback
    def _async_write(self) -> None:
        self.async_write_ha_state()


class OpenWrtGlobalClientTracker(ScannerEntity):
    """One MAC-based tracker aggregated across all configured observers."""

    _attr_has_entity_name = True
    _attr_name = "Global Presence"
    _attr_should_poll = False

    def __init__(self, coordinator: GlobalPresenceCoordinator, client_id: str) -> None:
        self._coordinator = coordinator
        self._client_id = client_id
        self._mac = client_id.removeprefix("mac:").upper()
        self._attr_mac_address = self._mac

    @property  # type: ignore[misc]
    def device_info(self) -> DeviceInfo:
        """Attach the global tracker to the same MAC-address device."""
        return DeviceInfo(
            connections={(CONNECTION_NETWORK_MAC, self._mac)},
            name=f"Client {self._mac}",
        )

    @property
    def unique_id(self) -> str:
        """Keep one stable identity independent of observer ownership."""
        return f"global_{self._client_id}"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Enable the global tracker by default independently of source options."""
        return True

    @property
    def available(self) -> bool:
        """Reflect aggregate transport availability."""
        return self._coordinator.state(self._client_id) != "unavailable"

    @property
    def is_connected(self) -> bool | None:
        """Expose the aggregate presence state."""
        state = self._coordinator.state(self._client_id)
        if state == "home":
            return True
        if state == "not_home":
            return False
        return None

    async def async_added_to_hass(self) -> None:
        """Subscribe while this global entity is loaded."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self._coordinator.subscribe_client(self._client_id, self._async_write)
        )

    @callback
    def _async_write(self) -> None:
        self.async_write_ha_state()
