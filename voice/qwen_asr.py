"""Local Qwen3-ASR. Run inference in the Voice worker, without a dictation client or server."""
import asyncio
from contextlib import AsyncExitStack, suppress
import logging
from pathlib import Path
import re
from threading import Thread

from . import asr_terms, qwen_hybrid
from .audio import floats, read_wav
from .asr_chunks import format_segments, split_pcm_chunks
from .dictation_text import warm_hotwords

log = logging.getLogger(__name__)


def _onnx_provider(value):
    name, sep, custom = value.partition(":")
    if sep:
        return name.lower() + sep + custom
    if name.lower() == "cpu":
        # Sherpa treats an unreadable provider file as fatal. Partial or
        # manually copied installations can still use its built-in defaults.
        try:
            config = Path(__file__).with_name("qwen_cpu.conf").resolve()
            with config.open("rb"):
                return f"cpu:{config}"
        except OSError:
            return "cpu"
    return name.lower()


class QwenRecognizer:
    # Offline, local and independent per request. No incremental state or
    # remote calls are committed by decoding a provisional end of speech.
    supports_tail_preview = True
    supports_idle_release = True

    def __init__(self):
        self.configure({})

    @property
    def model(self):
        return self.engine.child if isinstance(self.engine, _Isolated) else self.engine.model

    @property
    def options(self):
        return self.engine.options

    @property
    def gguf(self):
        return self.options.get("backend") == "gguf"

    @staticmethod
    def asr_protocol():
        from .asr_skill import ASRProtocol

        return ASRProtocol(
            engine="qwen3_asr",
            label="Qwen3-ASR · 本地",
            produces_cues=False,
            chunk_seconds=25,
            aliases=("qwen3_asr", "qwen3asr", "qwen3 asr", "qwen asr", "千问三asr", "千问3asr", "千问语音识别"),
            context_note=(
                "语音经由 Qwen3-ASR 转译为纯文本，不附带语气或情绪标签；"
                "口语转译可能存在同音误识别或标点偏差，结合上下文自然理解即可。"
                "若文本中出现方括号等符号，属于正文内容而非语气标注。"
            ),
        )

    @staticmethod
    def fields():
        return [
            dict(key="model", section="模型", type="directory", label="Qwen3-ASR 模型目录"),
            dict(key="backend", type="choice", label="推理方式", default="onnx",
                 choices=[("Sherpa ONNX", "onnx"), ("ONNX 编码器 + GGUF 解码器", "gguf")]),
            dict(key="provider", label="编码器设备", default="cpu"),
            dict(key="threads", type="int", label="CPU 线程数", min=1, max=256, default=4),
            dict(key="vocabulary", type="text", label="术语及热词"),
            dict(key="language", section="GGUF", label="GGUF 语言（留空自动识别）"),
            dict(key="relisten", type="bool", label="按读音复听专名", default=False,
                 hint="仅用于 GGUF。首遍发现近音词时，用同一模型重听一次。未确认的改动保留原文。"),
            dict(key="relisten_words", type="text", label="复听词表（每行一个）",
                 hint="写成 目标词|读音别名 ~~~ 排除词。只提示本段匹配的词，留空不复听。"),
            dict(key="gpu", type="bool", label="GGUF 解码器使用 GPU", default=True),
            dict(key="gguf_python", type="file", label="GGUF 独立环境的 python.exe（可选）",
                 hint="留空时使用 Voice 自带的 Python。独立环境需安装 qwen_asr_gguf 及相应推理库。"),
            dict(key="temperature", type="float", label="GGUF 解码温度", min=0, max=5, default=0.4),
            dict(key="gguf_timeout", type="int", label="独立 GGUF 单段推理超时（秒，0 自动）",
                 hint="自动模式按分段时长留出慢速推理时间。超时会回收卡住的进程，下一次识别会重新加载。",
                 min=0, max=2147483647, default=0),
            dict(key="n_ctx", type="int", label="GGUF 上下文长度", min=1, max=2147483647, default=2048),
            dict(key="chunk_size", type="float", label="GGUF 每段最长秒数", min=0.01, max=2147483647, default=40),
            dict(key="memory_num", type="int", label="GGUF 分段记忆数", min=0, max=2147483647, default=1),
            dict(key="dml_pad_to", type="int", label="DirectML 填充秒数", min=0, max=2147483647, default=40),
            dict(key="frontend", section="自选文件", type="file", label="自选前端 ONNX"),
            dict(key="encoder", type="file", label="自选编码器 ONNX"),
            dict(key="decoder", type="file", label="自选解码器 ONNX 或 GGUF"),
        ]

    def configure(self, options):
        # Keep the synchronous SDK for local recognition. Bind the async
        # lifecycle directly when a different Python ABI is needed.
        previous = getattr(self, "engine", None)
        if isinstance(previous, _Isolated) and previous.child is not None:
            raise RuntimeError("请先关闭正在运行的 GGUF 引擎。")
        if isinstance(previous, _Native):
            previous.close()
        options = dict(options)
        if options.get("backend") == "gguf" and options.get("relisten"):
            asr_terms.validate_words(options.get("relisten_words", ""))
        for key in ("model", "frontend", "encoder", "decoder", "gguf_python", "provider", "language"):
            if isinstance(options.get(key), str):
                options[key] = options[key].strip()
        engine = (_Isolated(options) if options.get("backend") == "gguf" and options.get("gguf_python")
                  else _Native(options))
        self.engine = engine
        self.start = engine.start
        self.transcribe, self.transcribe_chunk = engine.transcribe, engine.transcribe_chunk

    def is_running(self):
        if isinstance(self.engine, _Isolated):
            return self.engine.child is not None and self.engine.child.returncode is None
        return self.engine.model is not None

    def close(self):
        # A cleanup callback may have been captured before configure().
        return self.engine.close()


