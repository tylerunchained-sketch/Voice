import asyncio
import os
import unittest
from unittest.mock import patch

from voice.environment import CHAT_KEY, DISCORD_KEY, access_key, plain_environment, requested_keys, selected_access


class AccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {CHAT_KEY: "chat-test", DISCORD_KEY: "discord-test"}))

    async def test_existing_discord_file_is_used_only_by_the_requested_bridge(self):
        from contextlib import asynccontextmanager
        from pathlib import Path
        import tempfile
        from unittest.mock import AsyncMock
        from voice.discord import Discord

        profile = Path(self.enterContext(tempfile.TemporaryDirectory())) / "机器人 配置.env"
        profile.write_text("DISCORD_TOKEN=file-fixture", encoding="utf8")
        opts = dict(mode="text", guild="1", channel="3", user="2", node="mock.exe", token_file=str(profile))
        for action in ("connect", "deliver", "load", "live"):
            self.assertFalse(requested_keys(dict(action=action, channel=dict(name="discord", options=opts))))
        channel = Discord()
        with patch("voice.discord.access_key") as key:
            channel.configure(opts)
            channel.start()
            key.assert_not_called()
        self.assertIsNone(channel._token)
        captured = []

        @asynccontextmanager
        async def launch(*args, **kwargs):
            captured.append(kwargs["env"])
            yield AsyncMock()

        with patch("voice.discord.pipe_process", launch), patch("voice.discord.write_message"), \
                patch("voice.discord.Path.is_file", return_value=True), patch("voice.discord.Path.is_dir", return_value=True), \
                patch.object(channel, "_read", return_value={"type": "ready"}):
            async with channel._open(send_only=True):
                self.assertEqual(captured[0]["VOICE_DISCORD_TOKEN_FILE"], str(profile))
                self.assertNotIn(DISCORD_KEY, captured[0])
                self.assertNotIn("file-fixture", str(captured))
                self.assertNotIn(CHAT_KEY, captured[0])
            channel.options["token_file"] = "relative.env"
            with self.assertRaisesRegex(ValueError, "完整路径"):
                async with channel._open():
                    self.fail("invalid file should never start the gateway")
        self.assertEqual(len(captured), 1)
        await channel.close()

    async def test_only_the_selected_builtin_receives_its_credentials(self):
        settings = dict(agent=dict(name="chat_api", options={"auth": True}), channel=dict(name="discord"))
        for action in ("read", "transcribe", "describe", "reset", "record", "dictate", "stop"):
            self.assertFalse(requested_keys(dict(action=action, **settings)))
        self.assertEqual(requested_keys(dict(action="deliver", **settings)), {DISCORD_KEY: "discord-test"})
        self.assertEqual(requested_keys(dict(action="live", **settings)), {CHAT_KEY: "chat-test"})
        settings["agent"]["name"] = "third-party"
        self.assertEqual(requested_keys(dict(action="connect", **settings)), {DISCORD_KEY: "discord-test"})
        self.assertNotIn(CHAT_KEY, plain_environment())
        self.assertNotIn(DISCORD_KEY, plain_environment())

    async def test_absent_or_null_grants_never_inherit_ambient_values(self):
        keys = {CHAT_KEY: "chat", DISCORD_KEY: "discord"}
        for grant in (None, {}, 0, False):
            with self.subTest(grant=grant), selected_access(grant):
                self.assertIsNone(access_key(CHAT_KEY))
                self.assertIsNone(access_key(DISCORD_KEY))
        with selected_access(keys, component=("agent", "chat_api")):
            keys[CHAT_KEY] = "changed"
            self.assertEqual(access_key(CHAT_KEY), "chat")
            self.assertIsNone(access_key(DISCORD_KEY))
        with selected_access(keys, component=("channel", "discord")):
            self.assertIsNone(access_key(CHAT_KEY))
            self.assertEqual(access_key(DISCORD_KEY), "discord")
        with selected_access(keys, component=("agent", "demo")):
            self.assertIsNone(access_key(CHAT_KEY))
            self.assertIsNone(access_key(DISCORD_KEY))
        for agent in (None, {"name": "chat_api", "options": None},
                      {"name": "chat_api", "options": {"auth": False}}):
            self.assertFalse(requested_keys(dict(action="connect", agent=agent, channel=None)))

    async def test_two_overlapping_requests_keep_separate_contexts(self):
        async def get():
            await asyncio.sleep(0)
            return access_key(CHAT_KEY), access_key(DISCORD_KEY)

        with selected_access({DISCORD_KEY: "selected-bot"}):
            first = asyncio.create_task(get())
        with selected_access({CHAT_KEY: "selected-chat"}):
            second = asyncio.create_task(get())
        self.assertEqual(await first, (None, "selected-bot"))
        self.assertEqual(await second, ("selected-chat", None))
        self.assertEqual(access_key(CHAT_KEY), "chat-test")

    async def test_factory_and_configuration_have_no_implicit_grants(self):
        from types import SimpleNamespace
        from voice.engines import Engines

        seen = []

        def observe(*args):
            seen.append((access_key(CHAT_KEY), access_key(DISCORD_KEY)))

        def load(*args):
            observe()
            return SimpleNamespace(configure=observe, start=observe)

        for name in ("chat_api", "third-party"):
            bank = Engines()
            self.addAsyncCleanup(bank.close)
            seen.clear()
            with patch("voice.plugins.load", side_effect=load):
                await bank.get("agent", dict(name=name), access={CHAT_KEY: "selected", DISCORD_KEY: "other"})
            self.assertEqual(seen[:2], [(None, None), (None, None)])
            self.assertEqual(seen[2], ("selected" if name == "chat_api" else None, None))
