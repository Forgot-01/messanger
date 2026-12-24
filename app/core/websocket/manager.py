import asyncio
import contextlib
import logging
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from itertools import batched
from typing import Any
from uuid import uuid4

import orjson
from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.core.configs.app import app_config
from app.core.metrics import (
    WS_ACTIVE_CONNECTIONS,
    WS_ACTIVE_SUBSCRIPTIONS,
    WS_CONNECTION_EVICTIONS,
    WS_DELIVERY_LATENCY,
    WS_GATEWAY_STREAM_CLAIMED,
    WS_GATEWAY_STREAM_LENGTH,
    WS_GATEWAY_STREAM_PENDING,
    EvictionReasonEnum,
)
from app.core.utils import now_utc
from app.core.websocket.dtos import DeliveryDTO
from app.core.websocket.keys import WebsocketKeys
from app.core.websocket.presence import PresenceService
from app.core.websocket.websocket import WSConnection

logger = logging.getLogger(__name__)

_LOCAL_SEND_BATCH_SIZE = 1_024
_CLAIM_START_ID = "0-0"


def default_gateway_id() -> str:
    host = os.getenv("GATEWAY_ID") or os.getenv("HOSTNAME") or "local-gateway"
    return f"{host}-{os.getpid()}-{uuid4().hex[:12]}"



