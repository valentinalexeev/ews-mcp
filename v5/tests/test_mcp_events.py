"""MCP Events: change log, sync hook, and the wire protocol (DESIGN.md §Events)."""

import asyncio
import json
import socket
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from conftest import FIXED_OFFSET_TZ, make_settings
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from ewsmcp.audit import AuditLog
from ewsmcp.cache.store import CacheStore
from ewsmcp.cache.sync import MESSAGE_CREATED, WEB_LINK_FIELD, SyncEngine
from ewsmcp.http import build_app
from ewsmcp.ids import get_aliaser
from ewsmcp.server import build_mcp_server
from ewsmcp.tools.base import Context
from test_sync_engine import FakeGateway, _account, _msg

LINK = "https://mail.corp.example/owa/?ItemID=X&exvsurl=1&viewmodel=ReadMessageItem"


def _row(ews_id, folder="inbox", subject="Hello"):
    return {"event": MESSAGE_CREATED, "folder": folder, "ews_id": ews_id,
            "payload": {"ews_id": ews_id, "changekey": "CK", "subject": subject,
                        "sender_name": "Sender", "sender_email": "sender@corp.example",
                        "date_iso": "2026-07-10T09:00:00+04:00", "is_read": 0,
                        "has_attachments": 1, "importance": "High",
                        "conversation_id": "CONV-1",
                        "internet_message_id": f"<{ews_id}@corp.example>",
                        "web_link": LINK}}


# ------------------------------------------------------------------ store


def test_change_log_dedupes_prunes_and_never_reuses_seq(tmp_path):
    store = CacheStore(tmp_path / "m.db")
    assert store.change_log_bounds() == (0, 0)
    assert store.append_changes([_row("A"), _row("B")], keep=10) == 2
    assert store.append_changes([_row("A")], keep=10) == 0  # replayed cycle
    assert store.change_log_bounds() == (1, 2)
    store.append_changes([_row(f"X{i}") for i in range(5)], keep=3)
    lo, hi = store.change_log_bounds()
    assert hi - lo == 2  # seqs may skip (an ignored duplicate uses one)
    assert [r["payload"]["ews_id"] for r in
            store.read_changes(MESSAGE_CREATED, "inbox", 0, 10)] == ["X2", "X3", "X4"]
    # A pruned seq is never handed out again.
    store.append_changes([_row("Z")], keep=1)
    lo2, hi2 = store.change_log_bounds()
    assert lo2 == hi2 > hi


def test_purge_keeps_the_change_log(tmp_path):
    store = CacheStore(tmp_path / "m.db")
    store.append_changes([_row("A")], keep=10)
    before = store.change_log_bounds()
    store.purge()
    assert store.change_log_bounds() == before


# -------------------------------------------------------------- sync hook


def _events_engine(tmp_path, account, **overrides):
    overrides.setdefault("ews_tz", FIXED_OFFSET_TZ)
    overrides.setdefault("ews_events_enabled", True)
    settings = make_settings(**overrides)
    store = CacheStore(tmp_path / "mirror.db")
    calls = []
    engine = SyncEngine(settings, FakeGateway(account), store,
                        on_change=lambda: calls.append(1))
    return engine, store, calls


def _with_fetch(account, links=None, fail=False):
    seen = []

    def fetch(ids, only_fields=None):
        seen.append((list(ids), only_fields))
        if fail:
            raise RuntimeError("GetItem down")
        for raw, _ in ids:
            if raw in (links or {}):
                yield SimpleNamespace(id=raw, **{WEB_LINK_FIELD: links[raw]})
            else:
                yield Exception("not found")

    account.fetch = fetch
    return seen


def _cycle(engine):
    engine._sync_mail_folders(engine.gateway.account)


