"""Native GGUF model calls. This module can run under a separate, user-selected Python."""
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import sys


def configuration(options):
    """Use the same model names and settings for the in-process and isolated runtimes."""
    folder = str(options.get("model") or "").strip()
    if not folder or not Path(folder).is_dir():
        raise ValueError("请选择 Qwen3-ASR 的 ONNX 和 GGUF 模型目录")
    root = Path(folder).resolve()
    for field, fallback, minimum, fractional in (
        ("n_ctx", 2048, 1, False), ("dml_pad_to", 40, 0, False), ("chunk_size", 40, 0.01, True),
        ("memory_num", 1, 0, False), ("gguf_timeout", 0, 0, False), ("temperature", 0.4, 0, True),
    ):
        value = options.get(field, fallback)
        if (type(value) is not int and not (fractional and type(value) is float)
                or not minimum <= value <= 2147483647 or not math.isfinite(value)):
            raise ValueError(f"GGUF 参数 {field} 无效，请检查配置。")

    def find(key, *names):
        override = str(options.get(key) or "").strip()
        choices = [Path(override)] if override else [root / name for name in names]
        for file in choices:
            if file.is_file():
                return str(file.resolve())
        raise FileNotFoundError(f"模型目录中缺少 {names[0]}，也可以单独选择对应文件")

    return dict(
        model_dir=str(root),
        encoder_frontend_fn=find("frontend", "qwen3_asr_encoder_frontend.int4.onnx", "qwen3_asr_encoder_frontend.onnx"),
        encoder_backend_fn=find("encoder", "qwen3_asr_encoder_backend.int4.onnx", "qwen3_asr_encoder_backend.onnx"),
        llm_fn=find("decoder", "qwen3_asr_llm.q4_k.gguf", "qwen3_asr_llm.gguf"),
        onnx_provider=(options.get("provider") or "cpu").upper(), llm_use_gpu=options.get("gpu", True),
        n_ctx=options.get("n_ctx", 2048), dml_pad_to=options.get("dml_pad_to", 40),
        chunk_size=options.get("chunk_size", 40), memory_num=options.get("memory_num", 1),
        verbose=False, enable_aligner=False,
    )


def load(config):
    try:
        from qwen_asr_gguf.inference.asr import QwenASREngine
        from qwen_asr_gguf.inference.schema import ASREngineConfig
    except ImportError as error:
        raise RuntimeError("请为 GGUF 选择装有 qwen_asr_gguf 和推理依赖的 Python。") from error
    return QwenASREngine(ASREngineConfig(**config))


def recognize(engine, samples, options, *, hint=""):
    # The library pads the last chunk to chunk_size_sec. Avoid generating 40 s
    # of zeros for a short utterance. Round up by less than one input sample.
    if not len(samples):
        return ""
    duration = min(options.get("chunk_size", 40), (len(samples) + 0.25) / 16000)
    context = options.get("vocabulary", "")
    if hint:
        context = (context + "\n" if context else "") + hint
    result = engine.asr(audio=samples, context=context,
                        language=options.get("language") or None,
                        temperature=0.0 if hint else options.get("temperature", 0.4),
                        chunk_size_sec=duration, memory_chunks=options.get("memory_num", 1))
    return re.sub(r"^(?:language\s+[^<]+)?<asr_text>", "", (result.text or "").strip()).strip()


class _UtteranceEncoder:
    """Share only the acoustic features of the current, unchanged single chunk."""

    def __init__(self, encoder, audio):
        self._encoder = encoder
        self._audio = audio
        self._features = None

    def __getattr__(self, key):
        return getattr(self._encoder, key)

    def encode(self, chunk):
        import numpy as np

        # The SDK slices the input and can pad or subdivide it. Those paths
        # keep their normal per-chunk encoder, even during a second pass.
        if (chunk.shape != self._audio.shape or chunk.strides != self._audio.strides
                or chunk.dtype != self._audio.dtype or chunk.ctypes.data != self._audio.ctypes.data):
            return self._encoder.encode(chunk)
        if self._features is not None:
            return self._features, 0.0
        result = self._encoder.encode(chunk)
        if (isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], np.ndarray)
                and result[0].ndim == 2 and result[0].nbytes <= 8 * 1024 * 1024):
            # Copy only the valid frames, not the full DirectML padding.
            self._features = result[0].copy()
        return result


@contextmanager
def relisten_audio(engine, samples, enabled):
    """The ASR bank serializes each adapter. Never change the SDK class or another instance."""
    encoder = getattr(engine, "encoder", None) if enabled else None
    if (type(encoder).__module__ != "qwen_asr_gguf.inference.encoder"
            or type(encoder).__name__ != "QwenAudioEncoder"
            or not 0 < len(samples) <= 25 * 16000 or getattr(engine, "__dict__", {}).get("encoder") is not encoder):
        yield
        return
    engine.encoder = _UtteranceEncoder(encoder, samples)
    try:
        yield
    finally:
        engine.encoder = encoder


def _read_samples(stream, size):
    import numpy as np

    if type(size) is not int or size < 0 or size % 2:
        raise ValueError("需要完整的 16 位音频样本")
    raw = stream.read(size)
    if len(raw) != size:
        raise ValueError("音频传输不完整")
    return np.multiply(np.frombuffer(raw, dtype="<i2"), 1 / 32768, dtype=np.float32)


def _utterance(model, options, header, stream, send):
    samples = _read_samples(stream, header["pcm_bytes"])
    review = header.get("relisten", False)
    with relisten_audio(model, samples, review):
        text = recognize(model, samples, options)
        send({"text": text})
        if review and text:
            # The host keeps the private dictionary. An empty hint finishes
            # this utterance without a second decode or a retained audio cache.
            hint = json.loads(stream.readline())["hint"]
            send({"text": recognize(model, samples, options, hint=hint) if hint else ""})


def main():
    # Keep library progress messages and native stdout out of the protocol.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        model = None

        def send(response):
            output.write(json.dumps(response).encode("ascii") + b"\n")
            output.flush()

        try:
            for line in sys.stdin.buffer:
                message = json.loads(line)
                if model is None:
                    options = message["options"]
                    model = load(message["config"])
                    send({"ready": True})
                else:
                    _utterance(model, options, message, sys.stdin.buffer, send)
        except Exception as error:
            send({"error": str(error) or type(error).__name__})
            return 1
        finally:
            if model is not None:
                model.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
