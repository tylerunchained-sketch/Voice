"""One optional Breeze session. WebSocket and HTTP transports share the reference cache."""
import asyncio
from contextlib import aclosing
from pathlib import Path
import threading

from .audio import pcm16
from .breeze_client import BreezeTTSClient, CHAT_SAMPLING, DEFAULT_BREEZE_PORT
from .breeze_protocol import BREEZE_PROTOCOL, BREEZE_SKILL_PATH
from .breeze_ws import BreezeWSClient


REFERENCES = {"zh": ("ref_audio", "ref_text"), "en": ("ref_audio_en", "ref_text_en")}


def reference_keys(options):
    # Older configurations already contain the complete Chinese pair.
    language = options.get("ref_language", "zh")
    if language not in REFERENCES:
        raise ValueError("请选择中文或英文参考音色")
    return REFERENCES[language]


def missing_reference(options):
    return [key for key in reference_keys(options) if not options.get(key, "").strip()]


def reference(options):
    audio, text = reference_keys(options)
    return options.get(audio, ""), options.get(text, "")


def same_server(before, after):
    """Per-utterance choices do not change the process, model or endpoint."""
    def server(options):
        values = dict(root="", executable="", model="", external=False, cpu=False, port=DEFAULT_BREEZE_PORT)
        values.update(options)
        values["ws_port"] = values.get("ws_port") or values["port"] + 1
        for key in ("idle_minutes", "ref_language", *REFERENCES["zh"], *REFERENCES["en"], "seed", *CHAT_SAMPLING):
            values.pop(key, None)
        return values

    return server(before) == server(after)


class Breeze:
    supports_idle_release = True

    def __init__(self):
        self.http = self.ws = None
        self._cancelled = threading.Event()

    @staticmethod
    def tts_protocol():
        return BREEZE_PROTOCOL

    @staticmethod
    def tts_skill():
        return BREEZE_SKILL_PATH

    @staticmethod
    def fields():
        return [
            dict(key="external", section="模型", type="bool", label="连接已有本机服务（不启动或关闭它）"),
            dict(key="root", type="directory", label="Breeze 安装目录"),
            dict(key="executable", type="file", label="自选 breeze-server.exe"),
            dict(key="model", type="file", label="自选 GGUF 模型"),
            dict(key="cpu", section="服务", type="bool", label="仅使用 CPU"),
            dict(key="port", type="int", label="HTTP 端口", default=DEFAULT_BREEZE_PORT, min=1, max=65535),
            dict(key="ws_port", type="int", label="WebSocket 端口（0 跟随，−1 使用 HTTP）",
                 default=0, min=-1, max=65535),
            dict(key="ref_language", section="音色", type="choice", label="参考音色", default="zh",
                 choices=[("中文", "zh"), ("English", "en")]),
            dict(key="ref_audio", type="file", label="中文参考音频 WAV"),
            dict(key="ref_text", type="text", label="中文参考音频逐字稿"),
            dict(key="ref_audio_en", type="file", label="英文参考音频 WAV"),
            dict(key="ref_text_en", type="text", label="英文参考音频逐字稿"),
            dict(key="seed", section="调音", type="int", label="随机种子", min=0, max=2147483647, default=42),
            dict(key="temperature", type="float", label="温度", default=0.78, min=0, max=5),
            dict(key="cfg_scale", type="float", label="引导系数 CFG", default=1, min=0, max=20),
            dict(key="top_k", type="int", label="Top K", default=50, min=0, max=65535),
            dict(key="top_p", type="float", label="Top P", default=1, min=0, max=1),
        ]

    def configure(self, options):
        self.reference = reference(options)
        self.seed = options.get("seed", 42)
        if not (options.get("external") or options.get("root") or
                (options.get("model") and options.get("executable"))):
            raise ValueError("请先选择 Breeze 安装目录、模型与程序，或勾选连接已有服务")
        self.http = BreezeTTSClient(
            options.get("root") or Path.cwd(), port=options.get("port", DEFAULT_BREEZE_PORT),
            ws_port=options.get("ws_port") or None, cpu=bool(options.get("cpu")),
            external=bool(options.get("external")), executable=options.get("executable"),
            model=options.get("model"), sampling={k: options[k] for k in CHAT_SAMPLING if k in options},
        )

    async def select_voice(self, options):
        """Called under the synthesizer's playback lock, before a new utterance."""
        selected = reference(options)
        sampling = {k: options.get(k, default) for k, default in CHAT_SAMPLING.items()}
        if self.ws:
            if selected != self.reference:
                # The previous turn may have been cancelled during registration.
                self.http.abort_active_request()
                previous = self.ws
                self.ws = BreezeWSClient(self.http, *selected, sampling=sampling)
                self.reference = selected
                await previous.close()
            else:
                self.ws.set_sampling(sampling)
        self.reference = selected
        self.seed = options.get("seed", 42)
        self.http.sampling = sampling

    def _prepare(self):
        self.http.start(cancelled=self._cancelled.is_set)
        if all(str(value or '').strip() for value in self.reference) and not self.http.external:
            self.http.ensure_voice(*self.reference, cancelled=self._cancelled.is_set)

    async def start(self):
        self._cancelled.clear()
        task = asyncio.create_task(asyncio.to_thread(self._prepare))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            self._cancelled.set()
            self.http.abort_active_request()
            await asyncio.gather(task, return_exceptions=True)
            raise
        if self.http.ws_port != -1:
            self.ws = BreezeWSClient(self.http, *self.reference, sampling=self.http.sampling)

    async def stream_turn(self, turn, first, rest, *, direction=None):
        if self.ws:
            seed = first.cue_seed if first.cue_seed is not None else self.seed
            async with aclosing(self.ws.stream_turn(turn, first, rest, direction=direction, seed=seed)) as events:
                async for event in events:
                    yield event
            return

        from .engines import piece_events

        async def stream(piece):
            stopped = threading.Event()
            stream = self.http.stream_piece(piece, *self.reference, seed=self.seed,
                                            cancelled=stopped.is_set, request_tag=turn.playback_gen_id)
            pending = None
            try:
                while True:
                    pending = asyncio.create_task(asyncio.to_thread(next, stream, None))
                    item = await asyncio.shield(pending)
                    if item is None:
                        break
                    yield pcm16(item[0])
            finally:
                stopped.set()
                self.http.abort_active_request(request_tag=turn.playback_gen_id)
                if pending and not pending.done():
                    await asyncio.gather(pending, return_exceptions=True)
                stream.close()

        async with aclosing(piece_events(turn, first, rest, stream)) as events:
            async for event in events:
                yield event

    async def cancel_and_retire(self, gen_id):
        if self.ws:
            return await self.ws.cancel_and_retire(gen_id)
        return self.http.abort_active_request(request_tag=gen_id)

    async def close(self):
        self._cancelled.set()
        if self.http:
            self.http.abort_active_request()
        if self.ws:
            await self.ws.close()
            self.ws = None
        if self.http:
            await asyncio.to_thread(self.http.stop)
