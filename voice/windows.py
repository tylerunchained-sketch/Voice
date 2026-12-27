"""Windows desktop SAPI adapter. No speaker access, even when running in a worker thread."""
from contextlib import contextmanager
from io import BytesIO
import wave


@contextmanager
def _com():
    import pythoncom

    pythoncom.CoInitialize()
    try:
        yield
    finally:
        pythoncom.CoUninitialize()


def _without_sapi_padding(raw: bytes, rate=16000) -> bytes:
    """Keep all nonzero samples and 60 ms of tail. SentencePause paces the next piece."""
    end = len(raw.rstrip(b"\x00"))
    if not end:
        return raw
    return raw[:end + end % 2 + round(rate * 0.06) * 2]


class SystemVoice:
    voice_id = ""

    @staticmethod
    def tts_protocol():
        from .tts_skill import TTSProtocol

        return TTSProtocol(engine="windows", label="Windows 系统语音", direction_mode="none")

    @staticmethod
    def fields():
        from win32com.client.dynamic import Dispatch

        with _com():
            voices = Dispatch("SAPI.SpVoice").GetVoices()
            choices = [("系统默认", "")] + [(v.GetDescription(), v.Id) for v in voices]
            del voices
            return [dict(key="voice", label="音色", type="choice", choices=choices, default="")]

    def configure(self, options):
        self.voice_id = options.get("voice") or ""

    def synthesize(self, text: str, *, volume: int, rate: int) -> bytes:
        with _com():
            return self._speak(text, volume, rate)

    def _speak(self, text, volume, rate):
        from win32com.client.dynamic import Dispatch

        voice = Dispatch("SAPI.SpVoice")
        if self.voice_id:
            selected = next((token for token in voice.GetVoices() if token.Id == self.voice_id), None)
            if selected is None:
                raise ValueError("所选音色未安装，请在设置中切换音色")
            voice.Voice = selected
        stream = Dispatch("SAPI.SpMemoryStream")
        stream.Format.Type = 18
        voice.AllowAudioOutputFormatChangesOnNextSet = False
        voice.AudioOutputStream = stream
        voice.Volume = volume
        voice.Rate = rate
        voice.Speak(text, 16)  # SVSFIsNotXML
        if stream.Format.Type != 18:
            raise RuntimeError("系统语音返回了意外的音频格式")
        output = BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            wav.writeframes(_without_sapi_padding(bytes(stream.GetData())))
        return output.getvalue()