def test_first_sync_is_backfill_then_creates_are_logged_with_links(tmp_path):
    account = _account()
    seen = _with_fetch(account, {"M2": LINK})
    engine, store, calls = _events_engine(tmp_path, account)
    account.inbox.queue([("create", _msg("M1"))], "T1")
    _cycle(engine)
    assert store.change_log_bounds() == (0, 0) and calls == [] and seen == []

    account.inbox.queue([("create", _msg("M2", subject="New")),
                         ("create", _msg("M3")),
                         ("update", _msg("M1", subject="Edited"))], "T2")
    _cycle(engine)
    rows = store.read_changes(MESSAGE_CREATED, "inbox", 0, 10)
    assert [r["payload"]["ews_id"] for r in rows] == ["M2", "M3"]
    assert rows[0]["payload"]["web_link"] == LINK
    assert "web_link" not in rows[1]["payload"]
    assert rows[0]["payload"]["subject"] == "New"
    assert seen == [([("M2", None), ("M3", None)], [WEB_LINK_FIELD])]
    assert calls == [1]


def test_link_failure_never_holds_back_the_event(tmp_path):
    account = _account()
    _with_fetch(account, fail=True)
    engine, store, calls = _events_engine(tmp_path, account)
    store.set_sync_state("item:inbox", "T0")
    account.inbox.queue([("create", _msg("M9"))], "T1")
    _cycle(engine)
    rows = store.read_changes(MESSAGE_CREATED, "inbox", 0, 10)
    assert [r["payload"]["ews_id"] for r in rows] == ["M9"] and calls == [1]


def test_only_event_folders_and_only_when_enabled(tmp_path):
    account = _account()
    _with_fetch(account)
    engine, store, _ = _events_engine(tmp_path, account)
    store.set_sync_state("item:sent", "T0")
    account.sent.queue([("create", _msg("S1"))], "T1")
    _cycle(engine)
    assert store.change_log_bounds() == (0, 0)

    off, off_store, calls = _events_engine(tmp_path / "off", account,
                                           ews_events_enabled=False)
    off_store.set_sync_state("item:inbox", "T0")
    account.inbox.queue([("create", _msg("M1"))], "T1")
    _cycle(off)
    assert off_store.change_log_bounds() == (0, 0) and calls == []


# --------------------------------------------------------------- protocol


def _ctx(tmp_path, enabled=True):
    settings = make_settings(ews_events_enabled=enabled, mcp_transport="http")
    ctx = Context(settings=settings, gateway=None, manager=None,
                  aliaser=get_aliaser(str(tmp_path / "alias")),
                  audit=AuditLog(str(tmp_path / "audit")))
    ctx.cache = CacheStore(tmp_path / "mirror.db")
    return ctx


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Served:
    def __init__(self, ctx):
        self.ctx = ctx
        self.server = build_mcp_server(ctx)
        self.port = _free_port()

    async def __aenter__(self):
        manager = StreamableHTTPSessionManager(app=self.server, json_response=False,
                                               stateless=True)
        app = build_app(self.ctx, self.ctx.settings, manager)
        self._run = manager.run()
        await self._run.__aenter__()
        self.uv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port,
                                                lifespan="off", log_level="warning"))
        self.task = asyncio.create_task(self.uv.serve())
        while not self.uv.started:
            await asyncio.sleep(0.01)
        self.http = httpx.AsyncClient(base_url=f"http://127.0.0.1:{self.port}",
                                      timeout=10)
        return self

    async def __aexit__(self, *exc):
        await self.http.aclose()
        self.uv.should_exit = True
        await self.task
        await self._run.__aexit__(None, None, None)

    HEADERS = {"Accept": "application/json, text/event-stream",
               "Content-Type": "application/json",
               "MCP-Protocol-Version": "2025-11-25"}

    async def rpc(self, method, params=None, id=1):
        body = {"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}
        r = await self.http.post("/mcp", json=body, headers=self.HEADERS)
        assert r.status_code == 200, r.text
        frames = [json.loads(line[5:]) for line in r.text.splitlines()
                  if line.startswith("data:")]
        return frames[-1]


def _init_params():
    return {"protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"}}