@dataclass(slots=True)
class ConnectionManager:
    redis: Redis
    presence_service: PresenceService
    gateway_id: str = field(default_factory=default_gateway_id)
    connections_by_id: dict[str, WSConnection] = field(default_factory=dict)
    connections_by_user: dict[int, set[str]] = field(default_factory=lambda: defaultdict(set))
    connections_by_chat: dict[str, set[str]] = field(default_factory=dict)
    _subscription_count: int = 0
    _heartbeat_slots: list[set[str]] = field(
        default_factory=lambda: [set() for _ in range(max(1, app_config.WS_HEARTBEAT_INTERVAL))]
    )
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _shutdown_event: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def stream_key(self) -> str:
        return WebsocketKeys.gateway_stream_key(self.gateway_id)

    @property
    def stream_group(self) -> str:
        return f"ws-gateway-{self.gateway_id}"

    @property
    def stream_consumer(self) -> str:
        return self.gateway_id

    async def startup(self) -> None:
        self._shutdown_event.clear()
        tasks = [
            asyncio.create_task(self._heartbeat_loop(), name=f"ws:heartbeat:{self.gateway_id}"),
            asyncio.create_task(self._refresh_routes_loop(), name=f"ws:routes:{self.gateway_id}"),
            asyncio.create_task(self._consume_gateway_stream_loop(), name=f"ws:stream:{self.gateway_id}"),
            asyncio.create_task(self._claim_pending_loop(), name=f"ws:claim:{self.gateway_id}"),
            asyncio.create_task(self._stream_metrics_loop(), name=f"ws:metrics:{self.gateway_id}"),
        ]
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        self._shutdown_event.set()
        async with self._lock:
            conns = list(self.connections_by_id.values())

        for batch in batched(conns, 32, strict=False):
            WS_CONNECTION_EVICTIONS.labels(
                gateway_id=self.gateway_id, reason=EvictionReasonEnum.EVICTION_REASON_SHUTDOWN
            ).inc(len(batch))
            await asyncio.gather(*(
                self.unregister(conn, close_code=1001, close_reason="server shutdown") for conn in batch
            ), return_exceptions=True)

        gateway_connections = await self.redis.smembers(
            WebsocketKeys.gateway_route_key(self.gateway_id)
        )
        if gateway_connections:
            pipe = self.redis.pipeline(transaction=False)
            for cid in gateway_connections:
                pipe.delete(WebsocketKeys.connection_key(cid)) # pyright: ignore[reportArgumentType]
            pipe.delete(WebsocketKeys.gateway_route_key(self.gateway_id))
            await pipe.execute()

        self._export_state_metrics()
        logger.info("ChannelConnectionManager shut down")

    async def register(self, conn: WSConnection) -> None:
        conn.gateway_id = self.gateway_id

        stale_to_close: list[WSConnection] = []
        async with self._lock:
            self.connections_by_id[conn.connection_id] = conn
            self._heartbeat_slot(conn.connection_id).add(conn.connection_id)
            user_conns = self.connections_by_user[conn.user_id]
            user_conns.add(conn.connection_id)
            is_first_local_connection = len(user_conns) == 1

            overflow = len(user_conns) - app_config.WS_MAX_CONNECTIONS_PER_USER
            if overflow > 0:
                stale_to_close.extend(
                    sorted((
                        self.connections_by_id[cid]
                        for cid in user_conns
                        if cid in self.connections_by_id
                    ),
                    key=lambda c: c.connected_at,
                    )[:overflow]
                )

        await self.set_route_users(conn)
        await conn.start()

        if is_first_local_connection:
            await self.presence_service.set_online(conn.user_id)

        for stale in stale_to_close:
            if stale.connection_id == conn.connection_id:
                continue
            WS_CONNECTION_EVICTIONS.labels(
                gateway_id=self.gateway_id, reason=EvictionReasonEnum.EVICTION_REASON_CONNECTION_LIMIT
            ).inc()
            asyncio.create_task(
                self.unregister(stale, close_code=1012, close_reason="connection limit exceeded"),
                name=f"ws:evict:{stale.connection_id}",
            )

        self._export_state_metrics()
        logger.debug(
            "WebSocket registered",
            extra={"connection_id": conn.connection_id, "user_id": conn.user_id},
        )

    async def unregister(
        self,
        conn: WSConnection,
        *,
        close_code: int = 1000,
        close_reason: str = "",
    ) -> None:
        async with self._lock:
            if self.connections_by_id.pop(conn.connection_id, None) is None:
                return
            self._heartbeat_slot(conn.connection_id).discard(conn.connection_id)
            user_conns = self.connections_by_user.get(conn.user_id)
            if user_conns is not None:
                user_conns.discard(conn.connection_id)
                if not user_conns:
                    self.connections_by_user.pop(conn.user_id, None)

            subscribed_channels = set(conn.subscriptions)
            for channel in subscribed_channels:
                self._unsubscribe_channel_in_memory(conn, channel)

        route_value = f"{self.gateway_id}:{conn.connection_id}"
        pipe = self.redis.pipeline(transaction=False)
        pipe.srem(WebsocketKeys.user_route_key(conn.user_id), route_value)
        pipe.srem(WebsocketKeys.gateway_route_key(self.gateway_id), conn.connection_id)
        pipe.delete(WebsocketKeys.connection_key(conn.connection_id))
        try:
            await pipe.execute()
        finally:
            self._export_state_metrics()
            await conn.close(code=close_code, reason=close_reason)

    def _heartbeat_slot(self, cid: str) -> set[str]:
        return self._heartbeat_slots[hash(cid) % len(self._heartbeat_slots)]

    async def _heartbeat_loop(self) -> None:
        slot = 0
        while not self._shutdown_event.is_set():
            await asyncio.sleep(1)
            try:
                await self._ping_slot(self._heartbeat_slots[slot])
            except Exception:
                logger.exception("Gateway heartbeat failed")
            slot = (slot + 1) % len(self._heartbeat_slots)

    async def _ping_slot(self, slot: set[str]) -> None:
        now = time.monotonic()
        for batch in batched(tuple(slot), 512, strict=False):
            failed = []
            for cid in batch:
                conn = self.connections_by_id.get(cid)
                if conn is None:
                    continue
                idle = now - conn.last_activity
                if conn.closed or idle > app_config.WS_HEARTBEAT_TIMEOUT:
                    if not conn.closed:
                        WS_CONNECTION_EVICTIONS.labels(
                            gateway_id=self.gateway_id, reason=EvictionReasonEnum.EVICTION_REASON_HEARTBEAT_TIMEOUT
                        ).inc()
                    failed.append((conn, 1001, "heartbeat timeout"))
                elif not conn.try_send({"type": "ws.ping", "connection_id": cid}):
                    failed.append((conn, 1013, "heartbeat queue full"))
            for group in batched(failed, 16, strict=False):
                await asyncio.gather(*(
                    self.unregister(conn, close_code=code, close_reason=reason)
                    for conn, code, reason in group
                ))
            await asyncio.sleep(0)

    def _renew_topic(self, pipe: Any, channel: str) -> None:
        key = WebsocketKeys.chat_gateways(channel)
        ttl = app_config.WS_ACTIVE_SUBSCRIPTION_TTL
        now = int(time.time())
        pipe.zremrangebyscore(key, "-inf", now)
        pipe.zadd(key, {self.gateway_id: now + ttl})
        pipe.expire(key, ttl)

    async def subscribe_channel(self, conn: WSConnection, channel: str) -> None:
        # Publish the lease before acknowledging the subscription. Concurrent
        # first subscribers may both renew it; ZADD is idempotent.
        if channel not in self.connections_by_chat:
            pipe = self.redis.pipeline(transaction=False)
            self._renew_topic(pipe, channel)
            await pipe.execute()
        if conn.closed or self.connections_by_id.get(conn.connection_id) is not conn:
            return
        if channel not in conn.subscriptions:
            self.connections_by_chat.setdefault(channel, set()).add(conn.connection_id)
            conn.subscriptions.add(channel)
            self._subscription_count += 1
            self._export_state_metrics()

    async def unsubscribe_channel(self, conn: WSConnection, channel: str) -> None:
        # Let the last gateway lease expire: a delayed ZREM must never undo
        # a concurrent re-subscription. Delivery always checks local membership.
        self._unsubscribe_channel_in_memory(conn, channel)
        self._export_state_metrics()

    async def send_to_users_local(self, event: DeliveryDTO) -> None:
        delivery = event.delivery
        if delivery.local_topic:
            if not delivery.require_subscription:
                raise ValueError("Topic delivery requires a subscription")
            ids = tuple(self.connections_by_chat.get(event.channel, ()))
        else:
            ids = tuple(
                cid for uid in set(delivery.recipients)
                for cid in self.connections_by_user.get(uid, ())
            )
        if not ids:
            return
        excluded = set(delivery.excluded_users)

        frame = orjson.dumps(
            {
                "type": event.type, "channel": event.channel,
                "payload": event.payload, "ts": event.ts, "enqueued_at": now_utc().isoformat()
            }
        )

        delta = event.payload.get("event") or {}
        name = event.payload.get("event_name")
        revoke = name in ("chats.member.left", "chats.member.kicked") or (
            name == "chats.member.banned" and delta.get("ban")
        )
        for batch in batched(ids, _LOCAL_SEND_BATCH_SIZE, strict=False):
            failed = []
            sent = 0
            for cid in batch:
                conn = self.connections_by_id.get(cid)
                if conn is None or conn.closed or conn.user_id in excluded:
                    continue
                if delivery.require_subscription and event.channel not in conn.subscriptions:
                    continue
                if name == "chats.chat.deleted" or (revoke and delta.get("target_user_id") == conn.user_id):
                    self._unsubscribe_channel_in_memory(conn, event.channel)
                    self._export_state_metrics()
                if conn.try_enqueue(frame):
                    sent += 1
                else:
                    failed.append(conn)
            if sent:
                self._observe_delivery_latency(event, sent)
            for group in batched(failed, 16, strict=False):
                WS_CONNECTION_EVICTIONS.labels(
                    gateway_id=self.gateway_id, reason=EvictionReasonEnum.EVICTION_REASON_SLOW_CONSUMER
                ).inc(len(group))
                await asyncio.gather(*(
                    self.unregister(conn, close_code=1013, close_reason="slow consumer") for conn in group
                ))
            if len(ids) > _LOCAL_SEND_BATCH_SIZE:
                await asyncio.sleep(0)

    def _observe_delivery_latency(self, event: DeliveryDTO, sent: int) -> None:
        try:
            latency = (now_utc() - datetime.fromisoformat(event.ts)).total_seconds()
        except (ValueError, TypeError):
            return
        if latency < 0:
            return
        histogram = WS_DELIVERY_LATENCY.labels(gateway_id=self.gateway_id)
        for _ in range(sent):
            histogram.observe(latency)

    async def set_route_users(self, conn: WSConnection) -> None:
        pipe = self.redis.pipeline(transaction=False)
        self._stage_route(pipe, conn)
        await pipe.execute()

    def _stage_route(self, pipe: Any, conn: WSConnection) -> None:
        route_value = f"{self.gateway_id}:{conn.connection_id}"
        pipe.sadd(WebsocketKeys.user_route_key(conn.user_id), route_value)
        pipe.expire(WebsocketKeys.user_route_key(conn.user_id), app_config.WS_REDIS_CONNECTION_TTL)
        pipe.sadd(WebsocketKeys.gateway_route_key(self.gateway_id), conn.connection_id)
        pipe.expire(WebsocketKeys.gateway_route_key(self.gateway_id), app_config.WS_REDIS_CONNECTION_TTL)
        pipe.set(
            WebsocketKeys.connection_key(conn.connection_id),
            orjson.dumps(
                {
                    "user_id": conn.user_id,
                    "gateway_id": self.gateway_id,
                    "device_id": conn.device_id,
                    "connected_at": conn.connected_at.isoformat(),
                }
            ),
            ex=app_config.WS_REDIS_CONNECTION_TTL,
        )

    async def _refresh_routes(self) -> None:
        await self.redis.expire(self.stream_key, app_config.WS_REDIS_CONNECTION_TTL)
        conns = list(self.connections_by_id.values())
        for batch in batched(conns, 100, strict=False):
            pipe = self.redis.pipeline(transaction=False)
            for conn in batch:
                if not conn.closed:
                    self._stage_route(pipe, conn)
            await pipe.execute()
            for conn in batch:
                if conn.closed:
                    await self.unregister(conn)

        for channels in batched(tuple(self.connections_by_chat), 100, strict=False):
            pipe = self.redis.pipeline(transaction=False)
            for channel in channels:
                if channel in self.connections_by_chat:
                    self._renew_topic(pipe, channel)
            await pipe.execute()
        for users in batched(conns, 1000, strict=False):
            await self._refresh_presence(list(users))

    async def _refresh_routes_loop(self) -> None:
        interval = max(1, min(30, app_config.WS_REDIS_CONNECTION_TTL // 2, app_config.WS_ACTIVE_SUBSCRIPTION_TTL // 2))
        tick = 0
        delay = interval
        while not self._shutdown_event.is_set():
            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=float(delay))
                break
            except TimeoutError:
                pass

            started = time.monotonic()
            tick += 1
            try:
                await self._refresh_routes()
                if tick % app_config.WS_PRESENCE_CLEANUP_EVERY_TICKS == 0:
                    await self.presence_service.cleanup_stale()

                self._export_state_metrics()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("WebSocket route refresh failed")
            delay = max(1.0, interval - (time.monotonic() - started))

    async def _refresh_presence(self, conns: list[WSConnection]) -> None:
        user_ids = {conn.user_id for conn in conns if not conn.closed}
        if not user_ids:
            return
        await self.presence_service.refresh(user_ids)

    async def _ensure_stream_group(self) -> None:
        try:
            await self.redis.xgroup_create(
                name=self.stream_key,
                groupname=self.stream_group,
                id="0-0",
                mkstream=True,
            )
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    async def _consume_gateway_stream_loop(self) -> None:
        consecutive_errors = 0
        with contextlib.suppress(Exception):
            await self._claim_pending_entries()

        while not self._shutdown_event.is_set():
            try:
                messages = await self.redis.xreadgroup(
                    groupname=self.stream_group,
                    consumername=self.stream_consumer,
                    streams={self.stream_key: ">"},
                    count=app_config.WS_GATEWAY_STREAM_READ_COUNT,
                    block=app_config.WS_GATEWAY_STREAM_BLOCK_MS,
                )
                consecutive_errors = 0

                if not messages:
                    continue

                entries = [
                    (message_id, fields)
                    for _stream_name, stream_messages in messages
                    for message_id, fields in stream_messages # pyright: ignore[reportGeneralTypeIssues]
                ]
                await self._process_entries(entries)

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if isinstance(exc, ResponseError) and "NOGROUP" in str(exc):
                    with contextlib.suppress(Exception):
                        await self._ensure_stream_group()
                consecutive_errors += 1
                backoff = min(consecutive_errors * 0.5, 10.0)
                logger.exception(
                    "WebSocket gateway stream consumer error; retrying in %.1fs",
                    backoff,
                )
                await asyncio.sleep(backoff)

    async def _claim_pending_loop(self) -> None:
        interval = float(app_config.WS_GATEWAY_STREAM_CLAIM_INTERVAL)
        while not self._shutdown_event.is_set():
            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=interval)
                break
            except TimeoutError:
                pass

            try:
                await self._claim_pending_entries()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Failed to claim pending gateway stream entries")

    async def _claim_pending_entries(self) -> int:
        await self._ensure_stream_group()

        claimed_total = 0
        cursor: Any = _CLAIM_START_ID
        while not self._shutdown_event.is_set():
            result = await self.redis.xautoclaim(
                name=self.stream_key,
                groupname=self.stream_group,
                consumername=self.stream_consumer,
                min_idle_time=app_config.WS_GATEWAY_STREAM_CLAIM_MIN_IDLE_MS,
                start_id=cursor,
                count=app_config.WS_GATEWAY_STREAM_CLAIM_COUNT,
            )

            next_cursor, entries = result[0], result[1]
            if entries:
                claimed_total += len(entries)
                WS_GATEWAY_STREAM_CLAIMED.labels(gateway_id=self.gateway_id).inc(len(entries))
                await self._process_entries(list(entries))

            cursor = _decode(next_cursor)
            if not cursor or cursor == _CLAIM_START_ID:
                break

        if claimed_total:
            logger.info(
                "Reclaimed pending websocket gateway stream entries",
                extra={"claimed": claimed_total},
            )
        return claimed_total

    async def _process_entries(self, entries: list[Any]) -> None:
        if not entries:
            return

        ack_ids = []
        # Process in stream order, including membership revocations.
        for message_id, fields in entries:
            try:
                await self._process_gateway_stream_entry(message_id, fields)
            except Exception:
                logger.exception("Gateway delivery failed", extra={"stream_id": message_id})
            else:
                ack_ids.append(message_id)

        if ack_ids:
            pipe = self.redis.pipeline(transaction=True)
            pipe.xack(self.stream_key, self.stream_group, *ack_ids)
            pipe.xdel(self.stream_key, *ack_ids)
            await pipe.execute()

    async def _stream_metrics_loop(self) -> None:
        interval = float(app_config.WS_GATEWAY_STREAM_METRICS_INTERVAL)
        while not self._shutdown_event.is_set():
            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=interval)
                break
            except TimeoutError:
                pass

            try:
                await self.export_stream_metrics()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Failed to export websocket gateway stream metrics")

    async def export_stream_metrics(self) -> None:
        length = await self.redis.xlen(self.stream_key)
        WS_GATEWAY_STREAM_LENGTH.labels(gateway_id=self.gateway_id).set(float(length or 0))

        with contextlib.suppress(ResponseError):
            summary = await self.redis.xpending(self.stream_key, self.stream_group)
            pending = summary.get("pending", 0) if isinstance(summary, dict) else 0
            WS_GATEWAY_STREAM_PENDING.labels(gateway_id=self.gateway_id).set(float(pending or 0))

        self._export_state_metrics()

    async def _process_gateway_stream_entry(self, message_id: Any, fields: dict[Any, Any]) -> Any:
        event = DeliveryDTO.model_validate_json(fields["event"])
        if event.expires_at is not None and datetime.fromisoformat(event.expires_at) <= now_utc():
            return message_id

        await self.send_to_users_local(event)
        return message_id

    async def send_user_payload(self, event: DeliveryDTO) -> None:
        routes: set[str] = await self.redis.smembers(
            WebsocketKeys.user_route_key(event.delivery.recipients[0])
        ) # pyright: ignore[reportAssignmentType]

        gateways: set[str] = set()
        for raw in routes or ():
            gateway_id, _sep, connection_id = raw.partition(":")
            if gateway_id and connection_id:
                gateways.add(gateway_id)

        if not gateways:
            return

        pipe = self.redis.pipeline(transaction=False)
        frame = event.model_dump_json()
        for gateway_id in gateways:
            pipe.xadd(
                WebsocketKeys.gateway_stream_key(gateway_id),
                fields={
                    "event": frame,
                },
                maxlen=app_config.WS_GATEWAY_STREAM_MAXLEN,
                approximate=True,
            )
            pipe.expire(WebsocketKeys.gateway_stream_key(gateway_id), app_config.WS_REDIS_CONNECTION_TTL, nx=True)
        await pipe.execute()

    def _export_state_metrics(self) -> None:
        WS_ACTIVE_CONNECTIONS.labels(gateway_id=self.gateway_id).set(len(self.connections_by_id))
        WS_ACTIVE_SUBSCRIPTIONS.labels(gateway_id=self.gateway_id).set(
            self._subscription_count
        )

    def _unsubscribe_channel_in_memory(self, conn: WSConnection, channel: str) -> None:
        if channel not in conn.subscriptions:
            return
        conn.subscriptions.remove(channel)
        members = self.connections_by_chat.get(channel)
        if members is not None:
            members.discard(conn.connection_id)
            self._subscription_count -= 1
            if not members:
                del self.connections_by_chat[channel]


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode()
    return str(value) if value is not None else ""
