"""One local operation per process. No microphone, listener or persistent files."""
from io import BytesIO
import json
from pathlib import Path
import sys
import wave

from . import plugins


def validate_wav(data: bytes):
    with wave.open(BytesIO(data), "rb") as audio:
        if audio.getsampwidth() != 2 or audio.getnchannels() not in (1, 2):
            raise ValueError("请使用 16 位单声道或双声道 PCM WAV")
        frames = audio.getnframes()
        if frames:
            audio.setpos(frames - 1)
        if not frames or len(audio.readframes(1)) != 2 * audio.getnchannels():
            raise ValueError("音频为空或不完整")


def synthesize(name: str, text: str, volume: int, rate: int) -> bytes:
    if not text.strip():
        raise ValueError("请输入要朗读的文本")
    if not 0 <= volume <= 100 or not -10 <= rate <= 10:
        raise ValueError("音量或语速超出范围")
    engine: plugins.TTS = plugins.load("tts", name)
    if not callable(getattr(engine, "synthesize", None)):
        raise ValueError(f"{name} 仅支持在 Voice 运行时中流式合成")
    data = engine.synthesize(text, volume=volume, rate=rate)
    validate_wav(data)
    return data


def process(request: dict) -> str:
    if request["action"] == "read":
        import winsound

        data = synthesize(request["name"], request["text"], request["volume"], request["rate"])
        winsound.PlaySound(data, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
        return "朗读完成"
    if request["action"] == "transcribe":
        data = Path(request["path"]).read_bytes()
        validate_wav(data)
        engine: plugins.ASR = plugins.load("asr", request["name"])
        text = engine.transcribe(data)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("没有识别到文字")
        return text.strip()
    raise ValueError("未知操作")


def main() -> int:
    # Reserve stdout for the response even if an adapter prints diagnostics.
    from contextlib import redirect_stdout

    try:
        with redirect_stdout(sys.stderr):
            result = process(json.load(sys.stdin.buffer))
    except Exception as exc:
        print(json.dumps({"error": str(exc) or type(exc).__name__}))
        return 1
    print(json.dumps({"result": result}))
    return 0


if __name__ == "__main__":
    from .environment import configure_audio_worker

    configure_audio_worker()
    raise SystemExit(main())
