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


class PlaybackSink(StrEnum):
    PC = "pc"
    DISCORD = "discord"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class TurnEnvelope:
    turn_id: str
    playback_gen_id: int
    capture_source: CaptureSource
    profile_id: str
    discord_channel_id: str
    playback_sink: PlaybackSink


CHAT_DELIVERY = "像在跟熟人当面聊天，顺着意思自然连读，重点轻轻带出来，问句和转折有起伏。"


CHAT_TONES = {
    "自然": CHAT_DELIVERY,
    "忍笑": CHAT_DELIVERY + "说话时忍着笑，后半句才透出一点笑意。",
    "无奈释然": CHAT_DELIVERY + "开头有点无奈，转折后慢慢放松，轻声收尾。",
    "低落": CHAT_DELIVERY + "这段略带失落，语速稍缓，句尾自然收住。",
    "轻快": CHAT_DELIVERY + "这段带点笑意，节奏轻快一点。",
    "无奈": CHAT_DELIVERY + "这段带点无奈，转折处稍放慢。",
    "认真": CHAT_DELIVERY + "这段语气认真，稍稍强调关键词。",
    "释然": CHAT_DELIVERY + "这段语气放松下来，句尾带点释然。",
}


@dataclass(frozen=True, slots=True)
class SpeechPiece:
    text: str
    core_point: bool = False
    index: int = -1
    start_byte: int | None = None
    end_byte: int | None = None
    direction: str | None = CHAT_DELIVERY
    # The native socket takes a seed only at the start of a turn.
    cue_seed: int | None = None
    # Only an explicit long sigh at the first sentence break can be paced by ear.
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


@dataclass(frozen=True, slots=True)
class ProfileConfig:
    profile_id: str
    discord_channel_id: str
    voice_channel_id: str = ""
    label: str = ""
    default_effort: str | None = None
    text_playback_on_pc: bool = False
    command: str = ""

LIVE_SOURCES = (CaptureSource.DISCORD_VOICE, CaptureSource.MICROPHONE)
TEXT_SOURCES = (CaptureSource.DISCORD_TEXT, CaptureSource.DESKTOP_TEXT)
