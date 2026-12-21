"""Offline recognition. A warm model and a fresh decoder for each independent recording."""
from io import BytesIO
import json
import os
from pathlib import Path
import wave


class Recognizer:
    def __init__(self):
        self.root = os.environ.get("VOICE_VOSK_MODEL", "")
        self.model = None

    @staticmethod
    def fields():
        return [dict(key="model", type="directory", label="解压后的 Vosk 模型目录")]

    def configure(self, options):
        self.root = options.get("model") or os.environ.get("VOICE_VOSK_MODEL", "")

    def start(self):
        if not self.root or not Path(self.root).is_dir():
            raise ValueError("请在设置中选择解压后的 Vosk 模型目录，或设置 VOICE_VOSK_MODEL")
        if self.model is None:
            from vosk import Model, SetLogLevel

            SetLogLevel(-1)
            self.model = Model(self.root)

    def close(self):
        self.model = None

    def transcribe(self, wav: bytes) -> str:
        with wave.open(BytesIO(wav), "rb") as audio:
            if audio.getnchannels() != 1 or audio.getsampwidth() != 2 or audio.getframerate() != 16000:
                raise ValueError("Vosk 示例需要 16 kHz、16 位、单声道 WAV 文件")
            return " ".join(text for _, text in self.transcribe_chunk(audio.readframes(audio.getnframes()), ""))

    def transcribe_chunk(self, pcm: bytes, context: str):
        self.start()
        from vosk import KaldiRecognizer

        decoder = KaldiRecognizer(self.model, 16000)
        parts = []
        for offset in range(0, len(pcm), 8000):
            if decoder.AcceptWaveform(pcm[offset:offset + 8000]):
                parts.append(json.loads(decoder.Result())["text"])
        parts.append(json.loads(decoder.FinalResult())["text"])
        return [("", text.strip()) for text in parts if text.strip()]
