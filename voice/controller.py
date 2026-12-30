"""Serialized turn admission, routing, playback accounting and interruption."""

import asyncio
import inspect
import logging
import re
import time
from collections import Counter, deque
from collections.abc import AsyncGenerator, AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field, replace
from math import isfinite
from typing import Any, Literal, Protocol
from uuid import uuid4

from .asr_chunks import (
    CHUNK_SAMPLES, PARTIAL_TRANSCRIPT_NOTICE, RATE,
    build_context_hint, format_segments, legacy_cues, pick_chunk_end_samples, tagged_remainder,
)
from .asr_skill import ASRProtocol, ASRSessionTracker, ASRSkill, PendingASRAnnouncement
from .barge_evidence import is_filler_only, is_hallucination
from .model_idle import ASRRequest
from .models import (
    LIVE_SOURCES,
    TEXT_SOURCES,
    CaptureSource,
    EventKind,
    PlaybackCursorSnapshot,
    PlaybackSink,
    ProfileConfig,
    SpeechPiece,
    StreamEvent,
    TurnEnvelope,
    VoiceState,
    split_discord_attachment,
)
from .tts_skill import TTSProtocol, TTSSkill, inline_guidance, protocol_for, skill_for
from .voice_protocol import (
    ParsedDelta, VoiceCommand, VoiceControlResult, VoiceProtocolParser, parse_voice_command,
)


LOGGER = logging.getLogger(__name__)
MAX_THINKING_CHARS = 4000
THINKING_CONTEXT_TTL_S = 30.0
ASR_DRAIN_LIMIT_S = 2.0
REPLY_NOTICE_S = 8.0
HOLD_WATCHDOG_S = 1.5
_CHANNEL_SOURCES = (CaptureSource.CHANNEL_VOICE, CaptureSource.CHANNEL_TEXT)
_CAPTURE_STATES = (VoiceState.LISTENING, VoiceState.FINALIZING_ASR)
_HOLDABLE = (VoiceState.THINKING, VoiceState.SPEAKING, VoiceState.RECLAIMING)
AppendStatus = Literal["accepted", "sealed", "stale"]
_PROFILE_COMMANDS = {
    "切到技术讨论": "engineering", "切回日常聊天": "casual",
    "切到读书": "reading", "切到读书频道": "reading", "切到读书讨论": "reading",
}


class TurnJournal(Protocol):
    """Optional diagnostics sink. No persistence is enabled by default."""

    def record_diag(self, **fields) -> None: ...
    def get_turn(self, turn_id: str) -> object | None: ...
    def update_turn(self, turn_id: str, *, delivery_state: str) -> None: ...


class LLMDriver(Protocol):
    async def start(self) -> None: ...
    async def ensure_session(self, profile_id: str) -> str | None: ...
    def stream_turn(self, turn: TurnEnvelope, user_input: str,
                    *, prompt: str | None = None) -> AsyncGenerator[str, None]: ...
    async def interrupt_turn(self, turn_id: str) -> bool: ...
    async def close(self) -> None: ...


class StreamingTTS(Protocol):
    def stream_turn(self, turn: TurnEnvelope, first: SpeechPiece, rest: AsyncIterable[SpeechPiece],
                    *, direction: str | None = None) -> AsyncGenerator[StreamEvent, None]: ...
    async def cancel_and_retire(self, gen_id: int) -> bool: ...
    async def close(self) -> None: ...


class VoiceOutput(Protocol):
    """Transport adapter. Synchronous calls must be nonblocking and use the envelope.

    wait_writable waits for bounded PCM capacity. The controller checks the fence again
    before adding PCM. finish_audio requests a fenced PLAYBACK_DONE after sink drain.
    """

    async def wait_writable(self, turn: TurnEnvelope) -> None: ...
    def write_pcm(self, turn: TurnEnvelope, pcm: bytes, *, pace_long_sigh: bool = False) -> None: ...
    def finish_audio(self, turn: TurnEnvelope) -> bool | None: ...
    def stop(self, turn: TurnEnvelope) -> None: ...
    def stop_audio(self, turn: TurnEnvelope) -> None: ...
    def pause(self, turn: TurnEnvelope) -> None: ...
    def resume(self, turn: TurnEnvelope) -> None: ...
    def publish_text(self, turn: TurnEnvelope, delta: str, *, final: bool) -> None: ...
    def hold_desktop_transcript(self, turn: TurnEnvelope, text: str) -> None: ...
    def error(self, turn: TurnEnvelope, message: str) -> None: ...


class PlaybackCursor:
    """Classify semantic pieces by the sink clock, keeping uncertain pieces whole."""

    def __init__(self, *, speed: float, guard_ms: float):
        if not isfinite(speed) or speed <= 0 or not isfinite(guard_ms) or guard_ms < 0:
            raise ValueError("Playback speed and guard must be finite and in range")
        self.speed = speed
        self.guard_ms = guard_ms
        self.position_ms = 0.0
        self.uncertain = False
        self._pieces: list[SpeechPiece] = []
        self._output_bounds: dict[int, tuple[float, float | None]] = {}

    def register(self, piece: SpeechPiece) -> SpeechPiece:
        piece = replace(piece, index=len(self._pieces))
        self._pieces.append(piece)
        return piece

    def record(self, piece: SpeechPiece) -> None:
        if 0 <= piece.index < len(self._pieces):
            self._pieces[piece.index] = piece

    def output_bounds(self, index: int, start_ms: float, end_ms: float | None) -> None:
        """Use actual post-stretch content samples when the sink provides them."""
        if 0 <= index < len(self._pieces) and isfinite(start_ms) and start_ms >= 0:
            if end_ms is None or (isfinite(end_ms) and end_ms >= start_ms):
                self._output_bounds[index] = (start_ms, end_ms)

    def advance(self, position_ms: float, *, uncertain: bool = False) -> None:
        if isfinite(position_ms) and position_ms >= self.position_ms:
            self.position_ms = position_ms
            self.uncertain = uncertain

    def mark_drained(self) -> None:
        if self.position_ms or not self._pieces:
            return
        last = self._pieces[-1]
        _, end = self._output_bounds.get(last.index, last.bounds_ms(self.speed))
        if end is not None:
            # Without cursor telemetry, a guarded sink only establishes that it sent audio.
            self.advance(end, uncertain=self.guard_ms > 0)

    def _classify(self, piece: SpeechPiece) -> int:
        bounds = self._output_bounds.get(piece.index)
        start, end = bounds if bounds is not None else piece.bounds_ms(self.speed)
        if start is None or start >= self.position_ms:
            return 2
        if not self.uncertain and end is not None and end <= self.position_ms - self.guard_ms:
            return 0
        return 1

    def snapshot(self, pending: tuple[SpeechPiece, ...] = ()) -> PlaybackCursorSnapshot:
        buckets: list[list[str]] = [[], [], []]
        for piece in (*self._pieces, *pending):
            buckets[self._classify(piece)].append(piece.text)
        return PlaybackCursorSnapshot(*(" ".join(bucket) for bucket in buckets),
                                      uncertain=self.uncertain or bool(buckets[1]))

    def unheard_core(self, pending: tuple[SpeechPiece, ...] = ()) -> tuple[SpeechPiece, ...]:
        return tuple(piece for piece in (*self._pieces, *pending)
                     if piece.core_point and self._classify(piece) != 0)

    def ends_with_question(self) -> bool:
        return bool(self._pieces and self._pieces[-1].text.rstrip().endswith(("？", "?")))


def _describe_playback(snapshot: PlaybackCursorSnapshot) -> str:
    return (
        f"confirmed_spoken（已确认播出的片段）：{snapshot.confirmed_spoken or '无'}\n"
        f"possibly_heard（可能听到或未听全的片段）：{snapshot.possibly_heard or '无'}\n"
        f"unspoken_tail（确定尚未播出的片段）：{snapshot.unspoken_tail or '无'}\n"
        f"播放边界存在不确定性：{'是' if snapshot.uncertain else '否'}\n"
    )


def build_barge_in_prompt(snapshot: PlaybackCursorSnapshot, transcript: str, *,
                          reclaim: PlaybackCursorSnapshot | None = None,
                          earlier_input: str = "") -> str:
    context = "[打断前回复的播放情况]\n" + _describe_playback(snapshot)
    if reclaim is not None:
        context += "[核心点拉回的播放情况]\n" + _describe_playback(reclaim)
    if earlier_input:
        context += "[用户先前的插话]\n" + earlier_input + "\n"
    return context + "[用户打断时的原话]\n" + transcript


@dataclass(slots=True)
class _Interruption:
    cursor: PlaybackCursorSnapshot
    core_pieces: tuple[SpeechPiece, ...]
    reclaim_attempts: int = 0
    reclaim_cursor: PlaybackCursorSnapshot | None = None
    earlier_input: str = ""


@dataclass(frozen=True, slots=True)
class _ChannelText:
    profile_id: str
    text: str
    caption: str
    attachment_notice: str
    attachment_paths: tuple[str, ...] = ()
    message_id: str | None = None
    owner_direct: bool = False
    initiative_reply_id: str | None = None
    independent: bool = False
    quoted_reply_id: str | None = None
    origin_id: str | None = None
    received: float = field(default_factory=time.time)
    authored: str | None = None
    forwarded: bool = False

    @property
    def sent(self):
        event = self.origin_id or self.message_id
        if re.fullmatch("[1-9][0-9]{15,19}", event or ""):
            return ((int(event) >> 22) + 1420070400000) / 1000
        return self.received


@dataclass(frozen=True, slots=True)
class _ThinkingContext:
    fragments: tuple[tuple[str, str], ...] = ()
    attachment_notices: tuple[str, ...] = ()
    uploads: tuple[tuple[str, tuple[str, ...]], ...] = ()
    times: tuple[tuple[str, float], ...] = ()
    delayed: frozenset[str] = frozenset()
    asr_entries: tuple[tuple[str, ASRProtocol, ASRSkill | None], ...] = ()

    @property
    def asr_protocol(self) -> ASRProtocol | None:
        return self.asr_entries[-1][1] if self.asr_entries else None

    @property
    def asr_skill(self) -> ASRSkill | None:
        return self.asr_entries[-1][2] if self.asr_entries else None

    def append(self, turn_id: str, text: str, attachment_notice: str,
               paths: tuple[str, ...] = (), occurred: float | None = None, *, delayed=False,
               asr_protocol: ASRProtocol | None = None, asr_skill: ASRSkill | None = None) -> "_ThinkingContext":
        remaining = MAX_THINKING_CHARS
        newest = []
        for source_id, fragment in reversed((*self.fragments, (turn_id, text))):
            kept = fragment[-remaining:]
            newest.append((source_id, kept))
            remaining -= len(kept)
            if not remaining:
                break
        notices = self.attachment_notices
        if attachment_notice and attachment_notice not in notices:
            notices += (attachment_notice,)
        retained = {key for key, _ in newest}
        uploads = tuple((k, p) for k, p in (*self.uploads, (turn_id, paths)) if p and k in retained)
        times = tuple((k, t) for k, t in (*self.times, (turn_id, occurred)) if t is not None and k in retained)
        boundaries = self.delayed | {turn_id} if delayed else self.delayed
        entries = self.asr_entries + (((turn_id, asr_protocol, asr_skill),) if asr_protocol is not None else ())
        kept_asr = tuple(entry for entry in entries if entry[0] in retained)
        return _ThinkingContext(tuple(reversed(newest)), notices, uploads, times,
                                boundaries.intersection(retained), kept_asr)


@dataclass(slots=True)
class _TailPreview:
    """An append-only capture can reuse a decode only at the exact same bounds."""
    start: int
    end: int
    started: float = field(default_factory=time.monotonic)
    request: ASRRequest = field(default_factory=ASRRequest)
    task: asyncio.Task[None] | None = None
    segments: list[tuple[str, str]] | None = None
    finished: float = 0.0


