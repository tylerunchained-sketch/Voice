"""In-memory test doubles for the session controller. No real channels or accounts."""
import asyncio
from collections import deque
from dataclasses import replace
from functools import partial
import sqlite3
from types import SimpleNamespace

from voice.controller import SessionController as Controller
from voice.asr_chunks import RATE
from voice.models import CaptureSource, EventKind, ProfileConfig, StreamEvent

DEFAULT_PROFILES = {k: ProfileConfig(k, k) for k in ("casual", "engineering", "reading")}
MAX_PCM = 300 * RATE * 2
SessionController = partial(Controller, profiles=DEFAULT_PROFILES, capture_limit_s=300)


class TurnJournal:
    def __init__(self, name):
        assert name == ":memory:"
        self._db = sqlite3.connect(name)
        self._db.row_factory = sqlite3.Row
        self._db.execute("CREATE TABLE turn_diag(turn_id,action,speech_ms,eou_reason,partial_text,rms)")
        self.turns = {}

    def begin_turn(self, turn_id, profile, provider, session, user_input):
        self.turns[turn_id] = SimpleNamespace(user_input=user_input)

    def get_turn(self, turn_id):
        return self.turns.get(turn_id)

    def update_turn(self, turn_id, *, delivery_state):
        self.turns[turn_id].delivery_state = delivery_state

    def record_diag(self, **details):
        self._db.execute("INSERT INTO turn_diag VALUES (?,?,?,?,?,?)", tuple(
            details.get(k) for k in ("turn_id", "action", "speech_ms", "eou_reason", "partial_text", "rms")
        ))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._db.close()


CASUAL = DEFAULT_PROFILES["casual"].discord_channel_id


ENGINEERING = DEFAULT_PROFILES["engineering"].discord_channel_id


VOICE = CaptureSource.DISCORD_VOICE


PC = CaptureSource.DESKTOP_PTT


async def eventually(predicate, timeout=3):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


class RecordingOutput:
    def __init__(self):
        self.calls = []
        self.writable = asyncio.Event()
        self.writable.set()
        self.on_write = lambda turn: None

    async def wait_writable(self, turn):
        await self.writable.wait()

    def write_pcm(self, turn, pcm, *, pace_long_sigh=False):
        self.calls.append(("pcm", turn, pcm))
        self.on_write(turn)

    def finish_audio(self, turn):
        self.calls.append(("drain", turn))

    def stop(self, turn):
        self.calls.append(("stop", turn))

    def stop_audio(self, turn):
        self.calls.append(("stop_audio", turn))

    def pause(self, turn):
        self.calls.append(("pause", turn))

    def resume(self, turn):
        self.calls.append(("resume", turn))

    def publish_text(self, turn, delta, *, final):
        self.calls.append(("text", turn, delta, final))

    def error(self, turn, message):
        self.calls.append(("error", turn, message))


class FakeDriver:
    def __init__(self, *replies):
        self.replies = deque(replies)
        self.calls = []
        self.interrupted = []

    async def stream_turn(self, turn, user_input, *, prompt=None):
        self.calls.append((turn, user_input, prompt))
        reply = self.replies.popleft() if self.replies else ()
        for delta in reply:
            if isinstance(delta, asyncio.Event):
                await delta.wait()
            else:
                yield delta

    async def interrupt_turn(self, turn_id):
        self.interrupted.append(turn_id)
        return True

    async def close(self):
        pass


class FakeTTS:
    def __init__(self):
        self.streams = []
        self.pieces = []
        self.retired = []

    async def stream_turn(self, turn, first, rest, *, direction=None):
        self.streams.append((turn, first, direction))

        async def pieces():
            yield first
            async for piece in rest:
                yield piece

        offset = 0
        async for piece in pieces():
            self.pieces.append((turn, piece))
            start = replace(piece, start_byte=offset)
            yield StreamEvent.for_turn(turn, EventKind.SPEAKING, piece=start)
            yield StreamEvent.for_turn(turn, EventKind.PCM, pcm=bytes(48_000), piece=start)
            offset += 48_000
            yield StreamEvent.for_turn(turn, EventKind.PIECE_DONE, piece=replace(start, end_byte=offset))
        yield StreamEvent.for_turn(turn, EventKind.TTS_DONE)

    async def cancel_and_retire(self, generation):
        self.retired.append(generation)
        return True

    async def close(self):
        pass
