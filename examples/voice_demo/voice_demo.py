"""Offline examples for Voice. Importing this module never loads a model or opens a device."""
import asyncio
from io import BytesIO
from pathlib import Path
import wave


def _required(path):
    if not path.is_file():
        raise FileNotFoundError(f"模型目录中缺少 {path.name}，请检查解压后的目录")
    return str(path)


class _LocalModel:
    model = None
    root = None
    threads = 2

    @classmethod
    def fields(cls):
        return [
            dict(key="model", type="directory", label=f"{cls.__name__} 模型目录"),
            dict(key="threads", type="int", label="CPU 线程数", default=2, min=1, max=256),
        ]

    def configure(self, options):
        folder = options.get("model")
        if not folder or not Path(folder).is_dir():
            raise ValueError("请在设置中选择解压后的模型目录")
        self.root = Path(folder)
        self.threads = int(options.get("threads", 2))
        if self.threads < 1:
            raise ValueError("CPU 线程数应为正整数")

    def close(self):
        self.model = None


class Zipformer(_LocalModel):
    """Offline transducer. Reuse the model but allocate a fresh stream for each chunk."""

    def start(self):
        import sherpa_onnx as sherpa

        tokens = _required(self.root / "tokens.txt")
        parts = {}
        for component in ("encoder", "decoder", "joiner"):
            files = sorted(self.root.glob(f"{component}-*.onnx"))
            candidates = [p for p in files if p.name.endswith(".int8.onnx")] or files
            if len(candidates) != 1:
                raise ValueError(f"请在模型目录中保留一套完整的 Zipformer 权重，检查 {component}")
            parts[component] = _required(candidates[0])
        self.model = sherpa.OfflineRecognizer.from_transducer(
            **parts, tokens=tokens, num_threads=self.threads, provider="cpu"
        )

    def transcribe_chunk(self, pcm: bytes, context: str) -> list[tuple[str, str]]:
        import numpy as np

        stream = self.model.create_stream()
        stream.accept_waveform(16000, np.frombuffer(pcm, "<i2").astype(np.float32) / 32768.0)
        self.model.decode_stream(stream)
        text = stream.result.text.strip()
        return [("", text)] if text else []


class Piper(_LocalModel):
    """One real WAV per speech piece. The host controls playback, pacing and cancellation."""

    @classmethod
    def fields(cls):
        return [
            *super().fields(),
            dict(key="lexicon", type="file", label="发音词典", hint="留空使用模型目录下的 lexicon.txt"),
            dict(key="speaker", type="int", label="说话人编号", min=0, max=2147483647, default=0),
            dict(key="repeatable", type="bool", label="固定示例发音", default=False,
                 hint="验证识别或播放效果时关闭两项随机采样，平时可保留自然变化。"),
        ]

    def configure(self, options):
        super().configure(options)
        self.lexicon = Path(options.get("lexicon") or self.root / "lexicon.txt")
        self.speaker = int(options.get("speaker", 0))
        self.repeatable = bool(options.get("repeatable"))

    def start(self):
        import sherpa_onnx as sherpa

        weights = list(self.root.glob("*.onnx"))
        if len(weights) != 1:
            raise ValueError("请在 Piper 模型目录内保留一个 ONNX 文件")
        vits = sherpa.OfflineTtsVitsModelConfig(
            model=_required(weights[0]), tokens=_required(self.root / "tokens.txt"),
            lexicon=_required(self.lexicon),
            **({"noise_scale": 0.0, "noise_scale_w": 0.0} if self.repeatable else {}),
        )
        config = sherpa.OfflineTtsConfig(model=sherpa.OfflineTtsModelConfig(
            vits=vits, num_threads=self.threads, provider="cpu"
        ))
        if not config.validate():
            raise ValueError("请检查 Piper 模型、符号表及发音词典")
        self.model = sherpa.OfflineTts(config)
        if not 0 <= self.speaker < self.model.num_speakers:
            raise ValueError(f"说话人编号应在 0 至 {self.model.num_speakers - 1} 之间")

    def synthesize(self, text: str, *, volume: int, rate: int) -> bytes:
        import numpy as np

        if not text.strip():
            raise ValueError("请输入朗读内容")
        result = self.model.generate(text, sid=self.speaker, speed=2 ** (rate / 10))
        audio = np.asarray(result.samples, dtype=np.float32)
        if not audio.size or not np.isfinite(audio).all() or not np.any(audio):
            raise ValueError("Piper 没有生成有效音频，请检查输入语言和发音词典")
        pcm = np.clip(np.rint(audio * (32768 * volume / 100)), -32768, 32767).astype("<i2")
        output = BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setparams((1, 2, result.sample_rate, 0, "NONE", ""))
            wav.writeframes(pcm.tobytes())
        return output.getvalue()


class CounterAgent:
    """Stream two short messages based on raw user input, omitting any delivery instructions."""
    include_spaces = False

    @staticmethod
    def fields():
        return [dict(key="include_spaces", label="计入空白字符", type="bool", default=False)]

    def configure(self, options):
        self.include_spaces = bool(options.get("include_spaces", False))

    async def stream_turn(self, turn, user_input, *, prompt=None):
        count = len(user_input) if self.include_spaces else sum(not c.isspace() for c in user_input)
        yield f"共 {count} 个字符。"
        await asyncio.sleep(0)
        yield f"其中有 {sum(c.isdigit() for c in user_input)} 个数字。"


class Loopback:
    """A local inbox for tests. Replies never re-enter the input queue."""

    def __init__(self):
        self.received = []
        self.sample = "试一试 Voice 123。"

    @staticmethod
    def fields():
        return [dict(key="sample", label="连接后收到的示例文字", type="text", default="试一试 Voice 123。")]

    def configure(self, options):
        self.sample = options.get("sample", self.sample).strip()

    async def start(self):
        self.closed = asyncio.Event()

    async def events(self):
        yield {"type": "ready"}
        if self.sample:
            yield {"type": "text", "channel": "channel", "text": self.sample}
        await self.closed.wait()

    async def deliver(self, text):
        self.received.append(text)

    async def send_event(self, event):
        if event["type"] == "text" and event["channel"] == "channel":
            await self.deliver(event["text"])

    async def close(self):
        if hasattr(self, "closed"):
            self.closed.set()
        self.received.clear()