def _warm_relisten(options):
    words = options.get("relisten_words")
    if not options.get("relisten") or not words:
        return

    def prepare():
        # This is optional. A real recheck still retries and reports any failure.
        with suppress(Exception):
            warm_hotwords(words)

    # Both model runtimes can load in parallel with the host's pinyin dictionary.
    with suppress(RuntimeError, OSError):
        Thread(target=prepare, name="Voice ASR hotwords", daemon=True).start()


class _Native:
    def __init__(self, options):
        self.options = options
        self.model = None

    def start(self):
        if self.model is not None:
            return
        opts = self.options
        if not opts.get("model") or not Path(opts["model"]).is_dir():
            raise ValueError("请先选择解压后的 Qwen3-ASR 模型目录")
        root = Path(opts["model"]).resolve()
        self.gguf = opts.get("backend") == "gguf"

        def find(key, *names):
            if opts.get(key):
                choices = [Path(opts[key])]
            else:
                choices = [root / name for name in names]
            for path in choices:
                if path.is_file():
                    return str(path.resolve())
            raise FileNotFoundError(f"模型目录中缺少 {names[0]}，也可以单独选择对应文件")

        provider = opts.get("provider") or "cpu"
        if self.gguf:
            config = qwen_hybrid.configuration(opts)
            _warm_relisten(opts)
            self.model = qwen_hybrid.load(config)
        else:
            frontend = find("frontend", "conv_frontend.onnx", "conv_frontend.int8.onnx")
            encoder = find("encoder", "encoder.int8.onnx", "encoder.onnx")
            decoder = find("decoder", "decoder.int8.onnx", "decoder.onnx")
            tokenizer = root / "tokenizer"
            for name in ("vocab.json", "merges.txt", "tokenizer_config.json"):
                if not (tokenizer / name).is_file():
                    raise FileNotFoundError(f"缺少 tokenizer/{name}")
            from sherpa_onnx import OfflineRecognizer

            self.model = OfflineRecognizer.from_qwen3_asr(
                conv_frontend=frontend, encoder=encoder, decoder=decoder, tokenizer=str(tokenizer),
                num_threads=int(opts.get("threads", 4)), provider=_onnx_provider(provider),
                max_total_len=1024, max_new_tokens=512, hotwords=opts.get("vocabulary", ""),
            )

    def transcribe_chunk(self, pcm: bytes, context: str):
        self.start()
        audio = floats(pcm)
        if self.gguf:
            words = self.options.get("relisten") and self.options.get("relisten_words")
            with qwen_hybrid.relisten_audio(self.model, audio, bool(words)):
                text = qwen_hybrid.recognize(self.model, audio, self.options)
                if text and words:
                    try:
                        check = asr_terms.select(text, words)
                        if check:
                            second = qwen_hybrid.recognize(self.model, audio, self.options, hint=check.hint)
                            text = check.confirmed(second)
                    except Exception as error:
                        log.warning("Qwen 复听失败，保留首遍结果 (%s)", type(error).__name__)
            return [("", text)] if text else []
        else:
            stream = self.model.create_stream()
            stream.accept_waveform(16000, audio)
            self.model.decode_stream(stream)
            result = stream.result
        text = re.sub(r"^(?:language\s+[^<]+)?<asr_text>", "", result.text.strip()).strip()
        return [("", text)] if text else []

    def transcribe(self, wav):
        return format_segments([s for chunk in split_pcm_chunks(read_wav(wav), sample_width=2)
                                for s in self.transcribe_chunk(chunk, "")])

    def close(self):
        if self.model is not None and self.gguf:
            self.model.shutdown()
        self.model = None


