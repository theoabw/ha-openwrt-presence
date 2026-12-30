"""Cross-observer global presence aggregation for device trackers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import cast

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN
from .store import ObserverStore

AddGlobalEntities = Callable[[set[str]], None]


@dataclass(slots=True)
class GlobalPresenceCoordinator:
    """Aggregate the same MAC address across all configured observers."""

    hass: HomeAssistant
    stores: dict[str, ObserverStore] = field(default_factory=dict)
    add_callbacks: dict[str, AddGlobalEntities] = field(default_factory=dict)
    _client_listeners: dict[str, set[Callable[[], None]]] = field(default_factory=dict)
    _store_unsubscribers: dict[str, list[Callable[[], None]]] = field(
        default_factory=dict
    )
    _owner: str | None = None

    @callback
    def register(
        self,
        entry_id: str,
        store: ObserverStore,
        add_entities: AddGlobalEntities,
    ) -> None:
        """Register one loaded observer and elect an entity-platform owner."""
        if entry_id in self.stores:
            return
        self.stores[entry_id] = store
        self.add_callbacks[entry_id] = add_entities

        @callback
        def client_discovered(client_id: str) -> None:
            self._async_client_discovered(entry_id, client_id)

        unsubscribers = [
            store.subscribe_new_clients(client_discovered),
            store.subscribe_availability(self._async_observer_changed),
        ]
        for client_id in store.clients:

            @callback
            def client_changed(client_id: str = client_id) -> None:
                self._async_notify_client(client_id)

            unsubscribers.append(store.subscribe_client(client_id, client_changed))
        self._store_unsubscribers[entry_id] = unsubscribers
        if self._owner is None:
            self._owner = entry_id
            add_entities(self.known_client_ids())
        else:
            self.add_callbacks[self._owner](set(store.clients))

        # Notify existing global trackers after every observer registration.
        self._async_observer_changed()

    @callback
    def unregister(self, entry_id: str) -> None:
        """Remove one observer and hand global entity ownership to a survivor."""
        for unsubscribe in self._store_unsubscribers.pop(entry_id, []):
            unsubscribe()
        self.stores.pop(entry_id, None)
        self.add_callbacks.pop(entry_id, None)
        if self._owner == entry_id:
            self._owner = next(iter(self.add_callbacks), None)
            if self._owner is not None:
                registry = er.async_get(self.hass)
                for registry_entry in tuple(registry.entities.values()):
                    if (
                        registry_entry.domain == "device_tracker"
                        and registry_entry.platform == DOMAIN
                        and registry_entry.unique_id.startswith("global_mac:")
                        and registry_entry.config_entry_id == entry_id
                    ):
                        registry.async_update_entity(
                            registry_entry.entity_id,
                            config_entry_id=self._owner,
                        )
                self.add_callbacks[self._owner](self.known_client_ids())
        self._async_observer_changed()

    @callback
    def known_client_ids(self) -> set[str]:
        """Return MAC client IDs known by any active observer or registry."""
        known = {
            client_id for store in self.stores.values() for client_id in store.clients
        }
        registry = er.async_get(self.hass)
        known.update(
            f"mac:{registry_entry.unique_id.removeprefix('global_mac:')}"
            for registry_entry in registry.entities.values()
            if registry_entry.domain == "device_tracker"
            and registry_entry.platform == DOMAIN
            and registry_entry.unique_id.startswith("global_mac:")
        )
        return known

    @callback
    def subscribe_client(
        self, client_id: str, listener: Callable[[], None]
    ) -> Callable[[], None]:
        """Subscribe a global tracker to changes affecting its MAC."""
        listeners = self._client_listeners.setdefault(client_id, set())
        listeners.add(listener)

        @callback
        def unsubscribe() -> None:
            listeners.discard(listener)
            if not listeners:
                self._client_listeners.pop(client_id, None)

        return unsubscribe

    @callback
    def state(self, client_id: str) -> str:
        """Return home, not_home, unknown, or unavailable."""
        states = []
        for store in self.stores.values():
            if not store.available:
                continue
            client = store.clients.get(client_id)
            states.append(client.state if client is not None else "absent")
        if "present" in states:
            return "home"
        if "unknown" in states:
            return "unknown"
        if not self._all_configured_observers_available():
            return "unavailable"
        return "not_home"

    @callback
    def _all_configured_observers_available(self) -> bool:
        """Require every configured observer entry to have an available store."""
        configured_ids = {
            entry.entry_id for entry in self.hass.config_entries.async_entries(DOMAIN)
        }
        return (
            bool(configured_ids)
            and configured_ids.issubset(self.stores)
            and all(self.stores[entry_id].available for entry_id in configured_ids)
        )

    @callback
    def _async_client_discovered(self, entry_id: str, client_id: str) -> None:
        """Add a newly discovered MAC and subscribe to its exact observer."""
        store = self.stores.get(entry_id)
        if store is not None:

            @callback
            def client_changed(client_id: str = client_id) -> None:
                self._async_notify_client(client_id)

            unsubscribe = store.subscribe_client(client_id, client_changed)
            self._store_unsubscribers[entry_id].append(unsubscribe)
        if self._owner is not None:
            self.add_callbacks[self._owner]({client_id})
        self._async_notify_client(client_id)

    @callback
    def _async_observer_changed(self) -> None:
        for client_id in tuple(self._client_listeners):
            self._async_notify_client(client_id)

    @callback
    def _async_notify_client(self, client_id: str) -> None:
        for listener in tuple(self._client_listeners.get(client_id, ())):
            listener()


def get_global_presence(hass: HomeAssistant) -> GlobalPresenceCoordinator:
    """Return the Home Assistant-wide global presence coordinator."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    coordinator = domain_data.get("global_presence")
    if coordinator is None:
        coordinator = GlobalPresenceCoordinator(hass)
        domain_data["global_presence"] = coordinator
    return cast(GlobalPresenceCoordinator, coordinator)
