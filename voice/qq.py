"""Personal QQ bot, scoped to a single app and its explicitly paired C2C user."""
import asyncio
import base64
from contextlib import asynccontextmanager, suppress
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
from uuid import uuid4
import wave

from .agents import pipe_process, read_message, write_message
from .channel_api import BridgeActivity, ChannelReady, channel_profiles
from .models import valid_channel_id
from .voice_messages import VoiceMessages

BRIDGE = Path(__file__).with_name("bridge")
APP = re.compile(r"[1-9][0-9]{0,19}")
USER = re.compile(r"[a-zA-Z0-9_-]{1,256}")
FAILED = "QQ 未确认全部送达。请核对聊天记录、回复时限及主动消息额度，避免重复发送。"


def node_program():
    bundled = BRIDGE / "node.exe"
    if bundled.is_file():
        return str(bundled)
    if path := shutil.which("node.exe"):
        return path
    raise ValueError("请使用完整便携包，或安装 Node.js 22.12 以上版本。")


def _command():
    if not (BRIDGE / "node_modules/@tencent-connect/qqbot-nodejs").is_dir():
        raise ValueError("请先安装 QQ 桥依赖，详见 QQ 接入说明。")
    return [node_program(), str(BRIDGE / "qq.cjs")]


@asynccontextmanager
async def _open(app_id, secret, **config):
    if not APP.fullmatch(app_id) or not secret:
        raise ValueError("请先完成 QQ 机器人绑定。")
    env = {k: os.environ[k] for k in ("SystemRoot", "PATH", "TEMP", "TMP") if k in os.environ}
    async with pipe_process(_command(), BRIDGE, env=env) as child:
        await write_message(child, dict(type="connect", appId=app_id, appSecret=secret, **config))
        yield child


async def _read(child):
    try:
        event = await read_message(child)
        if event.get("type") != "closed":
            return event
    except (OSError, RuntimeError, ValueError):
        pass
    raise RuntimeError("QQ 连接中断，请检查网络、机器人凭据及开放平台状态。")


async def pair(app_id: str, app_secret: str, code: str, *, cancelled=None, on_ready=None) -> str:
    """Only return the author of the exact challenge. Never answer or dispatch to an agent."""
    if not re.fullmatch(r"Voice-[0-9a-fA-F]{16}", code):
        raise ValueError("请重新生成 QQ 配对码。")

    async def receive():
        async with _open(app_id, app_secret, code=code, receiveOnly=True) as child:
            ready = False
            while True:
                event = await _read(child)
                if event["type"] == "ready" and not ready:
                    ready = True
                    if on_ready:
                        on_ready()
                if ready and event["type"] == "paired" and USER.fullmatch(event["user"]):
                    return event["user"]

    task = asyncio.create_task(receive())
    try:
        async with asyncio.timeout(180):
            while cancelled:
                if cancelled():
                    raise asyncio.CancelledError
                if task.done():
                    break
                await asyncio.wait([task], timeout=.1)
            return await task
    except TimeoutError:
        raise TimeoutError("QQ 配对超时，请重新获取配对码。") from None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _decode(event):
    if "pcm" in event:
        pcm = base64.b64decode(event["pcm"], validate=True)
        if len(pcm) > 60 * 32000:
            raise ValueError
        return pcm
    from .audio import read_wav
    data = base64.b64decode(event["wav"], validate=True)
    with wave.open(BytesIO(data)) as source:
        rate = source.getframerate()
        if rate not in (8000, 12000, 16000, 22050, 24000, 32000, 44100, 48000) or source.getnframes() > 60 * rate:
            raise ValueError
    return read_wav(data)