def test_capabilities_catalog_poll_and_errors(tmp_path):
    async def go():
        ctx = _ctx(tmp_path)
        async with Served(ctx) as s:
            init = await s.rpc("initialize", _init_params())
            caps = init["result"]["capabilities"]
            assert "events" in caps
            assert "io.modelcontextprotocol/events" in caps["extensions"]

            listed = (await s.rpc("events/list"))["result"]["events"]
            assert [e["name"] for e in listed] == [MESSAGE_CREATED]
            assert listed[0]["delivery"] == ["poll", "push"]

            first = (await s.rpc("events/poll", {"name": MESSAGE_CREATED}))["result"]
            assert first["events"] == [] and first["truncated"] is False

            ctx.cache.append_changes([_row("A"), _row("B", folder="sent")], keep=100)
            page = (await s.rpc("events/poll", {"name": MESSAGE_CREATED,
                                                "cursor": first["cursor"]}))["result"]
            assert len(page["events"]) == 1
            ev = page["events"][0]
            assert ev["name"] == MESSAGE_CREATED and ev["eventId"].startswith("evt_")
            data = ev["data"]
            assert data["id"].startswith("m") and data["id"] != "A"  # aliased
            assert ctx.aliaser.resolve(data["id"]) == "A"
            assert data["web_link"] == LINK and data["unread"] and data["attach"]
            assert data["importance"] == "high" and data["thread"].startswith("t")
            assert data["from"] == "Sender <sender@corp.example>"
            again = (await s.rpc("events/poll", {"name": MESSAGE_CREATED,
                                                 "cursor": page["cursor"]}))["result"]
            assert again["events"] == []

            stale = (await s.rpc("events/poll", {"name": MESSAGE_CREATED,
                                                 "cursor": "v1.0000000000000000.1"}))
            assert stale["result"]["truncated"] is True

            bad = await s.rpc("events/poll", {"name": "ews.other"})
            assert bad["error"]["code"] == -32023
            bad = await s.rpc("events/poll", {"name": MESSAGE_CREATED,
                                              "arguments": {"folder": "drafts"}})
            assert bad["error"]["code"] == -32602
            bad = await s.rpc("events/poll", {"name": MESSAGE_CREATED, "cursor": "junk"})
            assert bad["error"]["code"] == -32602
            sub = await s.rpc("events/subscribe", {"name": MESSAGE_CREATED})
            assert sub["error"]["code"] == -32026

    asyncio.run(go())


def test_stream_pushes_on_notify(tmp_path):
    async def go():
        ctx = _ctx(tmp_path)
        async with Served(ctx) as s:
            ctx.events.recheck_seconds = 30  # prove the push, not the recheck
            body = {"jsonrpc": "2.0", "id": 7, "method": "events/stream",
                    "params": {"name": MESSAGE_CREATED}}
            frames = []
            async with s.http.stream("POST", "/mcp", json=body, headers=s.HEADERS) as r:
                assert r.status_code == 200
                lines = r.aiter_lines()

                async def next_frame():
                    async for line in lines:
                        if line.startswith("data:"):
                            return json.loads(line[5:])

                active = await asyncio.wait_for(next_frame(), 5)
                assert active["method"] == "notifications/events/active"
                assert active["params"]["_meta"]["io.modelcontextprotocol/subscriptionId"] == 7
                await asyncio.to_thread(ctx.cache.append_changes, [_row("N1")], 100)
                await asyncio.to_thread(ctx.events.notify)
                frames.append(await asyncio.wait_for(next_frame(), 5))
            ev = frames[0]
            assert ev["method"] == "notifications/events/event"
            assert ctx.aliaser.resolve(ev["params"]["data"]["id"]) == "N1"

    asyncio.run(go())


def test_disabled_offers_nothing(tmp_path):
    async def go():
        ctx = _ctx(tmp_path, enabled=False)
        async with Served(ctx) as s:
            assert ctx.events is None
            init = await s.rpc("initialize", _init_params())
            caps = init["result"]["capabilities"]
            assert "events" not in caps
            assert "io.modelcontextprotocol/events" not in (caps.get("extensions") or {})
            listed = await s.rpc("events/list")
            assert listed["error"]["code"] == -32601

    asyncio.run(go())
