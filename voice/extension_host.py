"""Dialogue extension lifecycle. A provider completion and a delivery receipt are separate events."""
import asyncio
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
import re
import time
from typing import Callable
from uuid import uuid4

from . import plugins
from .models import CaptureSource, PlaybackSink, TurnEnvelope


@dataclass(frozen=True, slots=True)
class Incoming:
    text: str
    occurred: float
    message_id: str | None = None
    reply_id: str | None = None
    attachment: bool = False
    direct: bool = False
    coalesced: bool = False
    paths: tuple[str, ...] = ()
    times: tuple[tuple[str, float], ...] = ()
    forwarded: bool = False
    asr_final_ms: int | None = None
    dropped_frames: int = 0


@dataclass
class Interaction:
    """Extra model input for just this turn. Never passed as a channel message or transcript."""
    prefix: list[str] = field(default_factory=list)
    tools: list[dict] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    answer: str | None = None
    cwd: Path | None = None
    home: Path | None = None
    previous_cwd: Path | None = None
    native_memories: bool = False
    prior: str | None = None
    session_key: str = ""
    thread: Callable | None = None
    observe: Callable | None = None
    tool: Callable | None = None
    check: Callable | None = None
    finish: Callable | None = None
    commit_reply: Callable[[str, str], None] | None = None
    private: bool = False
    spoken: bool = False
    notify: str = ""
    captured_at: float | None = None
    on_done: Callable | None = None
    settle: Callable | None = None
    include_reply: bool = False
    opening: str = ""
    responding: bool = False
    dialogue: object | None = None
    restarted: bool = False
    choice: tuple[str, str] | None = None
    controlled: bool = False
    search: bool = False
    ephemeral: bool = False
    web_actions: list | None = None
    purpose: str = "dialogue"
    metrics: dict | None = None
    started: float = field(default_factory=time.monotonic)

    def mark(self, name):
        if self.metrics is not None:
            self.metrics.setdefault(name, round((time.monotonic() - self.started) * 1000))

    def prompt(self, original):
        return "\n\n".join(filter(None, (*self.prefix, original)))

    def validate(self):
        if self.check is not None and not self.check():
            raise RuntimeError("会话已改变，已取消旧请求。")


@dataclass
class _Turn:
    context: Interaction
    envelope: TurnEnvelope
    reply: str = ""
    request_id: str = ""
    finished: bool = False
    confirmed: bool | None = None
    receipt: dict | None = None


