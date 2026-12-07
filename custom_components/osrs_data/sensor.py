"""Per-account sensor entities for the OSRS Data integration."""

from __future__ import annotations

import logging
import re
from typing import Any

from datetime import datetime, timezone

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .account_store import AccountState
from .const import (
    DOMAIN,
    DATA_ACCOUNT_STORE,
    DATA_HISTORY_STORE,
    DATA_ICON_RESOLVER,
    DATA_HUB,
    DATA_RECEIVER_DEVICE_ID,
    SIGNAL_ACCOUNT_UPDATED,
    SIGNAL_HUB_UPDATED,
)
from .device import receiver_device_info, via_receiver_device
from .icons import IconResolver
from .parser.base import EQUIPMENT_SLOTS

# Number of recent history entries surfaced on the "Last …" sensors.
_RECENT_HISTORY_LIMIT = 10

_LOGGER = logging.getLogger(__name__)


_MAX_SLUG_LENGTH = 48


def _slugify_account(account_hash: str) -> str:
    """Create a short, entity-safe slug from an account identifier."""
    return re.sub(r"[^a-z0-9]+", "_", account_hash.lower()).strip("_")[:_MAX_SLUG_LENGTH]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up OSRS Data sensors from a config entry."""
    async_add_entities([OsrsStatusSensor(entry)])

    known_accounts: set[str] = set()
    known_detail_keys: dict[str, set[str]] = {}
    known_event_total_keys: dict[str, set[str]] = {}

    @callback
    def _handle_account_update(account_hash: str) -> None:
        """Create entities for a new account, or update existing ones."""
        store = hass.data[DOMAIN][entry.entry_id][DATA_ACCOUNT_STORE]
        state = store.get_by_hash(account_hash)
        if state is None:
            return

        slug = _slugify_account(account_hash)
        new_entities: list[SensorEntity] = []

        if account_hash not in known_accounts:
            known_accounts.add(account_hash)
            known_detail_keys[account_hash] = set()
            known_event_total_keys[account_hash] = set()

            new_entities.append(OsrsPlayerInfoSensor(entry, state, slug))
            new_entities.append(OsrsInventorySensor(entry, state, slug))
            new_entities.append(OsrsEquipmentSensor(entry, state, slug))
            new_entities.append(OsrsHealthSensor(entry, state, slug))
            new_entities.append(OsrsPrayerPointsSensor(entry, state, slug))
            new_entities.append(OsrsLocationSensor(entry, state, slug))
            new_entities.append(OsrsSpellbookSensor(entry, state, slug))
            new_entities.append(OsrsGameStateSensor(entry, state, slug))
            new_entities.append(OsrsTotalLevelSensor(entry, state, slug))
            new_entities.append(OsrsCombatLevelSensor(entry, state, slug))
            new_entities.append(OsrsLastDeathSensor(entry, state, slug))
            new_entities.append(OsrsLastLootSensor(entry, state, slug))
            new_entities.append(OsrsLastCollectionLogSensor(entry, state, slug))
            new_entities.extend(
                sensor_class(entry, state, slug) for sensor_class in PLUGIN_16_SENSORS
            )

        # Create detail sensors for any new keys (skill xp & level)
        for key in state.detail_sensors:
            if key not in known_detail_keys[account_hash]:
                known_detail_keys[account_hash].add(key)
                new_entities.append(
                    OsrsAccountDetailSensor(entry, state, slug, key)
                )

        # Create event total sensors for any new event types
        for ev_key in state.event_totals:
            if ev_key not in known_event_total_keys[account_hash]:
                known_event_total_keys[account_hash].add(ev_key)
                new_entities.append(
                    OsrsEventTotalSensor(entry, state, slug, ev_key)
                )

        if new_entities:
            async_add_entities(new_entities)

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_ACCOUNT_UPDATED, _handle_account_update)
    )


# ── Status sensor ──────────────────────────────────────────────────


class OsrsStatusSensor(SensorEntity):
    """Simple status sensor for the integration."""

    _attr_has_entity_name = True
    _attr_name = "Status"

    def __init__(self, entry: ConfigEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_status"
        self._attr_native_value = "ready"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return API endpoints for setup, and the hub connection's state."""
        attrs: dict[str, Any] = {
            "events_endpoint": "/api/osrs-data/events",
            "pair_endpoint": "/api/osrs-data/pair",
        }
        hub = (_entry_data(self) or {}).get(DATA_HUB)
        if hub is not None:
            attrs.update(hub.attributes())
        return attrs

    @property
    def device_info(self):
        return receiver_device_info(self._entry)

    @callback
    def _handle_hub_update(self) -> None:
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_HUB_UPDATED, self._handle_hub_update
            )
        )


