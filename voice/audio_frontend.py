"""CPU voice activity and semantic endpointing. Only the final ASR supplies the transcript."""

import asyncio
import os
import logging
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

import numpy as np

from .barge_evidence import classify, is_hallucination, normalize
from .controller import OutdoorWindow, SessionController, _HOLDABLE
from .models import LIVE_SOURCES, CaptureSource, PlaybackSink, TurnEnvelope, VoiceState


SAMPLE_RATE = 16_000
BYTES_PER_SAMPLE = 2  # 16 kHz mono signed 16-bit LE
BYTES_PER_MS = SAMPLE_RATE * BYTES_PER_SAMPLE // 1000  # 32 bytes/ms
VAD_WINDOW_SAMPLES = 512  # 32 ms at 16 kHz
VAD_WINDOW_BYTES = VAD_WINDOW_SAMPLES * BYTES_PER_SAMPLE  # 1024 bytes
INLINE_ENERGY_BYTES = 100 * BYTES_PER_MS
POST_CAP_QUIET_MS = 600.0
TAIL_FLUSH_SILENCE_MS = 150.0
TAIL_FLUSH_PCM = bytes(900 * BYTES_PER_MS)
TAIL_PREVIEW_MS = 220.0
PACKET_GAP_MS = 100.0
LOW_EVIDENCE_SPEECH_MS = 1200.0
SOFT_PAUSE_MAX_MS = 960
CAND_MAX_MS = 6000
REPAUSE_COOLDOWN_MS = 3000
ANSWER_WAIT_MS = 4000
LOGGER = logging.getLogger(__name__)

DEFAULT_MODELS_DIR = Path(os.environ.get("VOICE_MODELS_DIR") or Path.home() / ".voice" / "models")
DEFAULT_SILERO_VAD = DEFAULT_MODELS_DIR / "silero_vad.onnx"
DEFAULT_PARAFORMER_DIR = DEFAULT_MODELS_DIR / "sherpa-onnx-streaming-paraformer-bilingual-zh-en"

_TRAIL_PUNCT = " \t\r\n，、,;；:：-—…~"
_TERMINAL_PUNCT = re.compile(r"[。！？!?]$")
_COMPLETE_PARTICLES = re.compile(
    r"(?:吗|呢|吧|啊|呀|啦|咯|嘛|了|对不对|行不行|可以吗|好不好|是不是|怎么样|明白吗|懂了吗|谢谢|好的|可以|没问题|就这样|结束)$"
)
_INCOMPLETE_ENDINGS = re.compile(
    r"(?:"
    r"然后呢|然后|就是说|就是|因为|但是|不过|可是|然而|如果|要是|假如|所以|因此|而且|并且|或者|还是|还有|以及|"
    r"那个|这个|我觉得|我认为|我是说|我想说|比如说|例如说|例如|比如|关于|对于|其实|另外|同时|接着|接下来|"
    r"好像|似乎|感觉|应该|可能|大概|已经|正在|还在|准备|打算|想要|需要|不是|没有|有点|比较|特别|非常|刚刚|刚才|"
    r"的话|的时候|之后|之前|里面|上面|下面|呃|额|嗯|啊那个|那|就|把|被|让|给|向|从|在|和|跟|与|对|比|"
    r"\b(?:and|but|so|because|if|or|that|which|when|while|then|actually|like|um|uh)\b"
    r")$",
    re.IGNORECASE,
)
_BACKCHANNEL_ONLY = re.compile(r"^[嗯哼啊哦呃额唉哎哈咳嘶唔呀嘛哇]+$")


class VADEngine(Protocol):
    def accept_pcm_s16(self, pcm_s16: bytes) -> bool:
        """Process a chunk of 16 kHz mono s16le PCM and return whether speech is active."""
        ...

    def reset(self) -> None: ...


class ASRStream(Protocol):
    def accept_pcm_s16(self, pcm_s16: bytes) -> str:
        """Feed 16 kHz mono s16le PCM into the active stream and return current partial text."""
        ...

    def reset(self) -> None: ...


class StreamingASREngine(ASRStream, Protocol):
    def new_stream(self) -> ASRStream: ...


async def _accept_pcm(engine, pcm_s16: bytes):
    work = asyncio.create_task(asyncio.to_thread(engine.accept_pcm_s16, pcm_s16))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        # The bridge reuses these engines after reconnect. Let the worker leave
        # the recognizer before the next connection can reset it.
        await asyncio.gather(work, return_exceptions=True)
        raise


def _rms(pcm_s16: bytes) -> float:
    # Float32 squaring avoids int16 overflow. Normalize once after the reduction.
    samples = np.frombuffer(pcm_s16, dtype="<i2")
    return float(np.sqrt(np.square(samples, dtype=np.float32).mean())) / 32768.0


