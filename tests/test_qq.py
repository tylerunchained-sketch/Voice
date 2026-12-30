"""Exercise Tencent's actual SDK over loopback HTTP and WebSocket, without a QQ account."""
import asyncio
from contextlib import aclosing
import json
import os
from pathlib import Path
import shutil
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import websockets

from test_channel import Echo, request
from turn_fixtures import eventually
from voice import plugins, qq
from voice.audio import wav_bytes
from voice.channel_api import extension_identity, validate_audience
from voice.runtime import Runtime

OPTIONS = dict(guild="10001", user="fixture_ABC", secret_file=str(Path(__file__).resolve()),
               channel="c2c", mode="text", default_profile="default")
TARGET = dict(guild_id=OPTIONS["guild"], user_id=OPTIONS["user"], channel_id="c2c")
CODE = "Voice-1234abcd1234abcd"
BRIDGE = (os.name == "nt" and shutil.which("node.exe")
          and (qq.BRIDGE / "node_modules/@tencent-connect/qqbot-nodejs").is_dir())


class Configuration(unittest.TestCase):
    def test_c2c_default_is_limited_to_the_bound_qq_adapter(self):
        minimal = {k: OPTIONS[k] for k in ("guild", "user", "secret_file")}
        adapter = qq.QQ()
        adapter.configure(minimal)
        validate_audience(adapter, adapter.profiles, minimal, name="qq")
        for options in ({}, dict(minimal, guild=""), dict(minimal, user=""),
                        dict(minimal, secret_file="relative"), dict(minimal, channel="")):
            with self.subTest(options=options):
                self.assertEqual(extension_identity("qq", options, "")["channel"]["channel"], "")
                with self.assertRaises(ValueError):
                    validate_audience(adapter, adapter.profiles, options, name="qq")
        for options in (dict(minimal, channel="other"), dict(minimal, user="another")):
            with self.assertRaises(ValueError):
                validate_audience(adapter, adapter.profiles, options, name="qq")
        self.assertEqual(extension_identity("unknown", minimal, "")["channel"]["channel"], "")
        with self.assertRaises(ValueError):
            validate_audience(adapter, adapter.profiles, minimal, name="unknown")
        mimic = SimpleNamespace(guild=adapter.guild, user=adapter.user, voice_active=False)
        with self.assertRaises(ValueError):
            validate_audience(mimic, adapter.profiles, minimal)

    def test_discovery_and_binding(self):
        adapter = plugins.load("channel", "qq")
        self.assertIsInstance(adapter, qq.QQ)
        adapter.configure(OPTIONS)
        validate_audience(adapter, adapter.profiles, OPTIONS)
        self.assertFalse(adapter.voice_enabled)
        self.assertFalse(adapter.ready.is_set())
        self.assertNotIn("app_secret", [x["key"] for x in adapter.fields()])
        for options in ({}, dict(OPTIONS, profiles="other=123"), dict(OPTIONS, user="../group"),
                        dict(OPTIONS, channel="group"), dict(OPTIONS, guild="wrong"),
                        dict(OPTIONS, secret_file="relative")):
            with self.subTest(options=options), self.assertRaises(ValueError):
                adapter.configure(options)