@dataclass(slots=True)
class _TurnState:
    envelope: TurnEnvelope
    cursor: PlaybackCursor
    driver: LLMDriver
    received: float = field(default_factory=time.time)
    interruption: _Interruption | None = None
    # Only undecoded or provisional PCM is needed when speech resumes.
    audio: bytearray = field(default_factory=bytearray)
    committed_samples: int = 0
    prefix_segments: list[tuple[str, str]] = field(default_factory=list)
    asr_worker: asyncio.Task[None] | None = None
    asr_request: ASRRequest = field(default_factory=ASRRequest)
    preview: _TailPreview | None = None
    preview_used: bool = False
    sealed_by_cap: bool = False
    engine_token: object | None = None
    asr_protocol: ASRProtocol | None = None
    asr_skill: ASRSkill | None = None
    pending_asr_ticket: PendingASRAnnouncement | None = None
    dropped_frames: int = 0
    speech: asyncio.Queue[SpeechPiece | None] = field(default_factory=lambda: asyncio.Queue(4))
    generated_ms: float = 0
    text_sample: float | None = None
    text_units: int = 0
    units_per_s: float = 0
    parser: VoiceProtocolParser = field(default_factory=VoiceProtocolParser)
    asr: asyncio.Task[None] | None = None
    commit_after: float = 0.0
    commit_task: asyncio.Task[None] | None = None
    pending_transcript: str | None = None
    asr_start: float | None = None
    asr_final_ms: int | None = None
    silence_ms: float | None = None
    eou_reason: str = ""
    asr_ready: float | None = None
    accepted_at: float | None = None
    interaction: Any = None
    releasing: str = ""
    streaming_partial: str = ""
    mute_commit: bool = False
    llm: asyncio.Task[None] | None = None
    tts: asyncio.Task[None] | None = None
    transcript: str = ""
    thinking: _ThinkingContext = field(default_factory=_ThinkingContext)
    reply_started: float | None = None
    can_coalesce: bool = True
    context_retired: bool = False
    is_notice: bool = False
    notice_result: asyncio.Future[bool] | None = None
    notice_has_audio: bool = False
    started_speaking: bool = False
    text_message: _ChannelText | None = None
    context_input: str = ""
    speech_text: str | None = None
    voice_segments: tuple[tuple[str, str], ...] = ()
    pending_attachments: list[_ChannelText] = field(default_factory=list)
    finished_text: bool = False
    finished_audio: bool = False
    audio_stopped: bool = False
    control_revoked: bool = False
    paused: bool = False
    drained: bool = False
    unpaused: asyncio.Event = field(default_factory=asyncio.Event)
    hold_watchdog: asyncio.Task[None] | None = None
    prior_reply: "_TurnState | None" = None
    suspended: asyncio.Event | None = None
    progress_task: asyncio.Task | None = None
    progress: str = ""
    dialogue_request: bool = False

    def observe_text(self, delta: str) -> None:
        """Estimate recent text supply in the parser's weighted characters."""
        now = time.monotonic()
        if self.text_sample is None:
            self.text_sample = now
            return
        self.text_units += sum(1 if c.isascii() else 3 for c in delta)
        elapsed = now - self.text_sample
        if elapsed >= .25:
            sample = self.text_units / elapsed
            self.units_per_s = .6 * sample + .4 * (self.units_per_s or sample)
            self.text_units = 0
            self.text_sample = now

    def clause_target(self) -> int:
        # Prefer a nearby clause when the next ten Chinese characters might
        # take longer to arrive than the audio already in flight.
        ahead = self.generated_ms - self.cursor.position_ms
        if ahead < 800 or self.units_per_s and ahead < 300 + 30000 / self.units_per_s:
            return 30
        return 60 if ahead < 1800 else 96

    async def wait_for_input(self):
        # Another candidate may already have replaced the one that woke us.
        while self.suspended is not None:
            await self.suspended.wait()


class OutdoorWindow:
    """Track how much idle time remains before a channel requires onset evidence."""

    def __init__(self, *, enabled: bool = False, window_s: float = 25):
        self.enabled = enabled
        self.window_s = min(30, max(20, window_s))
        self._remaining = self.window_s if enabled else 0.0
        self._interaction_seq = 0
        self._ticked_at: float | None = None
        self._counting = False

    def refresh(self) -> None:
        self._remaining = self.window_s if self.enabled else 0.0
        self._ticked_at = None
        self._counting = False

    def update(self, controller: "SessionController", now: float, *, candidate: bool) -> str:
        interacted = controller.interaction_seq != self._interaction_seq
        self._interaction_seq = controller.interaction_seq
        state = controller.state
        if not self.enabled:
            self._remaining = 0.0
            phase = "off"
        else:
            if interacted or state in _HOLDABLE:
                self._remaining = self.window_s
            elif self._counting and self._ticked_at is not None:
                self._remaining = max(0.0, self._remaining - (now - self._ticked_at))
            if state != VoiceState.IDLE:
                phase = "active"
            else:
                phase = "hot" if self._remaining > 0 else "standby"
        self._ticked_at = now
        self._counting = self.enabled and state == VoiceState.IDLE and not candidate
        return phase

    def status(self, controller: "SessionController", now: float, *, candidate: bool) -> dict:
        phase = self.update(controller, now, candidate=candidate)
        return {"enabled": self.enabled, "window_s": self.window_s, "phase": phase,
                "remaining_ms": round(1000 * self._remaining)}


class SessionResetInProgress(ValueError):
    """The selected conversation cannot accept input across a reset boundary."""