class EnergyVAD:
    """Lightweight microphone fallback when no CPU model was selected."""

    def __init__(self, threshold: float = 0.018):
        self.threshold = threshold

    def measure(self, pcm_s16: bytes) -> tuple[bool, float]:
        if not pcm_s16:
            return False, 0.0
        rms = _rms(pcm_s16)
        return rms >= self.threshold, rms

    def accept_pcm_s16(self, pcm_s16: bytes) -> bool:
        return self.measure(pcm_s16)[0]

    def reset(self) -> None:
        pass


class SileroSherpaVAD:
    """Pure CPU Silero VAD via sherpa-onnx (0 GPU VRAM)."""

    def __init__(self, model_path: str | Path = DEFAULT_SILERO_VAD, *,
                 threshold: float = 0.5, min_silence_duration: float = 0.12,
                 min_speech_duration: float = 0.06, num_threads: int = 1):
        import sherpa_onnx

        path = Path(model_path)
        if not path.is_file():
            raise FileNotFoundError(f"Silero VAD model not found: {path}")
        cfg = sherpa_onnx.VadModelConfig()
        cfg.silero_vad.model = str(path)
        cfg.silero_vad.threshold = float(threshold)
        cfg.silero_vad.min_silence_duration = float(min_silence_duration)
        cfg.silero_vad.min_speech_duration = float(min_speech_duration)
        cfg.silero_vad.window_size = VAD_WINDOW_SAMPLES
        cfg.sample_rate = SAMPLE_RATE
        cfg.num_threads = int(num_threads)
        cfg.provider = "cpu"
        # Sherpa grows the ring without dropping samples. Most turns end
        # before the default 20 s threshold adjustment, even with pre-roll.
        self._vad = sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=30.0)
        self._buf = bytearray()

    def accept_pcm_s16(self, pcm_s16: bytes) -> bool:
        if not pcm_s16:
            return self._vad.is_speech_detected()
        self._buf.extend(pcm_s16)
        detected = False
        while len(self._buf) >= VAD_WINDOW_BYTES:
            samples = np.frombuffer(self._buf, dtype="<i2", count=VAD_WINDOW_SAMPLES).astype(np.float32)
            del self._buf[:VAD_WINDOW_BYTES]
            samples *= 1.0 / 32768.0
            self._vad.accept_waveform(samples)
            if self._vad.is_speech_detected():
                detected = True
            while not self._vad.empty():
                self._vad.pop()
        return detected or self._vad.is_speech_detected()

    def reset(self) -> None:
        self._buf.clear()
        self._vad.reset()


class _ParaformerStream:
    def __init__(self, recognizer):
        self._recognizer = recognizer
        self.reset()

    def accept_pcm_s16(self, pcm_s16: bytes) -> str:
        if pcm_s16:
            samples = np.frombuffer(pcm_s16, dtype="<i2").astype(np.float32)
            samples *= 1.0 / 32768.0
            self._stream.accept_waveform(SAMPLE_RATE, samples)
            decoded = False
            while self._recognizer.is_ready(self._stream):
                self._recognizer.decode_stream(self._stream)
                decoded = True
            if decoded:
                # Paraformer only changes tokens in decode_stream. Rebuilding
                # and normalizing the same prefix on every packet is expensive.
                self._text = self._recognizer.get_result(self._stream).strip()
        return self._text

    def reset(self) -> None:
        self._stream = self._recognizer.create_stream()
        self._text = ""


class ParaformerSherpaStreamingASR(_ParaformerStream):
    """Pure CPU streaming Chinese+English Paraformer ASR via sherpa-onnx (0 GPU VRAM)."""

    def __init__(self, model_dir: str | Path = DEFAULT_PARAFORMER_DIR, *, num_threads: int = 2):
        import sherpa_onnx

        root = Path(model_dir)
        tokens = root / "tokens.txt"
        encoder = root / "encoder.int8.onnx"
        if not encoder.is_file():
            encoder = root / "encoder.onnx"
        decoder = root / "decoder.int8.onnx"
        if not decoder.is_file():
            decoder = root / "decoder.onnx"
        for p in (tokens, encoder, decoder):
            if not p.is_file():
                raise FileNotFoundError(f"Streaming Paraformer asset not found: {p}")
        recognizer = sherpa_onnx.OnlineRecognizer.from_paraformer(
            tokens=str(tokens),
            encoder=str(encoder),
            decoder=str(decoder),
            num_threads=int(num_threads),
            sample_rate=SAMPLE_RATE,
            feature_dim=80,
            enable_endpoint_detection=False,
            decoding_method="greedy_search",
            provider="cpu",
        )
        super().__init__(recognizer)

    def new_stream(self) -> ASRStream:
        return _ParaformerStream(self._recognizer)


@dataclass(frozen=True, slots=True)
class EOUDecision:
    should_commit: bool
    reason: str
    required_silence_ms: float