def _mono(pcm):
    from .audio import convert, floats, pcm16
    mono = pcm16(convert(floats(pcm).reshape(-1, 2), 48000, 24000))
    # SILK consumes whole 20 ms frames.
    return base64.b64encode(mono.ljust((len(mono) + 959) // 960 * 960, b"\0")).decode("ascii")


def _parts(text):
    start = size = 0
    for index, char in enumerate(text):
        width = len(char.encode("utf-8"))
        if size + width > 1900:
            yield start, text[start:index]
            start, size = index, 0
        size += width
    if start < len(text):
        yield start, text[start:]


def bound_options(options):
    """Resolve the fixed route only for a complete binding, without opening the credential file."""
    app, user, path = (options.get(key) for key in ("guild", "user", "secret_file"))
    if (not all(isinstance(v, str) for v in (app, user, path))
            or not APP.fullmatch(app) or not USER.fullmatch(user) or not Path(path).is_absolute()):
        return None
    return {"channel": "c2c", **options}


class QQ:
    platform_label = "QQ"
    realtime = False
    capabilities = frozenset({"owner", "commands", "post", "extensions", "ready"})
    text_enabled = True
    reply_anchors = True
    receive_only = voice_active = voice_messages_active = False

    @staticmethod
    def fields():
        return [
            dict(key="guild", label="机器人 AppID"),
            dict(key="user", label="本人 OpenID", hint="仅接受已绑定的本人私聊。绑定时自动获取，请勿填写 QQ 号。"),
            dict(key="channel", label="接收范围", type="choice", choices=[("本人私聊", "c2c")], default="c2c"),
            dict(key="secret_file", label="机器人凭据文件", type="file", absolute=True,
                 hint="请使用绑定工具生成的本机文件。不要在此粘贴 AppSecret。"),
            dict(key="mode", label="接入方式", type="choice", default="text",
                 choices=[("文字", "text"), ("文字与语音条", "both")]),
            dict(key="echo", label="将语音转录同步到本人私聊", type="bool", default=False),
            dict(key="default_profile", label="会话名称", default="default"),
        ]

    def __init__(self):
        self.ready = ChannelReady()
        self._activity = BridgeActivity()
        self.grants = {}
        self._lock = asyncio.Lock()
        self._inbox = asyncio.Queue()
        self._pending = {}
        self._tasks = {}
        self._nonces = {}
        self.reply_epoch = 0
        self._submitting = None
        self._input_epoch = 0
        self._decoding = None
        self._clip_anchor = self._child = None
        self._clips = VoiceMessages(self._speak, self._inbox.put_nowait, max_seconds=60)

    def configure(self, options):
        options = bound_options(options)
        if options is None:
            raise ValueError("请先绑定 QQ 机器人和本人 OpenID，并选择凭据文件。")
        if (options["channel"] != "c2c" or options.get("profiles") or options.get("voice")
                or options.get("mode", "text") not in ("text", "both")):
            raise ValueError("QQ 仅支持绑定用户的单聊。")
        self.guild, self.user, self.path = options["guild"], options["user"], options["secret_file"]
        self.profiles = channel_profiles(options)
        self.voice_enabled = options.get("mode") == "both"
        self.echo = self.voice_enabled and options.get("echo") is True

    def _secret(self):
        from .qq_credentials import read_secret
        return read_secret(self.path, self.guild, self.user)

    async def _listen(self, child):
        try:
            while True:
                event = await _read(child)
                if self._activity.receive(event):
                    continue
                kind = event["type"]
                if kind in ("failed", "receipt"):
                    future = self._pending.get(event["key"])
                    if future and not future.done():
                        future.set_result(event.get("id") if kind == "receipt" else None)
                elif kind in ("ready", "offline"):
                    self.voice_messages_active = self.voice_enabled and kind == "ready"
                    if kind == "ready":
                        self.ready.set()
                        self._inbox.put_nowait(event)
                    else:
                        self.ready.clear()
                        self._notice("QQ 连接中断，正在自动重连。")
                elif kind in ("text", "clip"):
                    if event.pop("stop", False):
                        self._input_epoch += 1
                        if self._decoding:
                            self._decoding.cancel()
                    event["input_epoch"] = self._input_epoch
                    self._inbox.put_nowait(event)
                elif kind == "blocked":
                    self._notice("本人已在 QQ 关闭主动消息。提醒与面板主动发送可能无法送达。")
                elif kind == "bad_audio":
                    self._notice("QQ 语音条解码失败，请改发短语音或文字。")
                elif kind in ("unsupported", "busy"):
                    self._notice("QQ 消息未处理，请检查语音模式、格式、60 秒时长及消息队列。")
        finally:
            self.ready.clear()
            self.voice_messages_active = False
            self._inbox.put_nowait(None)

    def _notice(self, text):
        self._inbox.put_nowait(dict(type="notice", message=text))

    @asynccontextmanager
    async def _connection(self, send_only=False):
        secret = await asyncio.to_thread(self._secret)
        async with _open(self.guild, secret, user=self.user, audio=self.voice_enabled,
                         receiveOnly=self.receive_only, sendOnly=send_only, lifecycle=not send_only) as child:
            self._child = child
            listener = asyncio.create_task(self._listen(child))
            try:
                try:
                    async with asyncio.timeout(45):
                        # The SDK can report disconnects while retrying the first handshake.
                        while (event := await self._inbox.get()) and event["type"] != "ready":
                            continue
                except TimeoutError:
                    event = None
                if not event or event["type"] != "ready":
                    raise RuntimeError("QQ 未确认连接，请检查机器人权限、凭据和网络。")
                yield
            finally:
                self._child = None
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)
                for future in self._pending.values():
                    if not future.done():
                        future.set_result(None)

    async def events(self):
        async with self._connection():
            yield dict(type="ready")
            while event := await self._inbox.get():
                if event.pop("input_epoch", self._input_epoch) != self._input_epoch:
                    continue
                kind = event["type"]
                if kind == "clip":
                    self._decoding = asyncio.create_task(asyncio.to_thread(_decode, event))
                    try:
                        pcm = await self._decoding
                    except asyncio.CancelledError:
                        if asyncio.current_task().cancelling():
                            raise
                        continue
                    except (ValueError, EOFError, RuntimeError, wave.Error):
                        self._notice("QQ 语音条解码失败，请改发短语音或文字。")
                        continue
                    finally:
                        self._decoding = None
                    if not pcm or len(pcm) % 2:
                        self._notice("QQ 语音条为空或不完整，请重新发送。")
                        continue
                    for frame in self._clips.incoming(pcm):
                        frame.update(id=event["id"], recorded=True)
                        yield frame
                else:
                    if kind == "text":
                        event["channel"] = "c2c"
                    yield event
            raise RuntimeError("QQ 连接已终止，请检查应用状态后重连。")

    async def _confirm_idle(self, token):
        return (await self._activity.confirm(self._child, token) and self._inbox.empty()
                and not self._decoding and not self._pending and not self._tasks)

    async def _send(self, kind, anchor, **data):
        if self.receive_only or not self.ready.is_set() or not self._child:
            raise ValueError
        key = uuid4().hex
        future = self._pending[key] = asyncio.get_running_loop().create_future()
        try:
            await write_message(self._child, dict(type=kind, user=self.user, key=key, anchor=anchor, **data))
            message_id = await future
            if not valid_channel_id(message_id):
                raise ValueError
            return message_id
        except asyncio.CancelledError:
            if self._child:
                with suppress(OSError, RuntimeError):
                    await write_message(self._child, dict(type="cancel", key=key))
            raise
        finally:
            del self._pending[key]

    async def _speak(self, pcm):
        anchor = self._clip_anchor
        async with asyncio.timeout(50):
            data = await asyncio.to_thread(_mono, pcm)
            await self._send("voice", anchor, pcm=data)

    def _allowed(self, event):
        if event.get("channel") != "c2c":
            return False
        if "confirm" not in event:
            return True
        confirm = event["confirm"]
        purpose = confirm.get("purpose")
        return (event.get("id") and confirm.get("request_id") == event["id"]
                and confirm.get("target") == dict(guild_id=self.guild, user_id=self.user, channel_id="c2c")
                and (purpose == "reply" or purpose in ("initiative", "reminder", "screen")
                     and "c2c" in self.grants.get(purpose, ())))

    async def _publish(self, event, anchor):
        confirm = event.get("confirm", {})
        push = "id" in event and confirm.get("purpose") != "reply"
        ids, spans = [], []
        async with asyncio.timeout(50), self._lock:
            if nonce := confirm.get("nonce"):
                if nonce in self._nonces:
                    raise ValueError
                self._nonces[nonce] = True
                if len(self._nonces) > 4096:
                    self._nonces.pop(next(iter(self._nonces)))
            for offset, part in _parts(event["text"]):
                if not push and event.get("reply_epoch") != self.reply_epoch:
                    if ids:
                        raise RuntimeError(FAILED)
                    raise asyncio.CancelledError
                if not self._allowed(event):
                    raise ValueError
                self._submitting = asyncio.current_task()
                try:
                    mid = await self._send("text", anchor, text=part, push=push)
                finally:
                    self._submitting = None
                if mid in ids:
                    raise ValueError
                ids.append(mid)
                spans.append([offset, len(part)])
        if not ids:
            raise ValueError
        return dict(confirm, type="sent", id=event.get("id"), gen=event.get("gen"),
                    message_id=ids[0], message_ids=ids, spans=spans)

    def _settle(self, task):
        event = self._tasks.pop(task)
        try:
            receipt = task.result()
        except asyncio.CancelledError:
            if "id" in event:
                self._inbox.put_nowait(dict(type="notice", failed=True, id=event["id"], message=FAILED))
        except Exception:
            self._inbox.put_nowait(dict(type="notice", failed=True, id=event.get("id"), message=FAILED))
        else:
            if "id" in event:
                self._inbox.put_nowait(receipt)

    def cancel_replies(self):
        # Keep a submitted segment's receipt alive. Fence the next segment and
        # also replies still in ChannelOutput, without touching posts or notices.
        self.reply_epoch += 1
        for task, event in self._tasks.items():
            if task is not self._submitting and ("id" not in event or event.get("confirm", {}).get("purpose") == "reply"):
                task.cancel()

    async def send_event(self, event):
        kind = event["type"]
        if kind in ("grants", "cancel_notice"):
            if kind == "grants":
                self.grants = event["grants"]
            for task, pending in self._tasks.items():
                if not self._allowed(pending) or kind == "cancel_notice" and pending.get("id") == event["id"]:
                    task.cancel()
        elif not self.receive_only and kind == "text":
            if not self._allowed(event) or len(self._tasks) >= 32:
                self._inbox.put_nowait(dict(type="notice", failed=True, id=event.get("id"), message=FAILED))
                return
            event.setdefault("reply_epoch", self.reply_epoch)
            task = asyncio.create_task(self._publish(event, event.get("reply_to")))
            self._tasks[task] = event
            task.add_done_callback(self._settle)
        elif self.voice_enabled and not self.receive_only:
            await self._clips.handle(event)
            if kind == "pcm":
                self._clip_anchor = event.get("reply_to")

    async def deliver(self, text):
        try:
            async with self._connection(send_only=True):
                await self._publish(dict(text=text, channel="c2c", id=uuid4().hex), None)
        except Exception:
            raise RuntimeError(FAILED) from None

    async def close(self):
        self.ready.clear()
        self.grants.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._clips.close()
