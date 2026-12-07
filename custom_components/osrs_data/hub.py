"""Hub mode: read accounts from a Scapekeeper hub (osrs-data-hub).

RuneLite clients that send to a hub don't need to be paired with Home
Assistant as well: the integration polls the hub's read API with an API
key (pull; the hub has no webhooks, its D-3) and feeds what it reads
through the same path as a paired client's payload. Every sensor and
``osrs_data_event`` therefore works the same in both modes.

- ``GET /api/v1/snapshot`` (with ``If-None-Match``) gives every account the
  key can read. Each account is turned back into the plugin's payload
  shape (``hub_account_payload``) and parsed by ``parser.base``.
- ``GET /api/v1/events/stream`` (Server-Sent Events, the hub's D-145) is
  kept open by ``HubStream``: a loot drop or a death arrives within a
  second. It has no replay, so the cursor feed below keeps running as the
  safety net for whatever the stream missed (a reconnect, a hub restart),
  and ``HubState.delivered`` drops an event that came both ways. A hub
  from before the stream answers 404 and only the poll is used.
- ``GET /api/v1/events?cursor=`` gives the events stored since the last
  read (10 s behind, the hub's settle margin). Each one's ``data`` is the
  plugin's own event object, eventId included, so the event dedupe also
  matches an event that a paired client already delivered.
- The hub decides presence (its ``online``): accounts read from it are not
  timed out here.
- An account that a paired client also sends to directly keeps the
  client's fresher data: its hub snapshot is skipped while the client is
  sending (``DIRECT_PRECEDENCE``). Its events still pass, deduped.

The hub's API is documented in osrs-data-hub ``docs/API.md``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp

from .account_store import SOURCE_HUB, SOURCE_PLUGIN, AccountState
from .parser.base import parse as parse_player_data

_LOGGER = logging.getLogger(__name__)

API_PREFIX = "/api/v1"
REQUEST_TIMEOUT = 30  # seconds
EVENTS_PAGE_LIMIT = 100
# Pages of events read in one poll before waiting for the next one
MAX_EVENT_PAGES = 10
# A hub snapshot isn't applied to an account that a paired client sent a
# snapshot for this recently: the client's data is fresher.
DIRECT_PRECEDENCE = timedelta(minutes=2)
# Longest wait after a failure (doubling from the poll interval)
MAX_BACKOFF = 600  # seconds

# The events stream (``HubStream``)
STREAM_PATH = "/events/stream"
# The hub sends a heartbeat every 15 s: a stream silent for longer is dead.
STREAM_READ_TIMEOUT = 45  # seconds
STREAM_MIN_DELAY = 1  # seconds, doubling after each failed attempt
STREAM_MAX_DELAY = 60  # seconds
# Random extra wait, so that many installs don't all come back at once
# after a hub restart.
STREAM_JITTER = 5  # seconds
# A hub without the stream (404) is asked again this rarely: it may be updated.
STREAM_UNSUPPORTED_RETRY = 3600  # seconds
# A stream that stayed open this long resets the backoff.
STREAM_HEALTHY_AFTER = 60  # seconds
# Hub event ids already fired, kept for this long (the cursor feed is at
# most a few poll intervals behind the stream).
DELIVERED_TTL = 900  # seconds
DELIVERED_MAX = 2000

# States of the stream shown on the Status sensor (``hub_stream``)
STREAM_CONNECTING = "connecting"
STREAM_CONNECTED = "connected"
STREAM_RECONNECTING = "reconnecting"
STREAM_UNSUPPORTED = "unsupported"
STREAM_UNAUTHORIZED = "unauthorized"

# Connection states shown on the Status sensor (``hub_status``)
STATUS_CONNECTING = "connecting"
STATUS_OK = "ok"
STATUS_UNAUTHORIZED = "unauthorized"
STATUS_RATE_LIMITED = "rate_limited"
STATUS_UNAVAILABLE = "unavailable"
STATUS_UNREACHABLE = "unreachable"
STATUS_ERROR = "error"

# The hub sends the spellbook's name; the plugin sends its id and name.
SPELLBOOK_IDS: dict[str, int] = {"standard": 0, "ancient": 1, "lunar": 2, "arceuus": 3}


class HubError(Exception):
    """A hub request failed; ``status`` is a STATUS_* value."""

    def __init__(self, status: str, message: str, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def normalize_hub_url(url: str) -> str:
    """``https://hub.example.com/`` (or with ``/api/v1``) → the bare base URL."""
    base = url.strip().rstrip("/")
    if base.endswith(API_PREFIX):
        base = base[: -len(API_PREFIX)]
    return base.rstrip("/")


