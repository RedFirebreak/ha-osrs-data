"""Hub mode (hub.py): a hub's /snapshot and /events read as plugin data."""

from __future__ import annotations

import asyncio
import copy
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

for mod_name in (
    "homeassistant",
    "homeassistant.core",
    "homeassistant.config_entries",
    "homeassistant.components",
    "homeassistant.components.http",
    "homeassistant.components.sensor",
    "homeassistant.helpers",
    "homeassistant.helpers.dispatcher",
    "homeassistant.helpers.entity_platform",
    "homeassistant.helpers.storage",
):
    sys.modules.setdefault(mod_name, MagicMock())

_root = os.path.join(os.path.dirname(__file__), "..")
if _root not in sys.path:
    sys.path.insert(0, _root)

from custom_components.osrs_data.account_store import (  # noqa: E402
    SOURCE_HUB,
    AccountStore,
)
from custom_components.osrs_data.hub import (  # noqa: E402
    MAX_BACKOFF,
    STATUS_OK,
    STATUS_RATE_LIMITED,
    STATUS_UNAUTHORIZED,
    HubError,
    HubPoller,
    HubState,
    apply_hub_account,
    hub_event_to_plugin,
    normalize_hub_url,
    parse_hub_account,
)
from custom_components.osrs_data.parser.base import parse  # noqa: E402

LAST_SEEN = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat().replace("+00:00", "Z")
ENDS_AT = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")

# One account of GET /api/v1/snapshot for a key with every category
# (osrs-data-hub docs/API.md).
ACCOUNT = {
    "id": "oC8RsqiTuyak",
    "name": "Alpha Main",
    "type": 0,
    "type_label": "Normal",
    "owner": {"name": "Owner", "discord_id": "100000000000000042"},
    "categories": ["stats", "events", "activity", "location_live", "equipment", "inventory"],
    "online": True,
    "world": 302,
    "special_world": False,
    "game_state": "LOGGED_IN",
    "last_seen": LAST_SEEN,
    "hp": {"current": 85, "max": 99},
    "prayer": {"current": 52, "max": 70},
    "spellbook": "lunar",
    "active_prayers": ["PROTECT_FROM_MELEE", "PIETY"],
    "slayer": {
        "task": {"name": "Abyssal demons", "location": None, "remaining": 87, "amount": 160},
        "points": 1234,
        "streaks": {"normal": 99, "wilderness": 12, "mortimer": 5},
    },
    "status": {
        "run_energy": 73,
        "running": True,
        "special_attack": 50,
        "poison": {"type": "venom", "damage": 8},
        "wilderness_level": 23,
        "effects": [{"id": "stamina", "name": "Stamina", "ends_at": ENDS_AT, "precision_ms": 6000}],
    },
    "location": {"x": 3164, "y": 3487, "plane": 0, "is_on_boat": False, "stale": False, "updated_at": LAST_SEEN},
    "skills": {
        "total_level": 2372,
        "overall_xp": 534951983,
        "skills": [
            {"skill": "Overall", "level": 2372, "real_level": 2372, "xp": 534951983},
            {"skill": "Attack", "level": 108, "real_level": 99, "xp": 34517847},
        ],
    },
    "equipment": {"value": 500000, "items": [
        {"id": 12954, "name": "Dragon defender", "quantity": 1, "ge_price": 500000, "ha_price": 68000,
         "equipment_slot": "SHIELD", "inventory_slot": None},
    ]},
    "bank": {"value": 2847193650, "read_at": "2026-12-06T18:02:11.000Z"},
    "world_types": ["MEMBERS", "PVP"],
    "inventory": {"value": 1650900, "items": [
        {"id": 4151, "name": "Abyssal whip", "quantity": 1, "ge_price": 1650000, "ha_price": 72000,
         "equipment_slot": None, "inventory_slot": 0},
        {"id": 385, "name": "Shark", "quantity": 1, "ge_price": 900, "ha_price": 60,
         "equipment_slot": None, "inventory_slot": 27},
    ]},
}

