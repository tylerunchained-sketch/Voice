"""Dialogue extension lifecycle. A provider completion and a delivery receipt are separate events."""
import asyncio
from contextlib import aclosing, suppress
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
import re
import time
from typing import Callable
from uuid import uuid4

from . import plugins
from .asr_skill import PLAIN_ASR_PROTOCOL
from .channel_api import extension_identity
from .models import CaptureSource, PlaybackSink, TurnEnvelope, valid_channel_id
from .tts_skill import PLAIN_PROTOCOL


LIVE_EXTENSION_FIELDS = {
    "companion": frozenset({
        "game_capture_interval", "game_send_interval",
        "screen_capture_interval", "screen_send_interval",
    }),
}
TRANSIENT_VOICE_LOSS = frozenset({"transport_lost", "receiver_retry", "gateway_lost", "session_restart"})
VOICE_RECOVERY_GRACE_S = 20.0
VOICE_RECOVERY_CAP_S = 35.0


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
class _ReusablePrefix:
    """An extension-owned section, kept separate from the speaker's words."""
    index: int
    parts: tuple[tuple[str, str], ...]
    reminder: str
    full: str | None = None
    sections: tuple[str, ...] = ()

    @property
    def content(self):
        return "".join(value for _, value in self.parts)

    def brief(self):
        return "\n\n".join(filter(None, self.sections))


@dataclass
class Interaction:
    """Extra model input for just this turn. Never passed as a channel message or transcript."""
    prefix: list[str] = field(default_factory=list)
    reusable_prefix: _ReusablePrefix | None = field(default=None, init=False, repr=False)
    tools: list[dict] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    answer: str | None = None
    fallback_answer: str = ""
    view_claims: set[str] = field(default_factory=set)
    view_pending: bool = False
    dialogue_only: bool = False
    commit_frames: Callable | None = None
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
    model_window: tuple[str, int] | None = None
    progress: Callable | None = None
    wait_for_input: Callable | None = None
    metrics: dict | None = None
    tts_guided: bool = False
    started: float = field(default_factory=time.monotonic)
    revoked_image_note: tuple[str, str] | None = None

    def mark(self, name):
        if self.metrics is not None:
            self.metrics.setdefault(name, round((time.monotonic() - self.started) * 1000))

    def add_reusable_prefix(self, parts: dict[str, str], reminder: str):
        """The normal prompt is always complete, including for older drivers."""
        self.reusable_prefix = _ReusablePrefix(len(self.prefix), tuple(parts.items()), reminder)
        self.prefix.append(self.reusable_prefix.content)

    def prompt(self, original):
        sections = [*self.prefix, original]
        full = "\n\n".join(filter(None, sections))
        block = self.reusable_prefix
        if block:
            block.full = None
            block.sections = ()
            if block.index < len(self.prefix) and sections[block.index] == block.content:
                # Replace exactly the registered section, never matching text
                # in a quote, an attachment, or the current user message.
                sections[block.index] = block.reminder
                block.full = full
                block.sections = tuple(sections)
        return full

    def validate(self):
        if self.check is not None and not self.check():
            raise RuntimeError("会话已改变，已取消旧请求。")


@dataclass
class _Turn:
    context: Interaction
    envelope: TurnEnvelope
    reply: str = ""
    spoken_text: str = ""
    request_id: str = ""
    finished: bool = False
    confirmed: bool | None = None
    receipt: dict | None = None


