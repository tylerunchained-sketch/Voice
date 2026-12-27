"""Generation-fenced streaming client for Breeze TTS 2 v0.1.7."""

import asyncio
import json
import time
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterable
from dataclasses import dataclass, replace
from contextlib import suppress
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed
from websockets.protocol import State

from .breeze_client import BreezeTTSClient, CHAT_SAMPLING, CHAT_SPLIT_CHARS, HOST, SAMPLE_RATE

from .breeze_protocol import breeze_delivery_label
from .models import EventKind, SpeechPiece, StreamEvent, TurnEnvelope


@dataclass(slots=True)
class _Connection:
    generation: int
    socket: ClientConnection | None = None
    opening: asyncio.Task[ClientConnection] | None = None
    streaming: bool = False
    clean_done: bool = False


class BreezeWSClient:
    """Run one reply at a time. Keep only a socket that reached clean done."""

    def __init__(self, http: BreezeTTSClient, ref_audio: str, ref_text: str,
                 *, timeout: float = 60.0, sampling: dict | None = None):
        if http.ws_port == -1:
            raise ValueError("Breeze WebSocket is disabled")
        self.url = f"ws://{HOST}:{http.ws_port}"
        self._http = http
        self._reference = (ref_audio, ref_text)
        self._voice_task: asyncio.Task[str] | None = None
        self._timeout = timeout
        self._sampling = {**CHAT_SAMPLING, **(sampling or {})}
        self._connection: _Connection | None = None
        self._retired_through = -1
        self._closed = False

    def set_sampling(self, sampling):
        # Every start frame captures this complete map. The caller serializes
        # replies and can reuse a clean connection as well as the voice ID.
        self._sampling = dict(sampling)

    @property
    def voice_id(self) -> str | None:
        task = self._voice_task
        if task is not None and task.done() and not task.cancelled() and task.exception() is None:
            return task.result()
        return None

    async def _open(self) -> ClientConnection:
        # Playback backpressure pauses socket reads, including pong frames. On this
        # loopback connection, time out active reads instead of timing the listener.
        socket = await connect(self.url, proxy=None, open_timeout=self._timeout,
                               max_queue=8, ping_interval=None)
        try:
            ready = await self._control(socket, "ready")
            if ready.get("sample_rate") != SAMPLE_RATE or ready.get("format") != "s16le":
                raise RuntimeError(f"Unexpected Breeze audio format: {ready}")
            return socket
        except BaseException:
            socket.transport.abort()
            raise

    async def _control(self, socket: ClientConnection, expected: str) -> dict[str, Any]:
        frame = await asyncio.wait_for(socket.recv(), self._timeout)
        message = json.loads(frame) if isinstance(frame, str) else {}
        if message.get("type") != expected:
            raise RuntimeError(f"Breeze expected {expected}; received {message}")
        return message

    async def prepare(self, gen_id: int) -> bool:
        """Reserve a socket before synthesis, including an idle cancellation window."""
        if self._closed or gen_id <= self._retired_through:
            return False
        current = self._connection
        if current is None:
            self._connection = current = _Connection(gen_id)
        elif current.clean_done:
            if gen_id <= current.generation:
                return False
            reuse = current.socket if current.socket and current.socket.state is State.OPEN else None
            self._connection = current = _Connection(gen_id, reuse)
        elif gen_id != current.generation:
            raise RuntimeError("A different Breeze generation still owns the WebSocket")
        if current.socket is None:
            if current.opening is None:
                current.opening = asyncio.create_task(self._open())
            try:
                current.socket = await asyncio.shield(current.opening)
            except asyncio.CancelledError:
                if self._connection is current:
                    self._retire(current)
                    raise
                if asyncio.current_task().cancelling():
                    raise
                return False
            except BaseException:
                self._retire(current)
                raise
        return self._connection is current

    def _retire(self, current: _Connection) -> None:
        if self._connection is not current:
            return
        self._retired_through = max(self._retired_through, current.generation)
        self._connection = None
        if current.socket is not None:
            current.socket.transport.abort()
        elif current.opening is not None:
            if current.opening.done() and not current.opening.cancelled():
                with suppress(Exception):
                    current.opening.result().transport.abort()
            else:
                current.opening.cancel()

    async def cancel_and_retire(self, gen_id: int) -> bool:
        """Detach before returning. Socket EOF cancels even idle and queued sessions."""
        current = self._connection
        if current is None:
            self._retired_through = max(self._retired_through, gen_id)
            return False
        if gen_id != current.generation and not (current.clean_done and gen_id > current.generation):
            return False
        self._retired_through = max(self._retired_through, gen_id)
        self._retire(current)
        return True

    async def close(self) -> None:
        self._closed = True
        if self._connection is not None:
            self._retire(self._connection)
        if self._voice_task is not None:
            await asyncio.gather(self._voice_task, return_exceptions=True)

    async def stream_turn(
        self, turn: TurnEnvelope, first: SpeechPiece, rest: AsyncIterable[SpeechPiece],
        *, direction: str | None = None, seed: int | None = None,
    ) -> AsyncGenerator[StreamEvent, None]:
        """Stream exact PCM byte intervals, reconciling each boundary on the next marker."""
        if not await self.prepare(turn.playback_gen_id):
            return
        lease = self._connection
        assert lease is not None and lease.socket is not None
        socket = lease.socket
        if lease.streaming:
            raise RuntimeError("Breeze generation is already streaming")
        lease.streaming = True
        sender: asyncio.Task[None] | None = None
        pending: deque[tuple[SpeechPiece, float]] = deque()
        slot = asyncio.Semaphore(1)
        offset = 0
        index = 0
        active: SpeechPiece | None = None

        async def send(**payload: Any) -> None:
            await socket.send(json.dumps(payload, ensure_ascii=False))

        async def send_piece(piece: SpeechPiece) -> None:
            nonlocal active_direction
            await slot.acquire()
            text = " ".join(piece.text.split())
            if not text or sum(1 if c.isascii() else 3 for c in text) > CHAT_SPLIT_CHARS:
                raise ValueError("Breeze requires a nonempty, clause-sized speech piece")
            if self._connection is not lease:
                raise asyncio.CancelledError
            # Breeze snapshots the current instruction on flush, even while prior PCM is playing.
            if piece.direction != active_direction and breeze_delivery_label(piece.direction):
                await send(type="instruction", instruction=piece.direction)
                active_direction = piece.direction
            pending.append((replace(piece, text=text), time.monotonic()))
            await send(type="flush", text=text)

        async def send_text() -> None:
            try:
                await send_piece(first)
                async for piece in rest:
                    await send_piece(piece)
                await send(type="end")
            except Exception:
                socket.transport.abort()
                raise

        try:
            voice_task = self._voice_task
            if voice_task is None or (voice_task.done() and self.voice_id is None):
                voice_task = self._voice_task = asyncio.create_task(
                    asyncio.to_thread(self._http.ensure_voice, *self._reference)
                )
            voice_id = await asyncio.shield(voice_task)
            if self._connection is not lease:
                return
            active_direction = first.direction or direction or ""
            if seed is None:
                seed = first.cue_seed if first.cue_seed is not None else 42
            await send(type="start", voice_id=voice_id, seed=seed, instruction=active_direction, **self._sampling)
            started = await self._control(socket, "started")
            if started.get("voice_id") != voice_id:
                raise RuntimeError("Breeze did not open the cached voice")
            sender = asyncio.create_task(send_text())
            while self._connection is lease:
                frame = await asyncio.wait_for(socket.recv(), self._timeout)
                if self._connection is not lease:
                    return
                if isinstance(frame, bytes):
                    if active is None or len(frame) % 2:
                        raise RuntimeError("Misaligned or unlabelled Breeze PCM")
                    offset += len(frame)
                    yield StreamEvent.for_turn(turn, EventKind.PCM, pcm=frame, piece=active)
                    continue
                message = json.loads(frame)
                kind = message.get("type")
                if kind == "queued":
                    yield StreamEvent.for_turn(turn, EventKind.QUEUED)
                elif kind == "instruction_set":
                    continue
                elif kind in ("speaking", "done"):
                    if active is not None:
                        if active.start_byte == offset:
                            raise RuntimeError("Breeze returned no PCM")
                        yield StreamEvent.for_turn(
                            turn, EventKind.PIECE_DONE, piece=replace(active, end_byte=offset)
                        )
                        if self._connection is not lease:
                            return
                    if kind == "done":
                        if pending:
                            raise RuntimeError("Breeze finished before speaking all submitted text")
                        await asyncio.wait_for(asyncio.shield(sender), self._timeout)
                        if self._connection is not lease:
                            return
                        if pending:
                            raise RuntimeError("Breeze finished before speaking all submitted text")
                        lease.clean_done = True
                        yield StreamEvent.for_turn(turn, EventKind.TTS_DONE)
                        return
                    if not pending or pending[0][0].text.strip() != message.get("text"):
                        raise RuntimeError(f"Unexpected Breeze piece: {message}")
                    piece, submitted_at = pending.popleft()
                    active = replace(piece, index=index if piece.index == -1 else piece.index,
                                     start_byte=offset, end_byte=None)
                    slot.release()
                    index += 1
                    yield StreamEvent.for_turn(turn, EventKind.SPEAKING, piece=active, submitted_at=submitted_at)
                else:
                    raise RuntimeError(f"Unexpected Breeze event: {message}")
        except ConnectionClosed:
            if self._connection is lease:
                if sender is not None and sender.done():
                    await sender
                raise
        finally:
            if not lease.clean_done:
                self._retire(lease)
            if sender is not None:
                if not sender.done():
                    sender.cancel()
                # The streaming path checks sender failures before it exits.
                with suppress(asyncio.CancelledError, Exception):
                    await sender