# One entry of GET /api/v1/events: ``data`` is the plugin's event.
EVENT = {
    "id": "01a0ed84-1827-7008-ad3e-ffb85a03171a",
    "type": "loot",
    "account": {"id": "oC8RsqiTuyak", "name": "Alpha Main"},
    "occurred_at": "2026-09-29T14:13:40.046Z",
    "received_at": "2026-09-29T14:13:42.046Z",
    "value_gp": 35237280,
    "data": {
        "type": "loot",
        "eventId": "d57690f0-0000-4000-8000-000000000001",
        "timestamp": 1790691220046,
        "data": {"type": "NPC", "npcId": 3162, "totalValue": 35237280, "items": []},
    },
}


class TestConvert:
    def test_account_becomes_plugin_data(self):
        parsed = parse_hub_account(ACCOUNT)
        assert parsed["name"] == "Alpha Main"
        assert parsed["accountType"] == "0"
        assert parsed["world"] == "302"
        assert parsed["state"] == "LOGGED_IN"
        assert parsed["online"] is True
        assert parsed["health"] == {"current": 85, "max": 99}
        assert parsed["prayerPoints"] == {"current": 52, "max": 70}
        assert parsed["spellbook"] == {"id": 2, "name": "lunar"}
        assert parsed["location"] == {"x": 3164, "y": 3487, "plane": 0}
        # Real level, and no "Overall"
        assert parsed["skills"] == {"Attack": {"xp": 34517847, "level": 99}}
        assert parsed["equipment"]["SHIELD"]["name"] == "Dragon defender"
        assert [i.get("inventorySlot") for i in parsed["inventory"]] == [0, 27]
        assert parsed["inventory"][0]["gePrice"] == 1650000
        assert parsed["activePrayers"] == ["PROTECT_FROM_MELEE", "PIETY"]
        assert parsed["slayer"]["task"] == "Abyssal demons"
        assert parsed["slayer"]["streaks"]["normal"] == 99
        assert parsed["status"]["runEnergy"] == 73
        assert parsed["status"]["poison"] == {"type": "venom", "damage": 8}
        assert parsed["status"]["wilderness"] == 23
        assert parsed["status"]["effects"][0]["id"] == "stamina"
        assert parsed["status"]["effects"][0]["precision"] == 6000
        # Hub D-146
        assert parsed["bank"] == {"value": 2847193650, "readAt": 1796580131000}
        assert parsed["worldTypes"] == ["MEMBERS", "PVP"]

    def test_sections_the_key_cant_read_are_left_out(self):
        account = {
            k: v for k, v in ACCOUNT.items() if k not in ("inventory", "location", "skills", "bank")
        }
        account["equipment"] = None  # readable, never sent
        parsed = parse_hub_account(account)
        for section in ("inventory", "location", "equipment", "bank"):
            assert section not in parsed
        assert parsed["skills"] == {}

    def test_offline_without_game_state(self):
        account = {**ACCOUNT, "online": False, "game_state": None}
        parsed = parse_hub_account(account)
        assert parsed["online"] is False
        assert parsed["state"] == "LOGIN_SCREEN"

    def test_service_key_hash_is_passed_on(self):
        parsed = parse_hub_account({**ACCOUNT, "account_hash": "de731bc0"})
        assert parsed["accountHash"] == "de731bc0"

    def test_event_passes_the_plugin_event_on(self):
        assert hub_event_to_plugin(EVENT) is EVENT["data"]

    def test_event_without_plugin_data(self):
        event = {**EVENT, "type": "level_up", "data": None}
        built = hub_event_to_plugin(event)
        assert built["type"] == "levelUp"
        assert built["eventId"] == EVENT["id"]

    def test_hub_url_is_normalized(self):
        assert normalize_hub_url(" https://hub.example.com/api/v1/ ") == "https://hub.example.com"
        assert normalize_hub_url("https://hub.example.com/") == "https://hub.example.com"