# ── Per-account device helpers ──────────────────────────────────────


def _entry_data(sensor: SensorEntity) -> dict[str, Any] | None:
    """Return the config entry's runtime data, or None before it's added."""
    hass = getattr(sensor, "hass", None)
    if hass is None:
        return None
    entry_data = hass.data.get(DOMAIN, {}).get(sensor._entry.entry_id)  # type: ignore[attr-defined]
    return entry_data if isinstance(entry_data, dict) else None


def _icon_resolver(sensor: SensorEntity) -> IconResolver | None:
    """Return the entry's icon resolver, or None when icons are off."""
    entry_data = _entry_data(sensor)
    if entry_data is None:
        return None
    resolver = entry_data.get(DATA_ICON_RESOLVER)
    if isinstance(resolver, IconResolver) and resolver.enabled:
        return resolver
    return None


def _with_icon(item: Any, icons: IconResolver | None) -> Any:
    """Return a copy of an item dict with an ``icon`` URL.

    The URL takes the quantity into account (coins show the right
    stack). The stored dict is never changed. An item without a known
    id, or any item while icons are off, is returned as is (no ``icon``).
    """
    if icons is None or not isinstance(item, dict):
        return item
    url = icons.item_url(item.get("id"), item.get("quantity", 1))
    return {**item, "icon": url} if url else item


def _items_with_icons(items: Any, icons: IconResolver | None) -> Any:
    """Apply :func:`_with_icon` to every item of a list."""
    if icons is None or not isinstance(items, list):
        return items
    return [_with_icon(item, icons) for item in items]


def _account_device_info(entity: Any) -> dict[str, Any]:
    """Build device_info for the per-account device of an account entity."""
    entry: ConfigEntry = entity._entry
    state: AccountState = entity._state
    entry_data = _entry_data(entity) or {}
    info: dict[str, Any] = {
        "identifiers": {(DOMAIN, state.account_hash)},
        "name": f"OSRS {state.player_name}",
        "manufacturer": "RuneLite",
        "model": "OSRS Account",
        **via_receiver_device(entry, entry_data.get(DATA_RECEIVER_DEVICE_ID)),
    }
    if state.plugin_version:
        # HA Exporter plugin version (X-Osrs-Exporter-Version header)
        info["sw_version"] = state.plugin_version
    return info


# ── Player info sensor ──────────────────────────────────────────────


class OsrsPlayerInfoSensor(SensorEntity):
    """Sensor whose state is the player name, attributes hold account info."""

    _attr_has_entity_name = True
    _attr_name = "Player Info"

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_player_info"

    @property
    def native_value(self) -> str | None:
        return self._state.player_name

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {"display_name": self._state.player_name}
        if self._state.previous_names:
            attrs["previous_names"] = self._state.previous_names
        if self._state.account_type:
            attrs["account_type"] = self._state.account_type
        if self._state.world is not None:
            attrs["world"] = self._state.world
        if self._state.world_types:
            attrs["world_types"] = self._state.world_types
        if self._state.last_update:
            attrs["last_update"] = self._state.last_update
        if self._state.plugin_version:
            attrs["plugin_version"] = self._state.plugin_version
        if self._state.events:
            attrs["events"] = self._state.events
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


