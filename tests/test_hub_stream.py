"""Hub mode's events stream (hub.py HubStream, the hub's D-145).

A real aiohttp server stands in for the hub's GET /api/v1/events/stream.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from unittest.mock import MagicMock

import aiohttp
import pytest
from aiohttp import web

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

from custom_components.osrs_data import hub as hub_mod  # noqa: E402
from custom_components.osrs_data.account_store import AccountStore  # noqa: E402
from custom_components.osrs_data.hub import (  # noqa: E402
    DELIVERED_TTL,
    MAX_BACKOFF,
    STREAM_CONNECTED,
    STREAM_JITTER,
    STREAM_MAX_DELAY,
    STREAM_RECONNECTING,
    STREAM_UNAUTHORIZED,
    STREAM_UNSUPPORTED,
    STREAM_UNSUPPORTED_RETRY,
    HubState,
    HubStream,
    deliver_hub_event,
    parse_sse,
)


def _event(hub_id: str, plugin_id: str, kind: str = "loot") -> dict:
    return {
        "id": hub_id,
        "type": kind,
        "account": {"id": "oC8RsqiTuyak", "name": "Alpha Main"},
        "occurred_at": "2026-12-07T09:00:00.000Z",
        "data": {"type": kind, "eventId": plugin_id, "timestamp": 1, "data": {}},
    }


def _sse(name: str, data) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n".encode()


class TestParseSse:
    def test_messages_comments_and_partial_rest(self):
        text = "retry: 5000\n: connected\n\n: ping\n\nevent: event\ndata: {\"a\":1}\n\nevent: ev"
        messages, rest = parse_sse(text)
        assert messages == [("event", '{"a":1}')]
        assert rest == "event: ev"

    def test_crlf_and_multiline_data(self):
        messages, rest = parse_sse("event: x\r\ndata: one\r\ndata: two\r\n\r\n")
        assert messages == [("x", "one\ntwo")]
        assert rest == ""

    def test_a_message_split_over_chunks(self):
        buffer = ""
        found = []
        for chunk in ["event: ev", "ent\nda", "ta: {}\n", "\n"]:
            messages, buffer = parse_sse(buffer + chunk)
            found += messages
        assert found == [("event", "{}")]


class TestDelivered:
    def test_an_event_fires_once_whichever_way_it_came(self):
        state, store, fired = HubState("https://hub.example.com"), AccountStore(), []
        ev = _event("h1", "p1")
        assert deliver_hub_event(state, store, lambda a, e: fired.append(e), ev)
        assert not deliver_hub_event(state, store, lambda a, e: fired.append(e), dict(ev))
        assert len(fired) == 1

    def test_delivered_ids_survive_a_restart_and_expire(self):
        state = HubState("https://hub.example.com")
        state.cursor = "c1"
        now = time.time()
        assert state.first_delivery("h1", now)
        state.delivered["old"] = now - DELIVERED_TTL - 5
        again = HubState("https://hub.example.com")
        again.load_dict(json.loads(json.dumps(state.to_dict())))
        assert not again.first_delivery("h1")
        assert "old" not in again.delivered

    def test_the_list_is_bounded(self):
        state = HubState("https://hub.example.com")
        for i in range(hub_mod.DELIVERED_MAX + 50):
            state.first_delivery(f"h{i}", 1_000_000 + i / 100)
        assert len(state.delivered) == hub_mod.DELIVERED_MAX
        assert "h0" not in state.delivered


class FakeHub:
    """GET /api/v1/events/stream answering from a script of handlers."""

    def __init__(self):
        self.requests: list[web.Request] = []
        self.handler = None

    async def stream(self, request: web.Request):
        self.requests.append(request)
        return await self.handler(request)


async def _start(fake: FakeHub):
    app = web.Application()
    app.router.add_get("/api/v1/events/stream", fake.stream)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}"


def _stream(session, url):
    state, store = HubState(url), AccountStore()
    fired, changes = [], []
    stream = HubStream(
        session, url, "ohub_test_key", state, store,
        lambda acct, ev: fired.append((acct.player_name, ev)),
        lambda: changes.append(state.stream),
    )
    return stream, state, fired, changes


@pytest.mark.asyncio
async def test_events_are_fired_and_the_key_is_sent():
    fake = FakeHub()

    async def handler(request):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(b"retry: 5000\n: connected\n\n")
        await resp.write(_sse("event", _event("h1", "p1")))
        await resp.write(b": ping\n\n")
        await resp.write(_sse("event", _event("h2", "p2", "death")))
        await resp.write(_sse("event", _event("h1", "p1")))  # a repeat
        return resp

    fake.handler = handler
    runner, url = await _start(fake)
    try:
        async with aiohttp.ClientSession() as session:
            stream, state, fired, changes = _stream(session, url)
            delay = await stream.connect_once()
    finally:
        await runner.cleanup()
    assert [e["eventId"] for _n, e in fired] == ["p1", "p2"]
    assert fired[0][0] == "Alpha Main"
    assert fake.requests[0].headers["Authorization"] == "Bearer ohub_test_key"
    assert fake.requests[0].headers["Accept"] == "text/event-stream"
    # It ended (the hub closed it): reconnect soon, with jitter.
    assert STREAM_CONNECTED in changes
    assert state.stream == STREAM_RECONNECTING
    assert 1 <= delay <= 1 + STREAM_JITTER


@pytest.mark.asyncio
async def test_unauthorized_ends_it_and_waits_long():
    fake = FakeHub()

    async def handler(request):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        await resp.write(_sse("unauthorized", {}))
        await asyncio.sleep(5)
        return resp

    fake.handler = handler
    runner, url = await _start(fake)
    try:
        async with aiohttp.ClientSession() as session:
            stream, state, _fired, _changes = _stream(session, url)
            delay = await asyncio.wait_for(stream.connect_once(), 3)
    finally:
        await runner.cleanup()
    assert delay == MAX_BACKOFF
    assert state.stream == STREAM_UNAUTHORIZED
    assert state.attributes()["hub_stream"] == STREAM_UNAUTHORIZED


@pytest.mark.asyncio
async def test_an_older_hub_without_the_stream():
    fake = FakeHub()

    async def handler(_request):
        return web.json_response({"error": {"code": "not_found"}}, status=404)

    fake.handler = handler
    runner, url = await _start(fake)
    try:
        async with aiohttp.ClientSession() as session:
            stream, state, _fired, _changes = _stream(session, url)
            delay = await stream.connect_once()
    finally:
        await runner.cleanup()
    assert delay == STREAM_UNSUPPORTED_RETRY
    assert state.stream == STREAM_UNSUPPORTED


@pytest.mark.asyncio
async def test_429_waits_retry_after_and_failures_back_off():
    fake = FakeHub()

    async def limited(_request):
        return web.json_response({}, status=429, headers={"Retry-After": "30"})

    fake.handler = limited
    runner, url = await _start(fake)
    try:
        async with aiohttp.ClientSession() as session:
            stream, _state, _fired, _changes = _stream(session, url)
            delay = await stream.connect_once()
            assert 30 <= delay <= 30 + STREAM_JITTER

            async def down(_request):
                return web.Response(status=503)

            fake.handler = down
            delays = [await stream.connect_once() for _ in range(9)]
    finally:
        await runner.cleanup()
    bases = [1, 2, 4, 8, 16, 32, 60, 60, 60]
    for got, base in zip(delays, bases):
        assert base <= got <= base + STREAM_JITTER
    assert max(delays) <= STREAM_MAX_DELAY + STREAM_JITTER


@pytest.mark.asyncio
async def test_unreachable_hub_reconnects():
    async with aiohttp.ClientSession() as session:
        stream, state, _fired, _changes = _stream(session, "http://127.0.0.1:9")
        delay = await stream.connect_once()
    assert state.stream == STREAM_RECONNECTING
    assert 1 <= delay <= 1 + STREAM_JITTER