class Gateway:
    async def setup_gateway(self):
        self.messages, self.uploads, self.auth, self.handshakes = [], [], [], []
        self.connections = asyncio.Queue()
        self.tokens = self.gateways = self.sockets = 0
        self.reply = None
        self.drop_first = False
        self.recording = None
        self.ack = None
        self.sequence = 1
        server = await self.enterAsyncContext(websockets.serve(self.websocket, "127.0.0.1", 0))
        self.url = "ws://127.0.0.1:" + str(server.sockets[0].getsockname()[1])
        api = await self.enterAsyncContext(await asyncio.start_server(self.http, "127.0.0.1", 0))
        port = api.sockets[0].getsockname()[1]
        # Restrict fetch even if the installed SDK changes its endpoint defaults.
        code = (
            f"const baseUrl='http://127.0.0.1:{port}', original=fetch;"
            "global.fetch=(url,init)=>{if(new URL(url).origin!==baseUrl) throw Error();return original(url,init)};"
            "require('./qq.cjs').run({baseUrl,tokenBaseUrl:baseUrl,reconnect:{delays:[50]}},"
            "async()=>Buffer.from(await (await fetch(baseUrl+'/voice')).arrayBuffer()));"
        )
        self.enterContext(patch.object(qq, "_command", return_value=[qq.node_program(), "-e", code]))
        self.enterContext(patch.object(qq.QQ, "_secret", return_value="fixture-only"))

    async def http(self, reader, writer):
        try:
            header = (await reader.readuntil(b"\r\n\r\n")).decode()
            path = header.split()[1]
            headers = dict(line.lower().split(": ", 1) for line in header.splitlines()[1:] if line)
            size = int(headers.get("content-length", 0))
            body = json.loads(await reader.readexactly(size)) if size else None
            if path == "/app/getAppAccessToken" and body == dict(appId="10001", clientSecret="fixture-only"):
                self.tokens += 1
                result = dict(access_token="isolated", expires_in=7200)
            elif path == "/voice":
                import base64
                result = self.recording if self.recording is not None else base64.b64decode(self.uploads[0]["file_data"])
            else:
                self.auth.append(headers.get("authorization"))
                if path == "/gateway":
                    self.gateways += 1
                    result = dict(url=self.url)
                elif path == "/v2/users/fixture_ABC/files":
                    self.uploads.append(body)
                    result = dict(file_uuid="file-id", file_info="fixture-file", ttl=100)
                elif path == "/v2/users/fixture_ABC/messages":
                    self.messages.append(body)
                    n = len(self.messages)
                    result = dict(id=f"out-{n}", ext_info=dict(ref_idx=f"ref-{n}"))
                    if self.ack:
                        await self.ack.wait()
                    if self.reply is not None:
                        result, self.reply = self.reply, None
                else:
                    result = {"code": 403}
            data = result if isinstance(result, bytes) else json.dumps(result).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: application/json\r\n"
                         + f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
            await writer.drain()
        finally:
            writer.close()

    async def websocket(self, ws):
        self.sockets += 1
        if self.drop_first:
            self.drop_first = False
            await ws.close(code=4009)
            return
        await ws.send(json.dumps(dict(op=10, d=dict(heartbeat_interval=1000))))
        try:
            async for raw in ws:
                event = json.loads(raw)
                if event["op"] == 1:
                    await ws.send('{"op":11}')
                elif event["op"] in (2, 6):
                    self.handshakes.append(event)
                    kind = "READY" if event["op"] == 2 else "RESUMED"
                    await ws.send(json.dumps(dict(op=0, t=kind, s=self.sequence, d=dict(session_id="local"))))
                    self.connections.put_nowait(ws)
        except websockets.ConnectionClosed:
            pass

    async def incoming(self, text, *, user="fixture_ABC", kind="C2C_MESSAGE_CREATE", **data):
        self.sequence += 1
        msg = dict(id=f"in-{self.sequence}", content=text, author={"user_openid": user})
        msg.update(data)
        await self.socket.send(json.dumps(dict(op=0, t=kind, s=self.sequence, d=msg)))
        return msg["id"]

    async def connected(self, task=None):
        # Observe early exit as well as the first SDK handshake. Never include
        # gateway payloads, credentials or agent prompts in startup diagnostics.
        if task is None:
            task = getattr(getattr(self, "runtime", None), "channel_task", None)
        incoming = asyncio.create_task(self.connections.get())
        try:
            done, _ = await asyncio.wait([incoming, task] if task else [incoming],
                                         timeout=15, return_when=asyncio.FIRST_COMPLETED)
            if incoming not in done:
                reason = "exited" if task in done else "timeout"
                self.fail(f"QQ fixture {reason}: tokens={self.tokens}, gateways={self.gateways}, "
                          f"sockets={self.sockets}, handshakes={len(self.handshakes)}")
            self.socket = incoming.result()
        finally:
            incoming.cancel()
            await asyncio.gather(incoming, return_exceptions=True)

    async def open_qq(self, **options):
        self.channel = qq.QQ()
        self.channel.configure(dict(OPTIONS, **options))
        self.addAsyncCleanup(self.channel.close)
        self.events = await self.enterAsyncContext(aclosing(self.channel.events()))
        self.assertEqual((await self.next())["type"], "ready")
        await self.connected()

    async def next(self):
        return await asyncio.wait_for(anext(self.events), 6)