# ── Inventory sensor ────────────────────────────────────────────────


class OsrsInventorySensor(SensorEntity):
    """Single sensor whose attributes hold the entire inventory dump."""

    _attr_has_entity_name = True
    _attr_name = "Inventory"

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_inventory"

    @property
    def native_value(self) -> int:
        """Number of occupied inventory slots."""
        return len(self._state.inventory)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "items": _items_with_icons(self._state.inventory, _icon_resolver(self)),
            "slots_used": len(self._state.inventory),
            "slots_total": 28,
            "received": "inventory" in self._state.received_sections,
        }
        if self._state.last_update:
            attrs["last_update"] = self._state.last_update
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


# ── Spellbook sensor ─────────────────────────────────────────────────


class OsrsSpellbookSensor(SensorEntity):
    """Sensor whose state is the spellbook name, attribute holds the id."""

    _attr_has_entity_name = True
    _attr_name = "Spellbook"

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_spellbook"

    @property
    def native_value(self) -> str:
        """Active spellbook name."""
        return self._state.spellbook.get("name", "")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "id": self._state.spellbook.get("id", 0),
            "received": "spellbook" in self._state.received_sections,
        }
        if self._state.last_update:
            attrs["last_update"] = self._state.last_update
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


# ── Location sensor ──────────────────────────────────────────────────


class OsrsLocationSensor(SensorEntity):
    """Sensor whose state is the tile coordinates, attributes hold x/y/plane."""

    _attr_has_entity_name = True
    _attr_name = "Location"

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_location"

    @property
    def native_value(self) -> str:
        """Tile coordinates as 'x, y'."""
        loc = self._state.location
        return f"{loc.get('x', 0)}, {loc.get('y', 0)}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        loc = self._state.location
        attrs: dict[str, Any] = {
            "x": loc.get("x", 0),
            "y": loc.get("y", 0),
            "plane": loc.get("plane", 0),
            "received": "location" in self._state.received_sections,
        }
        if self._state.last_update:
            attrs["last_update"] = self._state.last_update
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


# ── Prayer Points sensor ─────────────────────────────────────────────


class OsrsPrayerPointsSensor(SensorEntity):
    """Sensor whose state is current prayer points, attributes hold current/max."""

    _attr_has_entity_name = True
    _attr_name = "Prayer Points"

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_prayer_points"

    @property
    def native_value(self) -> int:
        """Current prayer points."""
        return self._state.prayer_points.get("current", 0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "current": self._state.prayer_points.get("current", 0),
            "max": self._state.prayer_points.get("max", 0),
            "received": "prayerPoints" in self._state.received_sections,
        }
        if self._state.last_update:
            attrs["last_update"] = self._state.last_update
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


# ── Health sensor ────────────────────────────────────────────────────


class OsrsHealthSensor(SensorEntity):
    """Sensor whose state is current HP, attributes hold current/max."""

    _attr_has_entity_name = True
    _attr_name = "Health"

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_health"

    @property
    def native_value(self) -> int:
        """Current hitpoints."""
        return self._state.health.get("current", 0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "current": self._state.health.get("current", 0),
            "max": self._state.health.get("max", 0),
            "received": "health" in self._state.received_sections,
        }
        if self._state.last_update:
            attrs["last_update"] = self._state.last_update
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


# ── Equipment sensor ────────────────────────────────────────────────


class OsrsEquipmentSensor(SensorEntity):
    """Single sensor whose attributes hold per-slot equipment data."""

    _attr_has_entity_name = True
    _attr_name = "Equipment"

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_equipment"

    @property
    def native_value(self) -> int:
        """Number of equipped slots."""
        return sum(1 for v in self._state.equipment.values() if v)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        # Always include all known slots; missing slots are empty dicts
        # (also with icons on, so ``if item`` still means "equipped").
        icons = _icon_resolver(self)
        attrs: dict[str, Any] = {}
        for slot in EQUIPMENT_SLOTS:
            attrs[slot] = _with_icon(self._state.equipment.get(slot, {}), icons)
        if icons is not None:
            # Empty-slot silhouettes, for the slots that have one.
            attrs["slot_icons"] = {
                slot: url for slot in EQUIPMENT_SLOTS if (url := icons.slot_url(slot))
            }
        attrs["received"] = "equipment" in self._state.received_sections
        if self._state.last_update:
            attrs["last_update"] = self._state.last_update
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


