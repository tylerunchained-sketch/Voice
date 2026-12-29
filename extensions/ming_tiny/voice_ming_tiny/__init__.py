"""Voice Framework v1 TTS plugin for Ming-3.0-tts-tiny (Q8GB / BF16).

Importing this module and calling MingTiny.fields() stays lightweight and never
imports PyTorch or launches the model subprocess.
"""
from __future__ import annotations

import asyncio
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
import threading

DEFAULT_PORT = 28096

MING_NATIVE_CUES: tuple[str, ...] = (
    "[Breathing]",
    "[Cough]",
    "[Sigh]",
    "[Laughter]",
    "[Uhm]",
    "[Surprise-ah]",
    "[Surprise-oh]",
    "[Dissatisfaction-hnn]",
    "[Confirmation-en]",
    "[Question-ei]",
    "[Question-ah]",
    "[Question-en]",
    "[Question-oh]",
    "[Question-huh]",
)

_MING_COMPACT_PROMPT = (
    "[语音合成：Ming-3.0-tts-tiny。默认自然聊天；明显语气变化时在句前加 "
    "<!-- tone: 简短风格描述 --> 或 <!-- tone: 描述 | 2 -->。"
    "需要副语言声音时在发生处写 <!-- cue: 标签 -->，原生支持 "
    "[Sigh]、[Laughter]、[Breathing]、[Uhm]、[Cough]、"
    "[Surprise-ah]、[Surprise-oh]、[Dissatisfaction-hnn]、[Confirmation-en]、"
    "[Question-ei]、[Question-ah]、[Question-en]、[Question-oh]、[Question-huh]，单句少而准。"
    "[Laughter]必须放在句首或逗号后的分句开头且后面有字承接，严禁放在句号末尾悬空或逗号前。]"
)

# Tuned defaults matching Preset P2 (Balanced Natural): hybrid prompt_latent + tone instruction + mild SDE.
DEFAULT_OPTIONS = {
    "mode": "hybrid",
    "instruction_language": "zh",
    "cfg_scale": 2.0,
    "temperature": 0.22,
    "sigma": 0.25,
    "flow_steps": 12,
    "seed": 1234,
    "stop_threshold": 0.5,
    "stream_chunk_steps": 6,
    "compile_flow": True,
    "device": "cuda:0",
    "port": DEFAULT_PORT,
    "ref_language": "auto",
}


