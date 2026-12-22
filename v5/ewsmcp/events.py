"""MCP Events: ``ews.message.created`` over poll and stream (DESIGN.md §Events).

The sync engine appends new mail in the event folders to the mirror's
``change_log`` and calls :meth:`EventHub.notify`. This module serves that
log through ``events/list``, ``events/poll`` and ``events/stream``.

The Python SDK 1.x has no Events support, so :func:`install_events` adds
the request type to the SDK's closed request union and registers one
handler; the SDK's own dispatcher stays in charge. Streams are the reply
to one request, so they work with the stateless Streamable HTTP transport.

Payloads carry metadata only (no body). Subject and sender are untrusted
text from the mailbox. Raw EWS ids never leave: ids are aliased when an
event is served (§Ids).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Any, ClassVar, Dict, List, Literal, Optional, Tuple, Union

import mcp.types as types
from mcp.shared.exceptions import McpError
from mcp.shared.message import ServerMessageMetadata, SessionMessage
from pydantic import ConfigDict, Field, model_serializer

from .cache.sync import MESSAGE_CREATED

logger = logging.getLogger(__name__)

EVENTS_EXTENSION = "io.modelcontextprotocol/events"
CORRELATION_KEY = "io.modelcontextprotocol/subscriptionId"
HEARTBEAT_SECONDS = 30.0
# A process that does not hold the sync lease gets no in-process wake-up;
# it re-reads the shared log at least this often.
RECHECK_SECONDS = 5.0
PAGE_MAX = 100
POLL_HINT_MS = 5000

_CURSOR = re.compile(r"v1\.([0-9a-f]{16})\.([0-9]{1,20})")


class EventError(Exception):
    def __init__(self, message: str, code: int = -32602,
                 data: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.data = data


# ----------------------------------------------------------------- SDK glue


class EventParams(types.RequestParams):
    model_config = ConfigDict(extra="allow")


class EventRequest(types.Request[EventParams, str]):
    method: Literal["events/list", "events/poll", "events/stream",
                    "events/subscribe", "events/unsubscribe"]
    params: EventParams = Field(default_factory=EventParams)


class EventResult(types.EmptyResult):
    resultType: Literal["complete"] = "complete"

    @model_serializer(mode="wrap")
    def _keep_cursor(self, serialize):
        result = serialize(self)
        # The SDK drops None fields; an explicit null cursor is meaningful.
        if self.model_extra and "cursor" in self.model_extra:
            result["cursor"] = self.model_extra["cursor"]
        return result


def _install_types() -> None:
    """Extend the SDK 1.x closed request union. ServerSession reads
    ``types.ClientRequest`` when it is built, so this must run before the
    first session (it does: install_events runs at server build time)."""
    if getattr(types.ClientRequest, "_ews_events", False):
        return

    class ClientRequest(types.ClientRequest):  # type: ignore[valid-type,misc]
        root: Union[types.ClientRequestType, EventRequest]  # type: ignore[assignment]
        _ews_events: ClassVar[bool] = True

    types.ClientRequest = ClientRequest  # type: ignore[misc]


async def _notify(context: Any, kind: str, data: Dict[str, Any]) -> None:
    """Send one notifications/events/<kind> on the request's own stream."""
    message = types.JSONRPCNotification(
        jsonrpc="2.0",
        method="notifications/events/" + kind,
        params={**data, "_meta": {CORRELATION_KEY: context.request_id}},
    )
    await context.session._write_stream.send(
        SessionMessage(
            types.JSONRPCMessage(message),
            metadata=ServerMessageMetadata(related_request_id=context.request_id),
        )
    )


# --------------------------------------------------------------------- hub


