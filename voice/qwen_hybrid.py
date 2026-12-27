"""Native GGUF model calls. This module can run under a separate, user-selected Python."""
import base64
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


def main():
    # Keep library progress messages and native stdout out of the protocol.
    with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        model = None
        try:
            import numpy as np

            for line in sys.stdin.buffer:
                message = json.loads(line)
                if model is None:
                    options = message["options"]
                    model = load(message["config"])
                    response = {"ready": True}
                else:
                    raw = base64.b64decode(message["pcm"], validate=True)
                    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768
                    response = {"text": recognize(model, samples, options, hint=message.get("hint", ""))}
                output.write(json.dumps(response).encode("ascii") + b"\n")
                output.flush()
        except Exception as error:
            output.write(json.dumps({"error": str(error) or type(error).__name__}).encode("ascii") + b"\n")
            output.flush()
            return 1
        finally:
            if model is not None:
                model.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