class TestApply:
    def test_creates_an_account_read_from_the_hub(self):
        store = AccountStore()
        acct = apply_hub_account(store, ACCOUNT)
        assert acct.player_name == "Alpha Main"
        assert acct.source == SOURCE_HUB
        assert acct.hub_account_id == "oC8RsqiTuyak"
        assert acct.is_online is True
        assert acct.health["current"] == 85
        assert acct.last_seen.isoformat().startswith(LAST_SEEN[:19])

    def test_hub_decides_offline(self):
        store = AccountStore()
        acct = apply_hub_account(store, {**ACCOUNT, "online": False})
        assert acct.is_online is False
        assert acct.offline_reason == "offline"

    def test_joins_an_account_that_was_paired_directly(self):
        store = AccountStore()
        direct = store.get_or_create(None, "Alpha Main", plugin_hash="de731bc0")
        direct.update_player_data(parse({"player": {"name": "Alpha Main"}}), player_name="Alpha Main")
        direct.last_direct_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        acct = apply_hub_account(store, ACCOUNT)
        assert acct is direct
        assert len(store.accounts) == 1

    def test_a_paired_client_that_is_sending_wins(self):
        store = AccountStore()
        direct = store.get_or_create(None, "Alpha Main")
        direct.update_player_data(
            parse({"player": {"name": "Alpha Main", "health": {"current": 99, "max": 99}}}),
            player_name="Alpha Main",
        )
        assert apply_hub_account(store, ACCOUNT) is None
        assert direct.health["current"] == 99
        assert direct.hub_account_id == "oC8RsqiTuyak"

    def test_renamed_on_the_hub_stays_one_account(self):
        store = AccountStore()
        first = apply_hub_account(store, ACCOUNT)
        renamed = apply_hub_account(store, {**ACCOUNT, "name": "Alpha Renamed"})
        assert renamed is first
        assert first.player_name == "Alpha Renamed"
        assert first.previous_names == ["Alpha Main"]

    def test_hub_id_survives_a_restart(self):
        store = AccountStore()
        apply_hub_account(store, ACCOUNT)
        again = AccountStore()
        again.load_dict(store.to_dict())
        assert again.find_by_hub_id("oC8RsqiTuyak").player_name == "Alpha Main"


