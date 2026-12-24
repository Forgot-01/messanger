import asyncio
import contextlib
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import uuid4

import orjson
from fastapi import WebSocket
from starlette.websockets import WebSocketState

from app.core.configs.app import app_config
from app.core.utils import now_utc


@dataclass(slots=True)
class WSConnection:
    websocket: WebSocket
    user_id: int
    device_id: str
    gateway_id: str
    connection_id: str = field(default_factory=lambda: str(uuid4()))
    connected_at: datetime = field(default_factory=now_utc)
    last_seen_at: datetime = field(default_factory=now_utc)
    subscriptions: set[str] = field(default_factory=set)
    last_seq_by_chat: dict[str, int] = field(default_factory=dict)
    typing_by_chat: dict[str, Any] = field(default_factory=dict)
    send_queue: asyncio.Queue[bytes] = field(
        default_factory=lambda: asyncio.Queue(maxsize=app_config.WS_SEND_QUEUE_SIZE)
    )
    max_queue_bytes: int = 4 * 1024 * 1024
    queued_bytes: int = field(default=0, init=False)
    write_timeout: float = 10.0
    last_activity: float = field(default_factory=time.monotonic)
    writer_task: asyncio.Task[None] | None = field(default=None)
    closed: bool = field(default=False)

    @property
    def is_active(self) -> bool:
        return (
            not self.closed
            and self.websocket.application_state == WebSocketState.CONNECTED
        )

    async def start(self) -> None:
        await self._start_writer()

    async def _start_writer(self) -> None:
        if self.writer_task and not self.writer_task.done():
            return

        self.writer_task = asyncio.create_task(
            self._writer_loop(), name=f"ws:writer:{self.connection_id}"
        )

    async def _writer_loop(self) -> None:
        try:
            while (
                not self.closed
                and self.websocket.application_state == WebSocketState.CONNECTED
            ):
                payload = await self.send_queue.get()
                try:
                    async with asyncio.timeout(self.write_timeout):
                        await self.websocket.send_text(payload.decode())
                finally:
                    self.queued_bytes -= len(payload)
                    self.send_queue.task_done()
        except TimeoutError:
            await self.close(code=1013, reason="write timeout")
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self.closed:
                await self.close(code=1011, reason="writer error")

    def touch(self) -> None:
        self.last_seen_at = now_utc()
        self.last_activity = time.monotonic()


    def try_send(self, event: dict[str, Any]) -> bool:
        return not self.closed and self.try_enqueue(
            orjson.dumps({**event, "enqueued_at": now_utc().isoformat()})
        )

    def try_enqueue(self, payload: bytes) -> bool:
        if self.closed or self.queued_bytes + len(payload) > self.max_queue_bytes:
            return False

        try:
            self.send_queue.put_nowait(payload)
        except asyncio.QueueFull:
            return False

        self.queued_bytes += len(payload)

        return True

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return

        self.closed = True

        current = asyncio.current_task()
        writer = self.writer_task
        if writer and writer is not current and not writer.done():
            writer.cancel()

        if self.websocket.application_state == WebSocketState.CONNECTED:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(2):
                    await self.websocket.close(code=code, reason=reason[:120])

        if writer and writer is not current:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await writer