class ExtensionHost:
    def __init__(self, session):
        self.session = session
        self.lifecycle_changed = getattr(session, "_report_lifecycle", lambda: None)
        self.active = []
        self._modules = {}
        self._specs = {}
        self.turns = {}
        self.waiting = {}
        self.connected = False
        self.closed = False
        self.interaction = time.monotonic()
        self.voice_epoch = 0
        self.voice_session = 0
        self._voice_lost_since = 0.0
        self.voice_recovering_until = 0.0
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

    def tts_context(self):
        controller = self.controller
        if controller is not None and hasattr(controller, "active_tts_protocol"):
            return controller.active_tts_protocol(), controller.active_tts_skill()
        return PLAIN_PROTOCOL, None

    def asr_context(self, turn=None):
        controller = self.controller
        if controller is not None:
            if turn is not None and hasattr(controller, "turn_asr_context"):
                return controller.turn_asr_context(turn)
            if hasattr(controller, "active_asr_protocol"):
                proto = controller.active_asr_protocol()
                return proto, controller.active_asr_skill(), proto
        return PLAIN_ASR_PROTOCOL, None, PLAIN_ASR_PROTOCOL

    def speech_available(self):
        controller = self.controller
        if controller is not None and callable(getattr(controller, "_speech_available", None)):
            return bool(controller._speech_available())
        return False

    def notice(self, message):
        self.session.emit("notice", text=message)

    def save_extension_settings(self, name, fields):
        if not isinstance(name, str) or not isinstance(fields, dict) or not fields or self.closed:
            return False
        allowed = LIVE_EXTENSION_FIELDS.get(name, frozenset())
        if not fields.keys() <= allowed:
            return False
        if name in self._specs:
            self._specs[name].update(fields)
        req_exts = self.session.request.get("extensions")
        if isinstance(req_exts, dict) and isinstance(req_exts.get(name), dict):
            req_exts[name].update(fields)
        self.session.emit("extension_settings", extension=name, fields=dict(fields))
        return True

    def note_voice(self, active, reason=None):
        self.voice_epoch += 1
        now = time.monotonic()
        if active:
            if not (self._voice_lost_since and now < self.voice_recovering_until):
                self.voice_session += 1
            self._voice_lost_since = 0.0
            self.voice_recovering_until = 0.0
            return
        if reason in TRANSIENT_VOICE_LOSS and self.connected and not self.closed:
            if not self._voice_lost_since:
                self._voice_lost_since = now
            self.voice_recovering_until = min(now + VOICE_RECOVERY_GRACE_S, self._voice_lost_since + VOICE_RECOVERY_CAP_S)
            return
        self._voice_lost_since = 0.0
        self.voice_recovering_until = 0.0
        self.voice_session += 1

    def note_mute(self):
        self.voice_epoch += 1
        self.voice_session += 1
        self._voice_lost_since = 0.0
        self.voice_recovering_until = 0.0

    def voice_recovering(self):
        return bool(self.connected and not self.closed and not self.channel.voice_active
                    and self.voice_recovering_until > 0.0 and time.monotonic() < self.voice_recovering_until)

    def target(self, profile):
        return dict(guild_id=self.channel.guild, user_id=self.channel.user,
                    channel_id=self.profiles[profile].channel_id)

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
        request = self.session.request
        spec = request.get("channel", {})
        options = spec.get("options") or getattr(self.channel, "options", None) or {}
        identity = extension_identity(spec.get("name", "discord"), options, request.get("profile_name", ""))
        for name, settings in specs.items():
            if settings.get("enabled") is not True:
                continue
            extension = plugins.load("extension", name)
            module = await extension.open(self, options=settings, identity=identity)
            self.active.append(module)
            self._modules[name] = module
            self._specs[name] = deepcopy(settings)
        self.channel.grants = deepcopy(self.grants)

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
        turn = TurnEnvelope(turn_id, 0, CaptureSource.CHANNEL_TEXT, profile,
                            self.profiles[profile].channel_id, PlaybackSink.NONE)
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
        self.lifecycle_changed()
        return deepcopy(info)

    def _settle(self, key, receipt):
        pending = self.waiting.pop(key, None)
        if pending:
            info, _, timer, callback = pending
            timer.cancel()
            if not receipt and info["purpose"] != "reply" and not self.closed:
                self.session.output.enqueue(dict(type="cancel_notice", id=key))
            callback(receipt)
            self.lifecycle_changed()

    def receive(self, event):
        if not self.switching and event.get("type") in ("voice", "notice") and event.get("voiceReason"):
            detail = event.get("voiceDetail")
            for module in self.active:
                if record := getattr(module, "voice_diagnostic", None):
                    with suppress(Exception):  # a failed diagnostic must not interrupt audio
                        record(event["voiceReason"], detail)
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
                 and (re.fullmatch(r"[1-9][0-9]{15,19}", event["message_id"])
                      if self.session.request.get("channel", {}).get("name", "discord") == "discord"
                      else valid_channel_id(event["message_id"])))
        if valid:
            self._settle(key, dict(event))
        return True

    async def send(self, purpose, item):
        channel = item["target"].get("channel_id")
        profiles = [k for k, p in self.profiles.items() if p.channel_id == channel]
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

    def done(self, turn, *, spoken=False, spoken_text="", state="completed"):
        entry = self.turns.get(turn.turn_id)
        if not entry:
            return
        if state != "completed":
            self._finish(entry, state)
            return
        entry.context.spoken = spoken
        entry.spoken_text = spoken_text if spoken else ""
        entry.finished = True
        if entry.context.on_done and spoken:
            callback, entry.context.on_done = entry.context.on_done, None
            try:
                callback(True, True, entry.receipt, entry.spoken_text)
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
                confirmed_text = entry.spoken_text if entry.context.spoken else entry.reply
                entry.context.on_done(state == "completed", entry.context.spoken, entry.receipt, confirmed_text)
            except Exception as error:
                self.notice(f"扩展未执行本轮操作。{error}")
        if entry.context.finish:
            try:
                entry.context.finish(state=state, text=entry.reply,
                                     delivered=bool(entry.confirmed and state == "completed"),
                                     receipt=entry.receipt)
            except Exception as error:
                self.notice(f"扩展未能记下本轮结果。{error}")
        self.lifecycle_changed()

    def _publish_grants(self):
        self.channel.grants = deepcopy(self.grants)
        if self.connected and not self.closed:
            self.session.output.enqueue(dict(type="grants", grants=deepcopy(self.grants)))

    def _try_hot_update(self, specs):
        if self.failure or not self._modules:
            return False
        enabled = {name: settings for name, settings in specs.items() if settings.get("enabled") is True}
        if set(enabled) != set(self._modules):
            return False
        updates = []
        for name, settings in enabled.items():
            module = self._modules[name]
            check = getattr(module, "can_hot_update", None)
            apply = getattr(module, "apply_hot_update", None)
            if not callable(check) or not callable(apply):
                if settings != self._specs.get(name):
                    return False
                continue
            if not check(settings):
                return False
            updates.append((name, settings, apply))
        for name, settings, apply in updates:
            apply(settings)
            self._specs[name] = deepcopy(settings)
        return True

    async def reconfigure(self, specs):
        """Revoke queued effects first. Keep the transport and the current spoken reply alive."""
        if self.closed:
            return
        async with self._lifecycle:
            if self.closed:
                return
            if self._try_hot_update(specs):
                return
        self.switching = True
        self.voice_epoch += 1
        self.voice_session += 1
        if self.controller is not None and hasattr(self.controller, "reset_asr_context"):
            self.controller.reset_asr_context()
        self._voice_lost_since = 0.0
        self.voice_recovering_until = 0.0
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
        self._voice_lost_since = 0.0
        self.voice_recovering_until = 0.0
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
        self._modules.clear()
        self._specs.clear()
