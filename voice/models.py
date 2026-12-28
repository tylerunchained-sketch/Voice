"""Value types shared by the speech pipeline. PCM is mono, 24 kHz signed 16-bit."""
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


PCM_BYTES_PER_SECOND = 48_000


class VoiceState(StrEnum):
    IDLE = "idle"
    LISTENING = "listening"
    FINALIZING_ASR = "finalizing_asr"
    THINKING = "thinking"
    SPEAKING = "speaking"
    RECLAIMING = "reclaiming"


class CaptureSource(StrEnum):
    MICROPHONE = "microphone"
    DESKTOP_TEXT = "desktop_text"
    DESKTOP_PTT = "desktop_ptt"
    DISCORD_VOICE = "discord_voice"
    DISCORD_TEXT = "discord_text"
    # Keep persisted v1 values and legacy enum names (including .name).
    CHANNEL_TEXT = DISCORD_TEXT
    CHANNEL_VOICE = DISCORD_VOICE


class PlaybackSink(StrEnum):
    PC = "pc"
    DISCORD = "discord"
    CHANNEL = DISCORD
    NONE = "none"


@dataclass(frozen=True, slots=True)
class TurnEnvelope:
    turn_id: str
    playback_gen_id: int
    capture_source: CaptureSource
    profile_id: str
    discord_channel_id: str
    playback_sink: PlaybackSink

    @property
    def channel_id(self) -> str:
        return self.discord_channel_id


from .breeze_protocol import BREEZE_CHAT_DELIVERY as CHAT_DELIVERY, BREEZE_CHAT_TONES as CHAT_TONES


@dataclass(frozen=True, slots=True)
class SpeechPiece:
    text: str
    core_point: bool = False
    index: int = -1
    start_byte: int | None = None
    end_byte: int | None = None
    direction: str | None = None
    # Optional engine-specific metadata (e.g. Breeze turn seed / long-sigh pacing).
    cue_seed: int | None = None
    pace_long_sigh: bool = False

    def bounds_ms(self, speed: float = 1.0) -> tuple[float | None, float | None]:
        if speed <= 0:
            raise ValueError("Playback speed must be positive")
        bytes_per_ms = PCM_BYTES_PER_SECOND * speed / 1000
        return (
            None if self.start_byte is None else self.start_byte / bytes_per_ms,
            None if self.end_byte is None else self.end_byte / bytes_per_ms,
        )


class EventKind(StrEnum):
    ASR_RESULT = "asr_result"
    LLM_DELTA = "llm_delta"
    LLM_DONE = "llm_done"
    QUEUED = "queued"
    SPEAKING = "speaking"
    PCM = "pcm"
    PIECE_DONE = "piece_done"
    TTS_DONE = "tts_done"
    PLAYBACK_CURSOR = "playback_cursor"
    PLAYBACK_BOUNDARY = "playback_boundary"
    PLAYBACK_DONE = "playback_done"
    STOP = "stop"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class StreamEvent:
    turn_id: str
    playback_gen_id: int
    kind: EventKind
    text: str = ""
    pcm: bytes = b""
    piece: SpeechPiece | None = None
    position_ms: float = 0.0
    end_ms: float | None = None
    uncertain: bool = False
    submitted_at: float | None = None
    first_frame_at: float | None = None
    playback_started: bool = False
    underruns: int | None = None
    gap_ms: float | None = None

    @classmethod
    def for_turn(cls, turn: TurnEnvelope, kind: EventKind, **fields: Any) -> "StreamEvent":
        return cls(turn.turn_id, turn.playback_gen_id, kind, **fields)


@dataclass(frozen=True, slots=True)
class PlaybackCursorSnapshot:
    confirmed_spoken: str = ""
    possibly_heard: str = ""
    unspoken_tail: str = ""
    uncertain: bool = False


DISCORD_ATTACHMENT_PREFIX = "[用户通过 Discord 发送了本地附件"


def split_discord_attachment(text: str) -> tuple[str, str]:
    """Separate the Discord upload notice from the caption without changing the transcript."""
    header, _, remainder = text.lstrip().partition("\n")
    header = header.rstrip()
    if header.startswith(DISCORD_ATTACHMENT_PREFIX) and header.endswith("]"):
        return header, remainder
    return "", text


def valid_channel_id(value) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 256
            and value.isprintable() and value.strip() == value)


@dataclass(frozen=True, slots=True, init=False)
class ProfileConfig:
    profile_id: str
    discord_channel_id: str
    voice_channel_id: str = ""
    label: str = ""
    default_effort: str | None = None
    text_playback_on_pc: bool = False
    command: str = ""

    def __init__(self, profile_id, discord_channel_id=None, voice_channel_id="", label="",
                 default_effort=None, text_playback_on_pc=False, command="", *, channel_id=None):
        # Preserve the v1 dataclass field for replace(), serialization and old plugins.
        if channel_id is not None:
            discord_channel_id = channel_id
        if discord_channel_id is None:
            raise TypeError("channel_id is required")
        object.__setattr__(self, "profile_id", profile_id)
        object.__setattr__(self, "discord_channel_id", discord_channel_id)
        object.__setattr__(self, "voice_channel_id", voice_channel_id)
        object.__setattr__(self, "label", label)
        object.__setattr__(self, "default_effort", default_effort)
        object.__setattr__(self, "text_playback_on_pc", text_playback_on_pc)
        object.__setattr__(self, "command", command)

    @property
    def channel_id(self) -> str:
        return self.discord_channel_id


LIVE_SOURCES = (CaptureSource.CHANNEL_VOICE, CaptureSource.MICROPHONE)
TEXT_SOURCES = (CaptureSource.CHANNEL_TEXT, CaptureSource.DESKTOP_TEXT)
