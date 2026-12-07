"""Plugin 1.6 sections: active prayers, bank, slayer and status.

Parsing (``parser.base``), state as of now (``AccountState``) and the
sensors that show them.
"""

from __future__ import annotations

import os
import sys
import time
from unittest.mock import MagicMock

for mod_name in (
    "homeassistant",
    "homeassistant.core",
    "homeassistant.config_entries",
    "homeassistant.components",
    "homeassistant.components.http",
    "homeassistant.helpers",
    "homeassistant.helpers.dispatcher",
    "homeassistant.helpers.entity_platform",
    "homeassistant.helpers.storage",
):
    sys.modules.setdefault(mod_name, MagicMock())


class _SensorEntity:
    """Minimal stand-in for homeassistant.components.sensor.SensorEntity."""

    _attr_has_entity_name: bool = False
    _attr_name: str | None = None
    _attr_unique_id: str | None = None
    _attr_native_value = None

    @property
    def native_value(self):
        return self._attr_native_value


_sensor_mod = MagicMock()
_sensor_mod.SensorEntity = _SensorEntity
sys.modules["homeassistant.components.sensor"] = _sensor_mod
sys.modules.pop("custom_components.osrs_data.sensor", None)

_root = os.path.join(os.path.dirname(__file__), "..")
if _root not in sys.path:
    sys.path.insert(0, _root)

from custom_components.osrs_data.account_store import (  # noqa: E402
    AccountState,
    AccountStore,
)
from custom_components.osrs_data.icons import IconResolver  # noqa: E402
from custom_components.osrs_data.parser.base import parse  # noqa: E402
from custom_components.osrs_data.sensor import (  # noqa: E402
    PLUGIN_16_SENSORS,
    OsrsActivePrayersSensor,
    OsrsBankValueSensor,
    OsrsPoisonSensor,
    OsrsRunEnergySensor,
    OsrsSlayerTaskSensor,
    OsrsSpecialAttackSensor,
    OsrsStatusEffectsSensor,
    OsrsWildernessLevelSensor,
)

NOW_MS = int(time.time() * 1000)


def _payload(**player) -> dict:
    """A payload as plugin 1.6.4 sends it (README "JSON Payload Structure")."""
    return {
        "player": {
            "name": "Zezima",
            "activePrayers": {"prayers": ["PROTECT_FROM_MELEE", "PIETY"]},
            "bank": {"value": 2004500000, "readAt": 1735689000000},
            "slayer": {
                "task": "Abyssal demons",
                "location": "Catacombs of Kourend",
                "remaining": 87,
                "amount": 160,
                "points": 1234,
                "streaks": {"normal": 100, "wilderness": 12, "mortimer": 5},
            },
            "status": {
                "runEnergy": 73,
                "running": True,
                "specialAttack": 50,
                "poison": {"type": "venom", "damage": 8},
                "wilderness": {"level": 23},
                "effects": [
                    {"id": "divine_super_combat", "name": "Divine super combat",
                     "endsAt": NOW_MS + 300_000, "precision": 600},
                    {"id": "stamina", "name": "Stamina",
                     "endsAt": NOW_MS - 1_000, "precision": 6000},
                ],
            },
            **player,
        },
        "events": [],
        "state": "LOGGED_IN",
        "timestamp": NOW_MS,
    }


def _state(payload: dict | None = None) -> AccountState:
    state = AccountState("zezima", "Zezima")
    state.update_player_data(parse(payload or _payload()), player_name="Zezima")
    return state


def _sensor(cls, state: AccountState, icons: IconResolver | None = None):
    entry = MagicMock()
    entry.entry_id = "entry_1"
    sensor = cls(entry, state, "zezima")
    if icons is not None:
        sensor.hass = MagicMock()
        sensor.hass.data = {"osrs_data": {"entry_1": {"icon_resolver": icons}}}
    return sensor


class TestParse:
    def test_reads_every_section(self):
        parsed = parse(_payload())
        assert parsed["activePrayers"] == ["PROTECT_FROM_MELEE", "PIETY"]
        assert parsed["bank"] == {"value": 2004500000, "readAt": 1735689000000}
        assert parsed["slayer"] == {
            "task": "Abyssal demons",
            "location": "Catacombs of Kourend",
            "remaining": 87,
            "amount": 160,
            "points": 1234,
            "streaks": {"normal": 100, "wilderness": 12, "mortimer": 5},
        }
        status = parsed["status"]
        assert status["runEnergy"] == 73
        assert status["running"] is True
        assert status["specialAttack"] == 50
        assert status["poison"] == {"type": "venom", "damage": 8}
        assert status["wilderness"] == 23
        assert [e["id"] for e in status["effects"]] == ["divine_super_combat", "stamina"]

    def test_sections_left_out_are_absent(self):
        payload = _payload()
        for section in ("activePrayers", "bank", "slayer", "status"):
            del payload["player"][section]
        parsed = parse(payload)
        for section in ("activePrayers", "bank", "slayer", "status"):
            assert section not in parsed

    def test_no_task_and_no_wilderness(self):
        payload = _payload(
            slayer={"points": 10, "streaks": {"normal": 3}},
            status={"runEnergy": 100, "running": False, "specialAttack": 100,
                    "poison": {"type": "none"}, "effects": []},
        )
        parsed = parse(payload)
        assert parsed["slayer"]["task"] is None
        assert parsed["slayer"]["streaks"] == {"normal": 3, "wilderness": None, "mortimer": None}
        assert parsed["status"]["wilderness"] is None
        assert parsed["status"]["poison"] == {"type": "none", "damage": None}

    def test_wrong_types_are_skipped_not_fatal(self):
        payload = _payload(
            activePrayers={"prayers": "PIETY"},
            bank={"value": "lots"},
            slayer=[1, 2],
            status={"runEnergy": "x", "poison": "venom", "effects": [{"id": 5}, "x"]},
        )
        parsed = parse(payload)
        assert parsed is not None
        assert "activePrayers" not in parsed
        assert "bank" not in parsed
        assert "slayer" not in parsed
        assert parsed["status"]["runEnergy"] is None
        assert parsed["status"]["poison"]["type"] == "none"
        assert parsed["status"]["effects"] == []

    def test_unknown_effect_id_is_kept(self):
        payload = _payload(status={"effects": [
            {"id": "brand_new_potion", "name": "Brand new potion", "endsAt": NOW_MS + 5000, "precision": 600}
        ]})
        effects = parse(payload)["status"]["effects"]
        assert effects[0]["name"] == "Brand new potion"