class _Isolated:
    """All engine calls are serialized by the ASR bank. Never reuse a cancelled pipe."""

    def __init__(self, options):
        self.options = options
        self.child = None
        self._stack = AsyncExitStack()

    async def _request(self, message):
        from .agents import read_message, write_message

        try:
            # The private helper runs in another Python environment. Frame raw
            # PCM after its JSON header instead of building a base64 JSON string.
            if "pcm" in message:
                pcm = message["pcm"]
                await write_message(self.child, dict(pcm_bytes=len(pcm), relisten=message["relisten"]))
                self.child.stdin.write(pcm)
                await self.child.stdin.drain()
            else:
                await write_message(self.child, message)
            response = await read_message(self.child)
        except (OSError, RuntimeError, ValueError) as error:
            raise RuntimeError("GGUF 推理进程已退出，请检查 Python、模型和推理依赖。") from error
        if "error" in response:
            raise RuntimeError("GGUF 推理失败。" + str(response["error"]))
        return response

    async def start(self):
        from .agents import pipe_process
        from .environment import audio_environment

        if self.child and self.child.returncode is None:
            return
        await self.close()
        config = qwen_hybrid.configuration(self.options)
        python = Path(self.options["gguf_python"]).resolve()
        if not python.is_file():
            raise FileNotFoundError("找不到 GGUF 推理环境的 python.exe")
        command = [str(python), "-B", "-I", "-X", "utf8", "-u", str(Path(qwen_hybrid.__file__).resolve())]
        options = {k: self.options[k] for k in ("vocabulary", "language", "temperature", "chunk_size", "memory_num")
                   if k in self.options}
        _warm_relisten(self.options)
        try:
            async with asyncio.timeout(180):
                self.child = await self._stack.enter_async_context(
                    pipe_process(command, python.parent, env=audio_environment()))
                if (await self._request(dict(config=config, options=options))).get("ready") is not True:
                    raise RuntimeError("GGUF 推理进程初始化失败")
        except TimeoutError as error:
            await self.close()
            raise RuntimeError("GGUF 推理进程启动超时，请检查模型和运行环境后重试。") from error
        except BaseException:
            await self.close()
            raise

    def _timeout(self, pcm):
        return self.options.get("gguf_timeout") or max(90.0, len(pcm) / 32000 * 4 + 60)

    async def _decode(self, message, timeout):
        try:
            try:
                async with asyncio.timeout(timeout):
                    response = await self._request(message)
            except TimeoutError as error:
                raise RuntimeError("GGUF 单段识别超时，已停止本次推理。可调整超时秒数后重试。") from error
            text = response.get("text")
            if not isinstance(text, str):
                raise RuntimeError("GGUF 未返回转录文字")
            return text
        except BaseException:
            await self.close()
            raise

    async def transcribe_chunk(self, pcm, context):
        await self.start()
        clock = asyncio.get_running_loop().time
        timeout = self._timeout(pcm)
        started = clock()
        words = self.options.get("relisten") and self.options.get("relisten_words")
        text = await self._decode(dict(pcm=pcm, relisten=bool(words)), timeout)
        if text and words:
            try:
                # Pinyin belongs to Voice, not the user's standalone GGUF environment.
                check = await asyncio.to_thread(asr_terms.select, text, words)
                elapsed = clock() - started
                if check and elapsed < timeout:
                    budget = min(timeout - elapsed, max(2.0, 3 * elapsed))
                    second = await self._decode(dict(hint=check.hint), budget)
                    text = check.confirmed(second)
                else:
                    await self._decode(dict(hint=""), 2.0)
            except asyncio.CancelledError:
                if self.child is not None:
                    await self.close()
                raise
            except Exception as error:
                # Selection can also fail before satisfying the child's pending hint read.
                if self.child is not None:
                    await self.close()
                log.warning("Qwen 复听失败，保留首遍结果 (%s)", type(error).__name__)
        return [("", text)] if text else []

    async def transcribe(self, wav):
        segments = []
        data = await asyncio.to_thread(read_wav, wav)
        for chunk in split_pcm_chunks(data, sample_width=2):
            segments.extend(await self.transcribe_chunk(chunk, ""))
        return format_segments(segments)

    async def close(self):
        self.child = None
        await self._stack.aclose()