# ── Game State sensor ───────────────────────────────────────────────


class OsrsGameStateSensor(SensorEntity):
    """Sensor whose state is the RuneLite client game state."""

    _attr_has_entity_name = True
    _attr_name = "Game State"

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_game_state"

    @property
    def native_value(self) -> str:
        """Current game state."""
        return self._state.game_state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self._state.last_update:
            attrs["last_update"] = self._state.last_update
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


# ── Total Level sensor ──────────────────────────────────────────────


class OsrsTotalLevelSensor(SensorEntity):
    """Sum of all skill levels; total XP in an attribute."""

    _attr_has_entity_name = True
    _attr_name = "Total Level"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_total_level"

    @property
    def native_value(self) -> int:
        return self._state.total_level

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "total_xp": self._state.total_xp,
            "skill_count": len(self._state.skills),
        }
        if self._state.last_update:
            attrs["last_update"] = self._state.last_update
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


# ── Combat Level sensor ─────────────────────────────────────────────


class OsrsCombatLevelSensor(SensorEntity):
    """OSRS combat level computed from combat skill levels."""

    _attr_has_entity_name = True
    _attr_name = "Combat Level"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_combat_level"

    @property
    def native_value(self) -> int | None:
        return self._state.combat_level

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self._state.last_update:
            attrs["last_update"] = self._state.last_update
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


# ── Last Death / Last Loot sensors ──────────────────────────────────


def _recent_history(
    sensor: SensorEntity, account_key: str, event_type: str
) -> list[dict[str, Any]]:
    """Return the most recent history entries for an account + event type."""
    entry_data = _entry_data(sensor)
    if entry_data is None:
        return []
    history_store = entry_data.get(DATA_HISTORY_STORE)
    if history_store is None:
        return []
    entries = history_store.get_or_create(account_key).get(event_type)
    return list(reversed(entries[-_RECENT_HISTORY_LIMIT:]))


class OsrsLastDeathSensor(SensorEntity):
    """Details of the player's most recent death."""

    _attr_has_entity_name = True
    _attr_name = "Last Death"

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_last_death"

    @property
    def native_value(self) -> str | None:
        death = self._state.last_death
        if not death:
            return None
        return death.get("killerName") or "Unknown"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        death = self._state.last_death
        attrs: dict[str, Any] = {}
        if death:
            icons = _icon_resolver(self)
            attrs.update(
                {
                    "value_lost": death.get("valueLost", 0),
                    "danger": death.get("danger"),
                    "killer_name": death.get("killerName"),
                    "killer_npc_id": death.get("killerNpcId"),
                    "kept_items": _items_with_icons(death.get("keptItems", []), icons),
                    "lost_items": _items_with_icons(death.get("lostItems", []), icons),
                    "location": death.get("location"),
                    "timestamp": death.get("timestamp"),
                }
            )
        attrs["recent"] = _recent_history(self, self._state.account_hash, "DEATH")
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


