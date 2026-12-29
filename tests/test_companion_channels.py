"""Companion integration with a local, non-Discord transport and opaque IDs."""
from unittest.mock import patch

from companion_fixtures import DISCORD, SessionTest
from test_channel import Transport, request
from test_companion_solitude import AUDIENCE, Journey, draft
from turn_fixtures import eventually
from voice.channel_api import channel_profiles, extension_identity
from voice_companion.channel_ids import ChannelIds
from voice_companion.settings import Bindings, digest, normalize
from voice_companion.workspace import Workspace


ROOMS = dict(guild="space:a", user="someone", channel="chat/日常", mode="text",
             default_profile="home", profiles="reading=books")
QQ = dict(guild="10001", user="fixture_ABC", channel="c2c", default_profile="default", mode="both")


class Chat(Transport):
    capabilities = {"owner", "extensions"}
    voice_active = False

    def configure(self, options):
        self.guild, self.user = options["guild"], options["user"]
        self.profiles = channel_profiles(options)

    def receipt(self, event, message_id="ack:1"):
        receipt = dict(type="sent", id=event["id"], message_id=message_id, **event["confirm"])
        if "gen" in event:
            receipt["gen"] = event["gen"]
        return receipt


class ChannelCompanion(SessionTest):
    def test_audience_and_computer_grant_include_platform_but_preserve_discord(self):
        def bind(name):
            return Bindings(normalize({}), extension_identity(name, DISCORD, "main"))

        legacy = bind("discord")
        self.assertEqual(legacy.audience, digest(["main", legacy.target, ""]))
        self.assertEqual(legacy.computer_code,
                         digest(["local-computer-read-open-v2", legacy.audience, "home", "", "text"]))
        first, second = bind("chat"), bind("other")
        self.assertEqual(3, len({x.audience for x in (legacy, first, second)}))
        self.assertEqual(3, len({x.computer_code for x in (legacy, first, second)}))
        self.assertFalse(legacy.ids.valid("msg:abc"))
        self.assertFalse(first.ids.valid("bad\n"))
        self.assertFalse(first.ids.valid("x" * 257))

    def test_qq_private_route_keeps_manual_discord_roles_and_grants_separate(self):
        options = normalize(dict(self.options, daily_profile="home", reading_profile="book"))
        discord = dict(DISCORD, profiles=DISCORD["profiles"].replace("reading=", "book="))
        legacy = Bindings(options, extension_identity("discord", discord, "demo"))
        self.assertTrue(legacy.mapped)
        options.update(controlled=True, computer_binding=legacy.computer_code)
        self.assertTrue(legacy.computer_enabled)
        for route in (QQ, dict(QQ, mode="text", default_profile="book")):
            binding = Bindings(options, extension_identity("qq", route, "demo"))
            self.assertTrue(binding.mapped)
            self.assertEqual(binding.role(route["default_profile"]), "daily")
            self.assertEqual(binding.reading, "")
            self.assertFalse(binding.computer_enabled)
        restored = Bindings(options, extension_identity("discord", discord, "demo"))
        self.assertEqual((restored.daily, restored.reading), ("home", "book"))
        self.assertTrue(restored.computer_enabled)

        for name, route in (("discord", DISCORD), ("chat", QQ), ("qq", dict(QQ, user="")),
                            ("qq", dict(QQ, guild="")), ("qq", dict(QQ, channel="group")),
                            ("qq", dict(QQ, profiles="extra=room")), ("qq", dict(QQ, voice="room")),
                            ("qq", dict(QQ, mode="unknown")), ("qq", dict(QQ, mode="voice", voice="room"))):
            with self.subTest(name=name, route=route):
                identity = extension_identity(name, route, "demo")
                self.assertFalse(Bindings(options, identity).mapped)
                with self.assertRaisesRegex(ValueError, "请核对日常"):
                    Workspace(options, identity, active=True)

    async def start_chat(self, name, rooms=ROOMS, *, authorized=True):
        self.transport = Chat()
        params = request()
        params.update(channel=dict(name=name, options=rooms), channel_extensions=authorized,
                      extensions={"companion": dict(self.options, reminders=True)})
        await self.runtime.receive(params)
        await eventually(lambda: self.runtime.bridge is None or self.runtime.bridge._controllable)
        self.assertIsNotNone(self.runtime.bridge, self.events[-2:])
        self.host = self.runtime.bridge.extensions
        if not authorized:
            self.assertIsNone(self.host)
            return
        self.ext = self.host.active[0]
        self.ws = self.ext.ws

    async def test_qq_omitted_mode_defaults_to_text_only_with_extension_access(self):
        self.options.update(daily_profile="home", reading_profile="book")
        route = QQ.copy()
        del route["mode"]
        self.assertEqual(extension_identity("qq", route, "demo")["channel"]["mode"], "")
        await self.start_chat("qq", route, authorized=False)
        await self.disconnect()
        await self.start_chat("qq", route)
        self.assertEqual(self.ws.binding.role("default"), "daily")
        reply = await self.respond("你好。", "c2c", id="text_1")
        self.assertEqual(reply["text"], "这是已答复的内容。")

    async def test_qq_daily_reply_requires_access_and_isolates_peer_and_platform(self):
        self.options.update(daily_profile="home", reading_profile="book")
        await self.start_chat("qq", QQ, authorized=False)
        await self.disconnect()
        await self.start_chat("qq", QQ)
        reply = await self.respond("聊聊航海。", "c2c", id="in_1")
        self.assertEqual(reply["confirm"]["target"], self.ws.binding.target)
        self.assertEqual(reply["text"], "这是已答复的内容。")
        self.assertIn("喜欢航海", self.calls[-1][2])
        original = self.ws.session("default")
        recent = self.ws.memory.recent(audience=self.ws.audience, session=original)
        self.assertEqual(recent[0]["assistant"], reply["text"])
        await self.respond("十分钟后提醒我出门", "c2c", id="in_2")
        self.assertTrue(self.ws.reminders.pending())
        grant = self.ws.binding.computer_code
        await self.disconnect()
        for name, route in (("qq", dict(QQ, user="fixture_XYZ")), ("qq", dict(QQ, guild="10002")),
                            ("chat", QQ)):
            if name == "chat":
                self.options.update(daily_profile="", reading_profile="")
            await self.start_chat(name, route)
            session = self.ws.session("default")
            self.assertNotEqual(session, original)
            self.assertNotEqual(self.ws.binding.computer_code, grant)
            self.assertFalse(self.ws.memory.recent(audience=self.ws.audience, session=session))
            self.assertFalse(self.ws.reminders.pending())
            await self.disconnect()

    async def test_memory_quotes_and_receipt_are_scoped_to_platform_and_room(self):
        await self.start_chat("chat")
        room = ROOMS["channel"]
        reply = await self.respond("聊一聊纸船。", room, id="client-01", ack=False)
        self.assertNotIn("Discord", self.calls[-1][2])
        event = self.transport.receipt(reply, "message_abc")
        self.host.receive(dict(event, message_id=""))
        self.host.receive(dict(event, target={"channel_id": "books"}))
        self.assertIn(reply["id"], self.host.waiting)
        self.assertTrue(self.host.receive(event))
        await self.respond("这一句说什么？", room, id="client-02", reply_id="message_abc")
        self.assertIn("对方引用", self.calls[-1][2])
        await self.respond("跨频道引用", "books", id="client-03", reply_id="message_abc")
        self.assertNotIn("对方引用", self.calls[-1][2])
        original = self.ws.session("home")
        recent = self.ws.memory.recent(audience=self.ws.audience, session=original)
        self.assertEqual(recent[0]["source"], "channel_text")
        await self.disconnect()
        await self.start_chat("other")
        self.assertNotEqual(self.ws.session("home"), original)
        self.assertFalse(self.ws.memory.recent(audience=self.ws.audience, session=self.ws.session("home")))

    async def test_reminder_accepts_opaque_message_id_only_after_confirmation(self):
        await self.start_chat("chat")
        scheduler = self.ext.reminders
        await self.respond("十分钟后提醒我出门", ROOMS["channel"], id="user:1")
        item, = self.ws.reminders.pending()
        with patch.object(scheduler, "_clock", return_value=item.due_at + 1):
            await scheduler._tick()
            message = await self.pop()
            self.assertEqual(message["confirm"]["purpose"], "reminder")
            await self.transport.received.put(self.transport.receipt(message, "reminder:ok"))
            await eventually(lambda: not self.ws.reminders.pending())
            row = self.ws.journal.connection.execute("SELECT state,message_id FROM reminder_attempts").fetchone()
            self.assertEqual(tuple(row), ("confirmed", "reminder:ok"))


class ChannelInitiative(Journey):
    async def test_opaque_message_ids_are_neither_ordered_nor_decoded_as_timestamps(self):
        self.opts.update(guild_id="guild", user_id="owner", channel_id="room", web=False)
        self.s = self.make(ids=ChannelIds("chat"))
        self.messages = [draft()]
        self.assertEqual((await self.explore())["status"], "done")

        async def send(item):
            return self.receipt(item, message_id="zz/random")

        self.assertEqual((await self.deliver(send=send))["status"], "sent")
        reply = self.s.reply(AUDIENCE, "清晨", incoming_id="a-new", reply_id="zz/random")
        self.assertIn("quoted_message_reason", reply)
        self.assertFalse(self.s.reply(AUDIENCE, "清晨", incoming_id="zz/random", reply_id="zz/random"))
        self.assertEqual(self.s.experiences(AUDIENCE)[0]["已发原文"], draft()["message"])