class TestState:
    def test_section_left_out_keeps_last_value(self):
        state = _state()
        payload = _payload()
        del payload["player"]["slayer"]
        state.update_player_data(parse(payload))
        assert state.slayer["task"] == "Abyssal demons"
        assert "slayer" not in state.received_sections
        assert "status" in state.received_sections

    def test_ended_effects_are_left_out(self):
        status = _state().current_status()
        assert [e["id"] for e in status["effects"]] == ["divine_super_combat"]

    def test_offline_has_no_effects_poison_wilderness_or_prayers(self):
        state = _state()
        state.is_online = False
        status = state.current_status()
        assert status["effects"] == []
        assert status["poison"]["type"] == "none"
        assert status["wilderness"] is None
        assert status["runEnergy"] == 73
        assert state.current_prayers == []

    def test_persisted_and_restored(self):
        state = _state()
        restored = AccountStore()
        restored.load_dict([state.to_dict()])
        again = restored.get_by_hash("zezima")
        assert again.active_prayers == ["PROTECT_FROM_MELEE", "PIETY"]
        assert again.bank["value"] == 2004500000
        assert again.slayer["points"] == 1234
        assert again.status["specialAttack"] == 50

    def test_data_from_before_received_sections_marks_only_old_sections(self):
        data = AccountState("a", "A").to_dict()
        data.pop("received_sections")
        store = AccountStore()
        store.load_dict([data])
        received = store.get_by_hash("a").received_sections
        assert "status" not in received
        assert "inventory" in received


class TestSensors:
    def test_every_account_gets_them(self):
        assert len(PLUGIN_16_SENSORS) == 8
        ids = {_sensor(cls, _state())._attr_unique_id for cls in PLUGIN_16_SENSORS}
        assert len(ids) == 8

    def test_before_any_data_they_are_unknown(self):
        state = AccountState("zezima", "Zezima")
        for cls in PLUGIN_16_SENSORS:
            assert _sensor(cls, state).native_value is None, cls.__name__

    def test_active_prayers(self):
        sensor = _sensor(OsrsActivePrayersSensor, _state(), IconResolver("https://icons.example"))
        assert sensor.native_value == 2
        attrs = sensor.extra_state_attributes
        assert attrs["prayers"] == ["PROTECT_FROM_MELEE", "PIETY"]
        assert attrs["prayer_icons"]["PIETY"] == "https://icons.example/prayers/piety.png"
        assert attrs["received"] is True

    def test_bank_value(self):
        sensor = _sensor(OsrsBankValueSensor, _state())
        assert sensor.native_value == 2004500000
        assert sensor.extra_state_attributes["read_at"] == "2024-12-31T23:50:00+00:00"

    def test_slayer_task(self):
        sensor = _sensor(OsrsSlayerTaskSensor, _state())
        assert sensor.native_value == "Abyssal demons"
        attrs = sensor.extra_state_attributes
        assert attrs["killed"] == 73
        assert attrs["points"] == 1234
        assert attrs["streak"] == 100
        assert attrs["wilderness_streak"] == 12

    def test_slayer_between_tasks(self):
        state = _state(_payload(slayer={"points": 5, "streaks": {}}))
        assert _sensor(OsrsSlayerTaskSensor, state).native_value == "none"

    def test_status_sensors(self):
        state = _state()
        assert _sensor(OsrsRunEnergySensor, state).native_value == 73
        assert _sensor(OsrsRunEnergySensor, state).extra_state_attributes["running"] is True
        assert _sensor(OsrsSpecialAttackSensor, state).native_value == 50
        assert _sensor(OsrsPoisonSensor, state).native_value == "venom"
        assert _sensor(OsrsPoisonSensor, state).extra_state_attributes["damage"] == 8
        assert _sensor(OsrsWildernessLevelSensor, state).native_value == 23
        effects = _sensor(OsrsStatusEffectsSensor, state)
        assert effects.native_value == 1
        assert effects.extra_state_attributes["effects"][0]["id"] == "divine_super_combat"

    def test_outside_the_wilderness_is_level_0(self):
        payload = _payload()
        del payload["player"]["status"]["wilderness"]
        sensor = _sensor(OsrsWildernessLevelSensor, _state(payload))
        assert sensor.native_value == 0
        assert sensor.extra_state_attributes["in_wilderness"] is False