def _iso_to_ms(value: Any) -> int | None:
    """An ISO-8601 time from the hub as epoch millis, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp() * 1000)


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _items(section: Any, *, inventory: bool) -> dict[str, Any] | None:
    """The hub's ``{items: [...]}`` (snake_case) → the plugin's item list."""
    if not isinstance(section, dict) or not isinstance(section.get("items"), list):
        return None
    items: list[dict[str, Any]] = []
    for item in section["items"]:
        if not isinstance(item, dict):
            continue
        out: dict[str, Any] = {
            "id": item.get("id"),
            "name": item.get("name") or "",
            "quantity": item.get("quantity", 1),
            "gePrice": item.get("ge_price", 0),
            "haPrice": item.get("ha_price", 0),
        }
        if inventory:
            if item.get("inventory_slot") is not None:
                out["inventorySlot"] = item["inventory_slot"]
        elif item.get("equipment_slot"):
            out["equipmentSlot"] = item["equipment_slot"]
        items.append(out)
    return {"items": items}


def _vital(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict) and _number(value.get("current")):
        return {"current": value["current"], "max": value.get("max", 0)}
    return None


def _slayer(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {
        "points": value.get("points"),
        "streaks": value.get("streaks") if isinstance(value.get("streaks"), dict) else {},
    }
    task = value.get("task")
    if isinstance(task, dict):
        out.update({
            "task": task.get("name"),
            "location": task.get("location"),
            "remaining": task.get("remaining"),
            "amount": task.get("amount"),
        })
    return out


def _status(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {
        "runEnergy": value.get("run_energy"),
        "running": value.get("running"),
        "specialAttack": value.get("special_attack"),
        "poison": value.get("poison") if isinstance(value.get("poison"), dict) else {"type": "none"},
        "effects": [],
    }
    if _number(value.get("wilderness_level")):
        out["wilderness"] = {"level": value["wilderness_level"]}
    for effect in value.get("effects") or []:
        if not isinstance(effect, dict):
            continue
        out["effects"].append({
            "id": effect.get("id"),
            "name": effect.get("name"),
            "endsAt": _iso_to_ms(effect.get("ends_at")),
            "precision": effect.get("precision_ms"),
        })
    return out


def hub_account_payload(account: dict[str, Any]) -> dict[str, Any] | None:
    """Turn one ``/snapshot`` account into the plugin's payload shape.

    A section the key can't read is left out of the snapshot, and one the
    plugin never sent is null: both are left out here, so the sensor keeps
    its last value (as when a paired client's filters leave it out).
    Returns None for an account without a name.
    """
    name = account.get("name")
    if not isinstance(name, str) or not name.strip():
        return None
    player: dict[str, Any] = {"name": name}
    if account.get("type") is not None:
        player["accountType"] = str(account["type"])
    if account.get("world") is not None:
        player["world"] = str(account["world"])
    if isinstance(account.get("account_hash"), str):
        player["accountHash"] = account["account_hash"]
    world_types = account.get("world_types")
    if isinstance(world_types, list):
        player["worldTypes"] = [t for t in world_types if isinstance(t, str)]

    if (health := _vital(account.get("hp"))) is not None:
        player["health"] = health
    if (prayer := _vital(account.get("prayer"))) is not None:
        player["prayerPoints"] = prayer
    spellbook = account.get("spellbook")
    if isinstance(spellbook, str) and spellbook:
        player["spellbook"] = {
            "id": SPELLBOOK_IDS.get(spellbook.lower(), -1),
            "name": spellbook.lower(),
        }
    location = account.get("location")
    if isinstance(location, dict) and _number(location.get("x")):
        player["location"] = {
            "x": location["x"],
            "y": location.get("y", 0),
            "plane": location.get("plane", 0),
            "isOnBoat": bool(location.get("is_on_boat")),
        }
    skills = account.get("skills")
    if isinstance(skills, dict) and isinstance(skills.get("skills"), list):
        player["stats"] = {
            "skills": {
                skill["skill"]: {
                    "xp": skill.get("xp", 0),
                    "level": skill.get("real_level", skill.get("level", 1)),
                }
                for skill in skills["skills"]
                if isinstance(skill, dict)
                and isinstance(skill.get("skill"), str)
                and skill["skill"] != "Overall"
            }
        }
    if (equipment := _items(account.get("equipment"), inventory=False)) is not None:
        player["equipment"] = equipment
    if (inventory := _items(account.get("inventory"), inventory=True)) is not None:
        player["inventory"] = inventory
    if isinstance(account.get("active_prayers"), list):
        player["activePrayers"] = {"prayers": account["active_prayers"]}
    if (slayer := _slayer(account.get("slayer"))) is not None:
        player["slayer"] = slayer
    if (status := _status(account.get("status"))) is not None:
        player["status"] = status
    bank = account.get("bank")
    if isinstance(bank, dict) and _number(bank.get("value")):
        # Hub 2.16 and later (its D-146), with `inventory`.
        player["bank"] = {"value": bank["value"], "readAt": _iso_to_ms(bank.get("read_at"))}

    online = account.get("online") is True
    game_state = account.get("game_state")
    if not isinstance(game_state, str) or not game_state:
        game_state = "LOGGED_IN" if online else "LOGIN_SCREEN"
    return {
        "player": player,
        "events": [],
        "state": game_state,
        "timestamp": _iso_to_ms(account.get("last_seen")),
    }


def parse_hub_account(account: dict[str, Any]) -> dict[str, Any] | None:
    """Parse one ``/snapshot`` account like a plugin payload.

    The result also has ``online`` (the hub's verdict; False when the key
    can't read ``activity``) and ``lastSeen`` (epoch ms or None).
    """
    payload = hub_account_payload(account)
    if payload is None:
        return None
    parsed = parse_player_data(payload)
    if parsed is None:
        return None
    parsed["online"] = account.get("online") is True
    parsed["lastSeen"] = payload["timestamp"]
    return parsed


def hub_event_to_plugin(event: dict[str, Any]) -> dict[str, Any] | None:
    """One ``/events`` entry → the plugin's event object.

    The hub passes the plugin's event on unchanged in ``data``; an entry
    without one (never seen) gets a minimal event built from the hub's
    own fields.
    """
    data = event.get("data")
    if isinstance(data, dict) and isinstance(data.get("type"), str):
        return data
    if not isinstance(event.get("type"), str):
        return None
    camel = "".join(
        part if i == 0 else part.capitalize()
        for i, part in enumerate(event["type"].split("_"))
    )
    occurred = _iso_to_ms(event.get("occurred_at"))
    built: dict[str, Any] = {"type": camel, "data": {}, "eventId": event.get("id")}
    if occurred is not None:
        built["timestamp"] = occurred
    return built


def _fingerprint(account: dict[str, Any]) -> str:
    """A hash of an account's JSON, to skip accounts that didn't change."""
    raw = json.dumps(account, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha1(raw.encode()).hexdigest()


class HubClient:
    """The few read-API requests hub mode needs."""

    def __init__(self, session: aiohttp.ClientSession, url: str, api_key: str) -> None:
        self._session = session
        self.base = normalize_hub_url(url)
        self._headers = {"Authorization": f"Bearer {api_key.strip()}", "Accept": "application/json"}

    async def get(
        self, path: str, params: dict[str, Any] | None = None, etag: str | None = None
    ) -> tuple[int, Any, str | None]:
        """GET *path*; returns (status, JSON body or None, ETag).

        Raises HubError for an answer the caller can only wait out.
        """
        headers = dict(self._headers)
        if etag:
            headers["If-None-Match"] = etag
        url = f"{self.base}{API_PREFIX}{path}"
        try:
            async with self._session.get(
                url,
                params=params,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as resp:
                if resp.status == 304:
                    return 304, None, etag
                retry_after = _retry_after(resp.headers.get("Retry-After"))
                if resp.status == 401:
                    raise HubError(STATUS_UNAUTHORIZED, "The hub refused the API key (401)")
                if resp.status == 429:
                    raise HubError(STATUS_RATE_LIMITED, "Rate limited by the hub (429)", retry_after)
                if resp.status in (502, 503, 504):
                    raise HubError(STATUS_UNAVAILABLE, f"The hub is unavailable ({resp.status})", retry_after)
                if resp.status >= 400:
                    raise HubError(STATUS_ERROR, f"HTTP {resp.status} from {path}")
                body = await resp.json(content_type=None)
                return resp.status, body, resp.headers.get("ETag")
        except HubError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            raise HubError(STATUS_UNREACHABLE, f"Could not reach the hub: {err!r}") from err

    async def me(self) -> dict[str, Any]:
        """``GET /me``: the key and how many accounts it sees."""
        _status, body, _etag = await self.get("/me")
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            raise HubError(STATUS_ERROR, "Unexpected answer from /api/v1/me")
        return data


def _retry_after(value: str | None) -> int | None:
    try:
        seconds = int(value) if value is not None else None
    except ValueError:
        return None
    return seconds if seconds is not None and seconds >= 0 else None


class HubState:
    """What hub mode keeps: the events cursor (persisted) and its status."""

    def __init__(self, url: str) -> None:
        self.url = normalize_hub_url(url)
        self.cursor: str | None = None
        self.status: str = STATUS_CONNECTING
        self.error: str | None = None
        self.key: dict[str, Any] | None = None
        self.visible_accounts: int | None = None
        self.last_poll: str | None = None
        self.etag: str | None = None
        self.fingerprints: dict[str, str] = {}
        self.stream: str = STREAM_CONNECTING
        # Hub event id → when it was fired (epoch seconds). Persisted, so an
        # event the stream delivered just before a restart isn't fired again
        # by the cursor feed after it.
        self.delivered: dict[str, float] = {}

    def to_dict(self) -> dict[str, Any]:
        return {"url": self.url, "cursor": self.cursor, "delivered": self.delivered}

    def load_dict(self, data: Any) -> None:
        """Restore the cursor, unless it belonged to another hub."""
        if isinstance(data, dict) and data.get("url") == self.url:
            cursor = data.get("cursor")
            self.cursor = cursor if isinstance(cursor, str) and cursor else None
            delivered = data.get("delivered")
            if isinstance(delivered, dict):
                self.delivered = {
                    str(k): float(v)
                    for k, v in delivered.items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                }
                self._prune(time.time())

    def first_delivery(self, event_id: Any, now: float | None = None) -> bool:
        """True the first time a hub event id is seen; records it."""
        if not isinstance(event_id, str) or not event_id:
            return True
        now = time.time() if now is None else now
        self._prune(now)
        if event_id in self.delivered:
            return False
        self.delivered[event_id] = now
        self._prune(now)
        return True

    def _prune(self, now: float) -> None:
        cutoff = now - DELIVERED_TTL
        for key in [k for k, t in self.delivered.items() if t < cutoff]:
            del self.delivered[key]
        while len(self.delivered) > DELIVERED_MAX:
            # Oldest first: ids are added in the order they are fired.
            del self.delivered[next(iter(self.delivered))]

    def attributes(self) -> dict[str, Any]:
        """Attributes for the Status sensor."""
        attrs: dict[str, Any] = {
            "hub_url": self.url,
            "hub_status": self.status,
            "hub_stream": self.stream,
        }
        if self.error:
            attrs["hub_error"] = self.error
        if self.key:
            attrs["hub_key_name"] = self.key.get("name")
            attrs["hub_key_categories"] = self.key.get("categories")
        if self.visible_accounts is not None:
            attrs["hub_accounts"] = self.visible_accounts
        if self.last_poll:
            attrs["hub_last_poll"] = self.last_poll
        return attrs


def should_apply_hub_snapshot(acct: AccountState, now: datetime | None = None) -> bool:
    """False while a paired client sends this account's data directly."""
    if acct.source != SOURCE_PLUGIN or acct.last_direct_at is None or not acct.is_online:
        return True
    now = now or datetime.now(timezone.utc)
    return now - acct.last_direct_at > DIRECT_PRECEDENCE


def apply_hub_account(store: Any, account: dict[str, Any]) -> AccountState | None:
    """Apply one ``/snapshot`` account to the account store.

    Returns the account state when something changed, else None.
    """
    hub_id = account.get("id")
    if not isinstance(hub_id, str) or not hub_id:
        return None
    parsed = parse_hub_account(account)
    if parsed is None:
        return None
    acct = store.get_or_create_hub(
        hub_id, parsed["name"], plugin_hash=parsed.get("accountHash")
    )
    if not should_apply_hub_snapshot(acct):
        return None
    acct.update_player_data(
        parsed, player_name=parsed["name"], device_id=SOURCE_HUB, source=SOURCE_HUB
    )
    last_seen = parsed.get("lastSeen")
    if last_seen:
        acct.last_seen = datetime.fromtimestamp(last_seen / 1000, tz=timezone.utc)
    return acct


class HubPoller:
    """Reads the hub every poll interval until it is stopped.

    *on_accounts* gets the account states that changed, *on_event* each
    new event (with its account), *on_state* is called when the status
    or cursor changed (to save it and update the Status sensor).
    """

    def __init__(
        self,
        client: HubClient,
        state: HubState,
        store: Any,
        interval: int,
        on_accounts: Any,
        on_event: Any,
        on_state: Any,
    ) -> None:
        self.client = client
        self.state = state
        self.store = store
        self.interval = interval
        self._on_accounts = on_accounts
        self._on_event = on_event
        self._on_state = on_state
        self._failures = 0
        self._polls = 0

    async def run(self) -> None:
        """Poll forever (cancelled when the entry unloads)."""
        while True:
            delay = await self.poll_once()
            await asyncio.sleep(delay)

    async def poll_once(self) -> float:
        """One round: snapshot then events. Returns seconds to wait."""
        try:
            if self.state.key is None or self._polls % 60 == 0:
                me = await self.client.me()
                self.state.key = me.get("key") if isinstance(me.get("key"), dict) else None
                self.state.visible_accounts = me.get("visible_accounts")
            self._polls += 1
            await self._read_snapshot()
            await self._read_events()
        except HubError as err:
            return self._failed(err)
        except Exception as err:  # noqa: BLE001 - a bug must not stop polling
            _LOGGER.exception("Reading the hub failed")
            return self._failed(HubError(STATUS_ERROR, repr(err)))
        if self.state.status != STATUS_OK or self.state.error:
            if self.state.status != STATUS_CONNECTING:
                _LOGGER.info("Hub %s is reachable again", self.state.url)
            self.state.status = STATUS_OK
            self.state.error = None
        self._failures = 0
        self.state.last_poll = datetime.now(timezone.utc).isoformat()
        self._on_state()
        return self.interval

    def _failed(self, err: HubError) -> float:
        self._failures += 1
        if self._failures == 1 or err.status != self.state.status:
            log = _LOGGER.error if err.status == STATUS_UNAUTHORIZED else _LOGGER.warning
            log("Hub %s: %s", self.state.url, err)
        self.state.status = err.status
        self.state.error = str(err)
        self._on_state()
        if err.retry_after is not None:
            return max(err.retry_after, 1)
        if err.status == STATUS_UNAUTHORIZED:
            # A revoked key stays revoked: check now and then, quietly.
            return MAX_BACKOFF
        return min(self.interval * 2 ** min(self._failures, 8), MAX_BACKOFF)

    async def _read_snapshot(self) -> None:
        status, body, etag = await self.client.get("/snapshot", etag=self.state.etag)
        if status == 304:
            return
        self.state.etag = etag
        accounts = body.get("data") if isinstance(body, dict) else None
        if not isinstance(accounts, list):
            raise HubError(STATUS_ERROR, "Unexpected answer from /api/v1/snapshot")
        changed: list[AccountState] = []
        seen: set[str] = set()
        for account in accounts:
            if not isinstance(account, dict) or not isinstance(account.get("id"), str):
                continue
            seen.add(account["id"])
            fingerprint = _fingerprint(account)
            if self.state.fingerprints.get(account["id"]) == fingerprint:
                continue
            acct = apply_hub_account(self.store, account)
            if acct is not None:
                # Only remembered once applied: a snapshot skipped for a
                # paired client is applied after the client stops.
                self.state.fingerprints[account["id"]] = fingerprint
                changed.append(acct)
        for hub_id in set(self.state.fingerprints) - seen:
            # The key can't read it any more: forget it, keep its entities.
            self.state.fingerprints.pop(hub_id, None)
        if changed:
            self._on_accounts(changed)

    async def _read_events(self) -> None:
        if self.state.cursor is None:
            # First connection: start from now, don't replay the hub's past.
            _status, body, _etag = await self.client.get("/events", {"cursor": "now"})
            self._set_cursor(body)
            return
        for _page in range(MAX_EVENT_PAGES):
            _status, body, _etag = await self.client.get(
                "/events", {"cursor": self.state.cursor, "limit": EVENTS_PAGE_LIMIT}
            )
            events = body.get("data") if isinstance(body, dict) else None
            if not isinstance(events, list):
                raise HubError(STATUS_ERROR, "Unexpected answer from /api/v1/events")
            for event in events:
                if isinstance(event, dict):
                    try:
                        self._handle_event(event)
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("Skipping hub event %r", event.get("id"))
            self._set_cursor(body)
            if len(events) < EVENTS_PAGE_LIMIT:
                return

    def _set_cursor(self, body: Any) -> None:
        meta = body.get("meta") if isinstance(body, dict) else None
        cursor = meta.get("next_cursor") if isinstance(meta, dict) else None
        if isinstance(cursor, str) and cursor and cursor != self.state.cursor:
            self.state.cursor = cursor
            self._on_state()

    def _handle_event(self, event: dict[str, Any]) -> None:
        deliver_hub_event(self.state, self.store, self._on_event, event)


def deliver_hub_event(state: HubState, store: Any, on_event: Any, event: dict[str, Any]) -> bool:
    """Fire one hub event (from the stream or the cursor feed) once.

    Returns True when it was fired, False for a duplicate or a malformed one.
    """
    account = event.get("account")
    if not isinstance(account, dict):
        return False
    hub_id, name = account.get("id"), account.get("name")
    if not isinstance(hub_id, str) or not isinstance(name, str) or not name:
        return False
    plugin_event = hub_event_to_plugin(event)
    if plugin_event is None:
        return False
    if not state.first_delivery(event.get("id")):
        return False
    acct = store.find_by_hub_id(hub_id) or store.get_or_create_hub(hub_id, name)
    on_event(acct, plugin_event)
    return True


def parse_sse(buffer: str) -> tuple[list[tuple[str, str]], str]:
    """Split complete Server-Sent Events messages off *buffer*.

    Returns ([(event name, data)], the unfinished rest). Comment lines
    (heartbeats) and fields other than ``event`` and ``data`` are ignored;
    a message without ``event`` is named ``message``.
    """
    buffer = buffer.replace("\r\n", "\n").replace("\r", "\n")
    messages: list[tuple[str, str]] = []
    while "\n\n" in buffer:
        block, buffer = buffer.split("\n\n", 1)
        name, data, has_data = "message", [], False
        for line in block.split("\n"):
            if not line or line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            if value.startswith(" "):
                value = value[1:]
            if field == "event":
                name = value
            elif field == "data":
                data.append(value)
                has_data = True
        if has_data:
            messages.append((name, "\n".join(data)))
    return messages, buffer


class HubStream:
    """Keeps ``GET /api/v1/events/stream`` open and fires its events.

    Reconnects after any failure with a doubling, jittered delay (1 s to
    60 s, plus up to 5 s at random), so that the installs of a whole clan
    don't return in the same second after a hub restart. The cursor feed
    (``HubPoller``) catches up on whatever was missed meanwhile.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        url: str,
        api_key: str,
        state: HubState,
        store: Any,
        on_event: Any,
        on_state: Any,
    ) -> None:
        self._session = session
        self._url = f"{normalize_hub_url(url)}{API_PREFIX}{STREAM_PATH}"
        self._headers = {
            "Authorization": f"Bearer {api_key.strip()}",
            "Accept": "text/event-stream",
            "Cache-Control": "no-cache",
        }
        self.state = state
        self.store = store
        self._on_event = on_event
        self._on_state = on_state
        self._failures = 0

    async def run(self) -> None:
        """Stream forever (cancelled when the entry unloads)."""
        while True:
            delay = await self.connect_once()
            await asyncio.sleep(delay)

    def _set(self, status: str) -> None:
        if self.state.stream != status:
            self.state.stream = status
            self._on_state()

    def _retry_delay(self) -> float:
        self._failures += 1
        base = min(STREAM_MIN_DELAY * 2 ** (self._failures - 1), STREAM_MAX_DELAY)
        return base + random.uniform(0, STREAM_JITTER)

    async def connect_once(self) -> float:
        """One connection, until it ends. Returns seconds to wait."""
        opened = time.monotonic()
        try:
            async with self._session.get(
                self._url,
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(
                    total=None, connect=REQUEST_TIMEOUT, sock_read=STREAM_READ_TIMEOUT
                ),
            ) as resp:
                if resp.status == 404:
                    _LOGGER.info(
                        "Hub %s has no events stream (older hub): events come with the poll",
                        self.state.url,
                    )
                    self._set(STREAM_UNSUPPORTED)
                    return STREAM_UNSUPPORTED_RETRY
                if resp.status == 401:
                    self._set(STREAM_UNAUTHORIZED)
                    return MAX_BACKOFF
                if resp.status == 429:
                    self._set(STREAM_RECONNECTING)
                    retry = _retry_after(resp.headers.get("Retry-After"))
                    return (retry if retry is not None else STREAM_MAX_DELAY) + random.uniform(
                        0, STREAM_JITTER
                    )
                if resp.status != 200:
                    self._set(STREAM_RECONNECTING)
                    retry = _retry_after(resp.headers.get("Retry-After"))
                    delay = self._retry_delay()
                    return max(delay, retry) if retry is not None else delay
                if self.state.stream != STREAM_CONNECTED:
                    _LOGGER.info("Hub %s: events stream open", self.state.url)
                self._set(STREAM_CONNECTED)
                if await self._read(resp):
                    self._set(STREAM_UNAUTHORIZED)
                    return MAX_BACKOFF
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.debug("Hub %s: events stream ended: %r", self.state.url, err)
        except Exception:  # noqa: BLE001 - a bug must not stop the stream
            _LOGGER.exception("Hub %s: events stream failed", self.state.url)
        if time.monotonic() - opened >= STREAM_HEALTHY_AFTER:
            self._failures = 0
        self._set(STREAM_RECONNECTING)
        return self._retry_delay()

    async def _read(self, resp: aiohttp.ClientResponse) -> bool:
        """Reads messages until the stream ends. True on ``unauthorized``."""
        buffer = ""
        async for chunk in resp.content.iter_any():
            buffer += chunk.decode("utf-8", errors="replace")
            messages, buffer = parse_sse(buffer)
            for name, data in messages:
                if name == "unauthorized":
                    _LOGGER.error("Hub %s ended the events stream: the API key is no longer valid", self.state.url)
                    return True
                if name != "event":
                    continue
                try:
                    event = json.loads(data)
                except ValueError:
                    _LOGGER.warning("Hub %s: unreadable stream event", self.state.url)
                    continue
                if not isinstance(event, dict):
                    continue
                try:
                    if deliver_hub_event(self.state, self.store, self._on_event, event):
                        self._on_state()
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Skipping hub event %r", event.get("id"))
        return False
