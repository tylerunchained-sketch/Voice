"""Run the standalone channel template through the real Voice session."""
import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from examples.channel.voice_room import Room
from test_channel import Echo, request
from turn_fixtures import eventually
from voice.channel_api import capabilities, extension_identity, validate_audience
from voice.models import CaptureSource, PlaybackSink, ProfileConfig
from voice.runtime import Runtime


class ChannelAPI(IsolatedAsyncioTestCase):
    def setUp(self):
        self.room = Room()
        self.events = []
        self.runtime = Runtime(self.events.append)
        self.addAsyncCleanup(self.runtime.close)
        self.options = {f["key"]: f.get("default", "") for f in self.room.fields()}
        self.enterContext(patch("voice.plugins.load", side_effect=self.load))

    def load(self, kind, name):
        if kind == "channel":
            return self.room
        self.assertEqual(kind, "agent")
        return Echo()

    async def connect(self, **kwargs):
        params = request()
        params.update(channel=dict(name="example-room", options=self.options), **kwargs)
        await self.runtime.receive(params)
        await eventually(lambda: any(e["event"] == "ready_channel" for e in self.events))

    def test_legacy_names_and_neutral_construction(self):
        p = ProfileConfig("home", channel_id="a")
        self.assertEqual(p, ProfileConfig(profile_id="home", discord_channel_id="a"))
        self.assertEqual(replace(p, discord_channel_id="b").channel_id, "b")
        self.assertIs(CaptureSource.CHANNEL_TEXT, CaptureSource.DISCORD_TEXT)
        self.assertIs(PlaybackSink.CHANNEL, PlaybackSink.DISCORD)

    def test_commands_and_extensions_require_verified_owner(self):
        for capability in ("commands", "extensions"):
            self.room.capabilities = {capability}
            with self.assertRaises(ValueError):
                capabilities(self.room, "example-room")
        self.room.configure(self.options)
        with self.assertRaises(ValueError):
            validate_audience(self.room, self.room.profiles, dict(self.options, user="unbound"))
        identity = extension_identity("example-room", dict(self.options, token="private"), "main")
        self.assertNotIn("token", identity["channel"])

    async def test_rooms_commands_forwarding_and_confirmed_post(self):
        await self.connect()
        self.assertTrue(any(e.get("can_post") for e in self.events))
        room = self.room
        self.assertIsNone(self.runtime.bridge.extensions)
        room.receive(room.guild, "stranger", "room-a", "!new", "wrong")
        room.receive(room.guild, room.user, "room-a", "loop", "bot", bot=True)
        for i, (route, body, expected) in enumerate((
                ("room-a", "hello", "hello"), ("room-b", "test", "test"),
                ("room-a", "!new", "hello / !new"), ("room-a", "!channel work", "work"))):
            room.receive(room.guild, room.user, route, body, str(i), forwarded=i == 2)
            await eventually(lambda: len(room.published) == i + 1)
            target, reply, _ = room.published[-1]
            self.assertEqual(target, route)
            self.assertTrue(reply.startswith(expected), reply)
        self.assertEqual(self.runtime.bridge.controller.selected_profile, "work")
        await self.runtime.receive(dict(action="post", id=1, post_id="manual", text="local"))
        await eventually(lambda: any(e.get("post_id") == "manual" and e["delivered"] for e in self.events))
        self.assertEqual(room.published[-1][:2], ("room-a", "local"))

    async def test_extension_revoked_while_opening(self):
        starting, proceed = asyncio.Event(), asyncio.Event()

        async def start():
            starting.set()
            await proceed.wait()

        self.room.start = start
        task = asyncio.create_task(self.connect(channel_extensions=True, extensions={"old": {"enabled": True}}))
        try:
            await asyncio.wait_for(starting.wait(), 3)
            await self.runtime.receive(dict(action="extensions", id=1, extensions={}))
        finally:
            proceed.set()
            await task
        self.assertEqual(self.runtime.bridge.extensions.active, [])

    async def test_disabled_commands_remain_text(self):
        self.room.capabilities = set()
        await self.connect()
        self.room.receive(self.room.guild, self.room.user, "room-a", "!panel", "first")
        await eventually(lambda: self.room.published)
        self.assertEqual(self.room.published[0][1], "!panel")
        self.assertFalse(any(e.get("can_post") for e in self.events))

    async def test_native_panel_and_input_before_ready(self):
        self.room.capabilities = {"owner", "commands", "panel", "ready"}
        panels = asyncio.Queue()
        self.room.send_event = panels.put
        events = self.room.events

        async def opening():
            yield dict(type="text", channel="room-a", text="!channel work")
            async for event in events():
                yield event

        self.room.events = opening
        await self.connect()
        self.room.receive(self.room.guild, self.room.user, "room-a", "!panel", "id")
        first = await asyncio.wait_for(panels.get(), 2)
        self.assertEqual(first["type"], "panel")
        self.assertEqual(first["scope"]["profile"], "default")
        self.room.inbox.put_nowait(dict(type="text", text="!channel work", scope=first["scope"]))
        second = await asyncio.wait_for(panels.get(), 2)
        self.assertEqual(second["scope"]["profile"], "work")

    async def test_adapter_cannot_mutate_pending_receipt_target_or_grants(self):
        await self.connect(channel_extensions=True)
        host = self.runtime.bridge.extensions
        host.grant("reminder", ["default"])
        host._publish_grants()
        self.room.grants["reminder"].append("unexpected")
        self.assertEqual(host.grants["reminder"], ["room-a"])
        results = []
        confirm = host._expect("msg", host.target("default"), "reply", results.append)
        confirm["target"]["channel_id"] = "unexpected"
        host.receive(dict(type="sent", id="msg", message_id="ack", **confirm))
        self.assertFalse(results)
        confirm["target"]["channel_id"] = "room-a"
        host.receive(dict(type="sent", id="msg", message_id="ack", **confirm))
        self.assertEqual(results[0]["message_id"], "ack")
