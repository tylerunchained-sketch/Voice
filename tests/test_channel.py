import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from voice.channel import ChannelOutput
from voice.discord import Discord
from voice.engines import Engines
from voice.models import CaptureSource, EventKind, PlaybackSink, TurnEnvelope
from voice.runtime import Runtime


class Transport:
    text_enabled = True
    voice_enabled = False

    def __init__(self):
        self.received = asyncio.Queue()
        self.sent = asyncio.Queue()
        self.closed = False

    async def events(self):
        yield dict(type="ready")
        while True:
            yield await self.received.get()

    async def send_event(self, event):
        self.sent.put_nowait(event)

    async def close(self):
        self.closed = True


class Echo:
    def __init__(self):
        self.texts = []

    def reply(self, text):
        self.texts.append(text)
        return " / ".join(self.texts)


def request(key=1, action="connect", *, agent="test"):
    return dict(id=key, action=action, agent={"name": agent}, asr={"name": ""}, tts={"name": ""},
                channel={"name": "local"}, text="desktop")


class ChannelTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_connection_does_not_occupy_desktop_or_exchange_history(self):
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        bridge = Transport()
        with patch("voice.plugins.load", side_effect=lambda kind, name: bridge if kind == "channel" else Echo()):
            await runtime.receive(request())
            await bridge.received.put(dict(type="text", text="external"))
            first = await asyncio.wait_for(bridge.sent.get(), 3)
            self.assertEqual(first["text"], "external")
            await runtime.receive(request(2, "chat"))
            await asyncio.wait_for(runtime.task, 3)
            self.assertFalse(runtime.channel_task.done())
            self.assertEqual("".join(e["text"] for e in events if e["event"] == "reply" and e["id"] == 2), "desktop")
            await bridge.received.put(dict(type="text", text="next"))
            self.assertEqual((await asyncio.wait_for(bridge.sent.get(), 3))["text"], "external / next")
            await runtime.receive(dict(action="stop", id=1))
            self.assertTrue(bridge.closed)
            self.assertIsNone(runtime.bridge)
            self.assertEqual(runtime.bank.slots["agent"][2].texts, ["desktop"])

    async def test_relay_transcribes_voice_without_agent_and_never_replies(self):
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        bridge = Transport()
        bridge.voice_enabled = True
        bridge.echo = True
        recog = SimpleNamespace(transcribe=lambda wav: "这是接收的语音")
        with patch("voice.plugins.load", side_effect=lambda kind, name: bridge if kind == "channel" else recog):
            params = request(agent="")
            params["asr"] = dict(name="fake")
            await runtime.receive(params)
            await bridge.received.put(dict(type="audio", pcm=b"\x00\x40" * 8000))
            await bridge.received.put(dict(type="commit"))
            async with asyncio.timeout(3):
                while not any(e.get("text") == "这是接收的语音" for e in events):
                    await asyncio.sleep(0.01)
            await runtime.receive(dict(action="stop", id=1))
            self.assertTrue(bridge.sent.empty())
            self.assertFalse(bridge.echo)

    async def test_shared_model_outlives_one_client_and_is_closed_once(self):
        root = Engines()
        other = Engines(shared=root)
        model = SimpleNamespace(start=Mock(), close=Mock())
        with patch("voice.plugins.load", return_value=model) as factory:
            a, b = await asyncio.gather(root.get("asr", {"name": "shared"}), other.get("asr", {"name": "shared"}))
            self.assertIs(a, b)
            factory.assert_called_once()
            await root.close()
            model.close.assert_not_called()
            await other.close()
            model.close.assert_called_once()
            self.assertFalse(root._active)

    async def test_channel_playback_cursor_discard_and_failure(self):
        transport = Transport()
        sink = ChannelOutput(SimpleNamespace(emit=Mock(), volume=1.0), transport)
        sink.controller = SimpleNamespace(handle_event=AsyncMock(), stop_discord_audio=AsyncMock(return_value=False))
        sink.start()
        self.addAsyncCleanup(sink.close)
        turn = TurnEnvelope("first", 1, CaptureSource.DISCORD_VOICE, "one", "one", PlaybackSink.DISCORD)
        sink.write_pcm(turn, bytes(4800))
        self.assertTrue(sink.finish_audio(turn))
        await asyncio.wait_for(sink.queue.join(), 1)
        sample = transport.sent.get_nowait()
        tail = transport.sent.get_nowait()
        self.assertEqual(len(sample["pcm"]) + len(tail["pcm"]), 19200)
        self.assertLess(len(tail["pcm"]), 192)
        self.assertEqual(transport.sent.get_nowait(), {"type": "end", "gen": 1})
        await sink.feedback(dict(type="cursor", gen=1, ms=50, uncertain=True))
        self.assertEqual(sink.position(turn), 50)
        self.assertTrue(sink.controller.handle_event.await_args.args[0].uncertain)
        sink.stop(turn)
        await sink.feedback(dict(type="drained", gen=1, ms=100))
        self.assertEqual(sink.controller.handle_event.await_count, 1)
        later = TurnEnvelope("next", 2, CaptureSource.DISCORD_VOICE, "one", "one", PlaybackSink.DISCORD)
        sink.write_pcm(later, bytes(960))
        await sink.feedback(dict(type="drained", gen=2, failed=True))
        self.assertEqual(sink.controller.handle_event.await_args.args[0].kind, EventKind.ERROR)

    async def test_stopped_filter_tail_never_reaches_next_turn_and_tiny_clip_flushes(self):
        sink = ChannelOutput(SimpleNamespace(emit=Mock(), volume=1.0), Transport())
        first = TurnEnvelope("first", 1, CaptureSource.DISCORD_VOICE, "one", "one", PlaybackSink.DISCORD)
        later = TurnEnvelope("next", 2, CaptureSource.DISCORD_VOICE, "one", "one", PlaybackSink.DISCORD)
        sink.write_pcm(first, b"\xff\x7f" * 12)
        sink.stop_audio(first)
        self.assertEqual(sink.queue.get_nowait(), dict(type="stop", gen=1))
        sink.write_pcm(later, bytes(6))
        self.assertTrue(sink.finish_audio(later))
        self.assertEqual(sink.queue.get_nowait(), dict(type="pcm", gen=2, pcm=bytes(24)))
        self.assertEqual(sink.queue.get_nowait(), dict(type="end", gen=2))
        self.assertEqual(sink._sent, 3 / 24)

    async def test_queued_snapshots_and_cancel_only_refer_to_current_generation(self):
        transport = Transport()
        transport.partial_replies = True
        sink = ChannelOutput(SimpleNamespace(emit=Mock(), volume=1.0), transport)
        turn = TurnEnvelope("first", 8, CaptureSource.DISCORD_TEXT, "one", "one", PlaybackSink.NONE)
        sink.publish_text(turn, "Hi,", final=False)
        sink.publish_text(turn, " there", final=False)
        sink.publish_text(turn, ".", final=True)
        sink.stop(turn)
        self.assertEqual(sink.queue.get_nowait()["text"], "Hi,")
        self.assertEqual(sink.queue.get_nowait(), dict(type="text", text="Hi, there.", channel="one", gen=8, final=True))
        self.assertTrue(sink.queue.empty())
        sink.publish_text(turn, "partial", final=False)
        sink.stop(turn)
        self.assertEqual(sink.queue.get_nowait()["gen"], 8)
        self.assertEqual(sink.queue.get_nowait(), dict(type="cancel_text", gen=8))

    async def test_discord_uses_validated_destination_and_receipt_without_login(self):
        discord = Discord()
        with self.assertRaises(ValueError):
            discord.configure(dict(guild="", user="", channel=""))
        discord.configure(dict(guild="100", user="200", channel="300", mode="text", profiles="reading=400"))
        self.assertEqual(discord.channels, ["300", "400"])
        self.assertFalse(discord.voice_enabled)

        @asynccontextmanager
        async def simulate(**params):
            self.assertTrue(params["send_only"])
            yield

        receipts = []
        async def fake_send(message):
            receipts.append(dict(type="sent", id="stale"))
            receipts.append(dict(type="sent", id=message["id"]))

        async def fake_read():
            return receipts.pop(0)

        with patch.object(discord, "_open", simulate), patch.object(discord, "send_event", fake_send), \
                patch.object(discord, "_read", fake_read):
            await discord.deliver("test")
        self.assertFalse(receipts)
        with self.assertRaises(ValueError):
            discord.configure(dict(guild="100", user="200", channel="300", profiles="other=300"))


    async def test_discord_remote_switches_apply_to_only_the_selected_profile(self):
        from voice.models import ProfileConfig
        from voice.voice_protocol import parse_voice_command

        events, transport = [], Transport()
        transport.profiles = {"default": ProfileConfig("default", "1"), "音频": ProfileConfig("音频", "2")}
        transport.ready = asyncio.Event()
        transport.ready.set()
        transport.channels = ["1", "2"]
        transport.receive_only = False
        transport.can_speak = True
        params = request(agent="chat_api")
        params["channel"]["name"] = "discord"
        params["agent"]["options"] = {"model": "one", "model_aliases": "小模型=two"}
        params["asr_choices"] = {"test": {"name": "test"}}
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        with patch("voice.plugins.load", side_effect=lambda k, _: transport if k == "channel" else Echo()):
            await runtime.receive(params)
            async with asyncio.timeout(3):
                while not any(e["event"] == "ready_channel" for e in events):
                    await asyncio.sleep(0.005)
            session = runtime.bridge
            self.assertEqual(parse_voice_command("切换到小模型", targets=session._targets("default")).settings_patch,
                             {"model": "two"})
            self.assertEqual(parse_voice_command("切换到音频频道", targets=session._targets("default")).settings_patch,
                             {"profile_id": "音频"})
            self.assertEqual(parse_voice_command("把识别引擎切换到 test", targets=session._targets("default")).settings_patch,
                             {"asr_engine": "test"})
            self.assertEqual(parse_voice_command("把语音识别切换到千问三 ASR").settings_patch, {"asr_engine": "qwen3_asr"})
            for channel, text in (("2", "!model two"), ("1", "!panel"), ("1", "！音频")):
                await transport.received.put(dict(type="text", channel=channel, text=text))
                reply = await asyncio.wait_for(transport.sent.get(), 2)
                self.assertEqual(reply["type"], "panel")
                self.assertIn("two" if channel == "2" else "one", reply["text"])
            self.assertEqual(session.controller.selected_profile, "音频")
            self.assertEqual(params["agent"]["options"]["model"], "one")
            await runtime.receive(dict(id=1, action="post", post_id="test", text="manual"))
            outbound = await asyncio.wait_for(transport.sent.get(), 2)
            self.assertEqual(outbound, dict(type="text", channel="1", id="test", text="manual"))
            await transport.received.put(dict(type="sent", id="other"))
            await asyncio.sleep(0)
            self.assertFalse(any(e["event"] == "post" for e in events))
            await transport.received.put(dict(type="sent", id="test"))
            async with asyncio.timeout(2):
                while not any(e["event"] == "post" and e["delivered"] for e in events):
                    await asyncio.sleep(0.005)
            await runtime.receive(dict(id=1, action="stop"))

    async def test_transcript_echo_prefix_and_dropped_channel(self):
        transport = Transport()
        transport.echo = True
        sink = ChannelOutput(SimpleNamespace(emit=Mock(), volume=1.0), transport)
        turn = TurnEnvelope("first", 1, CaptureSource.DISCORD_VOICE, "one", "one", PlaybackSink.DISCORD)
        sink.publish_user_text(turn, "hello")
        self.assertEqual(sink.queue.get_nowait()["text"], "🎙️ hello")

    async def test_attachment_download_does_not_hold_stop_or_replay_after_a_new_message(self):
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        bridge = Transport()
        started = asyncio.Event()

        async def prepare(event, *_):
            if event.get("attachments"):
                started.set()
                await asyncio.Event().wait()
            return event["text"], (), []

        with patch("voice.plugins.load", side_effect=lambda k, _: bridge if k == "channel" else Echo()), \
                patch("voice.conversation.prepare_attachments", side_effect=prepare):
            await runtime.receive(request())
            await bridge.received.put(dict(type="text", text="wait", attachments=[{"name": "example"}]))
            await asyncio.wait_for(started.wait(), 2)
            await bridge.received.put(dict(type="interrupt"))
            await bridge.received.put(dict(type="text", text="fresh"))
            self.assertEqual((await asyncio.wait_for(bridge.sent.get(), 2))["text"], "fresh")
            self.assertFalse([e for e in events if e.get("text") == "wait"])

    async def test_enable_asr_after_channel_connection_starts_voice_capture(self):
        bridge = Transport()
        bridge.voice_enabled = True
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        params = request()
        params["channel"]["name"] = "discord"
        params["asr_choices"] = {"fixture": {"name": "fixture"}}
        asr = SimpleNamespace(transcribe=lambda data: "启用之后听到的语音")
        with patch("voice.plugins.load", side_effect=lambda kind, _: {
            "channel": bridge, "agent": Echo(), "asr": asr}[kind]):
            await runtime.receive(params)
            await bridge.received.put(dict(type="text", channel="channel", text="!asr fixture"))
            panel = await asyncio.wait_for(bridge.sent.get(), 2)
            self.assertIn("fixture", panel["text"])
            self.assertIsNotNone(runtime.bridge.frontend)
            await bridge.received.put(dict(type="audio", pcm=b"\x00\x40" * 8000))
            await bridge.received.put(dict(type="commit"))
            reply = await asyncio.wait_for(bridge.sent.get(), 3)
            self.assertIn("启用之后听到的语音", reply["text"])
            await runtime.receive(dict(id=1, action="stop"))

    async def test_discord_disconnect_serializes_close_and_rejects_pending_audio(self):
        discord = Discord()
        discord.configure(dict(guild="100", user="200", channel="300", node="fixture.exe"))
        discord._token = "fixture"
        child = SimpleNamespace(wait=AsyncMock())
        blocked, release = asyncio.Event(), asyncio.Event()
        writes = []

        @asynccontextmanager
        async def process(*args, **kwargs):
            yield child

        async def write(owner, event):
            self.assertIs(owner, child)
            writes.append(event["type"])
            if event["type"] == "pcm":
                blocked.set()
                await release.wait()
                writes.append("flushed")

        with patch("voice.discord.pipe_process", process), patch("voice.discord.write_message", write), \
                patch("voice.discord.Path.is_file", return_value=True), \
                patch("voice.discord.Path.is_dir", return_value=True), \
                patch.object(discord, "_read", return_value={"type": "ready"}):
            ctx = discord._open()
            await ctx.__aenter__()
            first = asyncio.create_task(discord.send_event({"type": "pcm", "pcm": bytes(960)}))
            await asyncio.wait_for(blocked.wait(), 1)
            queued = asyncio.create_task(discord.send_event({"type": "pcm", "pcm": bytes(960)}))
            await asyncio.sleep(0)
            closing = asyncio.create_task(ctx.__aexit__(None, None, None))
            async with asyncio.timeout(1):
                while discord.ready.is_set():
                    await asyncio.sleep(0)
            self.assertEqual(writes, ["connect", "pcm"])
            release.set()
            await asyncio.wait_for(first, 1)
            with self.assertRaisesRegex(RuntimeError, "尚未连接"):
                await queued
            await asyncio.wait_for(closing, 1)
        child.wait.assert_awaited_once()
        self.assertEqual(writes, ["connect", "pcm", "flushed", "close"])

    async def test_one_agent_close_failure_cannot_skip_other_profiles_or_channel_cleanup(self):
        from voice.models import ProfileConfig
        bridge = Transport()
        bridge.profiles = {"a": ProfileConfig("a", "100"), "b": ProfileConfig("b", "200")}
        first = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("fixture close failed")))
        second = SimpleNamespace(close=AsyncMock())
        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        with patch("voice.plugins.load", side_effect=[bridge, first, second]):
            await runtime.receive(request())
            async with asyncio.timeout(2):
                while not any(e["event"] == "ready_channel" for e in events):
                    await asyncio.sleep(0.01)
            await runtime.receive(dict(id=1, action="stop"))
        first.close.assert_awaited_once()
        second.close.assert_awaited_once()
        self.assertTrue(bridge.closed)
        self.assertTrue(any("fixture close failed" in e.get("text", "") for e in events))

    async def test_repeated_or_inapplicable_provider_command_does_not_end_the_turn(self):
        from voice.voice_protocol import VoiceCommand
        for name, options in (("cli", {}), ("cli", {"provider": ""}), ("chat_api", {})):
            with self.subTest(name=name, options=options):
                events = []
                runtime = Runtime(events.append)
                self.addAsyncCleanup(runtime.close)
                bridge = Transport()
                params = request(agent=name)
                params["agent"]["options"] = options
                params["channel"]["name"] = "discord"
                started = asyncio.Event()

                async def reply(text):
                    started.set()
                    await asyncio.Event().wait()
                    yield "late"

                agent = SimpleNamespace(stream_reply=reply)
                with patch("voice.plugins.load", side_effect=[bridge, agent]) as factory:
                    await runtime.receive(params)
                    for body in (None, "question"):
                        await bridge.received.put(dict(type="text", text=body))
                    await asyncio.wait_for(started.wait(), 2)
                    session = runtime.bridge
                    active = session.controller.active_turn
                    self.assertIsNotNone(active)
                    await bridge.received.put(dict(type="text", text="!provider codex"))
                    await asyncio.wait_for(bridge.sent.get(), 1)
                    self.assertIs(session.controller.active_turn, active)
                    if name == "cli":
                        result = await session._command(active, VoiceCommand({"provider": "codex"}))
                        self.assertFalse(result.reset_context)
                    self.assertEqual(factory.call_count, 2)
                    await runtime.receive(dict(id=1, action="stop"))