class ExtensionHost:
    def __init__(self, session):
        self.session = session
        self.active = []
        self.turns = {}
        self.waiting = {}
        self.connected = False
        self.closed = False
        self.interaction = time.monotonic()
        self.voice_epoch = 0
        self.grants = {}
        self._lifecycle = asyncio.Lock()
        self.switching = False
        self.failure = ""

    @property
    def controller(self):
        return self.session.controller

    @property
    def profiles(self):
        return self.session.profiles

    @property
    def channel(self):
        return self.session.channel

    def notice(self, message):
        self.session.emit("notice", text=message)

    def target(self, profile):
        return dict(guild_id=self.channel.guild, user_id=self.channel.user,
                    channel_id=self.profiles[profile].discord_channel_id)

    def grant(self, purpose, profiles):
        if purpose not in ("initiative", "reminder", "screen") or purpose in self.grants:
            raise ValueError("重复或未知的联系范围。")
        channels = [self.target(key)["channel_id"] for key in profiles]
        if not channels or not all(channels) or (purpose == "initiative" and len(channels) != 1):
            raise ValueError("请为主动联系选择有效的文字频道。")
        self.grants[purpose] = channels

    async def open(self, specs):
        async with self._lifecycle:
            await self._open(specs)

    async def _open(self, specs):
        options = getattr(self.channel, "options", None) or self.session.request.get("channel", {}).get("options", {})
        identity = dict(profile=self.session.request.get("profile_name", ""),
                        discord={k: options.get(k, "") for k in
                                 ("guild", "user", "channel", "profiles", "default_profile", "mode", "voice")})
        for name, settings in specs.items():
            if settings.get("enabled") is not True:
                continue
            extension = plugins.load("extension", name)
            module = await extension.open(self, options=settings, identity=identity)
            self.active.append(module)
        self.channel.grants = dict(self.grants)

    def ready(self):
        if self.connected:
            return
        self.connected = True
        if self.switching:
            return
        for module in self.active:
            module.start()

    def activity(self, channel=None, *, owner=False, voice=False):
        self.interaction = time.monotonic()
        if self.switching:
            return
        for module in self.active:
            module.activity(channel, owner=owner, voice=voice)
        for key, pending in list(self.waiting.items()):
            if pending[0]["purpose"] == "initiative":
                self.session.output.enqueue(dict(type="cancel_notice", id=key))

    def available(self):
        return bool(self.connected and not self.closed and not self.switching and not self.turns and self.controller is not None
                    and self.controller.notice_idle_key is not None and self.session._controllable
                    and not self.session._changes.locked() and self.session.texts.empty()
                    and not self.session._resolving)

    @property
    def quiet_seconds(self):
        return max(0.0, time.monotonic() - self.interaction)

    def provider(self, key):
        return self.session.drivers[key].engine

    async def internal(self, profile, turn_id, text, context):
        """Use the very same profile driver, without submitting a fictitious user utterance."""
        if not self.available():
            raise asyncio.CancelledError
        turn = TurnEnvelope(turn_id, 0, CaptureSource.DISCORD_TEXT, profile,
                            self.profiles[profile].discord_channel_id, PlaybackSink.NONE)
        context.private = True
        driver = self.session.drivers[profile]
        async with aclosing(driver.stream_turn(turn, text, prompt=context.prompt(text), interaction=context)) as stream:
            return "".join([part async for part in stream])

    async def before(self, turn, incoming):
        async with self._lifecycle:
            if self.failure:
                raise RuntimeError(self.failure)
            if self.closed:
                raise asyncio.CancelledError
            context = await self._begin(turn, incoming)
        # Activation may also hold the session settings lock. Never wait for it inside _lifecycle.
        if context.choice:
            if incoming.direct and self.session.request.get("commands", True):
                async with self.session._changes:
                    if (self.turns.get(turn.turn_id) is None or self.closed or self.switching
                            or self.controller.active_turn != turn):
                        raise RuntimeError("设置请求所对应的会话已经改变。")
                    context.answer = await self.session.direct_choice(turn, *context.choice)
            else:
                context.answer = "当前没有开启会话指令。"
        return context

    async def _begin(self, turn, incoming):
        context = Interaction()
        entry = self.turns[turn.turn_id] = _Turn(context, turn)
        for module in self.active:
            await module.before(turn, incoming, context)
            if self.turns.get(turn.turn_id) is not entry or self.closed:
                raise asyncio.CancelledError
            if context.answer is not None or context.choice:
                break
        return context

    def defer_command(self, turn, command):
        return any((check := getattr(module, "defer_command", None)) and check(turn, command)
                   for module in self.active)

    def current_voice(self, turn):
        return (self.connected and not self.closed and not self.switching and self.session._controllable
                and not self.session._changes.locked() and self.controller.can_control(turn))

    def reset(self, profile):
        self.activity()
        for module in self.active:
            module.reset(profile)

    def _expect(self, key, target, purpose, callback, gen=None):
        if key in self.waiting:
            raise ValueError("投递编号重复。")
        info = dict(request_id=key, target=dict(target), purpose=purpose)
        timer = asyncio.get_running_loop().call_later(90, self._settle, key, None)
        self.waiting[key] = info, gen, timer, callback
        return dict(info)

    def _settle(self, key, receipt):
        pending = self.waiting.pop(key, None)
        if pending:
            info, _, timer, callback = pending
            timer.cancel()
            if not receipt and info["purpose"] != "reply" and not self.closed:
                self.session.output.enqueue(dict(type="cancel_notice", id=key))
            callback(receipt)

    def receive(self, event):
        key = event.get("id")
        if not isinstance(key, str) or key not in self.waiting:
            return False
        if event.get("type") == "notice" and event.get("failed"):
            self._settle(key, None)
            return True
        if event.get("type") != "sent":
            return False
        expected, gen, _, _ = self.waiting[key]
        valid = (all(event.get(name) == value for name, value in expected.items())
                 and event.get("gen") == gen and isinstance(event.get("message_id"), str)
                 and re.fullmatch(r"[1-9][0-9]{15,19}", event["message_id"]))
        if valid:
            self._settle(key, dict(event))
        return True

    async def send(self, purpose, item):
        channel = item["target"].get("channel_id")
        profiles = [k for k, p in self.profiles.items() if p.discord_channel_id == channel]
        if (self.closed or self.switching or not self.connected or channel not in self.grants.get(purpose, ())
                or len(profiles) != 1 or self.target(profiles[0]) != item["target"]):
            raise ValueError("当前连接未授权向这个目标发送。")
        key = item["request_id"]
        future = asyncio.get_running_loop().create_future()
        confirm = self._expect(key, item["target"], purpose,
                               lambda answer: None if future.done() else future.set_result(answer))
        confirm["nonce"] = item["nonce"]
        try:
            self.session.output.enqueue(dict(type="text", text=item["text"], id=key, channel=channel, confirm=confirm))
            return await future
        finally:
            self._settle(key, None)

    def voice_only(self, turn, text):
        if entry := self.turns.get(turn.turn_id):
            entry.reply = text

    def expect_reply(self, turn, event):
        entry = self.turns.get(turn.turn_id)
        if not entry or not (entry.context.finish or entry.context.on_done):
            return
        entry.reply = event["text"]
        key = entry.request_id = uuid4().hex

        def completed(receipt):
            entry.context.mark("text_receipt_ms" if receipt else "text_unconfirmed_ms")
            entry.receipt = receipt
            entry.confirmed = receipt is not None
            if entry.finished:
                self._finish(entry, "completed")

        if entry.context.notify:
            event.pop("gen", None)
            event.pop("final", None)
            info = self._expect(key, self.target(turn.profile_id), entry.context.notify, completed)
            event.update(id=key, confirm=dict(info, nonce=key[:24]))
        else:
            event.update(id=key, gen=turn.playback_gen_id, final=True,
                         confirm=self._expect(key, self.target(turn.profile_id), "reply", completed,
                                              turn.playback_gen_id))

    def done(self, turn, *, spoken=False, state="completed"):
        entry = self.turns.get(turn.turn_id)
        if not entry:
            return
        if state != "completed":
            self._finish(entry, state)
            return
        entry.context.spoken = spoken
        entry.finished = True
        if entry.context.on_done and spoken:
            callback, entry.context.on_done = entry.context.on_done, None
            try:
                callback(True, True, entry.receipt)
            except Exception as error:
                self.notice(f"扩展未能确认本轮语音操作。{error}")
        if entry.request_id and entry.confirmed is None:
            return
        if not entry.request_id:
            entry.confirmed = bool(spoken)
        self._finish(entry, state)

    def _finish(self, entry, state):
        key = entry.envelope.turn_id
        if self.turns.pop(key, None) is not entry:
            return
        if entry.request_id and (pending := self.waiting.pop(entry.request_id, None)):
            pending[2].cancel()
        if entry.context.on_done:
            try:
                entry.context.on_done(state == "completed", entry.context.spoken, entry.receipt)
            except Exception as error:
                self.notice(f"扩展未执行本轮操作。{error}")
        if entry.context.finish:
            try:
                entry.context.finish(state=state, text=entry.reply,
                                     delivered=bool(entry.confirmed and state == "completed"),
                                     receipt=entry.receipt)
            except Exception as error:
                self.notice(f"扩展未能记下本轮结果。{error}")

    def _publish_grants(self):
        self.channel.grants = dict(self.grants)
        if self.connected and not self.closed:
            self.session.output.enqueue(dict(type="grants", grants=dict(self.grants)))

    async def reconfigure(self, specs):
        """Revoke queued effects first. Keep the transport and the current spoken reply alive."""
        if self.closed:
            return
        self.switching = True
        self.voice_epoch += 1
        self.grants.clear()
        self._publish_grants()
        async with self._lifecycle:
            if self.closed:
                return
            try:
                await self._retire(replacing=True)
                await self._open(specs)
                self.failure = ""
                self._publish_grants()
                if self.connected:
                    for module in self.active:
                        module.start()
            except Exception as error:
                self.grants.clear()
                self._publish_grants()
                await self._retire(replacing=True)
                self.failure = f"扩展未能加载，请修正配置或关闭该扩展。{error}"
                raise RuntimeError(self.failure) from error
            finally:
                self.switching = False

    async def close(self):
        self.connected = False
        self.closed = True
        async with self._lifecycle:
            await self._retire()

    async def _retire(self, *, replacing=False):
        for entry in list(self.turns.values()):
            if replacing:
                ctx = entry.context
                ctx.tool = ctx.observe = None
                if ctx.settle:
                    ctx.settle = None
                    ctx.answer = "陪伴设置已变化，本次操作已取消。"
            self._finish(entry, "interrupted" if replacing or not entry.finished else "completed")
        for key in list(self.waiting):
            self._settle(key, None)
        for module in reversed(self.active):
            try:
                await module.close()
            except Exception as error:
                self.notice(f"扩展关闭时出现问题。{error}")
        self.active.clear()