class OsrsLastLootSensor(SensorEntity):
    """Details of the player's most recent loot drop."""

    _attr_has_entity_name = True
    _attr_name = "Last Loot"

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_last_loot"

    @staticmethod
    def _notable_item(loot: dict[str, Any]) -> dict[str, Any] | None:
        """The highest-value item, else the first item (if it has a name)."""
        highest = loot.get("highestValueItem")
        if isinstance(highest, dict) and highest.get("name"):
            return highest
        items = loot.get("items")
        if isinstance(items, list) and items:
            first = items[0]
            if isinstance(first, dict) and first.get("name"):
                return first
        return None

    @property
    def native_value(self) -> str | None:
        """The most notable item from the drop (not the NPC/source)."""
        loot = self._state.last_loot
        if not loot:
            return None
        item = self._notable_item(loot)
        if item is not None:
            return item["name"]
        source = loot.get("source")
        if isinstance(source, dict) and source.get("text"):
            return source["text"]
        return "Loot"

    @property
    def entity_picture(self) -> str | None:
        """Icon of the item the state names."""
        loot = self._state.last_loot
        icons = _icon_resolver(self)
        if not loot or icons is None:
            return None
        item = self._notable_item(loot)
        if item is None:
            return None
        return icons.item_url(item.get("id"), item.get("quantity", 1))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        loot = self._state.last_loot
        attrs: dict[str, Any] = {}
        if loot:
            icons = _icon_resolver(self)
            attrs.update(
                {
                    "total_value": loot.get("totalValue", 0),
                    "highest_value_item": _with_icon(loot.get("highestValueItem"), icons),
                    "items": _items_with_icons(loot.get("items", []), icons),
                    "source": loot.get("source"),
                    "type": loot.get("type"),
                    "npc_id": loot.get("npcId"),
                    "timestamp": loot.get("timestamp"),
                }
            )
        attrs["recent"] = _recent_history(self, self._state.account_hash, "LOOT")
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


class OsrsLastCollectionLogSensor(SensorEntity):
    """The player's most recent new collection log item."""

    _attr_has_entity_name = True
    _attr_name = "Last Collection Log"

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_last_collection_log"

    @property
    def native_value(self) -> str | None:
        item = self._state.last_collection_log
        if not item:
            return None
        return item.get("itemName") or "Unknown item"

    @property
    def entity_picture(self) -> str | None:
        """Icon of the item (the plugin sends itemId -1 when it's unknown)."""
        item = self._state.last_collection_log
        icons = _icon_resolver(self)
        if not item or icons is None:
            return None
        return icons.item_url(item.get("itemId"))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        item = self._state.last_collection_log
        attrs: dict[str, Any] = {}
        if item:
            item_id = item.get("itemId")
            attrs.update(
                {
                    # The plugin sends -1 when the name can't be matched
                    "item_id": item_id if isinstance(item_id, int) and item_id >= 0 else None,
                    "value": item.get("value", 0),
                    "kill_count": item.get("killCount"),
                    "timestamp": item.get("timestamp"),
                }
            )
        attrs["recent"] = _recent_history(self, self._state.account_hash, "COLLECTIONLOG")
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


# ── Detail sensors ──────────────────────────────────────────────────


_MAX_DETAIL_SLUG_LENGTH = 64


def _slugify_detail_key(key: str) -> str:
    """Create an entity-safe slug from a detail sensor key."""
    return re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")[:_MAX_DETAIL_SLUG_LENGTH]


class OsrsAccountDetailSensor(SensorEntity):
    """Dynamic sensor for a specific detail (skill xp, skill level, etc.)."""

    _attr_has_entity_name = True

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
        detail_key: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._detail_key = detail_key
        detail_slug = _slugify_detail_key(detail_key)
        self._attr_unique_id = f"{state.account_hash}_detail_{detail_slug}"
        self._attr_name = detail_key

    @property
    def native_value(self):
        detail = self._state.detail_sensors.get(self._detail_key)
        if detail is None:
            return None
        return detail.get("value")

    @property
    def entity_picture(self) -> str | None:
        """Skill icon; None for a key that isn't one of the game's skills."""
        icons = _icon_resolver(self)
        return icons.skill_url(self._detail_key) if icons else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        detail = self._state.detail_sensors.get(self._detail_key)
        if detail is None:
            return {}
        attrs: dict[str, Any] = {}
        if detail.get("attributes"):
            attrs.update(detail["attributes"])
        if detail.get("last_update"):
            attrs["last_update"] = detail["last_update"]
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