class SemanticEOU:
    """Distinguish mid-sentence breath/thinking pauses from completed utterances."""

    def __init__(self, *, complete_silence_ms: float = 550.0,
                 neutral_silence_ms: float = 700.0,
                 incomplete_silence_ms: float = 1900.0,
                 max_silence_ms: float = 2400.0,
                 min_speech_ms: float = 220.0,
                 complete_grace_ms: float = 700.0,
                 neutral_grace_ms: float = 1200.0,
                 long_grace_ms: float = 1900.0):
        self.complete_silence_ms = complete_silence_ms
        self.neutral_silence_ms = neutral_silence_ms
        self.incomplete_silence_ms = incomplete_silence_ms
        self.max_silence_ms = max_silence_ms
        self.min_speech_ms = min_speech_ms
        self.complete_grace_ms = complete_grace_ms
        self.neutral_grace_ms = neutral_grace_ms
        self.long_grace_ms = long_grace_ms

    def commit_delay_ms(self, decision: EOUDecision, *, silence_ms: float, speech_ms: float) -> float:
        if speech_ms >= 15000.0 or decision.reason == "incomplete_connector":
            target_ms = self.long_grace_ms
        elif decision.reason == "complete_clause":
            target_ms = self.complete_grace_ms
        else:
            target_ms = self.neutral_grace_ms
        return max(0.0, target_ms - silence_ms)

    def evaluate(self, partial_text: str, *, silence_ms: float, speech_ms: float) -> EOUDecision:
        raw = (partial_text or "").strip()
        if not raw and speech_ms < self.min_speech_ms:
            return EOUDecision(False, "too_short", self.neutral_silence_ms)
        stripped = raw.rstrip(_TRAIL_PUNCT)
        if not stripped:
            # No partial text yet (e.g. ASR lagging or soft speech): wait conservatively.
            req = self.incomplete_silence_ms
            return EOUDecision(silence_ms >= req, "no_partial_fallback", req)

        if len(stripped) <= 2 and _BACKCHANNEL_ONLY.fullmatch(stripped) and speech_ms < 600.0:
            req = self.incomplete_silence_ms
            return EOUDecision(silence_ms >= req, "short_backchannel", req)

        if _TERMINAL_PUNCT.search(raw):
            req = self.complete_silence_ms
            return EOUDecision(silence_ms >= req, "complete_clause", req)

        if _INCOMPLETE_ENDINGS.search(stripped):
            req = self.incomplete_silence_ms
            return EOUDecision(silence_ms >= req, "incomplete_connector", req)

        if _COMPLETE_PARTICLES.search(stripped):
            req = self.complete_silence_ms
            return EOUDecision(silence_ms >= req, "complete_clause", req)

        if len(stripped) <= 3:
            req = min(self.max_silence_ms, self.neutral_silence_ms + 350.0)
            return EOUDecision(silence_ms >= req, "very_short_fragment", req)

        req = self.neutral_silence_ms
        return EOUDecision(silence_ms >= req, "neutral_clause", req)


def load_default_cpu_engines(
    vad_model: str | Path = DEFAULT_SILERO_VAD,
    paraformer_dir: str | Path = DEFAULT_PARAFORMER_DIR,
) -> tuple[VADEngine | None, StreamingASREngine | None]:
    """Load real CPU Silero VAD and Streaming Paraformer if model files exist."""
    vad: VADEngine | None = None
    asr: StreamingASREngine | None = None
    if Path(vad_model).is_file():
        vad = SileroSherpaVAD(vad_model)
    if Path(paraformer_dir).is_dir() and (Path(paraformer_dir) / "tokens.txt").is_file():
        asr = ParaformerSherpaStreamingASR(paraformer_dir)
    return vad, asr


@dataclass(slots=True)
class _Candidate:
    old: TurnEnvelope | None
    asr: ASRStream | None
    audio: bytearray
    opened_at: float
    last_speech_at: float
    speech_ms: float
    text: str = ""
    flushed: bool = False
    held: bool = False
    answer_until: float | None = None