class SessionController:
    """Own a single capture floor and a single generation of audible output."""

    def __init__(self, *, asr: Callable[[bytes], Awaitable[str]] | None = None,
                 drivers: Mapping[str, LLMDriver],
                 tts: StreamingTTS, output: VoiceOutput, journal: TurnJournal | None = None,
                 profiles: Mapping[str, ProfileConfig] | None = None,
                 aliases: tuple[str, ...] = (), capture_limit_s: int | None = None,
                 flush_opening: bool = False,
                 playback_speed: float = 1.0, pc_guard_ms: float = 0, discord_guard_ms: float = 300,
                 driver_for_profile: Callable[[str], LLMDriver] | None = None,
                 sample_cursor: Callable[[TurnEnvelope], float | None] | None = None,
                 voice_command: Callable[[TurnEnvelope, str], str | None] | None = None,
                 voice_control: Callable[[TurnEnvelope, VoiceCommand], Awaitable[VoiceControlResult]] | None = None,
                 on_settings_patch: (
                     Callable[[TurnEnvelope, dict[str, str]], None]
                     | Callable[[TurnEnvelope, dict[str, str], str | None], None] | None
                 ) = None,
                 extensions=None, channel_label: str = "Discord",
                 turn_context: Callable[[TurnEnvelope, str], str] | None = None,
                 extra_context: Callable[[TurnEnvelope, str], Awaitable[str]] | None = None,
                 speech_available: Callable[[], bool] = lambda: True,
                 text_sink: Callable[[], PlaybackSink] | None = None,
                 text_sink_for_profile: Callable[[ProfileConfig], PlaybackSink] | None = None,
                 chunk_asr: Callable[[bytes, str, object], Awaitable[list[tuple[str, str]]]] | None = None,
                 asr_engine_token: Callable[[], object] | None = None,
                 preview_asr: Callable[[], bool] | None = None,
                 asr_protocol: Callable[[], ASRProtocol | None] | None = None,
                 asr_skill: Callable[[], ASRSkill | None] | None = None,
                 command_targets: Callable[[str], Sequence[tuple[str, dict]]] | None = None,
                 tts_protocol: Callable[[], TTSProtocol] | None = None,
                 tts_skill: Callable[[], TTSSkill | None] | None = None):
        if asr is None and chunk_asr is None:
            raise ValueError("An ASR callback is required")
        self._channel_label = channel_label
        self._asr = asr
        self._chunk_asr = chunk_asr
        self._preview_asr = preview_asr
        self._preview_task: asyncio.Task[None] | None = None
        self._get_engine_token = asr_engine_token
        self._asr_protocol = asr_protocol
        self._asr_skill = asr_skill
        self._asr_tracker = ASRSessionTracker()
        self._tts_protocol = tts_protocol
        self._tts_skill = tts_skill
        self._drivers = dict(drivers)
        self._driver_for_profile = driver_for_profile or self._drivers.__getitem__
        self._sample_cursor = sample_cursor
        self._voice_command = voice_command
        self._voice_control = voice_control
        self._command_targets = command_targets
        self._on_settings_patch = on_settings_patch
        self._extensions = extensions
        self._turn_context = turn_context
        self._extra_context = extra_context
        self._speech_available = speech_available
        self._settings_patch_accepts_provider = False
        if on_settings_patch is not None:
            try:
                inspect.signature(on_settings_patch).bind(None, {}, None)
            except (TypeError, ValueError):
                pass
            else:
                self._settings_patch_accepts_provider = True
        if text_sink_for_profile is not None:
            self._resolve_text_sink = text_sink_for_profile
        elif text_sink is not None:
            self._resolve_text_sink = lambda _profile: text_sink()
        else:
            self._resolve_text_sink = lambda _profile: PlaybackSink.NONE
        self._tts = tts
        self._output = output
        self._journal = journal
        self._profiles = dict(profiles) if profiles is not None else {
            key: ProfileConfig(key, key) for key in drivers
        }
        if not self._profiles:
            raise ValueError("请先选择一个会话")
        self._selected_profile = next(iter(self._profiles))
        self.aliases = aliases
        self._flush_opening = flush_opening
        if capture_limit_s is not None and capture_limit_s <= 0:
            raise ValueError("录音时长必须为正")
        self._max_pcm = capture_limit_s * RATE * 2 if capture_limit_s else None
        self._speed = playback_speed
        self._guard = {PlaybackSink.PC: pc_guard_ms, PlaybackSink.CHANNEL: discord_guard_ms,
                       PlaybackSink.NONE: 0}
        for guard in self._guard.values():
            PlaybackCursor(speed=playback_speed, guard_ms=guard)
        self._lock = asyncio.Lock()
        self._llm_events = asyncio.Lock()
        self._state = VoiceState.IDLE
        self._state_changed = asyncio.Event()
        self.activity_changed = None
        self._generation = 0
        self.interaction_seq = 0
        self._active: _TurnState | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._retiring_tts: set[asyncio.Task[None]] = set()
        self._pending_reactions: dict[str, list[tuple[str, str]]] = {}
        self._pending_thinking: dict[str, tuple[float, _ThinkingContext]] = {}
        self._deferred_texts: deque[_ChannelText] = deque()
        self._session_resets: Counter[str] = Counter()
        self._epochs: Counter[str] = Counter()
        self._session_reset_seq = 0
        self._closed = False

    @property
    def state(self) -> VoiceState:
        return self._state

    def _set_state(self, state: VoiceState) -> None:
        self._state = state
        self._state_changed.set()
        if self.activity_changed:
            self.activity_changed()

    async def wait_for_state_change(self, state: VoiceState) -> bool:
        """Wait for a different state or shutdown. All changes run on this loop."""
        # A replacement can retire and reopen a turn before any waiter runs.
        # Recheck the state rather than treating that transient idle as completion.
        while not self._closed and self._state == state:
            self._state_changed.clear()
            await self._state_changed.wait()
        return not self._closed

    @property
    def active_turn(self) -> TurnEnvelope | None:
        return self._active.envelope if self._active else None

    @property
    def selected_profile(self) -> str:
        return self._selected_profile

    @property
    def discord_conversation(self) -> bool:
        active = self._active
        return bool(self._closed or self._deferred_texts or
                    active and not active.is_notice and active.envelope.capture_source in _CHANNEL_SOURCES)

    @property
    def notice_idle_key(self) -> tuple[int, int] | None:
        if (self._closed or self._active is not None or self._state != VoiceState.IDLE
                or self._session_resets or self._deferred_texts):
            return None
        return self._generation, self._session_reset_seq

    @property
    def exit_idle_key(self) -> tuple[int, int] | None:
        # A stopped turn can still be draining its decoder, driver or speaker.
        if any(not task.done() for task in self._tasks):
            return None
        return self.notice_idle_key

    def is_notice(self, turn: TurnEnvelope) -> bool:
        return bool((active := self._owns(turn)) and active.is_notice)

    @property
    def reclaim_attempts(self) -> int:
        chain = self._active.interruption if self._active else None
        return chain.reclaim_attempts if chain else 0

    def capture_epoch(self) -> tuple[str, int, bool]:
        """Invalidate buffered audio even if the entire reset occurs between two frames."""
        profile = self._active.envelope.profile_id if self._active else self._selected_profile
        return profile, self._epochs[profile], bool(self._session_resets[profile])

    async def select_profile(self, profile_id: str) -> ProfileConfig:
        async with self._lock:
            profile = self._profiles[profile_id]
            self._switch_profile(profile_id)
            return profile

    def _switch_profile(self, profile_id: str) -> None:
        if profile_id != self._selected_profile:
            self._selected_profile = profile_id
            self._pending_thinking.clear()
            if self._active is not None and self._active.envelope.profile_id != profile_id:
                self._drop_prior(self._active)
                self._active.thinking = _ThinkingContext()
                self._active.can_coalesce = False

    def can_control(self, turn):
        active = self._owns(turn)
        return bool(active and self._selected_profile == turn.profile_id and not (
            active.sealed_by_cap or active.dropped_frames or active.paused or active.control_revoked
            or active.context_retired or self._session_resets[turn.profile_id]))

    def settle_control(self, turn, *, reset=False):
        """On the event loop, after an extension has validated the active owner."""
        if not self.can_control(turn):
            raise ValueError("当前语音操作已结束。")
        self._active.can_coalesce = False
        if reset:
            self._clear_session_history(turn.profile_id)

    def _clear_session_history(self, profile_id: str) -> None:
        self._pending_reactions.pop(profile_id, None)
        self._pending_thinking.pop(profile_id, None)
        self.reset_asr_context(profile_id)
        self._deferred_texts = deque(msg for msg in self._deferred_texts if msg.profile_id != profile_id)
        self._epochs[profile_id] += 1
        self._session_reset_seq += 1

    def reset_asr_context(self, profile_id: str | None = None) -> None:
        """Clear announced ASR state so the next voice turn re-announces the active ASR once."""
        self._asr_tracker.reset(profile_id)
        seen = set()
        candidates = (
            list(self._drivers.values())
            if profile_id is None
            else [self._driver_for_profile(profile_id)] if profile_id in self._profiles else []
        )
        if self._active is not None and (profile_id is None or self._active.envelope.profile_id == profile_id):
            candidates.append(self._active.driver)
        for driver in candidates:
            engine = getattr(driver, "engine", driver)
            if id(engine) in seen:
                continue
            seen.add(id(engine))
            if callable(clear := getattr(engine, "clear_asr_context", None)):
                clear(profile_id)

    @asynccontextmanager
    async def reset_session_context(self, profile_id: str, *, stop_active: bool) -> AsyncIterator[None]:
        """Clear continuation state and hold queued input during provider reset."""
        async with self._lock:
            self._clear_session_history(profile_id)
            active = self._active
            if active is not None and active.envelope.profile_id == profile_id:
                active.thinking = _ThinkingContext()
                active.can_coalesce = False
                active.context_retired = True
                active.pending_attachments.clear()
                if stop_active or self._state in _CAPTURE_STATES or self._state == VoiceState.RECLAIMING:
                    self._retire(active)
                else:
                    active.interruption = None
            self._session_resets[profile_id] += 1
        try:
            yield
        finally:
            async with self._lock:
                self._session_resets[profile_id] -= 1
                if not self._session_resets[profile_id]:
                    del self._session_resets[profile_id]
                self._start_deferred_text()

    def _task(self, work: Awaitable[None]) -> asyncio.Task[None]:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        if len(self._tasks) == 1 and self.activity_changed:
            self.activity_changed()

        def done(completed: asyncio.Future[None]) -> None:
            self._tasks.discard(task)
            if not self._tasks and self.activity_changed:
                self.activity_changed()
            if not completed.cancelled() and (error := completed.exception()) is not None:
                completed.get_loop().call_exception_handler({
                    "message": "Voice background task failed", "exception": error,
                })
        task.add_done_callback(done)
        return task

    def active_asr_protocol(self) -> ASRProtocol | None:
        if self._asr_protocol is not None:
            return self._asr_protocol()
        return None

    def active_asr_skill(self) -> ASRSkill | None:
        if self._asr_skill is not None:
            return self._asr_skill()
        return None

    def turn_asr_context(self, turn: TurnEnvelope) -> tuple[ASRProtocol | None, ASRSkill | None, ASRProtocol | None]:
        live_proto = self.active_asr_protocol()
        active = self._owns(turn)
        if active is not None:
            proto = active.asr_protocol or active.thinking.asr_protocol
            if proto is not None:
                skill = active.asr_skill if active.asr_protocol is not None else active.thinking.asr_skill
                return proto, skill, live_proto
        return live_proto, self.active_asr_skill(), live_proto

    @staticmethod
    def _asr_session_key(turn: TurnEnvelope, driver: LLMDriver, extension=None):
        engine = getattr(driver, "engine", driver)
        driver_key = getattr(engine, "provider", "") or id(driver)
        if extension is not None:
            return (turn.profile_id, getattr(extension, "session_key", "") or "", driver_key)
        return (turn.profile_id, id(driver))

    def active_tts_protocol(self) -> TTSProtocol:
        if self._tts_protocol is not None:
            return self._tts_protocol()
        if hasattr(self._tts, "protocol"):
            return self._tts.protocol
        return protocol_for(self._tts)

    def active_tts_skill(self) -> TTSSkill | None:
        if self._tts_skill is not None:
            return self._tts_skill()
        if hasattr(self._tts, "skill"):
            return self._tts.skill
        return skill_for(self._tts)

    def _allocate(self, source: CaptureSource, profile_id: str,
                  prior: _TurnState | None = None, *, sink: PlaybackSink | None = None) -> _TurnState:
        self._generation += 1
        if prior is not None:
            envelope = replace(prior.envelope, playback_gen_id=self._generation)
        else:
            profile = self._profiles[profile_id]
            if not self._speech_available():
                sink = PlaybackSink.NONE
            elif sink is None and source == CaptureSource.CHANNEL_TEXT:
                sink = self._resolve_text_sink(profile)
            elif sink is None:
                sink = {CaptureSource.DESKTOP_PTT: PlaybackSink.PC, CaptureSource.MICROPHONE: PlaybackSink.PC,
                        CaptureSource.DESKTOP_TEXT: PlaybackSink.PC,
                        CaptureSource.CHANNEL_VOICE: PlaybackSink.CHANNEL}[source]
            envelope = TurnEnvelope(uuid4().hex, self._generation, source, profile_id,
                                    profile.channel_id, sink)
        active = _TurnState(envelope, PlaybackCursor(
            speed=self._speed, guard_ms=self._guard[envelope.playback_sink],
        ), prior.driver if prior else self._driver_for_profile(profile_id),
            parser=VoiceProtocolParser(protocol=self.active_tts_protocol()))
        if prior:
            active.received = prior.received
        active.unpaused.set()
        self.record_diag(envelope, "sink_assigned")
        return active

    def _owned(self, turn_id: str, generation: int) -> _TurnState | None:
        active = self._active
        if active and (turn_id, generation) == (active.envelope.turn_id, active.envelope.playback_gen_id):
            return active
        return None

    def _owns(self, turn: TurnEnvelope) -> _TurnState | None:
        return self._owned(turn.turn_id, turn.playback_gen_id)

    def buffer_target_ms(self, turn: TurnEnvelope, remaining: float) -> int:
        active = self._owns(turn)
        if not active or active.finished_text or not active.units_per_s:
            return 100
        # A slow source benefits from more runway at start/restart. Never
        # interrupt a running clock to grow the reserve.
        return round(min(480, max(100, 6000 / active.units_per_s - remaining / 2)))

    def record_diag(self, turn: TurnEnvelope, action: str, **details) -> None:
        if self._journal is None:
            return
        active = self._owns(turn)
        if active is not None and turn.capture_source != CaptureSource.CHANNEL_TEXT:
            engine_name = (
                active.asr_protocol.engine
                if active.asr_protocol is not None and active.asr_protocol.engine
                else getattr(active.engine_token, "engine", None)
            )
            details.setdefault("asr_engine", engine_name)
            details.setdefault("dropped_frames", active.dropped_frames)
        self._journal.record_diag(turn_id=turn.turn_id, profile_id=turn.profile_id,
                                  source=turn.capture_source, sink=turn.playback_sink, action=action, **details)

    def note_discord_frame_dropped(self) -> None:
        if (self._state == VoiceState.LISTENING and self._active is not None
                and self._active.envelope.capture_source in LIVE_SOURCES):
            self._active.dropped_frames += 1

    def _set_delivery(self, turn: TurnEnvelope, delivery: str) -> None:
        if self._journal is not None and self._journal.get_turn(turn.turn_id) is not None:
            self._journal.update_turn(turn.turn_id, delivery_state=delivery)

    def _drop_prior(self, capture: _TurnState, *, accepted=False) -> None:
        prior, capture.prior_reply = capture.prior_reply, None
        if prior is not None:
            if not accepted and not prior.finished_text:
                # Only attachments arriving during this capture are still unsent.
                del capture.pending_attachments[:len(prior.pending_attachments)]
            self._retire(prior)

    def _retire(self, active: _TurnState, *, delivery: str = "interrupted") -> None:
        self._drop_prior(active)
        self._stop_progress(active)
        if active.notice_result is not None and not active.notice_result.done():
            active.notice_result.set_result(False)
        envelope = active.envelope
        self.record_diag(envelope, delivery)
        if self._extensions:
            self._extensions.done(envelope, state=delivery)
        if self._active is active:
            self._cancel_asr_read(self._preview_task)
            if self._state in _CAPTURE_STATES or self._state == VoiceState.RECLAIMING:
                self._queue_capture_attachments(active)
            self._active = None
            self._set_state(VoiceState.IDLE)
        self._clear_hold(active)
        if active.suspended is not None:
            active.suspended.set()
            active.suspended = None
        if active.is_notice:
            self._output.stop_audio(envelope)
        else:
            self._output.stop(envelope)
        if not active.audio_stopped:
            self._cancel_speech(active)
        active.pending_transcript = None
        for task in (active.asr, active.asr_worker, active.commit_task):
            if task is not None and task is not asyncio.current_task() and not task.cancelling():
                task.cancel()
        if active.llm is not None and not active.llm.done() and active.llm is not asyncio.current_task():
            self._task(self._interrupt_llm(active, delivery))
        self._set_delivery(envelope, delivery)

    def _cancel_speech(self, active: _TurnState) -> None:
        retiring = self._task(self._retire_tts(active.envelope.playback_gen_id))
        self._retiring_tts.add(retiring)
        retiring.add_done_callback(self._retiring_tts.discard)
        if active.tts is not None and active.tts is not asyncio.current_task():
            active.tts.cancel()
        # Unblock a text producer waiting on the bounded queue.
        while not active.speech.empty():
            active.speech.get_nowait()

    async def _retire_tts(self, generation: int) -> None:
        await self._tts.cancel_and_retire(generation)

    async def wait_for_tts_retirement(self) -> None:
        """A plugin's cancellation hook may outlive its synthesis lock."""
        if self._retiring_tts:
            await asyncio.wait(tuple(self._retiring_tts))

    async def _interrupt_llm(self, active: _TurnState, delivery: str) -> None:
        task = active.llm
        assert task is not None
        try:
            await active.driver.interrupt_turn(active.envelope.turn_id)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._set_delivery(active.envelope, delivery)

    def _can_continue_thinking(self, old: _TurnState, source: CaptureSource, profile_id: str) -> bool:
        return (self._state == VoiceState.THINKING and old.can_coalesce and bool(old.transcript)
                and not old.finished_text and not old.started_speaking
                and old.envelope.profile_id == profile_id and (
                    old.envelope.capture_source in _CHANNEL_SOURCES and source in _CHANNEL_SOURCES
                    or old.envelope.capture_source == source == CaptureSource.MICROPHONE
                ))

    def _take_thinking(self, source: CaptureSource, profile_id: str) -> _ThinkingContext:
        pending = self._pending_thinking.pop(profile_id, None)
        if (source in _CHANNEL_SOURCES or source == CaptureSource.MICROPHONE) and pending and pending[0] > asyncio.get_running_loop().time():
            return pending[1]
        return _ThinkingContext()

    def _continue_thinking(self, old: _TurnState) -> _ThinkingContext:
        message = old.text_message
        fragment = (message.caption or f"用户发送了 {self._channel_label} 附件。") if message else old.transcript
        return old.thinking.append(
            old.envelope.turn_id,
            fragment,
            message.attachment_notice if message else "",
            message.attachment_paths if message else (),
            occurred=message.sent if message else old.received,
            delayed=(old.envelope.capture_source == CaptureSource.CHANNEL_VOICE
                     and old.reply_started is not None and time.monotonic() - old.reply_started >= 8),
            asr_protocol=old.asr_protocol if message is None else None,
            asr_skill=old.asr_skill if message is None else None,
        )

    def _capture(self, source: CaptureSource, preroll: bytes, *, profile_id: str) -> TurnEnvelope:
        if self._extensions and source == CaptureSource.CHANNEL_VOICE:
            self._extensions.activity(self._profiles[profile_id].channel_id, owner=True, voice=True)
        old = self._active
        interruption: _Interruption | None = None
        thinking = self._take_thinking(source, profile_id)
        attachments: list[_ChannelText] = []
        suspended_reply = None
        if old is not None:
            # A VAD commitment only warrants recording. It may still turn out
            # to be silence, a filler, or an invalid ASR tail. Keep the original
            # request alive, including any tool results, until input is accepted.
            if (self._state == VoiceState.THINKING and old.dialogue_request and old.can_coalesce
                    and not old.started_speaking and not old.control_revoked and not old.context_retired
                    and old.envelope.capture_source == source == CaptureSource.CHANNEL_VOICE
                    and old.envelope.profile_id == profile_id):
                suspended_reply = old
                old.suspended = asyncio.Event()
                if old.interaction and old.interaction.metrics is not None:
                    metrics = old.interaction.metrics
                    metrics["barge_candidates"] = metrics.get("barge_candidates", 0) + 1
                self.record_diag(old.envelope, "await_barge_asr")
            if self._can_continue_thinking(old, source, profile_id):
                thinking = self._continue_thinking(old)
                attachments = list(old.pending_attachments)
                if suspended_reply is None:
                    old.pending_attachments.clear()
                interruption = old.interruption
            elif (not old.is_notice and not old.audio_stopped and not old.context_retired
                  and old.envelope.profile_id == profile_id and self._state in _HOLDABLE):
                if self._sample_cursor is not None:
                    position = self._sample_cursor(old.envelope)
                    if position is not None:
                        old.cursor.advance(position)
                # The parser snapshot contains only speech that hasn't been registered yet.
                dialogue = old.interaction.dialogue if old.interaction else None
                tail = dialogue.pending() if hasattr(dialogue, "pending") else ""
                pending = old.parser.pending_pieces(old.releasing + tail)
                cursor = old.cursor.snapshot(pending)
                prior = old.interruption
                if self._state == VoiceState.RECLAIMING and prior is not None:
                    # The old response and the repeated core have distinct playback intervals.
                    interruption = replace(prior, reclaim_cursor=cursor, earlier_input=old.transcript)
                    if source in LIVE_SOURCES:
                        thinking = old.thinking
                        attachments, old.pending_attachments = old.pending_attachments, []
                else:
                    core = old.cursor.unheard_core(pending) if old.started_speaking else ()
                    interruption = _Interruption(cursor, core,
                                                 prior.reclaim_attempts if prior else 0)
            if suspended_reply is None:
                self._retire(old)
        active = self._allocate(source, profile_id)
        active.prior_reply = suspended_reply
        active.interruption = interruption
        active.thinking = thinking
        active.pending_attachments = attachments
        if self._get_engine_token is not None:
            active.engine_token = self._get_engine_token()
        active.asr_protocol = self.active_asr_protocol()
        active.asr_skill = self.active_asr_skill()
        self._active = active
        self._set_state(VoiceState.LISTENING)
        self._append_capture(active, preroll)
        return active.envelope

    async def begin_capture(self, source: CaptureSource, preroll: bytes = b"") -> TurnEnvelope:
        """Explicit capture claim, such as desktop PTT down or an idle channel onset."""
        if source in TEXT_SOURCES:
            raise ValueError("A text message cannot claim the voice capture floor")
        async with self._lock:
            if self._closed:
                raise RuntimeError("Session controller is closed")
            if self._selected_profile in self._session_resets:
                raise SessionResetInProgress("Session reset in progress")
            if source != CaptureSource.DESKTOP_PTT and self._state in (
                VoiceState.LISTENING, VoiceState.FINALIZING_ASR, VoiceState.RECLAIMING,
            ):
                raise RuntimeError("Use a fenced speech onset while a capture or reclaim is active")
            return self._capture(source, preroll, profile_id=self._selected_profile)

    async def record_reaction(self, discord_channel_id: str, emoji: str, target_excerpt: str = "") -> bool:
        """Silently queue a channel message reaction to attach to the next turn's prompt."""
        clean_emoji = (emoji or "").strip()
        if not clean_emoji:
            return False
        async with self._lock:
            profile = next((p for p in self._profiles.values()
                            if p.channel_id == discord_channel_id), None)
            if profile is None or profile.profile_id in self._session_resets:
                return False
            excerpt = " ".join((target_excerpt or "").split())[:100]
            bucket = self._pending_reactions.setdefault(profile.profile_id, [])
            entry = (clean_emoji, excerpt)
            if entry in bucket:
                bucket.remove(entry)
            bucket.append(entry)
            if len(bucket) > 5:
                del bucket[:-5]
            return True

    async def submit_desktop(self, text: str) -> TurnEnvelope:
        """Start a local typed turn. Always bind it to the selected desktop session."""
        async with self._lock:
            if self._closed or self._selected_profile in self._session_resets:
                raise SessionResetInProgress("会话已关闭或正在重置")
            if self._active is not None:
                self._retire(self._active)
            active = self._active = self._allocate(CaptureSource.DESKTOP_TEXT, self._selected_profile)
            active.transcript = text
            self._launch_reply(active)
            return active.envelope

    async def submit_text(self, discord_channel_id: str, text: str, *, has_attachments: bool = False,
                          attachment_paths: Sequence[str] = (),
                          message_id: str | None = None, discord_message_id: str | None = None, owner_direct=False, origin_id=None,
                          authored=None, forwarded=False,
                          initiative_reply_id: str | None = None, quoted_reply_id: str | None = None) -> TurnEnvelope | None:
        """Return the owning turn, or None when an active capture defers the message."""
        if message_id is None:
            message_id = discord_message_id
        async with self._lock:
            if self._closed:
                raise RuntimeError("Session controller is closed")
            profile = next((p for p in self._profiles.values()
                            if p.channel_id == discord_channel_id), None)
            if profile is None:
                raise ValueError("Channel is not configured for voice turns")
            if profile.profile_id in self._session_resets:
                raise SessionResetInProgress("Session reset in progress")
            legacy_notice, caption = split_discord_attachment(text)
            legacy_paths = legacy_notice.partition("查看：")[2].removesuffix("]").split(" , ")
            missing_paths = tuple(dict.fromkeys(path for path in attachment_paths if path and path not in legacy_paths))
            notice = legacy_notice
            if missing_paths:
                path_notice = f"[用户通过 {self._channel_label} 发送了本地附件，可用 read_file 查看：{' , '.join(missing_paths)}]"
                notice = "\n".join(filter(None, (notice, path_notice)))
            elif has_attachments and not notice:
                notice = f"[用户通过 {self._channel_label} 发送了附件]"
            message = _ChannelText(profile.profile_id, text, caption, notice, tuple(attachment_paths),
                                   message_id, owner_direct is True, initiative_reply_id,
                                   quoted_reply_id=quoted_reply_id, origin_id=origin_id, authored=authored,
                                   forwarded=forwarded)
            active = self._active
            if active is not None:
                turn = active.envelope
                if (self._state in _CAPTURE_STATES or active.paused) and turn.channel_id != discord_channel_id:
                    # A separate text message keeps its own identity. A delayed
                    # request may never attest a foreground window.
                    self._deferred_texts.append(replace(message, independent=not notice))
                    return None
                if self._state in _CAPTURE_STATES and notice and turn.capture_source in LIVE_SOURCES:
                    active.pending_attachments.append(message)
                    self.record_diag(turn, "attached_to_voice", eou_reason=message_id)
                    return turn
            return self._start_text(message, fresh=not notice)

    def _start_text(self, message: _ChannelText, *, fresh: bool = False) -> TurnEnvelope:
        self.interaction_seq += 1
        source = CaptureSource.CHANNEL_TEXT
        profile_id = message.profile_id
        thinking = self._take_thinking(source, profile_id)
        interruption = None
        attachments: list[_ChannelText] = []
        old = self._active
        if old is not None:
            if self._can_continue_thinking(old, source, profile_id):
                thinking = self._continue_thinking(old)
                # The interrupted request might never have reached the provider.
                # Preserve its playback evidence when a late attachment replaces it.
                interruption = old.interruption
                attachments, old.pending_attachments = old.pending_attachments, []
            elif old.envelope.profile_id == profile_id and self._state in _CAPTURE_STATES:
                thinking = old.thinking
                interruption = old.interruption
                attachments, old.pending_attachments = old.pending_attachments, []
            self._retire(old)
        active = self._active = self._allocate(source, profile_id)
        active.transcript = message.text
        active.interruption = interruption
        active.text_message = message
        if fresh:
            active.context_input = message.text
        active.thinking = thinking
        active.pending_attachments = attachments
        self._launch_reply(active)
        return active.envelope

    def _queue_capture_attachments(self, active: _TurnState) -> None:
        # Same-channel attachments are the remainder of the discarded capture.
        self._deferred_texts.extendleft(reversed(active.pending_attachments))
        active.pending_attachments.clear()

    def _start_deferred_text(self) -> None:
        if not self._closed and not self._session_resets and self._active is None and self._deferred_texts:
            message = self._deferred_texts.popleft()
            self._start_text(message, fresh=message.independent)

    def _append_capture(self, active: _TurnState, pcm: bytes) -> AppendStatus:
        received = 2 * active.committed_samples + len(active.audio)
        count = len(pcm) if self._max_pcm is None else min(len(pcm), self._max_pcm - received)
        count -= count % 2
        active.audio.extend(pcm[:count])
        if count and active.preview:
            self._drain_asr(active.preview.task, active.preview.request)
            active.preview = None
        if received + count == self._max_pcm:
            active.sealed_by_cap = True
            self.record_diag(active.envelope, "submit_asr", eou_reason="capture_limit")
            self._finalize_asr(active)
            return "sealed"
        chunk_samples = active.asr_protocol.chunk_samples() if active.asr_protocol is not None else CHUNK_SAMPLES
        if self._chunk_asr is not None and len(active.audio) // 2 > chunk_samples:
            self._start_asr_worker(active)
        return "accepted"

    def capture_sealed_by_cap(self, turn: TurnEnvelope) -> bool:
        active = self._owns(turn)
        return bool(active and active.sealed_by_cap)

    async def append_audio_status(self, turn: TurnEnvelope, pcm: bytes, *, source: CaptureSource,
                                  streaming_partial: str = "") -> AppendStatus:
        async with self._lock:
            active = self._owns(turn)
            if active is None:
                return "stale"
            if self._state != VoiceState.LISTENING or source != active.envelope.capture_source:
                return "stale"
            active.streaming_partial = streaming_partial
            return self._append_capture(active, pcm)

    async def append_audio(self, turn: TurnEnvelope, pcm: bytes, *, source: CaptureSource) -> bool:
        return await self.append_audio_status(turn, pcm, source=source) != "stale"

    async def speech_onset(self, turn: TurnEnvelope, source: CaptureSource,
                           preroll: bytes = b"") -> TurnEnvelope | None:
        """Accept an already confirmed onset or reopen a provisional ASR turn."""
        if source in TEXT_SOURCES:
            return None
        async with self._lock:
            active = self._owns(turn)
            if active is None or active.envelope.profile_id in self._session_resets:
                return None
            turn = active.envelope
            if self._state == VoiceState.FINALIZING_ASR:
                if source != turn.capture_source or active.sealed_by_cap:
                    return None
                if active.pending_transcript is not None and asyncio.get_running_loop().time() >= active.commit_after:
                    return None
                active.pending_transcript = None
                if active.preview:
                    self._drain_asr(active.preview.task, active.preview.request)
                for task in (active.asr, active.asr_worker, active.commit_task):
                    if task is not None:
                        if (task is active.asr_worker and not task.done()
                                and (active.asr_request.waking or self._preview_asr and self._preview_asr())
                                and (self._preview_task is None or self._preview_task.done())):
                            self._drain_asr(task, active.asr_request)
                            continue
                        self._cancel_asr_read(task)
                reopened = self._allocate(source, turn.profile_id, prior=active)
                reopened.interruption = active.interruption
                reopened.audio = active.audio
                reopened.committed_samples = active.committed_samples
                reopened.prefix_segments = list(active.prefix_segments)
                reopened.streaming_partial = active.streaming_partial
                reopened.thinking = active.thinking
                reopened.prior_reply = active.prior_reply
                reopened.can_coalesce = active.can_coalesce
                reopened.pending_attachments = active.pending_attachments
                reopened.engine_token = active.engine_token
                reopened.asr_protocol = active.asr_protocol
                reopened.asr_skill = active.asr_skill
                reopened.dropped_frames = active.dropped_frames
                self._active = reopened
                self._set_state(VoiceState.LISTENING)
                self._append_capture(reopened, preroll)
                return reopened.envelope
            if self._state in _HOLDABLE:
                return self._commit_barge_in(active, source, preroll)
            return None

    def is_held(self, turn: TurnEnvelope) -> bool:
        return bool((active := self._owns(turn)) and active.paused)

    def ends_with_question(self, turn: TurnEnvelope) -> bool:
        active = self._owns(turn)
        return bool(active and active.finished_audio and active.cursor.ends_with_question())

    async def hold_turn(self, turn: TurnEnvelope) -> bool:
        async with self._lock:
            active = self._owns(turn)
            if active is None or active.paused or self._state not in _HOLDABLE:
                return False
            active.paused = True
            active.unpaused.clear()
            active.hold_watchdog = self._task(self._watch_hold(active.envelope))
            self._output.pause(active.envelope)
            return True

    async def _watch_hold(self, turn: TurnEnvelope) -> None:
        await asyncio.sleep(HOLD_WATCHDOG_S)
        await self.release_hold(turn)

    def _clear_hold(self, active: _TurnState) -> None:
        task, active.hold_watchdog = active.hold_watchdog, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        active.paused = False
        active.unpaused.set()

    def _release_hold(self, active: _TurnState) -> bool:
        if not active.paused:
            return False
        self._clear_hold(active)
        if not active.audio_stopped:
            self._output.resume(active.envelope)
        if active.drained or (active.finished_text and active.tts is None):
            self._playback_drained(active)
        return True

    async def release_hold(self, turn: TurnEnvelope) -> bool:
        async with self._lock:
            active = self._owns(turn)
            return active is not None and self._release_hold(active)

    def _commit_barge_in(self, active: _TurnState, source: CaptureSource, pcm: bytes) -> TurnEnvelope | None:
        turn = active.envelope
        if turn.profile_id in self._session_resets:
            return None
        if (self._state != VoiceState.RECLAIMING and active.finished_text
                and (active.drained or active.tts is None)):
            self._finish(active)
        return self._capture(source, pcm, profile_id=turn.profile_id)

    async def commit_barge_in(self, turn: TurnEnvelope | None, source: CaptureSource,
                              pcm: bytes) -> TurnEnvelope | None:
        async with self._lock:
            if self._closed or source in TEXT_SOURCES:
                return None
            if turn is None:
                if self._state == VoiceState.IDLE and self._selected_profile not in self._session_resets:
                    return self._capture(source, pcm, profile_id=self._selected_profile)
            elif self._state in _HOLDABLE and (active := self._owns(turn)) is not None:
                return self._commit_barge_in(active, source, pcm)
            return None

    async def expedite_commit(self, turn: TurnEnvelope, *, mute_commit: bool = False) -> bool:
        async with self._lock:
            active = self._owns(turn)
            if active is None or self._state != VoiceState.FINALIZING_ASR:
                return False
            active.mute_commit |= mute_commit
            active.commit_after = 0.0
            if active.pending_transcript is not None:
                self._accept_pending(active)
            return True

    async def end_utterance(self, turn: TurnEnvelope, *, semantic_eou: bool, commit_delay_ms: float = 0.0,
                            streaming_partial: str = "", mute_commit: bool = False, capture_limit: bool = False,
                            silence_ms: float | None = None, eou_reason: str = "") -> bool:
        async with self._lock:
            active = self._owns(turn)
            if not semantic_eou or active is None or self._state != VoiceState.LISTENING or not active.audio:
                return False
            active.streaming_partial = streaming_partial
            active.mute_commit = mute_commit
            active.silence_ms = silence_ms
            active.eou_reason = eou_reason
            if capture_limit and turn.capture_source == CaptureSource.DESKTOP_PTT:
                active.sealed_by_cap = True
            self._finalize_asr(active, commit_delay_ms)
            return True

    def capture_has_chunks(self, turn: TurnEnvelope) -> bool:
        active = self._owns(turn)
        return bool(active and (active.committed_samples or active.asr_worker is not None))

    async def discard_capture(self, turn: TurnEnvelope, reason: str, **details) -> bool:
        async with self._lock:
            active = self._owns(turn)
            if active is None or self._state != VoiceState.LISTENING or self.capture_has_chunks(turn):
                return False
            self._discard_capture(active, reason, **details)
            return True

    def _discard_capture(self, active: _TurnState, reason: str, **details) -> None:
        if active.preview:
            self._drain_asr(active.preview.task, active.preview.request)
            active.preview = None
        self.record_diag(active.envelope, "discard_capture", eou_reason=reason, **details)
        prior, active.prior_reply = active.prior_reply, None
        if prior is not None:
            if not prior.finished_text:
                del active.pending_attachments[:len(prior.pending_attachments)]
            self._queue_capture_attachments(active)
            self._active = prior
            self._set_state(VoiceState.THINKING)
            prior.suspended.set()
            prior.suspended = None
            self.record_diag(prior.envelope, "resume_reply", eou_reason=reason)
            if prior.interaction and prior.interaction.metrics is not None:
                metrics = prior.interaction.metrics
                metrics["barge_resumed"] = metrics.get("barge_resumed", 0) + 1
                metrics["last_discard"] = reason if reason in {
                    "asr_error", "empty_final_asr", "hallucination", "filler_only",
                    "too_short", "no_partial_after_flush",
                } else "discarded"
            if prior.audio_stopped and prior.finished_text:
                # The stopped TTS will never send a drain event. Only now,
                # after ASR discarded the candidate, can this reply finish.
                self._complete(prior)
                return
            self._release_hold(prior)
            if prior.progress:
                self._show_progress(prior, prior.progress)
            return
        if active.thinking.fragments:
            expires = asyncio.get_running_loop().time() + THINKING_CONTEXT_TTL_S
            self._pending_thinking[active.envelope.profile_id] = (expires, active.thinking)
        self._queue_capture_attachments(active)
        self._active = None
        self._set_state(VoiceState.IDLE)
        self._start_deferred_text()

    @staticmethod
    def _cancel_asr_read(task: asyncio.Task | None) -> None:
        # Stop can beat the drain deadline. Never cancel a second time while
        # the adapter is waiting for native inference or closing a child.
        if task and not task.done() and not task.cancelling():
            task.cancel()

    def _drain_asr(self, task: asyncio.Task | None, request: ASRRequest) -> None:
        request.obsolete = True
        if task and not task.done():
            self._preview_task = task
            # The next utterance needs the same weights. The bank checks
            # obsolescence before inference, so only bound an actual read.
            if request.waking:
                return
            deadline = asyncio.get_running_loop().call_later(ASR_DRAIN_LIMIT_S, self._cancel_asr_read, task)
            task.add_done_callback(lambda _: deadline.cancel())

    def can_preview_tail(self, turn: TurnEnvelope) -> bool:
        active = self._owns(turn)
        return bool(active and self._state == VoiceState.LISTENING and turn.capture_source in LIVE_SOURCES
                    and active.audio and not active.asr_worker and not active.preview
                    and (self._preview_task is None or self._preview_task.done())
                    and self._chunk_asr is not None and self._preview_asr and self._preview_asr())

    async def preview_tail(self, turn: TurnEnvelope) -> None:
        """Overlap local inference with silence. Leave capture and all side effects alone."""
        async with self._lock:
            if not self.can_preview_tail(turn):
                return
            active = self._active
            # The buffer begins after the released prefix. Only the snapshot
            # bounds (and the duration cap) use absolute sample positions.
            start = active.committed_samples
            end = start + len(active.audio) // 2
            preview = active.preview = _TailPreview(start, end)
            pcm = bytes(active.audio)
            hint = build_context_hint(active.prefix_segments, protocol=active.asr_protocol)

            async def decode():
                try:
                    self._check_asr_engine(active)
                    preview.segments = await preview.request.decode(self._chunk_asr, pcm, hint, active.engine_token)
                    preview.finished = time.monotonic()
                except Exception:
                    # No input has been committed. Retry through the regular
                    # final path, including its engine check and error handling.
                    pass

            self._preview_task = preview.task = self._task(decode())

    def _finalize_asr(self, active: _TurnState, commit_delay_ms: float = 0.0) -> None:
        active.asr_start = time.monotonic()
        self._set_state(VoiceState.FINALIZING_ASR)
        if (active.envelope.capture_source in LIVE_SOURCES and not active.sealed_by_cap
                and isfinite(commit_delay_ms) and commit_delay_ms > 0):
            active.commit_after = asyncio.get_running_loop().time() + commit_delay_ms / 1000
        if self._chunk_asr is not None:
            self._start_asr_worker(active)
        else:
            active.asr = self._task(self._decode(active.envelope, bytes(active.audio)))

    def _start_asr_worker(self, active: _TurnState) -> None:
        if active.asr_worker is None or active.asr_worker.done():
            active.asr_worker = self._task(self._decode_chunks(active))

    def _check_asr_engine(self, active: _TurnState) -> None:
        if self._get_engine_token is not None and self._get_engine_token() != active.engine_token:
            raise RuntimeError("转录期间 ASR 引擎已切换")

    async def _decode_chunks(self, active: _TurnState) -> None:
        turn = active.envelope
        include_cues = turn.capture_source in LIVE_SOURCES
        assert self._chunk_asr is not None
        try:
            while True:
                async with self._lock:
                    if self._owns(turn) is not active:
                        return
                    committed = active.committed_samples
                    total = len(active.audio) // 2
                    finalizing = self._state == VoiceState.FINALIZING_ASR
                    chunk_samples = (
                        active.asr_protocol.chunk_samples()
                        if active.asr_protocol is not None
                        else CHUNK_SAMPLES
                    )
                    if not finalizing and total <= chunk_samples:
                        active.asr_worker = None
                        return
                    self._check_asr_engine(active)
                    end = pick_chunk_end_samples(active.audio, sample_width=2, max_samples=chunk_samples)
                    # A provisional final tail may need to be decoded again with
                    # resumed speech. Full prefix chunks alone survive reopen.
                    tail = finalizing and end == total
                    preview = active.preview if tail else None
                    if preview and (preview.start != committed or preview.end != committed + end):
                        preview = None
                    pending = preview.task if preview and preview.task and not preview.task.done() else None
                    if not pending and (not preview or preview.segments is None):
                        pcm = bytes(memoryview(active.audio)[:end * 2])
                        hint = build_context_hint(active.prefix_segments, protocol=active.asr_protocol)
                if pending:
                    # The buffer may belong to a reopened turn by the time the
                    # preview finishes. Recheck ownership before any fallback.
                    await asyncio.shield(pending)
                    continue
                if preview and preview.segments is not None:
                    segments = preview.segments
                    active.preview_used = True
                    active.asr_final_ms = round((preview.finished - preview.started) * 1000)
                else:
                    segments = (await active.asr_request.decode(self._chunk_asr, pcm, hint, active.engine_token)
                                if pcm else [])
                async with self._lock:
                    if (self._owns(turn) is not active or active.committed_samples != committed
                            or self._state not in (VoiceState.LISTENING, VoiceState.FINALIZING_ASR)):
                        return
                    self._check_asr_engine(active)
                    if tail:
                        complete = active.prefix_segments + segments
                        transcript = format_segments(complete, include_cues=include_cues, protocol=active.asr_protocol)
                        active.speech_text = format_segments(complete, include_cues=False) if include_cues else transcript
                        if include_cues:
                            active.voice_segments = tuple(complete)
                            active.context_input = active.speech_text
                        self._stage_transcript(active, transcript)
                        return
                    # Reopened turns share the buffer. Only the current owner
                    # may release a prefix, and only after a successful decode.
                    active.prefix_segments.extend(segments)
                    del active.audio[:end * 2]
                    active.committed_samples += end
        except Exception as exc:
            async with self._lock:
                if self._owns(turn) is not active:
                    return
                partial = format_segments(active.prefix_segments + getattr(exc, "partial_segments", []),
                                          include_cues=False)
            await self._asr_error(turn, exc, partial)

    async def _asr_error(self, turn, exc, partial="") -> None:
        message = f"转录失败，请重试。{exc}"
        if partial:
            message += f"\n\n{PARTIAL_TRANSCRIPT_NOTICE}\n{partial}"
        await self.handle_event(StreamEvent.for_turn(turn, EventKind.ERROR, text=message))

    async def _decode(self, turn: TurnEnvelope, audio: bytes) -> None:
        try:
            assert self._asr is not None
            transcript = await self._asr(audio)
            await self.handle_event(StreamEvent.for_turn(turn, EventKind.ASR_RESULT, text=transcript))
        except Exception as exc:
            await self._asr_error(turn, exc)

    def _stage_transcript(self, active: _TurnState, transcript: str) -> None:
        if active.pending_transcript is not None:
            return
        active.asr_ready = time.monotonic()
        if active.asr_start is not None and active.asr_final_ms is None:
            active.asr_final_ms = round((active.asr_ready - active.asr_start) * 1000)
        active.preview = None
        if active.envelope.capture_source in LIVE_SOURCES:
            plain = active.speech_text if active.speech_text is not None else transcript
            if not plain.strip():
                self._discard_capture(active, "empty_final_asr")
                return
            if is_hallucination(plain, streaming_partial=active.streaming_partial):
                self._discard_capture(active, "hallucination")
                return
        elif not transcript.strip():
            raise ValueError("empty transcript")
        if asyncio.get_running_loop().time() >= active.commit_after:
            self._accept_transcript(active, transcript)
        else:
            active.pending_transcript = transcript
            active.commit_task = self._task(self._commit_transcript(active))

    async def _commit_transcript(self, active: _TurnState) -> None:
        clock = asyncio.get_running_loop().time
        while (remaining := active.commit_after - clock()) > 0:
            await asyncio.sleep(remaining)
        async with self._lock:
            if (self._active is active and self._state == VoiceState.FINALIZING_ASR
                    and active.pending_transcript is not None):
                self._accept_pending(active)

    def _accept_pending(self, active: _TurnState) -> None:
        transcript, active.pending_transcript = active.pending_transcript, None
        task, active.commit_task = active.commit_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        # A switch can also happen after inference, during the continuation grace.
        try:
            self._check_asr_engine(active)
        except RuntimeError as exc:
            self._turn_error(active, f"转录失败，请重试。{exc}")
            return
        self._accept_transcript(active, transcript)

    def _accept_transcript(self, active: _TurnState, transcript: str) -> None:
        if active.sealed_by_cap and active.envelope.capture_source == CaptureSource.DESKTOP_PTT:
            # No voice commands, model turns or publication for a desktop timeout.
            self._output.hold_desktop_transcript(active.envelope, transcript)
            self._complete(active)
            return
        # Wait out the continuation window: more speech or a mute gesture can still arrive.
        plain_check = active.speech_text if active.speech_text is not None else transcript
        if (active.envelope.capture_source in LIVE_SOURCES
                and not active.mute_commit and is_filler_only(plain_check)):
            self._discard_capture(active, "filler_only")
            return
        self._drop_prior(active, accepted=True)
        active.accepted_at = time.monotonic()
        self.interaction_seq += 1
        active.transcript = transcript
        active.audio.clear()
        active.prefix_segments.clear()
        legacy = ""
        if active.speech_text is None:
            legacy, active.speech_text = legacy_cues(transcript)
        clean_text = active.speech_text
        if active.envelope.capture_source in LIVE_SOURCES:
            active.context_input = clean_text
        if clean_text and hasattr(self._output, "publish_user_text"):
            self._output.publish_user_text(active.envelope, clean_text)
        command = clean_text.strip(" 。！？!?\t\r\n")
        targets = self._command_targets(active.envelope.profile_id) if self._command_targets else ()
        if (self._voice_control is not None and (spoken := parse_voice_command(
                clean_text, aliases=self.aliases, targets=targets)) is not None
                and not (self._extensions and self._extensions.defer_command(active.envelope, spoken))):
            if spoken.remainder:
                active.speech_text = spoken.remainder
                tagged = (tagged_remainder(active.voice_segments, spoken.remainder, protocol=active.asr_protocol)
                          if active.voice_segments else legacy + spoken.remainder)
                spoken = replace(spoken, remainder=tagged)
            else:
                # A pure command is never a thinking fragment of the next utterance.
                self._queue_capture_attachments(active)
                active.can_coalesce = False
            self._launch_reply(active, voice_command=spoken)
            return
        if self._voice_command is not None:
            spoken_ack = self._voice_command(active.envelope, command)
            if spoken_ack is not None:
                self._queue_capture_attachments(active)
                self._speak_ack(active, spoken_ack)
                return
        profile = _PROFILE_COMMANDS.get(command)
        if profile in self._profiles:
            self._switch_profile(profile)
            self._queue_capture_attachments(active)
            self._output.publish_text(active.envelope, command + "。", final=True)
            self._complete(active)
            return
        chain = active.interruption
        if (chain is not None and chain.core_pieces and chain.reclaim_attempts == 0
                and active.envelope.playback_sink != PlaybackSink.NONE and self._speech_available()):
            chain.reclaim_attempts = 1
            self._set_state(VoiceState.RECLAIMING)
            active.speech = asyncio.Queue(maxsize=len(chain.core_pieces) + 1)
            for piece in chain.core_pieces:
                piece = active.cursor.register(replace(piece, index=-1, start_byte=None, end_byte=None))
                active.speech.put_nowait(piece)
            active.speech.put_nowait(None)
            active.tts = self._task(self._synthesize(active))
        else:
            self._launch_reply(active)

    def _speak_ack(self, active: _TurnState, spoken_ack: str) -> None:
        """Answer with a short locally generated confirmation instead of an LLM turn."""
        self._output.publish_text(active.envelope, spoken_ack, final=True)
        if (active.audio_stopped or active.envelope.playback_sink == PlaybackSink.NONE
                or not self._speech_available()):
            self._complete(active)
            return
        self._speak_local(active, SpeechPiece(spoken_ack, direction=self.active_tts_protocol().default_direction))

    def _speak_local(self, active: _TurnState, piece: SpeechPiece) -> None:
        active.finished_text = True
        self._set_state(VoiceState.SPEAKING)
        active.speech.put_nowait(active.cursor.register(piece))
        active.speech.put_nowait(None)
        active.tts = self._task(self._synthesize(active))

    async def speak_notice(self, text: str, direction: str, *, current=None, result=None) -> TurnEnvelope | None:
        async with self._lock:
            profile_id = self._selected_profile
            if (self.notice_idle_key is None or (current is not None and not current())
                    or not self._speech_available()
                    or self._resolve_text_sink(self._profiles[profile_id]) != PlaybackSink.CHANNEL):
                return None
            active = self._active = self._allocate(CaptureSource.CHANNEL_TEXT, profile_id, sink=PlaybackSink.CHANNEL)
            active.is_notice = True
            active.notice_result = result
            active.can_coalesce = False
            # Pass notice direction only when the active TTS protocol supports directions.
            protocol = self.active_tts_protocol()
            notice_direction = direction if protocol.direction_mode != "none" else None
            self._speak_local(active, SpeechPiece(text, direction=notice_direction))
            return active.envelope

    def _launch_reply(self, active: _TurnState, *, voice_command: VoiceCommand | None = None) -> None:
        self._set_state(VoiceState.THINKING)
        active.dialogue_request = voice_command is None
        if (active.dialogue_request and active.envelope.capture_source in _CHANNEL_SOURCES
                and hasattr(self._output, "publish_progress")):
            active.progress_task = self._task(self._slow_reply(active))
        active.reply_started = time.monotonic()
        fragments = active.thinking.fragments
        if fragments:
            source_ids = ", ".join(turn_id[:8] for turn_id, _ in fragments[-10:])
            self.record_diag(active.envelope, "coalesced_thinking",
                             eou_reason=f"count={len(fragments)}; source_turns={source_ids}")
        active.llm = self._task(self._reply(active) if voice_command is None
                                else self._voice_control_reply(active, voice_command))

    async def _slow_reply(self, active):
        await asyncio.sleep(REPLY_NOTICE_S)
        if not active.progress:
            self._show_progress(active, "waiting")

    def _show_progress(self, active, stage):
        if active.progress_task is None or active.finished_text or active.started_speaking:
            return
        active.progress = stage
        if self._active is active:
            self._output.publish_progress(active.envelope, stage)

    def _stop_progress(self, active):
        if active.progress_task is not None:
            active.progress_task.cancel()
            active.progress_task = None

    async def _voice_control_reply(self, active: _TurnState, command: VoiceCommand) -> None:
        """Apply a spoken settings change first, then answer the rest with the new configuration."""
        assert self._voice_control is not None
        result, failure = VoiceControlResult(), ""
        remainder = active.speech_text if command.remainder else ""
        try:
            result = await self._voice_control(active.envelope, command)
        except Exception as error:
            failure = str(error) or type(error).__name__
        async with self._lock:
            if self._active is not active or self._state != VoiceState.THINKING:
                return
            self.record_diag(active.envelope, "voice_control",
                             eou_reason=("failed: " + failure if failure else ",".join(sorted(command.settings_patch)))[:200])
            reset = command.settings_patch.get("new_session") is True
            if failure and (reset or not command.remainder):
                self._fail(active, f"语音指令执行失败：{failure}")
                return
            pid = result.profile_id
            if pid in self._profiles and pid != active.envelope.profile_id:
                # Only the explicit remainder belongs to the destination. Keep pending
                # uploads on their original channel, including paths and captions.
                self._queue_capture_attachments(active)
                active.thinking = _ThinkingContext()
                active.interruption = None
                active.speech_text = ""
                active.envelope = replace(active.envelope, profile_id=pid,
                                          discord_channel_id=self._profiles[pid].channel_id)
            # The driver was bound when capture began; rebind to the freshly applied provider.
            active.driver = self._driver_for_profile(active.envelope.profile_id)
            if reset or result.reset_context:
                # A successful new session or provider switch takes no private
                # context from the previous conversation, even on a pure command.
                if not active.context_retired:
                    self._clear_session_history(active.envelope.profile_id)
                active.context_retired = False
                active.can_coalesce = False
                active.context_input = ""
                active.speech_text = ""
                active.interruption = None
                active.thinking = _ThinkingContext()
                active.pending_attachments.clear()
            if not command.remainder:
                self._speak_ack(active, result.spoken_ack or "好的。")
                return
            active.transcript = command.remainder
            active.context_input = active.speech_text = remainder
        await self._reply(active, control_remainder=True)

    async def _reply(self, active: _TurnState, *, control_remainder=False) -> None:
        await active.wait_for_input()
        if self._active is not active:
            return
        turn = active.envelope
        message = active.text_message
        current = message.caption if message and message.attachment_notice else active.transcript
        attachment_blocks = list(active.thinking.attachment_notices)
        attachment_blocks.extend(
            "\n".join(filter(None, (attachment.attachment_notice, attachment.caption)))
            for attachment in active.pending_attachments
        )
        if message and message.attachment_notice:
            attachment_blocks.append(message.attachment_notice)
        if attachment_blocks:
            current = "\n\n".join((*dict.fromkeys(attachment_blocks), current)).strip()
        chain = active.interruption
        prompt = current if attachment_blocks else None
        if chain is not None:
            prompt = build_barge_in_prompt(
                chain.cursor, current, reclaim=chain.reclaim_cursor, earlier_input=chain.earlier_input,
            )
        fragments = active.thinking.fragments
        if fragments:
            earlier_input = "\n".join(f"- {fragment}" + ("\n（此后等待较久，尚未收到答复）"
                                      if key in active.thinking.delayed else "") for key, fragment in fragments)
            guidance = ("用户等待回复后再次开口。区分先后问题，若只是催问，直接接着回答之前的问题；"
                        "若有更正或取消，以最新意图为准。" if active.thinking.delayed else
                        "用户在你尚未回复前连续补充了以下更早片段。请结合下面最新发言理解。")
            note = (
                f"[内部上下文：{guidance}"
                "其中部分内容可能已写入当前会话历史，也可能因中断未写入。"
                "不要当作重复说了两遍，不要向用户复述分段、合并或内部提示。\n"
                f"{earlier_input}\n]"
            )
            prompt = f"{note}\n\n{prompt or current}"
        reactions = self._pending_reactions.pop(turn.profile_id, [])
        if reactions:
            lines = [
                f"- 对你刚才的「{excerpt}」点了 {emoji}" if excerpt else f"- 对你刚才的消息点了 {emoji}"
                for emoji, excerpt in reactions
            ]
            note = (
                f"[{self._channel_label} 互动提示：在上一轮到这一轮之间，用户在文字频道给你的消息点了反应：\n"
                + "\n".join(lines)
                + "\n（自然知道即可，不必生硬复述）]"
            )
            prompt = f"{note}\n\n{prompt or active.transcript}"
        effective_asr_proto = active.asr_protocol or active.thinking.asr_protocol
        effective_asr_skill = active.asr_skill if active.asr_protocol is not None else active.thinking.asr_skill
        has_asr_input = (
            (turn.capture_source in LIVE_SOURCES or active.thinking.asr_protocol is not None)
            and effective_asr_proto is not None
        )
        if has_asr_input and not self._extensions:
            session_key = self._asr_session_key(turn, active.driver)
            if pending_asr := self._asr_tracker.pending(
                session_key, effective_asr_proto, effective_asr_skill, tool_available=False,
            ):
                asr_note, active.pending_asr_ticket = pending_asr
                prompt = f"{asr_note}\n\n{prompt or current}"
        speech_delivery = (not active.audio_stopped and turn.playback_sink != PlaybackSink.NONE
                           and self._speech_available())
        if speech_delivery and not self._extensions:
            if delivery := inline_guidance(self.active_tts_protocol(), self.active_tts_skill()):
                prompt = f"{delivery}\n\n{prompt or current}"
        if self._turn_context is not None:
            try:
                if context := self._turn_context(turn, active.transcript):
                    prompt = f"{context}\n\n{prompt or current}"
            except Exception:
                LOGGER.exception("Could not load turn context")
        try:
            if (self._extra_context and active.context_input and not attachment_blocks and not fragments
                    and not (message and message.independent)):
                context = await self._extra_context(turn, active.context_input)
                await active.wait_for_input()
                if self._active is not active:
                    return
                if context:
                    prompt = f"{context}\n\n{prompt or current}"
            if active.context_retired or turn.profile_id in self._session_resets:
                await self.stop(turn_id=turn.turn_id, gen_id=turn.playback_gen_id)
                return
            options = {}
            if self._extensions:
                from .extension_host import Incoming
                attached = [obj for obj in (*active.pending_attachments, message)
                            if obj and obj.profile_id == turn.profile_id]
                paths = [p for _, group in active.thinking.uploads for p in group]
                paths.extend(p for obj in attached for p in obj.attachment_paths)
                times = [("较早片段", at) for _, at in active.thinking.times]
                times.extend(("附带消息", m.sent) for m in active.pending_attachments)
                incoming = Incoming(
                    asr_final_ms=active.asr_final_ms, dropped_frames=active.dropped_frames,
                    text=(message.caption if message.authored is None else message.authored) if message
                         else active.speech_text or active.transcript,
                    paths=tuple(dict.fromkeys(paths)), times=tuple(times),
                    forwarded=bool(message and message.forwarded),
                    occurred=message.sent if message else active.received,
                    message_id=message.message_id if message else None,
                    reply_id=message.quoted_reply_id if message else None,
                    attachment=bool(attachment_blocks), coalesced=bool(fragments),
                    direct=not (fragments or control_remainder) and (
                        (message.owner_direct and not message.independent and not attachment_blocks
                         and not message.quoted_reply_id) if message
                        else turn.capture_source == CaptureSource.CHANNEL_VOICE and self.can_control(turn)),
                )
                extension = await self._extensions.before(turn, incoming)
                if extension.metrics is not None and active.asr_start is not None:
                    self._record_input_timing(active, extension)
                await active.wait_for_input()
                if self._active is not active:
                    return
                if extension.answer is not None:
                    async with self._producer_lock():
                        if self._active is active:
                            self._speak_ack(active, extension.answer)
                    return
                if has_asr_input:
                    has_recall = any(t["name"] == "recall_context" for t in extension.tools)
                    session_key = self._asr_session_key(turn, active.driver, extension)
                    if pending_asr := self._asr_tracker.pending(
                        session_key, effective_asr_proto, effective_asr_skill, tool_available=has_recall,
                    ):
                        asr_note, active.pending_asr_ticket = pending_asr
                        prompt = f"{asr_note}\n\n{prompt or current}"
                if speech_delivery and not extension.tts_guided:
                    if delivery := inline_guidance(self.active_tts_protocol(), self.active_tts_skill()):
                        prompt = f"{delivery}\n\n{prompt or current}"
                prompt = extension.prompt(prompt or current)
                options["interaction"] = extension
                active.interaction = extension
                extension.wait_for_input = active.wait_for_input
                extension.progress = lambda stage: self._show_progress(active, stage)
                extension.mark("agent_start_ms")
            report = []
            released = False
            engine = getattr(active.driver, "engine", active.driver)
            if hasattr(engine, "on_compacted"):
                engine.on_compacted = self.reset_asr_context
            chat_session = (
                extension.session_key
                if self._extensions and extension.session_key
                else turn.profile_id
            )
            announcing = (
                active.pending_asr_ticket is not None
                and callable(getattr(engine, "begin_asr_announcement", None))
                and callable(getattr(engine, "end_asr_announcement", None))
            )
            if announcing:
                engine.begin_asr_announcement(turn.turn_id)
            try:
                async with aclosing(active.driver.stream_turn(turn, active.transcript, prompt=prompt, **options)) as stream:
                    async for delta in stream:
                        await active.wait_for_input()
                        if self._active is not active:
                            return
                        if delta and turn.playback_sink == PlaybackSink.CHANNEL:
                            active.observe_text(delta)
                        if self._extensions:
                            if delta:
                                extension.mark("agent_first_text_ms")
                            if extension.answer is not None or extension.settle:
                                if extension.settle and extension.include_reply:
                                    report.append(delta)
                                continue
                            if extension.dialogue:
                                delta = extension.dialogue.feed(delta)
                                if not delta:
                                    continue
                            if delta:
                                extension.responding = True
                                delta, extension.opening = extension.opening + delta, ""
                        if delta:
                            released = True
                        await self._release_delta(active, delta)
            finally:
                if announcing:
                    engine.end_asr_announcement(turn.turn_id)
            await active.wait_for_input()
            if self._active is not active:
                return
            if active.pending_asr_ticket is not None:
                ticket, active.pending_asr_ticket = active.pending_asr_ticket, None
                if self._asr_tracker.commit(ticket) and callable(getattr(engine, "set_asr_context", None)):
                    engine.set_asr_context(turn.profile_id, chat_session, ticket.steady_guidance)
            if self._extensions:
                extension.mark("agent_done_ms")
                if extension.dialogue and extension.answer is None and not extension.settle:
                    if tail := extension.dialogue.finish():
                        tail, extension.opening = extension.opening + tail, ""
                        released = True
                        await self._release_delta(active, tail)
                async with self._producer_lock():
                    if self._active is not active:
                        return
                    if extension.settle:
                        extension.validate()
                        extension.answer = extension.settle()
                    # A compound request can have both a local receipt and a model
                    # report. Filter the report and use the normal display/TTS parser.
                    if extension.settle and extension.include_reply and report and extension.dialogue:
                        dialogue = extension.dialogue
                        body = dialogue.feed("".join(report)) + dialogue.finish()
                        combined = (extension.answer + "\n\n" + body).strip()
                    elif extension.answer is not None or extension.opening:
                        self._speak_ack(active, extension.answer or extension.opening)
                        return
                    elif not released and extension.fallback_answer:
                        self._speak_ack(active, extension.fallback_answer)
                        return
                    else:
                        combined = ""
                if combined:
                    await self._release_delta(active, combined)
            await self.handle_event(StreamEvent.for_turn(turn, EventKind.LLM_DONE))
        except Exception as error:
            await active.wait_for_input()
            message = str(error)
            await self.handle_event(StreamEvent.for_turn(turn, EventKind.ERROR, text=message))

    def _record_input_timing(self, active: _TurnState, interaction) -> None:
        """Record durations only. Do not add overlapping model time to the silence window."""
        metrics = interaction.metrics
        if active.asr_protocol:
            metrics["asr_engine"] = active.asr_protocol.engine
        if active.envelope.playback_sink != PlaybackSink.NONE:
            metrics["tts_engine"] = self.active_tts_protocol().engine
        if active.asr_ready is None or active.accepted_at is None:
            return
        metrics["asr_wait_ms"] = round((active.asr_ready - active.asr_start) * 1000)
        metrics["asr_preview_used"] = active.preview_used
        metrics["continuation_wait_ms"] = round((active.accepted_at - active.asr_ready) * 1000)
        if active.silence_ms is not None:
            metrics["eou_reason"] = active.eou_reason
            metrics["endpoint_ms"] = round(active.silence_ms)
            metrics["voice_to_input_ms"] = round(active.silence_ms + (interaction.started - active.asr_start) * 1000)

    async def _release_delta(self, active: _TurnState, delta: str) -> None:
        # Until parser/cursor registration under the lock, a barge-in snapshot
        # must still see the exact prefix just removed from the review buffer.
        active.releasing = delta
        await self.handle_event(StreamEvent.for_turn(active.envelope, EventKind.LLM_DELTA, text=delta))

    @asynccontextmanager
    async def _producer_lock(self):
        """Recheck suspension after acquiring the lock. Never wait for ASR under it."""
        task = asyncio.current_task()
        while True:
            async with self._lock:
                prior = self._active.prior_reply if self._active else None
                if prior is None or task not in (prior.tts, prior.llm):
                    yield
                    return
            await prior.wait_for_input()

    async def _synthesize(self, active: _TurnState) -> None:
        turn = active.envelope

        exhausted = False

        async def rest() -> AsyncIterator[SpeechPiece]:
            nonlocal exhausted
            while (piece := await active.speech.get()) is not None:
                yield piece
            exhausted = True

        try:
            first = await active.speech.get()
            if first is None:
                return
            if active.interaction:
                active.interaction.mark("tts_start_ms")
            async with aclosing(self._tts.stream_turn(
                turn, first, rest(), direction=first.direction,
            )) as stream:
                async for event in stream:
                    if active.audio_stopped:
                        return
                    await active.wait_for_input()
                    if event.kind == EventKind.TTS_DONE and not exhausted:
                        raise RuntimeError("合成流未读完剩余文本就结束了")
                    if event.kind == EventKind.ERROR and await self.stop_channel_audio(turn, "tts_error"):
                        return
                    if not await self.handle_event(event):
                        break
            if self._owns(turn) is active and not active.finished_audio and not active.audio_stopped:
                raise RuntimeError("合成流提前结束，未收到完成标记")
        except Exception as error:
            if active.audio_stopped:
                return
            await active.wait_for_input()
            if not await self.stop_channel_audio(turn, "tts_error"):
                await self.handle_event(StreamEvent.for_turn(turn, EventKind.ERROR, text=str(error)))

    def _publish(self, active: _TurnState, parsed: ParsedDelta, *,
                 final: bool) -> list[SpeechPiece | None]:
        turn = active.envelope
        if parsed.visible or final:
            self._output.publish_text(turn, parsed.visible, final=final)
            self._set_delivery(turn, "streaming")
        if (turn.playback_sink == PlaybackSink.NONE or active.audio_stopped or active.finished_audio
                or (active.tts is None and not self._speech_available())):
            return []
        pieces: list[SpeechPiece | None] = [active.cursor.register(piece) for piece in parsed.pieces]
        if pieces and active.tts is None:
            active.tts = self._task(self._synthesize(active))
        if final and active.tts is not None:
            pieces.append(None)
        return pieces

    async def _llm_event(self, event: StreamEvent) -> bool:
        # Preserve producer ordering while a bounded synthesis queue applies backpressure.
        async with self._llm_events:
            async with self._producer_lock():
                active = self._owned(event.turn_id, event.playback_gen_id)
                if active is None or active.finished_text or self._state not in {
                    VoiceState.THINKING, VoiceState.SPEAKING,
                }:
                    return False
                final = active.finished_text = event.kind == EventKind.LLM_DONE
                if active.llm is asyncio.current_task():
                    active.releasing = ""
                streaming = self._flush_opening and active.envelope.playback_sink == PlaybackSink.CHANNEL
                dialogue = active.interaction.dialogue if active.interaction else None
                parsed = active.parser.finish() if final else active.parser.feed(
                    event.text, flush_opening=self._flush_opening and active.tts is None,
                    stream_target=active.clause_target() if streaming else 0,
                    reviewed=dialogue is not None, clause_end=getattr(dialogue, "clause_end", ""))
                if final and active.parser.settings_patch and self._on_settings_patch is not None:
                    patch = dict(active.parser.settings_patch)
                    if self._settings_patch_accepts_provider:
                        self._on_settings_patch(active.envelope, patch, getattr(active.driver, "provider", None))
                    else:
                        self._on_settings_patch(active.envelope, patch)
                pieces = self._publish(active, parsed, final=final)
                if pieces and active.interaction and active.interaction.metrics is not None:
                    stamps = active.interaction.metrics.setdefault("piece_ready_ms", [])
                    for piece in pieces:
                        if piece is not None and len(stamps) < 100:
                            stamps.append(round((time.monotonic() - active.interaction.started) * 1000))
                if final and (active.tts is None or active.drained) and not active.paused:
                    self._complete(active)
            for piece in pieces:
                if ((self._active is not active and active.suspended is None)
                        or active.audio_stopped or active.finished_audio):
                    break
                await active.speech.put(piece)
                if active.audio_stopped and not active.speech.empty():
                    active.speech.get_nowait()
            return True

    async def stop_discord_audio(self, turn: TurnEnvelope, reason: str) -> bool:
        return await self.stop_channel_audio(turn, reason)

    async def stop_channel_audio(self, turn: TurnEnvelope, reason: str) -> bool:
        if turn.capture_source != CaptureSource.CHANNEL_TEXT or turn.playback_sink != PlaybackSink.CHANNEL:
            return False
        return await self.stop_output(turn, reason)

    async def stop_output(self, turn: TurnEnvelope, reason: str) -> bool:
        """Mute just this voice, preserving the rest of the text and the capture floor."""
        async with self._lock:
            active = self._owns(turn)
            if active is None or self._state not in _HOLDABLE:
                return False
            return self._stop_output(active, reason, revoke_control=True)

    async def stop_session_output(self, reason: str) -> None:
        """Panel mute/unload affects speech, never the pending input or its controls."""
        async with self._lock:
            active = self._active
            if active is None:
                return
            if self._state in _CAPTURE_STATES:
                # An accepted interruption may still have old core phrases
                # queued for replay. Keep the playback evidence for the model.
                if active.interruption:
                    active.interruption.core_pieces = ()
                active = active.prior_reply
            if active is not None:
                self._stop_output(active, reason, revoke_control=False)

    def _stop_output(self, active: _TurnState, reason: str, *, revoke_control: bool) -> bool:
        turn = active.envelope
        if turn.playback_sink == PlaybackSink.NONE:
            return False
        if active.audio_stopped or active.drained:
            if self._active is active:
                self._release_hold(active)
            return True
        active.audio_stopped = active.finished_audio = active.drained = True
        active.control_revoked = revoke_control
        self._clear_hold(active)
        self.record_diag(turn, "stop_audio", eou_reason=reason)
        if active.interaction and active.interaction.metrics is not None:
            active.interaction.metrics["audio_stop"] = reason
        self._output.stop_audio(turn)
        self._cancel_speech(active)
        if self._active is not active:
            # The recording still owns the floor. Keep the LLM suspended
            # until the candidate is discarded or accepted.
            return True
        if self._state == VoiceState.RECLAIMING:
            self._playback_drained(active)
        elif active.finished_text:
            self._complete(active)
        else:
            self._set_state(VoiceState.THINKING)
        return True

    async def handle_event(self, event: StreamEvent) -> bool:
        if event.kind in (EventKind.LLM_DELTA, EventKind.LLM_DONE):
            return await self._llm_event(event)
        if event.kind == EventKind.PCM:
            return await self._pcm_event(event)
        async with self._producer_lock():
            active = self._owned(event.turn_id, event.playback_gen_id)
            if active is None:
                return False
            turn = active.envelope
            kind = event.kind
            if kind == EventKind.STOP:
                self._retire(active)
                self._start_deferred_text()
                return True
            if kind == EventKind.ERROR:
                self._turn_error(active, event.text)
                return True
            if kind == EventKind.ASR_RESULT and self._state == VoiceState.FINALIZING_ASR:
                self._stage_transcript(active, event.text)
                return True
            if active.audio_stopped:
                return False
            if self._state not in (VoiceState.THINKING, VoiceState.SPEAKING, VoiceState.RECLAIMING):
                return False
            metrics = active.interaction.metrics if active.interaction else None
            if kind in (EventKind.SPEAKING, EventKind.PIECE_DONE) and event.piece:
                active.cursor.record(event.piece)
                if metrics is not None and event.submitted_at is not None:
                    metrics.setdefault("first_submit_ms", round((event.submitted_at - active.interaction.started) * 1000))
                if kind == EventKind.PIECE_DONE and metrics is not None:
                    metrics["tts_pieces"] = metrics.get("tts_pieces", 0) + 1
                    if event.piece.end_byte is not None and event.piece.start_byte is not None:
                        durations = metrics.setdefault("piece_audio_ms", [])
                        if len(durations) < 100:
                            durations.append(round((event.piece.end_byte - event.piece.start_byte) / 48))
            elif kind == EventKind.PLAYBACK_CURSOR:
                active.cursor.advance(event.position_ms, uncertain=event.uncertain)
                if metrics is not None:
                    active.interaction.mark("first_cursor_ms")
                    metrics["sent_audio_ms"] = round(event.position_ms)
                    if event.playback_started:
                        active.interaction.mark("playback_start_ms")
                        if "voice_to_input_ms" in metrics:
                            metrics["voice_to_playback_ms"] = metrics["voice_to_input_ms"] + metrics["playback_start_ms"]
                    if event.underruns is not None:
                        metrics["buffer_underruns"] = event.underruns
                    if event.gap_ms is not None:
                        gaps = metrics.setdefault("refill_gap_ms", [])
                        if len(gaps) < 100:
                            gaps.append(round(event.gap_ms))
                    if event.uncertain:
                        metrics["cursor_uncertain"] = True
            elif kind == EventKind.PLAYBACK_BOUNDARY and event.piece:
                active.cursor.output_bounds(event.piece.index, event.position_ms, event.end_ms)
                if metrics is not None and event.gap_ms is not None:
                    gaps = metrics.setdefault("piece_gap_ms", [])
                    if len(gaps) < 100:
                        gaps.append(round(event.gap_ms))
            elif kind == EventKind.TTS_DONE and not active.finished_audio:
                if active.interaction:
                    active.interaction.mark("tts_done_ms")
                active.finished_audio = True
                active.notice_has_audio = self._output.finish_audio(turn) is True
            elif kind == EventKind.PLAYBACK_DONE and active.finished_audio:
                if active.interaction:
                    active.interaction.mark("drained_ms")
                active.drained = True
                active.cursor.mark_drained()
                if not active.paused:
                    self._playback_drained(active)
            elif kind != EventKind.QUEUED:
                return False
            return True

    async def _pcm_event(self, event: StreamEvent) -> bool:
        active = self._owned(event.turn_id, event.playback_gen_id)
        if active is None or active.audio_stopped or active.envelope.playback_sink == PlaybackSink.NONE:
            return False
        if active.interaction and active.interaction.metrics is not None and event.pcm:
            first = event.first_frame_at or time.monotonic()
            active.interaction.metrics.setdefault("first_frame_ms", round((first - active.interaction.started) * 1000))
        producer = active.tts is asyncio.current_task()
        while True:
            await active.unpaused.wait()
            # The hold can wake us in the same tick that another candidate
            # suspends this turn. Only the owning TTS may retain its first PCM.
            if producer:
                await active.wait_for_input()
            if self._active is not active or active.audio_stopped:
                return False
            if active.paused:
                continue
            await self._output.wait_writable(active.envelope)
            async with self._lock:
                if producer and active.suspended is not None:
                    continue
                if (self._active is not active or active.finished_audio or active.audio_stopped
                        or self._state not in _HOLDABLE):
                    return False
                if active.paused:
                    continue
                if self._state == VoiceState.THINKING:
                    self._set_state(VoiceState.SPEAKING)
                    active.started_speaking = True
                    active.thinking = _ThinkingContext()
                self._output.write_pcm(active.envelope, event.pcm,
                                       pace_long_sigh=bool(event.piece and event.piece.pace_long_sigh))
                active.generated_ms += len(event.pcm) / 48
                if active.interaction:
                    active.interaction.mark("first_pcm_ms")
                return True

    def _playback_drained(self, active: _TurnState) -> None:
        if self._state == VoiceState.RECLAIMING:
            turn = active.envelope
            reply = self._allocate(turn.capture_source, turn.profile_id, prior=active)
            assert active.interruption is not None
            reply.interruption = replace(active.interruption, reclaim_cursor=active.cursor.snapshot())
            reply.transcript = active.transcript
            reply.speech_text = active.speech_text
            reply.context_input = active.context_input
            reply.asr_protocol = active.asr_protocol
            reply.asr_skill = active.asr_skill
            reply.sealed_by_cap = active.sealed_by_cap
            reply.dropped_frames = active.dropped_frames
            reply.thinking = active.thinking
            reply.can_coalesce = active.can_coalesce
            reply.pending_attachments = active.pending_attachments
            self._active = reply
            self._launch_reply(reply)
        elif active.finished_text:
            self._complete(active)

    def _finish(self, active: _TurnState) -> None:
        self._stop_progress(active)
        if active.notice_result is not None and not active.notice_result.done():
            active.notice_result.set_result(active.notice_has_audio and active.drained and not active.audio_stopped)
        self._clear_hold(active)
        if self._extensions:
            spoken = active.notice_has_audio and active.drained and not active.audio_stopped
            spoken_text = "".join(piece.text for piece in active.cursor._pieces) if spoken else ""
            self._extensions.done(active.envelope, spoken=spoken, spoken_text=spoken_text)
        self.record_diag(active.envelope, "delivered")
        self._set_delivery(active.envelope, "delivered")
        self._active = None
        self._set_state(VoiceState.IDLE)

    def _complete(self, active: _TurnState) -> None:
        self._finish(active)
        self._start_deferred_text()

    def _turn_error(self, active: _TurnState, message: str) -> None:
        if active.prior_reply is not None:
            self._output.error(active.envelope, message)
            self._discard_capture(active, "asr_error")
        else:
            self._fail(active, message)

    def _fail(self, active: _TurnState, message: str) -> None:
        self._output.error(active.envelope, message)
        self._retire(active, delivery="failed")
        self._start_deferred_text()

    async def stop(self, *, turn_id: str | None = None, gen_id: int | None = None) -> bool:
        async with self._lock:
            if self._active is None:
                if turn_id is None and gen_id is None:
                    self._cancel_asr_read(self._preview_task)
                return False
            turn = self._active.envelope
            if (turn_id is not None and turn_id != turn.turn_id
                    or gen_id is not None and gen_id != turn.playback_gen_id):
                return False
            self._retire(self._active)
            self._start_deferred_text()
            return True

    async def close(self) -> None:
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            self._state_changed.set()
            if self._active:
                self._retire(self._active)
            self._cancel_asr_read(self._preview_task)
            self._deferred_texts.clear()
            self._pending_thinking.clear()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._tts.close()
        drivers = {id(driver): driver for driver in self._drivers.values()}
        await asyncio.gather(*(driver.close() for driver in drivers.values()))