class EventHub:
    """The change log as an event source, plus the sync engine's wake-up."""

    def __init__(self, ctx: Any):
        self.ctx = ctx
        self.folders = [
            k.strip().lower()
            for k in (ctx.settings.ews_events_folders or "").split(",") if k.strip()
        ]
        self.heartbeat_seconds = HEARTBEAT_SECONDS
        self.recheck_seconds = RECHECK_SECONDS
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._signal: Optional[asyncio.Event] = None
        self._epoch: Optional[str] = None

    @property
    def store(self) -> Any:
        if self.ctx.cache is None:
            raise EventError("Event unavailable: the mail cache is off.", -32023,
                             {"kind": "event"})
        return self.ctx.cache

    # Wake-up. notify() runs on the EWS pool thread.

    def signal(self) -> asyncio.Event:
        loop = asyncio.get_running_loop()
        if self._signal is None or self._loop is not loop:
            self._loop, self._signal = loop, asyncio.Event()
        return self._signal

    def notify(self) -> None:
        loop, signal = self._loop, self._signal
        if loop is None or signal is None or loop.is_closed():
            return

        def wake() -> None:
            # Swap first, so a stream that re-arms after waking waits on a
            # fresh event, then release everyone waiting on the old one.
            self._signal = asyncio.Event()
            signal.set()

        try:
            loop.call_soon_threadsafe(wake)
        except RuntimeError:
            pass

    # Catalog.

    def catalog(self) -> List[Dict[str, Any]]:
        return [{
            "name": MESSAGE_CREATED,
            "description": (
                "New mail in a mailbox folder (default inbox): metadata only, "
                "no body. Fires once per message when the background sync "
                "first sees it there, including messages moved or restored "
                "into the folder. Subject and sender are untrusted text from "
                "the mailbox. Read the message with get_message using `id`."
            ),
            "delivery": ["poll", "push"],
            "inputSchema": {
                "type": "object",
                "properties": {
                    "folder": {"type": "string", "enum": list(self.folders),
                               "default": self.folders[0] if self.folders else "inbox"},
                },
                "additionalProperties": False,
            },
            "payloadSchema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Message alias for get_message."},
                    "folder": {"type": "string"},
                    "from": {"type": "string"},
                    "sender_email": {"type": "string"},
                    "subject": {"type": "string"},
                    "date": {"type": ["string", "null"], "format": "date-time"},
                    "unread": {"type": "boolean"},
                    "attach": {"type": "boolean"},
                    "importance": {"type": "string"},
                    "thread": {"type": "string"},
                    "web_link": {"type": "string", "format": "uri",
                                 "description": "Outlook on the web read URL, when Exchange returns one."},
                },
                "required": ["id", "folder", "subject"],
            },
        }]

    # Arguments and cursors.

    def check_name(self, name: Any) -> str:
        if not isinstance(name, str):
            raise EventError("Select an event name.")
        if name != MESSAGE_CREATED or not self.folders:
            raise EventError("Unknown event name.", -32023, {"kind": "event"})
        return name

    def folder_arg(self, arguments: Any) -> str:
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict) or set(arguments) - {"folder"}:
            raise EventError("Invalid event arguments: only `folder` is accepted.")
        folder = arguments.get("folder", self.folders[0])
        if not isinstance(folder, str) or folder.strip().lower() not in self.folders:
            raise EventError(
                f"Folder not watched. Watched folders: {', '.join(self.folders)}.")
        return folder.strip().lower()

    def epoch(self) -> str:
        if self._epoch is None:
            self._epoch = self.store.ensure_meta("events_epoch", secrets.token_hex(8))
        return self._epoch

    def cursor(self, seq: int) -> str:
        return f"v1.{self.epoch()}.{int(seq)}"

    def position(self, value: Any) -> Tuple[int, bool]:
        """(seq to read after, truncated). Null starts at the head."""
        lo, hi = self.store.change_log_bounds()
        if value is None:
            return hi, False
        match = _CURSOR.fullmatch(value) if isinstance(value, str) else None
        if match is None:
            raise EventError("Invalid event cursor.")
        epoch, number = match.group(1), int(match.group(2))
        earliest = lo - 1 if lo else hi
        if epoch != self.epoch() or number > hi:
            return earliest, True  # another mirror, or a future position
        if lo and number < lo - 1:
            return earliest, True  # pruned past the cursor
        return number, False

    # Reading.

    async def page(self, folder: str, after: int, limit: int,
                   max_age_ms: Optional[int] = None
                   ) -> Tuple[List[Dict[str, Any]], int, bool, bool]:
        """(events, new position, aged-out, more) after ``after``."""
        # Head first: a row logged after this read is returned by the read
        # below or by the next one, never skipped by the catch-up.
        _, head = await asyncio.to_thread(self.store.change_log_bounds)
        rows = await asyncio.to_thread(
            self.store.read_changes, MESSAGE_CREATED, folder, after, limit + 1)
        more = len(rows) > limit
        rows = rows[:limit]
        aged = False
        if max_age_ms is not None:
            cutoff = time.time() - max_age_ms / 1000
            kept = [r for r in rows if r["ts"] >= cutoff]
            aged = len(kept) != len(rows)
        else:
            kept = rows
        events = await asyncio.to_thread(self._render, folder, kept)
        position = rows[-1]["seq"] if rows else after
        if not more:
            # Nothing left in this folder: catch up to the global head so
            # an idle cursor keeps pace with the log and is not pruned past.
            position = max(position, head)
        return events, position, aged, more

    def _render(self, folder: str, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [self.event(folder, r["seq"], r["ts"], r["payload"]) for r in rows]

    def event(self, folder: str, seq: int, ts: int, p: Dict[str, Any]) -> Dict[str, Any]:
        aliaser = self.ctx.aliaser
        name, email = p.get("sender_name") or "", p.get("sender_email") or ""
        data: Dict[str, Any] = {
            "id": aliaser.alias_for(p["ews_id"], "m", changekey=p.get("changekey"),
                                    internet_message_id=p.get("internet_message_id")),
            "folder": folder,
            "from": f"{name} <{email}>" if name and name != email else email,
            "sender_email": email,
            "subject": p.get("subject") or "",
            "date": p.get("date_iso"),
        }
        if not p.get("is_read"):
            data["unread"] = True
        if p.get("has_attachments"):
            data["attach"] = True
        imp = (p.get("importance") or "").strip().lower()
        if imp in ("high", "low"):
            data["importance"] = imp
        if p.get("conversation_id"):
            data["thread"] = aliaser.alias_for(p["conversation_id"], "t")
        if p.get("web_link"):
            data["web_link"] = p["web_link"]
        identity = f"{folder}:{p['ews_id']}"
        stamp = (datetime.fromtimestamp(ts, timezone.utc)
                 .isoformat().replace("+00:00", "Z"))
        return {
            "eventId": "evt_" + hashlib.sha256(identity.encode()).hexdigest()[:32],
            "name": MESSAGE_CREATED,
            "timestamp": stamp,
            "data": data,
            "cursor": self.cursor(seq),
        }


# ---------------------------------------------------------------- protocol


def _stream_params(hub: EventHub, params: Dict[str, Any], mode: str
                   ) -> Tuple[str, Optional[int]]:
    allowed = {"name", "arguments", "cursor", "maxAgeMs",
               "maxEvents" if mode == "poll" else "heartbeatMs"}
    if set(params) - allowed:
        raise EventError("Invalid event parameters.")
    hub.check_name(params.get("name"))
    folder = hub.folder_arg(params.get("arguments"))
    age = params.get("maxAgeMs")
    if age is not None and (type(age) is not int or age < 0):
        raise EventError("maxAgeMs must be a non-negative integer.")
    if "heartbeatMs" in params and (type(params["heartbeatMs"]) is not int
                                    or params["heartbeatMs"] <= 0):
        raise EventError("heartbeatMs must be a positive integer.")
    return folder, age


class EventProtocol:
    def __init__(self, server: Any, hub: EventHub):
        self.server = server
        self.hub = hub

    async def handle(self, request: EventRequest) -> EventResult:
        params = request.params.model_dump(by_alias=True, exclude_unset=True)
        params.pop("_meta", None)
        try:
            if request.method == "events/list":
                if set(params) - {"cursor"} or params.get("cursor") is not None:
                    raise EventError("Invalid events catalog cursor.")
                return EventResult(events=self.hub.catalog())
            if request.method == "events/poll":
                return EventResult(**await self.poll(params))
            if request.method == "events/stream":
                return EventResult(**await self.stream(params))
            raise EventError(
                "Webhook delivery is not offered; use events/stream or events/poll.",
                -32026, {"feature": "deliveryMode", "value": "webhook"})
        except EventError as error:
            raise McpError(types.ErrorData(code=error.code, message=str(error),
                                           data=error.data)) from None

    async def poll(self, params: Dict[str, Any]) -> Dict[str, Any]:
        folder, max_age = _stream_params(self.hub, params, "poll")
        limit = params.get("maxEvents", PAGE_MAX)
        if type(limit) is not int or limit <= 0:
            raise EventError("maxEvents must be a positive integer.")
        after, gap = self.hub.position(params.get("cursor"))
        history = max_age if params.get("cursor") is not None else None
        events, position, aged, more = await self.hub.page(
            folder, after, min(limit, PAGE_MAX), history)
        return {"events": events, "cursor": self.hub.cursor(position),
                "truncated": gap or aged, "hasMore": more,
                "nextPollMs": POLL_HINT_MS}

    async def stream(self, params: Dict[str, Any]) -> Dict[str, Any]:
        hub = self.hub
        folder, max_age = _stream_params(hub, params, "stream")
        context = self.server.request_context
        after, gap = hub.position(params.get("cursor"))
        # maxAgeMs filters replayed history only, never later events.
        replay_age = max_age if params.get("cursor") is not None else None
        replay_head = hub.store.change_log_bounds()[1]
        heartbeat_ms = int(hub.heartbeat_seconds * 1000)
        heartbeat_ms = min(heartbeat_ms, max(1000, params.get("heartbeatMs", heartbeat_ms)))
        await _notify(context, "active", {"cursor": hub.cursor(after),
                                          "truncated": gap,
                                          "heartbeatMs": heartbeat_ms})
        beat_at = time.monotonic() + heartbeat_ms / 1000
        error = {"code": -32023, "message": "Event unavailable."}
        try:
            while True:
                signal = hub.signal()
                age = replay_age if after < replay_head else None
                events, after_next, aged, more = await hub.page(folder, after, PAGE_MAX, age)
                if aged:
                    await _notify(context, "active", {"cursor": hub.cursor(after),
                                                      "truncated": True,
                                                      "heartbeatMs": heartbeat_ms})
                for ev in events:
                    await _notify(context, "event", ev)
                    beat_at = time.monotonic() + heartbeat_ms / 1000
                after = after_next
                if more:
                    continue
                remaining = beat_at - time.monotonic()
                if remaining <= 0:
                    await _notify(context, "heartbeat", {"cursor": hub.cursor(after)})
                    beat_at = time.monotonic() + heartbeat_ms / 1000
                    continue
                try:
                    await asyncio.wait_for(signal.wait(),
                                           timeout=min(remaining, hub.recheck_seconds))
                except asyncio.TimeoutError:
                    pass
        except EventError as exc:
            error = {"code": exc.code, "message": str(exc)}
        await _notify(context, "terminated", {"error": error})
        return {"_meta": {CORRELATION_KEY: context.request_id}}


def install_events(server: Any, ctx: Any) -> Optional[EventHub]:
    """Serve Events on ``server`` when EWS_EVENTS_ENABLED; returns the hub."""
    if not getattr(ctx.settings, "ews_events_enabled", False):
        return None
    hub = EventHub(ctx)
    if not hub.folders:
        logger.warning("EWS_EVENTS_ENABLED but EWS_EVENTS_FOLDERS is empty — events off")
        return None
    cached = {k.strip().lower() for k in (ctx.settings.ews_cache_folders or "").split(",")}
    missing = [f for f in hub.folders if f not in cached]
    if missing:
        logger.warning("event folders %s are not in EWS_CACHE_FOLDERS; they never fire",
                       missing)
    _install_types()
    protocol = EventProtocol(server, hub)
    original = server.get_capabilities

    def capabilities(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        extensions = {**(getattr(result, "extensions", None) or {}), EVENTS_EXTENSION: {}}
        # Both forms: the extension, and the top-level key gateways read.
        return result.model_copy(update={"extensions": extensions, "events": {}})

    server.get_capabilities = capabilities
    server.request_handlers[EventRequest] = protocol.handle
    return hub