@unittest.skipUnless(BRIDGE, "install the locked bridge with npm ci on Windows")
class QQGateway(Gateway, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await self.setup_gateway()

    async def start_runtime(self, *, asr=None, reply=None, settings=None, **options):
        self.log = []
        self.runtime = Runtime(self.log.append)
        self.addAsyncCleanup(self.runtime.close)
        self.channel = qq.QQ()
        self.agent = SimpleNamespace(reply=reply) if reply else Echo()
        engines = dict(channel=self.channel, agent=self.agent, asr=asr)
        self.enterContext(patch("voice.plugins.load", side_effect=lambda kind, name: engines[kind]))
        params = dict(request(), asr=dict(name="mock" if asr else ""), commands=False,
                      channel=dict(name="qq", options=dict(OPTIONS, **options)))
        await self.runtime.receive({**params, **(settings or {})})
        await self.connected()
        await eventually(lambda: self.runtime.bridge is None or self.runtime.bridge._ready)
        self.assertIsNotNone(self.runtime.bridge, "QQ runtime exited after gateway handshake")

    async def clip(self):
        return await self.incoming("", attachments=[dict(content_type="voice", url="fixture")])

    async def test_idle_check_is_local_and_waits_for_qq_delivery(self):
        await self.start_runtime()
        session = self.runtime.bridge

        async def check(token):
            await self.runtime.receive(dict(id=1, action="idle_check", token=token, revision=session._revision))
            return next(e["idle"] for e in self.log if e.get("token") == token)

        self.assertTrue(await check("first"))
        self.assertFalse(self.messages)
        await self.incoming("sample")
        await eventually(lambda: self.messages and session._reported == "idle" and not self.channel._tasks)
        self.assertTrue(await check("after"))
        self.assertEqual(len(self.messages), 1)

    async def test_handshake_reconnect_and_invalid_riff_recovery(self):
        self.drop_first = True
        await self.open_qq(mode="both")
        self.recording = b"RIFF\x0c\0\0\0WAVEJUNK\x08\0\0\0"
        await self.clip()
        self.assertIn("解码失败", (await self.next())["message"])
        await self.incoming("还在吗")
        self.assertEqual((await self.next())["text"], "还在吗")
        self.assertEqual(len(self.handshakes), 1)

    async def test_sdk_ordinary_elements_are_not_a_quote(self):
        await self.start_runtime(mode="both", asr=SimpleNamespace(transcribe=lambda _: "收到。"))
        self.recording = wav_bytes(b"\x00\x40" * 3200)
        media = dict(attachments=[dict(content_type="voice", url="fixture")],
                     msg_elements=[dict(content="ordinary")])
        await self.incoming("", message_type=103, **media)
        await self.incoming("", message_scene=dict(ext=["ref_msg_idx=source"]), **media)
        await self.incoming("", forwarded=True, **media)
        direct = await self.incoming("", **media)
        await eventually(lambda: self.messages)
        self.assertEqual([m["msg_id"] for m in self.messages], [direct])
        self.assertEqual(len(self.agent.texts), 1)

    async def test_no_asr_notice_and_typed_commands_with_voice_commands_off(self):
        await self.start_runtime(mode="both")
        self.recording = wav_bytes(b"\x00\x40" * 16000)
        await self.clip()
        await eventually(lambda: any(e["event"] == "notice" and "语音识别" in e["text"] for e in self.log))
        status = await self.incoming("!status")
        await eventually(lambda: self.messages)
        self.assertEqual(self.messages[0]["msg_id"], status)
        await self.incoming("!bargein off")
        await eventually(lambda: len(self.messages) == 2)
        self.assertIn("实时通话", self.messages[-1]["content"])
        self.assertNotIn("barge", self.runtime.bridge.request)
        self.assertFalse(self.agent.texts)

    async def test_recorded_voice_never_changes_realtime_settings(self):
        phrases = iter(("好", "打开户外模式"))
        asr = SimpleNamespace(transcribe=lambda _: next(phrases))
        prefs = dict(audio=dict(outdoor=True), barge=True, commands=True,
                     asr_choices=dict(mock=dict(name="mock"), alt=dict(name="alt")))
        await self.start_runtime(mode="both", asr=asr, settings=prefs)
        session = self.runtime.bridge

        def controls():
            return next(e for e in reversed(self.log) if e["event"] == "controls")

        self.assertTrue(controls()["voice"])
        self.assertFalse(controls()["realtime"])
        self.assertFalse(controls()["barge"] or controls()["outdoor_enabled"])
        self.assertFalse(session.frontend.allow_barge_in)
        self.assertEqual(session.frontend.outdoor_status()["phase"], "off")
        for field in ("barge", "outdoor_enabled"):
            await session.adjust(controls()["scope"], field, True)
            self.assertFalse(controls()["applied"])
        await session.adjust(controls()["scope"], "asr_engine", "alt")
        self.assertEqual(controls()["asr_engine"], "alt")
        self.assertFalse(session.frontend.allow_barge_in)
        self.recording = wav_bytes(b"\x00\x40" * 1600)
        await self.clip()
        await eventually(lambda: self.messages)
        self.assertTrue(self.agent.texts[0].endswith("好"))
        for n, command in enumerate((None, "!outdoor on", "!bargein off"), start=2):
            msg_id = await self.incoming(command) if command else await self.clip()
            await eventually(lambda: len(self.messages) == n)
            self.assertEqual(self.messages[-1]["msg_id"], msg_id)
            self.assertIn("实时通话", self.messages[-1]["content"])
        self.assertFalse(session.outdoor.enabled or session.frontend.allow_barge_in)
        self.assertTrue(session.request["barge"])
        self.assertEqual(prefs["audio"], dict(outdoor=True))
        self.assertFalse(any(e["event"] == "settings" for e in self.log))

    async def test_gateway_failure_reports_stages_without_secret(self):
        with patch.object(qq.QQ, "_secret", side_effect=ValueError("sensitive fixture")):
            with self.assertRaisesRegex(AssertionError, "exited: tokens=0, gateways=0, sockets=0, handshakes=0") as exc:
                await self.start_runtime()
        self.assertNotIn("sensitive", str(exc.exception))

    async def test_stop_overtakes_decode_and_queued_audio(self):
        await self.start_runtime(mode="both")
        started, release = threading.Event(), threading.Event()

        def decode(event):
            started.set()
            release.wait(5)
            return bytes(32000)

        self.recording = wav_bytes(bytes(32000))
        with patch.object(qq, "_decode", side_effect=decode) as mocked:
            try:
                await self.clip()
                await eventually(started.is_set)
                await self.clip()
                await self.incoming("!stop")
                await eventually(lambda: self.runtime.bridge._epoch == 1)
                self.assertEqual(mocked.call_count, 1)
            finally:
                release.set()
        self.assertFalse(self.agent.texts)

    async def test_recordings_queue_behind_asr_and_stop_overtakes_both(self):
        lengths, gate = [], asyncio.Event()

        async def transcribe(wav):
            lengths.append(len(wav))
            await gate.wait()
            return f"第{len(lengths)}段录音。"

        await self.start_runtime(asr=SimpleNamespace(transcribe=transcribe), mode="both", echo=True)
        self.recording = wav_bytes(b"\x00\x40" * 16000)
        first = await self.clip()
        await eventually(lambda: lengths)
        second = await self.clip()
        await eventually(lambda: self.runtime.bridge._resolving is not None)
        gate.set()
        await eventually(lambda: len(self.messages) == 4)
        self.assertEqual(lengths, [32044, 32044])
        self.assertEqual([m["msg_id"] for m in self.messages], [first, first, second, second])
        self.assertEqual(len(self.agent.texts), 2)
        gate.clear()
        await self.clip()
        await eventually(lambda: len(lengths) == 3)
        await self.clip()
        await eventually(lambda: self.runtime.bridge._resolving is not None)
        await self.incoming("!stop")
        await eventually(lambda: self.runtime.bridge._epoch == 1)
        gate.set()
        await self.incoming("!status")
        await eventually(lambda: len(self.messages) >= 5)
        self.assertEqual(len(lengths), 3)
        self.assertEqual(len(self.agent.texts), 2)

    async def test_stop_cancels_waiting_reply_not_manual_post_or_authorized_notice(self):
        await self.start_runtime(reply=lambda _: "x" * 2600)
        async with self.channel._lock:
            await self.incoming("写长一些")
            await eventually(lambda: self.channel._tasks)
            self.runtime.bridge.post("manual", "面板发送")
            await self.channel.send_event(dict(type="grants", grants=dict(reminder=["c2c"])))
            confirm = dict(target=TARGET, request_id="note", purpose="reminder", nonce="n1")
            await self.channel.send_event(dict(type="text", channel="c2c", text="提醒", id="note", confirm=confirm))
            await eventually(lambda: len(self.channel._tasks) == 3)
            await self.incoming("!stop")
            await eventually(lambda: self.runtime.bridge._epoch == 1)
        await eventually(lambda: any(e["event"] == "post" and e["delivered"] for e in self.log))
        await eventually(lambda: not self.channel._tasks)
        self.assertCountEqual([m["content"] for m in self.messages], ["面板发送", "提醒"])
        await self.incoming("继续")
        await eventually(lambda: len(self.messages) == 4)

    async def test_stop_preserves_in_flight_receipt_but_blocks_remaining_segments(self):
        await self.open_qq()
        anchor = await self.incoming("你好")
        await self.next()
        for n, text in enumerate(["短答", "x" * 2600], start=1):
            self.ack = asyncio.Event()
            confirm = dict(target=TARGET, request_id=str(n), purpose="reply")
            await self.channel.send_event(dict(type="text", channel="c2c", text=text, id=str(n),
                                               reply_to=anchor, confirm=confirm))
            await eventually(lambda: len(self.messages) == n)
            self.channel.cancel_replies()
            self.ack.set()
            event = await self.next()
            self.assertEqual(event["id"], str(n))
            self.assertEqual(event.get("message_id"), "out-1" if n == 1 else None)
            self.assertEqual(bool(event.get("failed")), n == 2)
        self.assertEqual(len(self.messages), 2)

    async def test_pair_exact_direct_only_and_cancel(self):
        ready = asyncio.Event()
        task = asyncio.create_task(qq.pair("10001", "fixture-only", CODE, on_ready=ready.set))
        await self.connected(task)
        await asyncio.wait_for(ready.wait(), 3)
        await self.incoming(CODE, user="stranger", forwarded=True)
        await self.incoming(CODE, user="stranger", msg_elements=[{"content": CODE}])
        await self.incoming(CODE.lower(), user="stranger")
        await self.incoming(CODE, user="stranger", attachments=[{}])
        await self.incoming(CODE)
        self.assertEqual(await asyncio.wait_for(task, 5), "fixture_ABC")
        await asyncio.wait_for(self.socket.wait_closed(), 2)
        stop = asyncio.Event()
        task = asyncio.create_task(qq.pair("10001", "fixture-only", CODE, cancelled=stop.is_set))
        await self.connected(task)
        stop.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        await asyncio.wait_for(self.socket.wait_closed(), 2)
        self.assertFalse(self.messages)

    async def test_runtime_first_message_multi_turn_commands_and_resume(self):
        events, agent = [], Echo()
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        original = plugins.load
        self.enterContext(patch("voice.plugins.load", side_effect=lambda k, n: agent if k == "agent" else original(k, n)))
        await runtime.receive(dict(request(), channel=dict(name="qq", options=OPTIONS)))
        await self.connected(runtime.channel_task)
        self.assertEqual(self.handshakes[0]["d"]["intents"], 1 << 25)
        await self.incoming("stranger", user="other")
        await self.incoming("robot", author=dict(user_openid="fixture_ABC", bot=True))
        await self.incoming("not private", group_openid="group")
        await self.incoming("not c2c", kind="GROUP_AT_MESSAGE_CREATE", group_openid="group")
        first = await self.incoming("你好")
        await eventually(lambda: self.messages)
        self.assertEqual(self.messages[0]["msg_id"], first)
        self.assertEqual(self.messages[0]["content"], "你好")
        await self.socket.close()
        await self.connected(runtime.channel_task)
        self.assertEqual(self.handshakes[-1]["op"], 6)
        await self.incoming("replay", id=first)
        await self.incoming("继续")
        await eventually(lambda: len(self.messages) >= 2)
        self.assertEqual(self.messages[1]["content"], "你好 / 继续")
        await self.incoming("!status")
        await eventually(lambda: len(self.messages) >= 3)
        self.assertEqual(agent.texts, ["你好", "继续"])
        self.assertEqual(set(self.auth), {"qqbot isolated"})
        self.assertNotIn("fixture-only", str(events))

    async def test_multipart_receipts_error_recovery_grants_and_quote(self):
        await self.open_qq()
        anchor = await self.incoming("question")
        self.assertEqual((await self.next())["id"], anchor)
        confirm = dict(target=TARGET, purpose="reply", request_id="req")
        event = dict(type="text", text="心" * 633 + "🌙", channel="c2c", id="req", confirm=confirm, gen=7,
                     reply_to=anchor)
        await self.channel.send_event(event)
        receipt = await self.next()
        self.assertEqual(receipt["message_ids"], ["out-1", "out-2"])
        self.assertEqual(receipt["spans"], [[0, 633], [633, 1]])
        self.assertEqual(receipt["gen"], 7)
        self.assertNotEqual(self.messages[0]["msg_seq"], self.messages[1]["msg_seq"])
        await self.incoming("引用", message_scene=dict(ext=["ref_msg_idx=ref-2"]))
        self.assertEqual((await self.next())["reply_id"], "out-2")
        notice = dict(event, text="提醒", confirm=dict(confirm, purpose="reminder", nonce="one"))
        await self.channel.send_event(notice)
        self.assertTrue((await self.next())["failed"])
        await self.channel.send_event(dict(type="grants", grants=dict(reminder=["c2c"])))
        await self.channel.send_event(dict(event, confirm=dict(confirm, target=dict(TARGET, user_id="other"))))
        self.assertTrue((await self.next())["failed"])
        self.assertEqual(len(self.messages), 2)
        await self.channel.send_event(notice)
        self.assertEqual((await self.next())["message_id"], "out-3")
        self.assertNotIn("msg_id", self.messages[-1])
        await self.channel.send_event(notice)
        self.assertTrue((await self.next())["failed"])
        self.reply = dict(code=400, message="private server data")
        await self.channel.send_event(dict(event, text="failure"))
        failure = await self.next()
        self.assertTrue(failure["failed"])
        self.assertNotIn("private", str(failure))
        await self.channel.send_event(dict(event, text="recover"))
        self.assertEqual((await self.next())["message_id"], "out-5")

    async def test_real_silk_round_trip(self):
        await self.open_qq(mode="both")
        anchor = await self.incoming("读一句")
        await self.next()
        await self.channel.send_event(dict(type="pcm", pcm=b"\x00\x20" * 48000, gen=1, reply_to=anchor))
        self.assertEqual((await self.next())["type"], "buffered")
        await self.incoming("!stop")
        self.assertEqual((await self.next())["text"], "!stop")
        await self.channel.send_event(dict(type="end", gen=1))
        self.assertEqual((await self.next())["ms"], 500)
        self.assertEqual(self.messages[0]["msg_id"], anchor)
        self.assertFalse(self.uploads[0]["srv_send_msg"])
        self.assertEqual(self.uploads[0]["file_type"], 3)
        self.assertEqual(self.messages[0]["media"]["file_info"], "fixture-file")
        await self.incoming("", attachments=[dict(content_type="audio/silk", url="fixture")])
        pcm = b""
        while (event := await self.next())["type"] != "commit":
            pcm += event["pcm"]
        self.assertEqual(len(pcm), 16000)
        self.assertTrue(any(pcm))

    async def test_one_shot_no_subscription(self):
        channel = qq.QQ()
        channel.configure(OPTIONS)
        await channel.deliver("面板发送")
        self.assertFalse(self.handshakes)
        self.assertEqual(self.messages, [dict(content="面板发送", msg_type=0)])

    async def test_runtime_voice_asr_tts_and_no_live_call_presence(self):
        import numpy as np
        tone = (np.sin(np.arange(12000) * .11) * 12000).astype("<i2").tobytes()
        asr = SimpleNamespace(transcribe=lambda wav: "语音已收到。")
        tts = SimpleNamespace(synthesize=lambda text, **opts: wav_bytes(tone, 24000))
        events, agent, adapter = [], Echo(), qq.QQ()
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        engines = dict(agent=agent, asr=asr, tts=tts, channel=adapter)
        self.enterContext(patch("voice.plugins.load", side_effect=lambda kind, name: engines[kind]))
        params = dict(request(), asr=dict(name="mock"), tts=dict(name="mock"),
                      channel=dict(name="qq", options=dict(OPTIONS, mode="both", echo=True)))
        await runtime.receive(params)
        await self.connected(runtime.channel_task)
        await self.incoming("讲一句。")
        await eventually(lambda: len(self.messages) >= 2)
        self.assertFalse(adapter.voice_active)
        self.assertTrue(adapter.voice_messages_active)
        self.assertEqual(sorted(m["msg_type"] for m in self.messages), [0, 7])
        await self.incoming("", attachments=[dict(content_type="voice", url="fixture")])
        await eventually(lambda: len(self.messages) >= 5)
        self.assertTrue(agent.texts[-1].endswith("语音已收到。"))
        self.assertTrue(any(m.get("content") == "🎙️ 语音已收到。" for m in self.messages))
        self.assertEqual(len([m for m in self.messages if m["msg_type"] == 7]), 2)

    async def test_cancel_queued_notice_and_partial_send_failure(self):
        await self.open_qq()
        anchor = await self.incoming("第一条")
        await self.next()
        confirm = dict(target=TARGET, request_id="note", purpose="initiative", nonce="n1")
        await self.channel.send_event(dict(type="grants", grants=dict(initiative=["c2c"])))
        note = dict(type="text", channel="c2c", text="提醒", confirm=confirm, id="note")
        await self.channel.send_event(note)
        await self.channel.send_event(dict(type="cancel_notice", id="note"))
        self.assertTrue((await self.next())["failed"])
        async with self.channel._lock:
            await self.channel.send_event(note)
            await asyncio.sleep(0)
            await self.channel.send_event(dict(type="grants", grants={}))
        self.assertTrue((await self.next())["failed"])
        self.assertFalse(self.messages)
        event = dict(type="text", channel="c2c", text="x" * 7700, id="long", reply_to=anchor,
                     confirm=dict(target=TARGET, request_id="long", purpose="reply"))
        await self.channel.send_event(event)
        self.assertTrue((await self.next())["failed"])
        self.assertEqual(len(self.messages), 4)
        self.assertTrue(all(m.get("msg_id") for m in self.messages))

    async def test_busy_turn_and_status_use_independent_reply_quotas(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def reply(text):
            started.set()
            await release.wait()
            return "完成了。"

        events = []
        runtime = Runtime(events.append)
        self.addAsyncCleanup(runtime.close)
        adapter = qq.QQ()
        self.enterContext(patch("voice.plugins.load", side_effect=lambda k, n:
                                adapter if k == "channel" else SimpleNamespace(reply=reply)))
        await runtime.receive(dict(request(), channel=dict(name="qq", options=OPTIONS)))
        await self.connected(runtime.channel_task)
        first = await self.incoming("开始")
        await asyncio.wait_for(started.wait(), 3)
        second = await self.incoming("!status")
        await eventually(lambda: self.messages)
        release.set()
        await eventually(lambda: len(self.messages) == 2)
        self.assertEqual([m["msg_id"] for m in self.messages], [second, first])

    async def test_receive_only_and_binding_failure(self):
        channel = qq.QQ()
        channel.configure(OPTIONS)
        with patch.object(channel, "_secret", side_effect=ValueError("绑定无效")):
            with self.assertRaisesRegex(ValueError, "绑定无效"):
                await anext(channel.events())
        self.assertFalse(self.handshakes)
        channel.receive_only = True
        self.addAsyncCleanup(channel.close)
        stream = await self.enterAsyncContext(aclosing(channel.events()))
        self.assertEqual((await anext(stream))["type"], "ready")
        await self.connected()
        await self.incoming("!status")
        self.assertEqual((await asyncio.wait_for(anext(stream), 2))["text"], "!status")
        await channel.send_event(dict(type="text", channel="c2c", text="隐私"))
        self.assertFalse(channel._tasks)
        self.assertFalse(self.messages)