class FakeClient:
    """Answers HubClient.get from a list of (path, answer) in order."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    async def get(self, path, params=None, etag=None):
        self.calls.append((path, params, etag))
        expected, answer = self.answers.pop(0)
        assert expected == path, (expected, path)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def me(self):
        _status, body, _etag = await self.get("/me")
        return body["data"]


ME = (200, {"data": {"key": {"name": "Home Assistant", "categories": ["activity", "events"]},
                     "visible_accounts": 1}}, None)


def _poller(client, store=None, state=None):
    received = {"accounts": [], "events": [], "states": 0}
    poller = HubPoller(
        client,
        state or HubState("https://hub.example.com"),
        store or AccountStore(),
        10,
        lambda accounts: received["accounts"].extend(accounts),
        lambda acct, event: received["events"].append((acct.player_name, event)),
        lambda: received.__setitem__("states", received["states"] + 1),
    )
    return poller, received


def _run(coro):
    return asyncio.run(coro)


class TestPoller:
    def test_first_poll_reads_snapshot_and_starts_events_at_now(self):
        client = FakeClient([
            ("/me", ME),
            ("/snapshot", (200, {"data": [ACCOUNT]}, 'W/"1"')),
            ("/events", (200, {"data": [], "meta": {"next_cursor": "c1"}}, None)),
        ])
        poller, received = _poller(client)
        assert _run(poller.poll_once()) == 10
        assert client.calls[2][1] == {"cursor": "now"}
        assert [a.player_name for a in received["accounts"]] == ["Alpha Main"]
        assert poller.state.cursor == "c1"
        assert poller.state.status == STATUS_OK
        assert poller.state.etag == 'W/"1"'
        assert poller.state.attributes()["hub_key_name"] == "Home Assistant"

    def test_next_poll_sends_etag_and_follows_the_cursor(self):
        state = HubState("https://hub.example.com")
        state.cursor, state.etag = "c1", 'W/"1"'
        state.key = {"name": "k"}
        client = FakeClient([
            ("/snapshot", (304, None, 'W/"1"')),
            ("/events", (200, {"data": [EVENT], "meta": {"next_cursor": "c2"}}, None)),
        ])
        poller, received = _poller(client, state=state)
        poller._polls = 1
        _run(poller.poll_once())
        assert client.calls[0][2] == 'W/"1"'
        assert client.calls[1][1]["cursor"] == "c1"
        assert received["accounts"] == []
        assert received["events"] == [("Alpha Main", EVENT["data"])]
        assert state.cursor == "c2"

    def test_unchanged_accounts_are_not_applied_again(self):
        state = HubState("https://hub.example.com")
        state.cursor, state.key = "c1", {"name": "k"}
        empty_events = (200, {"data": [], "meta": {"next_cursor": "c1"}}, None)
        client = FakeClient([
            ("/snapshot", (200, {"data": [ACCOUNT]}, 'W/"1"')),
            ("/events", empty_events),
            ("/snapshot", (200, {"data": [ACCOUNT, {**ACCOUNT, "id": "x2", "name": "Bravo"}]}, 'W/"2"')),
            ("/events", empty_events),
        ])
        poller, received = _poller(client, state=state)
        poller._polls = 1
        _run(poller.poll_once())
        _run(poller.poll_once())
        assert [a.player_name for a in received["accounts"]] == ["Alpha Main", "Bravo"]

    def test_full_pages_are_read_until_caught_up(self):
        state = HubState("https://hub.example.com")
        state.cursor, state.key = "c1", {"name": "k"}
        page = [
            dict(EVENT, id=f"h{i}", data={**EVENT["data"], "eventId": f"e{i}"}) for i in range(100)
        ]
        client = FakeClient([
            ("/snapshot", (304, None, None)),
            ("/events", (200, {"data": page, "meta": {"next_cursor": "c2"}}, None)),
            ("/events", (200, {"data": [], "meta": {"next_cursor": "c2"}}, None)),
        ])
        poller, received = _poller(client, state=state)
        poller._polls = 1
        _run(poller.poll_once())
        assert len(received["events"]) == 100
        assert client.calls[2][1]["cursor"] == "c2"

    def test_revoked_key_waits_long(self):
        client = FakeClient([("/me", HubError(STATUS_UNAUTHORIZED, "401"))])
        poller, _received = _poller(client)
        assert _run(poller.poll_once()) == MAX_BACKOFF
        assert poller.state.status == STATUS_UNAUTHORIZED

    def test_rate_limit_waits_retry_after(self):
        client = FakeClient([("/me", HubError(STATUS_RATE_LIMITED, "429", retry_after=7))])
        poller, _received = _poller(client)
        assert _run(poller.poll_once()) == 7

    def test_cursor_is_kept_only_for_the_same_hub(self):
        state = HubState("https://hub.example.com/")
        state.load_dict({"url": "https://hub.example.com", "cursor": "c9"})
        assert state.cursor == "c9"
        other = HubState("https://other.example.com")
        other.load_dict({"url": "https://hub.example.com", "cursor": "c9"})
        assert other.cursor is None

    def test_a_vanished_account_is_forgotten_not_removed(self):
        state = HubState("https://hub.example.com")
        state.cursor, state.key = "c1", {"name": "k"}
        empty_events = (200, {"data": [], "meta": {"next_cursor": "c1"}}, None)
        store = AccountStore()
        client = FakeClient([
            ("/snapshot", (200, {"data": [ACCOUNT]}, None)),
            ("/events", empty_events),
            ("/snapshot", (200, {"data": []}, None)),
            ("/events", empty_events),
        ])
        poller, _received = _poller(client, store=store, state=state)
        poller._polls = 1
        _run(poller.poll_once())
        _run(poller.poll_once())
        assert state.fingerprints == {}
        assert store.find_by_hub_id("oC8RsqiTuyak") is not None


def test_account_copy_is_not_changed():
    before = copy.deepcopy(ACCOUNT)
    parse_hub_account(ACCOUNT)
    assert ACCOUNT == before