class CPUAudioFrontend:
    """Drive capture and endpointing from 16 kHz PCM and a wall-clock timer."""

    def __init__(
        self,
        controller: SessionController,
        *,
        vad: VADEngine,
        streaming_asr: StreamingASREngine | None = None,
        eou: SemanticEOU | None = None,
        source: CaptureSource = CaptureSource.CHANNEL_VOICE,
        allow_barge_in: bool = True,
        can_barge: Callable[[], bool] | None = None,
        outdoor: OutdoorWindow | None = None,
        preroll_ms: int = 400,
        idle_onset_ms: float = 96.0,
        barge_onset_ms: float = 160.0,
        reclaim_onset_ms: float = 64.0,
        reopen_onset_ms: float = 96.0,
        tick_interval_s: float = 0.05,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._controller = controller
        self._vad = vad
        self._asr = streaming_asr
        self._capture_asr: ASRStream | None = streaming_asr
        self._outdoor = outdoor or OutdoorWindow()
        self._eou = eou or SemanticEOU()
        self._source = source
        self.allow_barge_in = allow_barge_in
        self._can_barge = can_barge
        self._preroll_max_bytes = max(0, int(preroll_ms) * BYTES_PER_MS)
        self._idle_onset_ms = idle_onset_ms
        self._barge_onset_ms = barge_onset_ms
        self._reclaim_onset_ms = reclaim_onset_ms
        self._reopen_onset_ms = reopen_onset_ms
        self._tick_interval_s = tick_interval_s
        self._clock = clock

        self._preroll: deque[bytes] = deque()
        self._preroll_bytes = 0
        self._lock = asyncio.Lock()
        self._ticker: asyncio.Task[None] | None = None
        self._timer_wake = asyncio.Event()
        self._closed = False
        self._recorded = False

        # Tracking state
        self._consec_speech_ms: float = 0.0
        self._utterance_speech_ms: float = 0.0
        self._last_speech_at: float | None = None
        self._partial_text: str = ""
        self._tail_flushed = False
        self._speech_rms: float | None = None
        self._capturing_turn: TurnEnvelope | None = None
        self._await_quiet_after_cap = False
        self._cap_quiet_ms = 0.0
        self._last_rtp_at: float | None = None

        self._candidate: _Candidate | None = None
        self._repause_after = 0.0
        self._epoch = controller.capture_epoch()

    @property
    def partial_text(self) -> str:
        return self._partial_text

    @property
    def candidate_phase(self) -> str | None:
        cand = self._candidate
        if cand is None:
            return None
        return "paused" if cand.held and cand.old is not None and self._controller.is_held(cand.old) else "shadow"

    @property
    def input_pending(self) -> bool:
        # Speech can precede capture by a few packets. A lone noisy packet
        # must not outlive a silent RTP stream.
        return self._candidate is not None or bool(
            self._consec_speech_ms and self._last_rtp_at is not None
            and self._clock() - self._last_rtp_at < PACKET_GAP_MS / 1000)

    def start(self) -> None:
        if self._ticker is None or self._ticker.done():
            self._closed = False
            self._ticker = asyncio.create_task(self._tick_loop())

    async def pause_if_idle(self) -> None:
        """Fence new packets without discarding an utterance that just started."""
        async with self._lock:
            if self._candidate or self._controller.state in (VoiceState.LISTENING, VoiceState.FINALIZING_ASR):
                raise RuntimeError("频道正在收音或识别，请等这句话结束后重试。")
            self._closed = True

    async def close(self) -> None:
        self._closed = True
        if self._ticker is not None:
            self._ticker.cancel()
            await asyncio.gather(self._ticker, return_exceptions=True)
            self._ticker = None
        async with self._lock:
            if self._candidate is not None:
                await self._release_candidate_hold(self._candidate, self._clock())
                self._candidate = None
            turn = self._capturing_turn
            if turn and self._controller.state == VoiceState.LISTENING:
                await self._controller.stop(turn_id=turn.turn_id, gen_id=turn.playback_gen_id)
            self._clear_input()
            self._outdoor_phase()

    def _clear_input(self):
        self._clear_preroll()
        self._await_quiet_after_cap = False
        self._cap_quiet_ms = self._repause_after = 0.0
        self._last_rtp_at = None
        self._reset_utterance(reset_vad=True)

    async def _same_session(self):
        current = self._controller.capture_epoch()
        if current != self._epoch:
            self._epoch = current
            if self._candidate is not None:
                await self._discard_candidate(self._candidate, self._clock(), "session_changed")
            self._clear_input()
        return not (current[2] or self._closed)

    def _push_preroll(self, pcm_s16: bytes) -> None:
        if not pcm_s16 or self._preroll_max_bytes <= 0:
            return
        self._preroll.append(pcm_s16)
        self._preroll_bytes += len(pcm_s16)
        while (overflow := self._preroll_bytes - self._preroll_max_bytes) > 0:
            dropped = self._preroll.popleft()
            if len(dropped) > overflow:
                self._preroll.appendleft(dropped[overflow:])
            self._preroll_bytes -= min(overflow, len(dropped))

    def _clear_preroll(self) -> None:
        self._preroll.clear()
        self._preroll_bytes = 0

    def _take_preroll(self, *, onset_pcm: bytes) -> bytes:
        data = onset_pcm if len(onset_pcm) > self._preroll_max_bytes else b"".join(self._preroll)
        self._clear_preroll()
        return data

    def _reset_utterance(self, *, reset_vad: bool = False) -> None:
        self._consec_speech_ms = 0.0
        self._utterance_speech_ms = 0.0
        self._last_speech_at = None
        self._partial_text = ""
        self._tail_flushed = False
        self._speech_rms = None
        self._capturing_turn = None
        self._capture_asr = self._asr
        if self._asr is not None:
            self._asr.reset()
        if reset_vad:
            self._vad.reset()

    async def _tick_loop(self) -> None:
        while not self._closed:
            # Waiting for the next packet needs no timer. A live capture or
            # candidate must still time out when the sender stops sending RTP.
            if not (self._candidate or self._capturing_turn or self._await_quiet_after_cap or self._outdoor.enabled):
                self._timer_wake.clear()
                await self._timer_wake.wait()
            await asyncio.sleep(self._tick_interval_s)
            try:
                await self.poll_timers()
            except Exception:
                LOGGER.exception("Channel audio frontend timer failed")

    def _latch_after_cap(self) -> None:
        self._clear_preroll()
        self._reset_utterance()
        self._await_quiet_after_cap = True
        self._cap_quiet_ms = 0.0

    def _check_post_cap_gap(self, now: float) -> None:
        if (self._await_quiet_after_cap and self._last_rtp_at is not None
                and now >= self._last_rtp_at + POST_CAP_QUIET_MS / 1000):
            self._await_quiet_after_cap = False

    def outdoor_status(self):
        return self._outdoor.status(self._controller, self._clock(), candidate=self._candidate is not None)

    def refresh_outdoor(self) -> None:
        self._outdoor.refresh()
        if self._outdoor.enabled:
            self._timer_wake.set()

    def _outdoor_phase(self) -> str:
        return self._outdoor.update(self._controller, self._clock(), candidate=self._candidate is not None)

    async def _release_candidate_hold(self, cand: _Candidate, now: float) -> None:
        if cand.held and cand.old is not None:
            await self._controller.release_hold(cand.old)
            cand.held = False
            self._repause_after = now + REPAUSE_COOLDOWN_MS / 1000

    async def _discard_candidate(self, cand: _Candidate, now: float, reason: str) -> None:
        turn = cand.old or TurnEnvelope(
            "outdoor-standby", 0, self._source, self._controller.selected_profile, "", PlaybackSink.CHANNEL,
        )
        self._controller.record_diag(turn, "candidate_dismiss", eou_reason=reason,
                                     speech_ms=cand.speech_ms, partial_text=cand.text)
        await self._release_candidate_hold(cand, now)
        self._repause_after = now + REPAUSE_COOLDOWN_MS / 1000
        self._candidate = None
        self._consec_speech_ms = 0.0

    async def _sync_candidate(self, now: float, *, muted: bool = False) -> None:
        if not await self._same_session():
            return
        if self._can_barge is not None:
            self.allow_barge_in = self._can_barge()
        cand = self._candidate
        if cand is None:
            return
        active = self._controller.active_turn
        state = self._controller.state
        if cand.answer_until is not None and now >= cand.answer_until:
            await self._discard_candidate(cand, now, "answer_timeout")
        elif active is None and state == VoiceState.IDLE:
            submit_answer = muted and cand.answer_until is not None
            if cand.old is not None and await self._promote_candidate(cand, None, "idle_promotion", muted=submit_answer):
                if muted and not submit_answer and (turn := self._capturing_turn) is not None:
                    await self._commit_listening_on_mute(turn)
        elif not self.allow_barge_in and cand.old is not None:
            await self._discard_candidate(cand, now, "barge_in_disabled")
        elif (cand.answer_until is not None and active is not None and active != cand.old
              and active.capture_source == CaptureSource.CHANNEL_TEXT):
            await self._discard_candidate(cand, now, "floor_changed")
        elif active is not None and state in _HOLDABLE and (
            active == cand.old or active.capture_source == CaptureSource.CHANNEL_TEXT
            or (cand.old is not None and active.turn_id == cand.old.turn_id)
        ):
            if cand.held and (active != cand.old or not self._controller.is_held(active)):
                await self._release_candidate_hold(cand, now)
            cand.old = active
        else:
            await self._discard_candidate(cand, now, "floor_changed")

    async def _open_candidate(self, old: TurnEnvelope | None, pcm: bytes, now: float) -> None:
        held = old is not None and now >= self._repause_after and await self._controller.hold_turn(old)
        try:
            asr = self._asr.new_stream() if self._asr is not None else None
        except Exception:
            if held:
                await self._controller.release_hold(old)
            raise
        preroll = pcm if len(pcm) > self._preroll_max_bytes else b"".join(self._preroll)
        cand = self._candidate = _Candidate(
            old, asr, bytearray(preroll), now, now, self._consec_speech_ms, held=held,
        )
        if asr is not None:
            cand.text = await _accept_pcm(asr, preroll)

    async def _flush_candidate(self, cand: _Candidate) -> None:
        if not cand.flushed:
            if cand.asr is not None:
                cand.text = await _accept_pcm(cand.asr, TAIL_FLUSH_PCM)
            cand.flushed = True

    async def _promote_candidate(self, cand: _Candidate, old: TurnEnvelope | None,
                                 reason: str, *, muted: bool = False) -> bool:
        if not await self._same_session() or cand is not self._candidate:
            return False
        turn = await self._controller.commit_barge_in(old, self._source, bytes(cand.audio))
        if turn is None:
            await self._discard_candidate(cand, self._clock(), "admission_refused")
            self._clear_preroll()
            return False
        self._candidate = None
        self._clear_preroll()
        self._consec_speech_ms = 0.0
        self._capture_asr = cand.asr
        self._capturing_turn = turn
        self._partial_text = cand.text
        self._utterance_speech_ms = cand.speech_ms
        self._last_speech_at = cand.last_speech_at
        self._tail_flushed = cand.flushed
        self._controller.record_diag(turn, "candidate_commit", eou_reason=reason, **self._capture_metrics())
        if self._controller.capture_sealed_by_cap(turn):
            self._latch_after_cap()
        elif muted:
            await self._end_on_mute(turn)
        return True

    async def _check_candidate(self, now: float, *, muted: bool = False) -> None:
        cand = self._candidate
        if cand is None:
            return
        ended = muted or now >= cand.last_speech_at + TAIL_FLUSH_SILENCE_MS / 1000
        if ended:
            await self._flush_candidate(cand)
        # Decoding can yield while playback drains or another source takes the floor.
        await self._sync_candidate(now, muted=muted)
        if self._candidate is not cand:
            return
        elapsed_ms = (now - cand.opened_at) * 1000
        if now >= cand.opened_at + SOFT_PAUSE_MAX_MS / 1000:
            elapsed_ms = max(elapsed_ms, SOFT_PAUSE_MAX_MS)
        result, reason = classify(cand.text, ended=ended, elapsed_ms=elapsed_ms,
                                  speech_ms=cand.speech_ms, streaming=cand.asr is not None,
                                  aliases=self._controller.aliases)
        active = self._controller.active_turn
        answering = cand.answer_until is not None or (
            reason in {"backchannel", "weak_single"} and cand.old is not None
            and self._controller.ends_with_question(cand.old)
        )
        if (muted and cand.old is None and normalize(cand.text)
                and not is_hallucination(cand.text, streaming_partial=cand.text)):
            result, reason = "COMMIT", "standby_mute"
        if muted and answering:
            result, reason = "COMMIT", "answer_mute"
        if result == "COMMIT":
            await self._promote_candidate(cand, active, reason, muted=muted)
        elif result == "DISMISS":
            if answering:
                if cand.answer_until is None:
                    cand.answer_until = now + ANSWER_WAIT_MS / 1000
                    await self._release_candidate_hold(cand, now)
            else:
                await self._discard_candidate(cand, now, reason)
        elif now >= cand.opened_at + CAND_MAX_MS / 1000:
            await self._discard_candidate(cand, now, "expired")
        elif elapsed_ms >= SOFT_PAUSE_MAX_MS:
            await self._release_candidate_hold(cand, now)

    async def feed_recording(self, frames: list[bytes]) -> None:
        """Run VAD and partial ASR with a message boundary instead of RTP silence."""
        self._recorded = True
        try:
            async with self._lock:
                self._clear_input()
            for frame in frames:
                await self.feed_pcm(frame)
            await self.commit_on_mute()
        finally:
            self._recorded = False

    async def feed_pcm(self, pcm_s16: bytes) -> None:
        """Feed a chunk of 16 kHz mono s16le PCM into VAD and the owning capture stream."""
        if not pcm_s16 or self._closed:
            return
        async with self._lock:
            if self._closed:
                return
            now = self._clock()
            await self._sync_candidate(now)
            self._outdoor_phase()
            self._check_post_cap_gap(now)
            self._last_rtp_at = now
            chunk_ms = len(pcm_s16) / float(BYTES_PER_MS)
            if self._epoch[2]:
                return
            rms = None
            if type(self._vad) is EnergyVAD and len(pcm_s16) <= INLINE_ENERGY_BYTES:
                # Only the bounded, built-in energy reduction is cheaper than
                # dispatching a worker. Still yield to stop/reset and queued clips.
                speech, rms = self._vad.measure(pcm_s16)
                await asyncio.sleep(0)
            else:
                speech = await _accept_pcm(self._vad, pcm_s16)
            if self._closed or self._controller.capture_epoch() != self._epoch:
                await self._same_session()
                return
            if self._await_quiet_after_cap:
                self._cap_quiet_ms = 0.0 if speech else self._cap_quiet_ms + chunk_ms
                if self._cap_quiet_ms >= POST_CAP_QUIET_MS:
                    self._await_quiet_after_cap = False
                return
            await self._sync_candidate(now)
            state = self._controller.state
            active = self._controller.active_turn

            if self._capturing_turn is not None and self._capturing_turn != active:
                self._reset_utterance()
            if speech:
                self._timer_wake.set()
                self._consec_speech_ms += chunk_ms
                self._speech_rms = rms if rms is not None else _rms(pcm_s16)
            else:
                self._consec_speech_ms = 0.0

            if (cand := self._candidate) is not None:
                self._push_preroll(pcm_s16)
                cand.audio.extend(pcm_s16)
                if speech:
                    cand.last_speech_at = now
                    cand.speech_ms += chunk_ms
                    cand.flushed = False
                if cand.asr is not None:
                    cand.text = await _accept_pcm(cand.asr, pcm_s16)
                await self._check_candidate(now)
                self._outdoor_phase()
                return

            if state == VoiceState.LISTENING and active is not None and active.capture_source == self._source:
                self._capturing_turn = active
                status = await self._controller.append_audio_status(active, pcm_s16, source=self._source,
                                                                    streaming_partial=self._partial_text)
                if status == "sealed":
                    self._latch_after_cap()
                    return
                if status == "stale":
                    return
                if speech:
                    self._utterance_speech_ms += chunk_ms
                    self._last_speech_at = now
                    self._tail_flushed = False
                if self._capture_asr is not None:
                    self._partial_text = await _accept_pcm(self._capture_asr, pcm_s16)
                if self._closed:
                    return
                await self._check_eou_locked(now)
                self._outdoor_phase()
                return

            if state == VoiceState.FINALIZING_ASR and active is not None and active.capture_source == self._source:
                self._push_preroll(pcm_s16)
                if speech and self._consec_speech_ms >= self._reopen_onset_ms:
                    preroll = self._take_preroll(onset_pcm=pcm_s16)
                    reopened = await self._controller.speech_onset(active, self._source, preroll)
                    if reopened is not None:
                        if self._controller.capture_sealed_by_cap(reopened):
                            self._latch_after_cap()
                            return
                        self._capturing_turn = reopened
                        self._utterance_speech_ms += self._consec_speech_ms
                        self._last_speech_at = now
                        self._tail_flushed = False
                        if self._capture_asr is not None:
                            self._partial_text = await _accept_pcm(self._capture_asr, preroll)
                    else:
                        self._push_preroll(preroll)
                return

            if (active is not None and active.capture_source == CaptureSource.DESKTOP_PTT
                    and state not in _HOLDABLE):
                self._clear_preroll()
                self._consec_speech_ms = 0.0
                return

            self._push_preroll(pcm_s16)
            if state in _HOLDABLE and active is not None:
                threshold = self._reclaim_onset_ms if state == VoiceState.RECLAIMING else self._barge_onset_ms
                if not self._recorded and self.allow_barge_in and speech and self._consec_speech_ms >= threshold:
                    await self._open_candidate(active, pcm_s16, now)
            elif state == VoiceState.IDLE and speech and self._consec_speech_ms >= self._idle_onset_ms:
                if not self._recorded and self._source in LIVE_SOURCES and self._outdoor_phase() == "standby":
                    await self._open_candidate(None, pcm_s16, now)
                else:
                    preroll = self._take_preroll(onset_pcm=pcm_s16)
                    turn = await self._controller.commit_barge_in(None, self._source, preroll)
                    if turn is not None:
                        await self._start_listening_state(turn, preroll, now)
            self._outdoor_phase()

    async def _start_listening_state(self, turn: TurnEnvelope, preroll: bytes, now: float) -> None:
        if self._controller.capture_sealed_by_cap(turn):
            self._latch_after_cap()
            return
        self._capturing_turn = turn
        self._utterance_speech_ms = self._consec_speech_ms
        self._last_speech_at = now
        self._tail_flushed = False
        self._capture_asr = self._asr
        self._partial_text = ""
        if self._capture_asr is not None:
            self._capture_asr.reset()
            self._partial_text = await _accept_pcm(self._capture_asr, preroll) if preroll else ""

    async def poll_timers(self) -> None:
        """Advance candidate and EOU timers even when RTP stops."""
        async with self._lock:
            if self._closed:
                return
            now = self._clock()
            await self._sync_candidate(now)
            self._check_post_cap_gap(now)
            await self._check_candidate(now)
            await self._check_eou_locked(now)
            self._outdoor_phase()

    async def _end_on_mute(self, turn: TurnEnvelope) -> None:
        if self._closed:
            return
        silence = None
        if not self._recorded and self._last_speech_at is not None:
            silence = max(0.0, (self._clock() - self._last_speech_at) * 1000)
        if await self._controller.end_utterance(turn, semantic_eou=True, streaming_partial=self._partial_text,
                                                mute_commit=True, silence_ms=silence, eou_reason="mute_commit"):
            self._controller.record_diag(turn, "submit_asr", eou_reason="mute_commit", **self._capture_metrics())
            self._last_speech_at = None

    async def _commit_listening_on_mute(self, turn: TurnEnvelope) -> None:
        if self._capturing_turn != turn:
            self._reset_utterance()
            self._capturing_turn = turn
        if self._capture_asr is not None and not self._tail_flushed:
            self._partial_text = await _accept_pcm(self._capture_asr, TAIL_FLUSH_PCM)
            self._tail_flushed = True
        if self._closed:
            return
        reason = ""
        if is_hallucination(self._partial_text, streaming_partial=self._partial_text):
            reason = "hallucination"
        elif (not self._recorded and self._capture_asr is not None and not normalize(self._partial_text)
              and self._utterance_speech_ms < LOW_EVIDENCE_SPEECH_MS):
            reason = "no_partial_after_flush"
        if not reason or not await self._discard_capture_locked(reason):
            await self._end_on_mute(turn)

    async def commit_on_mute(self) -> None:
        async with self._lock:
            if self._closed:
                return
            now = self._clock()
            await self._sync_candidate(now, muted=True)
            turn = self._controller.active_turn
            if self._candidate is not None:
                await self._check_candidate(now, muted=True)
                if self._candidate is not None:
                    await self._discard_candidate(self._candidate, now, "mute_unconfirmed")
            elif turn is not None and turn.capture_source == self._source:
                if self._controller.state == VoiceState.LISTENING:
                    await self._commit_listening_on_mute(turn)
                elif self._controller.state == VoiceState.FINALIZING_ASR:
                    await self._controller.expedite_commit(turn, mute_commit=True)
            self._clear_preroll()
            self._consec_speech_ms = 0.0
            self._outdoor_phase()

    async def _check_eou_locked(self, now: float) -> None:
        turn = self._capturing_turn
        if self._closed or self._recorded or turn is None:
            return
        if self._controller.state != VoiceState.LISTENING or self._controller.active_turn != turn:
            if self._controller.state == VoiceState.IDLE:
                self._reset_utterance()
            return
        if self._last_speech_at is None:
            return
        silence_ms = max(0.0, (now - self._last_speech_at) * 1000.0)
        if (self._capture_asr is not None and not self._tail_flushed
                and now >= self._last_speech_at + TAIL_FLUSH_SILENCE_MS / 1000):
            self._tail_flushed = True
            self._partial_text = await _accept_pcm(self._capture_asr, TAIL_FLUSH_PCM)
        if self._closed or self._controller.active_turn != turn:
            return
        # A packet gap can allow local inference before any rule can commit.
        # Continuous microphone frames invalidate the snapshot on every append.
        may_preview = (now >= self._last_speech_at + TAIL_PREVIEW_MS / 1000
                       and self._last_rtp_at is not None and now >= self._last_rtp_at + PACKET_GAP_MS / 1000
                       and self._controller.can_preview_tail(turn)
                       and (self._utterance_speech_ms >= LOW_EVIDENCE_SPEECH_MS or bool(self._partial_text.strip())))
        if not may_preview and type(self._eou) is SemanticEOU and silence_ms < min(
            self._eou.complete_silence_ms, self._eou.neutral_silence_ms,
            self._eou.incomplete_silence_ms, self._eou.max_silence_ms,
        ):
            # No rule can fire yet. Keep the independent ASR tail flush above.
            return
        decision = self._eou.evaluate(
            self._partial_text,
            silence_ms=silence_ms,
            speech_ms=self._utterance_speech_ms,
        )
        if silence_ms < decision.required_silence_ms:
            if (may_preview and now >= self._last_speech_at + (decision.required_silence_ms - 600) / 1000
                    and decision.reason not in ("too_short", "short_backchannel")):
                await self._controller.preview_tail(turn)
            return
        if not self._controller.capture_has_chunks(turn):
            if decision.reason == "too_short" and await self._discard_capture_locked("too_short"):
                return
            if (self._source in LIVE_SOURCES and self._tail_flushed
                    and not self._partial_text.strip() and self._utterance_speech_ms < LOW_EVIDENCE_SPEECH_MS
                    and await self._discard_capture_locked("no_partial_after_flush")):
                return
        if not (decision.should_commit or decision.reason == "too_short"):
            return
        silence_ms = max(0.0, (self._clock() - self._last_speech_at) * 1000)
        commit_delay_ms = 0.0
        if self._source in LIVE_SOURCES:
            commit_delay_ms = self._eou.commit_delay_ms(
                decision, silence_ms=silence_ms,
                speech_ms=self._utterance_speech_ms,
            )
        if await self._controller.end_utterance(turn, semantic_eou=True, commit_delay_ms=commit_delay_ms,
                                                streaming_partial=self._partial_text, silence_ms=silence_ms,
                                                eou_reason=decision.reason):
            self._controller.record_diag(turn, "submit_asr", eou_reason=decision.reason, **self._capture_metrics())
            self._consec_speech_ms = 0.0
            self._last_speech_at = None

    def _capture_metrics(self) -> dict:
        return {"speech_ms": self._utterance_speech_ms, "rms": self._speech_rms, "partial_text": self._partial_text}

    async def discard_capture(self, reason: str) -> bool:
        async with self._lock:
            return await self._discard_capture_locked(reason)

    async def _discard_capture_locked(self, reason: str) -> bool:
        turn = self._capturing_turn
        if turn is None or not await self._controller.discard_capture(turn, reason, **self._capture_metrics()):
            return False
        self._clear_preroll()
        self._reset_utterance()
        return True