class MingTiny:
    """Streaming TTS plugin using an isolated Python/CUDA Ming-3.0-tts-tiny server."""

    supports_idle_release = True

    def __init__(self) -> None:
        self.options: dict = {}
        self.client = None
        self._cancelled = threading.Event()
        self._active_stops: dict[int, tuple[threading.Event, asyncio.Event, asyncio.AbstractEventLoop]] = {}

    @staticmethod
    def tts_protocol() -> dict:
        return {
            "id": "ming-tiny",
            "label": "Ming-3.0-tts-tiny",
            "direction_mode": "free",
            "max_direction_chars": 160,
            "max_tone_sentences": 2,
            "cues": list(MING_NATIVE_CUES),
            "inline_cues": True,
            "compact_prompt": _MING_COMPACT_PROMPT,
        }

    @staticmethod
    def tts_skill() -> Path:
        return Path(__file__).with_name("SKILL.md")

    @staticmethod
    def fields() -> list[dict]:
        return [
            dict(key="external", section="模型", type="bool", label="连接已有本机服务（不启动或关闭它）", default=False),
            dict(key="model", type="directory", label="Ming 模型目录（Q8GB 或原版权重）", absolute=True),
            dict(key="upstream_dir", type="directory", label="Ming-3.0-tts 源码目录", absolute=True),
            dict(key="python_executable", type="file", label="Ming 独立 CUDA Python.exe", absolute=True),
            dict(key="device", section="服务", type="string", label="推理设备", default="cuda:0", placeholder="cuda:0"),
            dict(key="port", type="int", label="本机 HTTP 端口", default=DEFAULT_PORT, min=1, max=65535),
            dict(key="compile_flow", type="bool", label="启用 Flow DiT CUDA Graph 编译加速", default=True),
            dict(key="stream_chunk_steps", type="int", label="流式步长（约 80ms/步，6 先发短块，0 输出整句）",
                 default=6, min=0, max=64),
            dict(key="ref_language", section="音色", type="choice", label="参考音色语言", default="auto",
                 choices=[("自动按文本切换", "auto"), ("中文", "zh"), ("English", "en")]),
            dict(key="ref_audio", type="file", label="中文参考音频 WAV", absolute=True),
            dict(key="ref_text", type="text", label="中文参考音频逐字稿"),
            dict(key="speaker_ref_audio", type="file", label="中文音色嵌入参考 WAV（可选，与声学参考解耦）", absolute=True),
            dict(key="ref_audio_en", type="file", label="英文参考音频 WAV", absolute=True),
            dict(key="ref_text_en", type="text", label="英文参考音频逐字稿"),
            dict(key="speaker_ref_audio_en", type="file", label="英文音色嵌入参考 WAV（可选，与声学参考解耦）", absolute=True),
            dict(key="mode", section="语气与调音", type="choice", label="推理模式", default="hybrid",
                 choices=[
                     ("混合克隆 + 语气指令 + 副语言（推荐）", "hybrid"),
                     ("纯克隆 + 副语言（最高音色还原）", "paralinguistic"),
                     ("Freeform 自由风格（仅说话人嵌入）", "freeform"),
                 ]),
            dict(key="instruction_language", type="choice", label="风格指令语言", default="zh",
                 choices=[("中文（贴合 Voice 语气协议）", "zh"), ("English（情绪起伏更强）", "en")]),
            dict(key="custom_style", type="string", label="附加默认语气风格（可选）",
                 placeholder="例如：语气更轻柔放松，像在深夜轻声聊天"),
            dict(key="seed", type="int", label="随机种子", default=1234, min=0, max=2147483647),
            dict(key="cfg_scale", type="float", label="引导系数 CFG", default=2.0, min=0.0, max=5.0,
                 step=0.05, decimals=2),
            dict(key="temperature", type="float", label="Flow SDE 随机度（0 为纯 ODE）", default=0.22,
                 min=0.0, max=1.5, step=0.02, decimals=2),
            dict(key="sigma", type="float", label="Flow Sigma", default=0.25, min=0.0, max=1.0,
                 step=0.05, decimals=2),
            dict(key="flow_steps", type="int", label="Flow 步数（推荐 10 / 12 / 16）", default=12, min=5, max=32),
        ]

    def configure(self, options: dict) -> None:
        merged = {**DEFAULT_OPTIONS, **(options or {})}
        external = bool(merged.get("external", False))
        model_dir = str(merged.get("model", "") or "").strip()
        upstream_dir = str(merged.get("upstream_dir", "") or "").strip()
        python_exe = str(merged.get("python_executable", "") or "").strip()

        if not external:
            if not model_dir:
                raise ValueError("请在设置中选择 Ming 模型目录，或勾选「连接已有本机服务」")
            if not Path(model_dir).is_dir():
                raise ValueError("Ming 模型目录不存在，请检查设置中的模型目录")
            if not upstream_dir or not Path(upstream_dir).is_dir():
                raise ValueError("请在设置中选择有效的 Ming-3.0-tts 源码目录")
            if not python_exe or not Path(python_exe).is_file():
                raise ValueError("请在设置中选择 Ming 独立的 CUDA Python 解释器")

        mode = str(merged.get("mode", "hybrid")).strip().lower()
        if mode not in ("hybrid", "paralinguistic", "freeform"):
            raise ValueError("不支持的 Ming 推理模式，请检查模式设置")

        ref_zh = str(merged.get("ref_audio", "") or "").strip()
        ref_zh_text = str(merged.get("ref_text", "") or "").strip()
        ref_en = str(merged.get("ref_audio_en", "") or "").strip()
        ref_en_text = str(merged.get("ref_text_en", "") or "").strip()
        if mode in ("hybrid", "paralinguistic"):
            if ref_zh and not ref_zh_text:
                raise ValueError("混合/克隆模式下配置中文参考音频时，必须同时填写中文参考逐字稿")
            if ref_en and not ref_en_text:
                raise ValueError("混合/克隆模式下配置英文参考音频时，必须同时填写英文参考逐字稿")
            if not ((ref_zh and ref_zh_text) or (ref_en and ref_en_text)):
                raise ValueError("混合/克隆模式需要至少配置一条带逐字稿的中文或英文参考音频")

        self.options = merged
        from .client import MingServerClient

        # Use the same language routing, speaker embedding and style as a
        # normal first request. The speaker reference can differ from the WAV
        # used for the acoustic prompt.
        warmup = self._build_payload("你好。")
        self.client = MingServerClient(
            python_executable=python_exe,
            model_dir=model_dir,
            upstream_dir=upstream_dir,
            port=int(merged.get("port", DEFAULT_PORT)),
            device=str(merged.get("device", "cuda:0") or "cuda:0"),
            compile_flow=bool(merged.get("compile_flow", True)),
            external=external,
            warmup_ref_audio=warmup["ref_audio"],
            warmup_ref_text=warmup["ref_text"],
            warmup_speaker_audio=warmup["speaker_ref_audio"],
            warmup_instruction=warmup["instruction"] or "",
            warmup_mode=warmup["mode"],
            warmup_target_language=warmup["target_language"],
        )

    def is_running(self) -> bool:
        return self.client is not None and self.client.is_running()

    @property
    def startup_stage(self) -> str:
        return self.client.startup_stage if self.client else ""

    @property
    def requires_confirmed_close(self) -> bool:
        return self.client is not None and not self.client.external

    async def start(self) -> None:
        client = self.client
        if client is None:
            raise RuntimeError("请先配置 Ming-3.0-tts-tiny")
        self._cancelled.clear()
        task = asyncio.create_task(asyncio.to_thread(client.start, cancelled=self._cancelled.is_set))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            self._cancelled.set()
            client.abort_start()
            await asyncio.gather(task, return_exceptions=True)
            raise

    def _build_payload(
        self,
        text: str,
        *,
        direction: str | None = None,
        seed_override: int | None = None,
    ) -> dict:
        from .protocol import format_instruction, normalize_text, select_reference, select_speaker_reference

        spoken = normalize_text(text)
        if not spoken:
            raise ValueError("合成文本为空")
        ref_audio, ref_text, target_language = select_reference(self.options, spoken)
        speaker_ref_audio = select_speaker_reference(self.options, target_language, ref_audio)
        mode = str(self.options.get("mode", "hybrid")).strip().lower()
        instruction = None
        if mode in ("hybrid", "freeform"):
            instruction = format_instruction(
                direction,
                instruction_language=str(self.options.get("instruction_language", "zh")),
                custom_style=str(self.options.get("custom_style", "") or ""),
            )
        base_seed = int(self.options.get("seed", 1234))
        seed = base_seed if seed_override is None else int(seed_override)
        return {
            "text": spoken,
            "mode": mode,
            "ref_audio": ref_audio,
            "ref_text": ref_text,
            "speaker_ref_audio": speaker_ref_audio,
            "target_language": target_language,
            "instruction": instruction,
            "seed": max(0, seed),
            "cfg_scale": float(self.options.get("cfg_scale", 2.0)),
            "temperature": float(self.options.get("temperature", 0.22)),
            "sigma": float(self.options.get("sigma", 0.25)),
            "flow_steps": int(self.options.get("flow_steps", 12)),
            "stop_threshold": float(self.options.get("stop_threshold", 0.5)),
            "stream_chunk_steps": int(self.options.get("stream_chunk_steps", 6)),
        }

    async def stream_turn(self, turn, first, rest, *, direction=None):
        """Stream 24 kHz mono s16le PCM events per SpeechPiece with full tone & cue support."""
        from voice.models import EventKind, StreamEvent

        if self.client is None:
            raise RuntimeError("Ming-3.0-tts-tiny 尚未启动")

        gen_id = turn.playback_gen_id
        loop = asyncio.get_running_loop()
        stopped = threading.Event()
        async_stop = asyncio.Event()
        self._active_stops[gen_id] = (stopped, async_stop, loop)
        offset = 0
        # The controller repeats the opening direction here. Subsequent pieces
        # carry their own parsed scope, including None for the default style.
        piece = first
        if piece is not None and piece.direction is None and direction is not None:
            piece = replace(piece, direction=direction)

        async def _next_piece():
            if stopped.is_set():
                return None
            next_task = asyncio.create_task(anext(rest, None))
            stop_task = asyncio.create_task(async_stop.wait())
            try:
                done, _ = await asyncio.wait(
                    {next_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if next_task in done:
                    return next_task.result()
                next_task.cancel()
                await asyncio.gather(next_task, return_exceptions=True)
                return None
            except BaseException:
                for task in (next_task, stop_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(next_task, stop_task, return_exceptions=True)
                raise
            finally:
                if not stop_task.done():
                    stop_task.cancel()
                    await asyncio.gather(stop_task, return_exceptions=True)

        from .protocol import is_cue_only

        try:
            while piece is not None:
                if stopped.is_set():
                    return
                piece = replace(piece, start_byte=offset)
                yield StreamEvent.for_turn(turn, EventKind.SPEAKING, piece=piece)

                if is_cue_only(piece.text):
                    # Satisfy Speech._render piece accounting with 10 ms silence instead of
                    # asking Ming to hallucinate an ungrounded 1+ second standalone vocal cue.
                    silence = b"\x00\x00" * 240
                    offset += len(silence)
                    yield StreamEvent.for_turn(turn, EventKind.PCM, piece=piece, pcm=silence)
                    yield StreamEvent.for_turn(turn, EventKind.PIECE_DONE, piece=replace(piece, end_byte=offset))
                    piece = await _next_piece()
                    continue

                payload = self._build_payload(
                    piece.text,
                    direction=piece.direction,
                    seed_override=getattr(piece, "cue_seed", None),
                )

                stream_iter = self.client.stream_pcm24k(
                    payload, request_tag=gen_id, cancelled=stopped.is_set
                )
                pending = None
                try:
                    while not stopped.is_set():
                        pending = asyncio.create_task(asyncio.to_thread(next, stream_iter, None))
                        chunk = await asyncio.shield(pending)
                        if stopped.is_set() or chunk is None:
                            break
                        if not chunk:
                            continue
                        if len(chunk) % 2:
                            raise ValueError("Ming 返回了不完整的 PCM 音频")
                        offset += len(chunk)
                        yield StreamEvent.for_turn(turn, EventKind.PCM, piece=piece, pcm=chunk)
                finally:
                    if pending is not None and not pending.done():
                        stopped.set()
                        async_stop.set()
                        await asyncio.to_thread(self.client.cancel_active, request_tag=gen_id)
                        await asyncio.gather(pending, return_exceptions=True)
                    stream_iter.close()

                if stopped.is_set():
                    return
                if offset == piece.start_byte:
                    raise ValueError("Ming-3.0-tts-tiny 未返回音频")
                yield StreamEvent.for_turn(turn, EventKind.PIECE_DONE, piece=replace(piece, end_byte=offset))
                piece = await _next_piece()

            if not stopped.is_set():
                yield StreamEvent.for_turn(turn, EventKind.TTS_DONE)
        finally:
            self._active_stops.pop(gen_id, None)

    async def cancel_and_retire(self, gen_id: int) -> bool:
        entry = self._active_stops.get(gen_id)
        if entry is not None:
            stopped, async_stop, loop = entry
            stopped.set()
            if not loop.is_closed():
                loop.call_soon_threadsafe(async_stop.set)
        client_cancelled = False
        if self.client is not None:
            client_cancelled = await asyncio.to_thread(self.client.cancel_active, request_tag=gen_id)
        return entry is not None or bool(client_cancelled)

    async def close(self) -> None:
        self._cancelled.set()
        for stopped, async_stop, loop in list(self._active_stops.values()):
            stopped.set()
            if not loop.is_closed():
                loop.call_soon_threadsafe(async_stop.set)
        self._active_stops.clear()
        if self.client is not None:
            self.client.abort_start()
            await asyncio.to_thread(self.client.stop)
            self.client = None