# ── Event total sensors ─────────────────────────────────────────────


class OsrsEventTotalSensor(SensorEntity):
    """Sensor that tracks the total count of a specific event type per account."""

    _attr_has_entity_name = True

    def __init__(
        self,
        entry: ConfigEntry,
        state: AccountState,
        slug: str,
        event_type: str,
    ) -> None:
        self._entry = entry
        self._state = state
        self._event_type = event_type
        event_slug = _slugify_detail_key(event_type)
        self._attr_unique_id = f"{state.account_hash}_event_{event_slug}_total"
        self._attr_name = f"{event_type} Total"

    @property
    def native_value(self) -> int:
        """Total number of events received."""
        entry = self._state.event_totals.get(self._event_type)
        if entry is None:
            return 0
        return entry.get("count", 0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        entry = self._state.event_totals.get(self._event_type)
        if entry is None:
            return {}
        attrs: dict[str, Any] = {}
        if entry.get("last_fired"):
            attrs["last_fired"] = entry["last_fired"]
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


# ── Plugin 1.6 sensors: prayers, bank, slayer, status ─────────────


def _ms_to_iso(value: Any) -> str | None:
    """Epoch millis → ISO UTC, or None."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


class _AccountSensor(SensorEntity):
    """An account sensor that follows the account's updates.

    Subclasses set ``_attr_name``, ``_key`` (the unique_id suffix) and
    ``_section`` (the parsed section whose ``received`` flag they show).
    """

    _attr_has_entity_name = True
    _key: str = ""
    _section: str | None = None

    def __init__(self, entry: ConfigEntry, state: AccountState, slug: str) -> None:
        self._entry = entry
        self._state = state
        self._attr_unique_id = f"{state.account_hash}_{self._key}"

    def _base_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if self._section is not None:
            attrs["received"] = self._section in self._state.received_sections
        if self._state.last_update:
            attrs["last_update"] = self._state.last_update
        return attrs

    @property
    def device_info(self) -> dict[str, Any]:
        return _account_device_info(self)

    @callback
    def _handle_update(self, account_hash: str) -> None:
        if account_hash == self._state.account_hash:
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_ACCOUNT_UPDATED, self._handle_update
            )
        )


class OsrsActivePrayersSensor(_AccountSensor):
    """Number of prayers that are on; ``prayers`` names them."""

    _attr_name = "Active Prayers"
    _attr_icon = "mdi:hands-pray"
    _key = "active_prayers"
    _section = "activePrayers"

    @property
    def native_value(self) -> int | None:
        prayers = self._state.current_prayers
        return None if prayers is None else len(prayers)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        prayers = self._state.current_prayers or []
        attrs = {"prayers": prayers, **self._base_attributes()}
        icons = _icon_resolver(self)
        if icons is not None:
            attrs["prayer_icons"] = {p: icons.prayer_url(p) for p in prayers}
        return attrs


class OsrsBankValueSensor(_AccountSensor):
    """The bank's GE value as the plugin last read it (when the bank was open)."""

    _attr_name = "Bank Value"
    _attr_icon = "mdi:bank"
    _attr_native_unit_of_measurement = "gp"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _key = "bank_value"
    _section = "bank"

    @property
    def native_value(self) -> int | None:
        bank = self._state.bank
        return bank.get("value") if bank else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = self._base_attributes()
        bank = self._state.bank
        if bank:
            attrs["read_at"] = _ms_to_iso(bank.get("readAt"))
        return attrs


class OsrsSlayerTaskSensor(_AccountSensor):
    """The slayer task (``none`` between tasks), with points and streaks."""

    _attr_name = "Slayer Task"
    _attr_icon = "mdi:sword-cross"
    _key = "slayer_task"
    _section = "slayer"

    @property
    def native_value(self) -> str | None:
        slayer = self._state.slayer
        if slayer is None:
            return None
        return slayer.get("task") or "none"

    @property
    def entity_picture(self) -> str | None:
        icons = _icon_resolver(self)
        return icons.skill_url("slayer") if icons else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = self._base_attributes()
        slayer = self._state.slayer
        if not slayer:
            return attrs
        remaining, amount = slayer.get("remaining"), slayer.get("amount")
        streaks = slayer.get("streaks") or {}
        attrs.update({
            "location": slayer.get("location"),
            "remaining": remaining,
            "amount": amount,
            "killed": (
                amount - remaining
                if isinstance(amount, int) and isinstance(remaining, int)
                else None
            ),
            "points": slayer.get("points"),
            "streak": streaks.get("normal"),
            "wilderness_streak": streaks.get("wilderness"),
            "mortimer_streak": streaks.get("mortimer"),
        })
        return attrs


class _StatusSensor(_AccountSensor):
    """A sensor on ``player.status`` as it stands now (see AccountState)."""

    _section = "status"

    def _status(self) -> dict[str, Any] | None:
        return self._state.current_status()


class OsrsRunEnergySensor(_StatusSensor):
    _attr_name = "Run Energy"
    _attr_icon = "mdi:run"
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _key = "run_energy"

    @property
    def native_value(self) -> int | None:
        status = self._status()
        return status.get("runEnergy") if status else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = self._base_attributes()
        status = self._status()
        if status:
            attrs["running"] = status.get("running")
        return attrs


class OsrsSpecialAttackSensor(_StatusSensor):
    _attr_name = "Special Attack"
    _attr_icon = "mdi:lightning-bolt"
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _key = "special_attack"

    @property
    def native_value(self) -> int | None:
        status = self._status()
        return status.get("specialAttack") if status else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._base_attributes()


class OsrsPoisonSensor(_StatusSensor):
    """``none``, ``poison`` or ``venom``; ``damage`` is the next hit."""

    _attr_name = "Poison"
    _attr_icon = "mdi:bottle-tonic-skull"
    _key = "poison"

    @property
    def native_value(self) -> str | None:
        status = self._status()
        if not status:
            return None
        return (status.get("poison") or {}).get("type", "none")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = self._base_attributes()
        status = self._status()
        if status:
            attrs["damage"] = (status.get("poison") or {}).get("damage")
        return attrs


class OsrsWildernessLevelSensor(_StatusSensor):
    """The wilderness level; 0 outside it."""

    _attr_name = "Wilderness Level"
    _attr_icon = "mdi:skull-crossbones"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _key = "wilderness_level"

    @property
    def native_value(self) -> int | None:
        status = self._status()
        if not status:
            return None
        return status.get("wilderness") or 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = self._base_attributes()
        status = self._status()
        if status:
            attrs["in_wilderness"] = bool(status.get("wilderness"))
        return attrs


class OsrsStatusEffectsSensor(_StatusSensor):
    """Number of effects running (potions, immunities, teleblock, …)."""

    _attr_name = "Status Effects"
    _attr_icon = "mdi:flask"
    _key = "status_effects"

    @property
    def native_value(self) -> int | None:
        status = self._status()
        return None if status is None else len(status.get("effects") or [])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = self._base_attributes()
        status = self._status()
        attrs["effects"] = [
            {
                "id": effect.get("id"),
                "name": effect.get("name"),
                "ends_at": _ms_to_iso(effect.get("endsAt")),
                "precision": effect.get("precision"),
            }
            for effect in ((status or {}).get("effects") or [])
        ]
        return attrs


# Created for every account, next to the sensors above.
PLUGIN_16_SENSORS: tuple[type[_AccountSensor], ...] = (
    OsrsActivePrayersSensor,
    OsrsBankValueSensor,
    OsrsSlayerTaskSensor,
    OsrsRunEnergySensor,
    OsrsSpecialAttackSensor,
    OsrsPoisonSensor,
    OsrsWildernessLevelSensor,
    OsrsStatusEffectsSensor,
)
