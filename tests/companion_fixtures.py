"""Local-only Discord and provider boundaries for the extension integration tests."""
import asyncio
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfoNotFoundError

from test_channel import Transport, request
from turn_fixtures import eventually
from voice.discord import Discord
from voice.runtime import Runtime

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "extensions/companion"))
try:
    from voice_companion import Companion
    from voice_companion.runtime import CompanionRuntime
except ZoneInfoNotFoundError as error:
    raise unittest.SkipTest("Install the companion extension timezone data") from error

GUILD, OWNER, DAILY, READING, TECH, VOICE = [str(111000000000000000 + i) for i in range(6)]
DISCORD = dict(guild=GUILD, user=OWNER, channel=DAILY, default_profile="home",
               profiles=f"reading={READING}\ntech={TECH}", mode="text")


def snowflake():
    return str((int(time.time() * 1000 - 1420070400000) << 22) + uuid4().int % (1 << 22))


class LocalDiscord(Transport):
    def configure(self, options):
        channel = Discord()
        channel.configure(options)
        self.__dict__.update(vars(channel))
        self.voice_enabled = False
        self.can_speak = True
        self.partial_replies = True

    def receipt(self, event, **edits):
        value = dict(id=event["id"], type="sent", message_id=snowflake(), **event["confirm"])
        if "gen" in event:
            value.update(gen=event["gen"])
        return {**value, **edits}


class LocalAgent:
    provider = "codex"

    def __init__(self, host):
        self.host = host

    async def stream_context(self, turn, user_input, *, prompt, interaction):
        interaction.validate()
        self.host.calls.append((turn, user_input, prompt, interaction))
        if interaction.thread:
            interaction.thread(interaction.prior or "local-" + uuid4().hex)
        if self.host.step:
            text = await self.host.step(turn, user_input, prompt, interaction)
        else:
            text = "这是已答复的内容。"
        if text:
            yield text

    async def stream_turn(self, turn, user_input, *, prompt=None):
        yield "普通对话。"


class SessionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.events, self.calls = [], []
        self.step = None
        self.runtime = Runtime(self.events.append)
        self.addAsyncCleanup(self.runtime.close)
        self.enterContext(patch("voice.plugins.load", side_effect=self._load))
        self.options = dict(directory=str(self.home), enabled=True, name="小岚", persona="喜欢航海。",
                            portrait="住在灯塔里。", review=False)

    def _load(self, kind, name):
        if kind == "extension":
            return Companion()
        if kind == "channel":
            return self.transport
        if kind == "agent":
            return LocalAgent(self)
        raise AssertionError(kind)

    async def connect(self, discord=None, *, agent=None, **options):
        self.transport = LocalDiscord()
        params = request()
        if agent:
            params["agent"] = agent
        self.options.update(options)
        params.update(channel=dict(name="discord", options=discord or DISCORD),
                      extensions={"companion": self.options.copy()})
        await self.runtime.receive(params)
        await eventually(lambda: self.runtime.bridge is None or self.runtime.bridge._controllable)
        if not self.runtime.bridge:
            self.fail(self.events[-2:])
        self.bridge = self.runtime.bridge
        self.host = self.bridge.extensions
        self.ext = self.host.active[0]
        self.assertIsInstance(self.ext, CompanionRuntime)
        self.ws = self.ext.ws

    async def disconnect(self):
        await self.runtime.receive(dict(action="stop", id=1))
        self.assertIsNone(self.runtime.bridge)

    async def pop(self, *, types=("text", "panel")):
        try:
            async with asyncio.timeout(getattr(self, "response_timeout", 5)):
                while True:
                    event = await self.transport.sent.get()
                    if event["type"] in types and event.get("final") is not False:
                        return event
        except TimeoutError:
            self.fail(self.events[-6:])

    async def emit(self, text, channel=DAILY, **extra):
        event = dict(type="text", id=snowflake(), channel=channel, text=text)
        await self.transport.received.put({**event, **extra})

    async def respond(self, text, channel=DAILY, *, ack=True, **extra):
        await self.emit(text, channel, **extra)
        message = await self.pop()
        self.assertEqual(message["channel"], channel)
        if ack and "confirm" in message:
            await self.transport.received.put(self.transport.receipt(message))
            await eventually(lambda: message["id"] not in self.host.waiting)
        return message
