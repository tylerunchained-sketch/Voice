"""Local JSON speech adapter. Copied verbatim into each HTTP plugin wheel."""
import asyncio
from io import BytesIO
import json
from pathlib import Path
from urllib.parse import urlsplit
import wave


class Adapter:
    def __init__(self):
        self.mapping = json.loads(Path(__file__).with_name("http.json").read_text(encoding="utf-8"))

    def fields(self):
        return [
            dict(key="endpoint", label="本机合成接口", required=True, placeholder="http://127.0.0.1:端口/路径",
                 hint="填写已启动的可信服务地址，不含账号、密码或查询参数。"),
            *(dict(key=name, label=name, required=True, hint="合成接口必填字符串") for name in self.mapping["options"]),
        ]

    def configure(self, options):
        self.endpoint = options.get("endpoint", "").strip()
        url = urlsplit(self.endpoint)
        if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "::1") or not url.port
                or url.netloc not in (f"127.0.0.1:{url.port}", f"[::1]:{url.port}")
                or url.query or url.fragment or "\\" in self.endpoint or not self.endpoint.isprintable()):
            raise ValueError("endpoint 需要 http://127.0.0.1:端口/路径 或 http://[::1]:端口/路径")
        self.params = dict(self.mapping["constants"])
        for name in self.mapping["options"]:
            value = options.get(name, "").strip()
            if not value:
                raise ValueError(f"请填写合成参数 {name}")
            self.params[name] = value

    def _decode(self, audio):
        if self.mapping["audio"] == "wav":
            from voice.audio import PLAY_RATE, read_wav
            try:
                with wave.open(BytesIO(audio)) as wav:
                    if not 8000 <= wav.getframerate() <= 192000:
                        raise ValueError("WAV 采样率超出 8–192 kHz")
                return read_wav(audio, PLAY_RATE)
            except (wave.Error, EOFError) as error:
                raise ValueError("合成服务未返回完整 PCM WAV") from error
        if not audio or len(audio) % 2 or audio.startswith(b"RIFF"):
            raise ValueError("需要 24 kHz 单声道裸 s16le PCM")
        return bytes(audio)

    async def stream_pcm(self, piece):
        import httpx

        payload = {**self.params, self.mapping["text"]: piece.text}
        direction = piece.direction or self.mapping.get("neutral")
        if direction and self.mapping.get("direction"):
            payload[self.mapping["direction"]] = direction
        audio = bytearray()
        try:
            async with asyncio.timeout(90), httpx.AsyncClient(trust_env=False, timeout=60) as client:
                async with client.stream("POST", self.endpoint, json=payload,
                                         headers={"Accept-Encoding": "identity"}) as response:
                    if response.status_code != 200:
                        raise ValueError(f"本机合成服务返回 HTTP {response.status_code}")
                    mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                    encoding = response.headers.get("content-encoding", "").strip().lower()
                    if (not (mime.startswith("audio/") or mime == "application/octet-stream")
                            or encoding not in ("", "identity")):
                        raise ValueError("本机合成服务未返回未压缩的音频响应")
                    if (self.mapping["audio"] != "wav"
                            and mime not in ("audio/pcm", "audio/x-pcm", "audio/raw", "application/octet-stream")):
                        raise ValueError("本机合成服务响应类型与裸 PCM 不符")
                    async for chunk in response.aiter_raw():
                        if len(audio) + len(chunk) > 32 * 1024 * 1024:
                            raise ValueError("单句音频超过 32 MiB")
                        audio.extend(chunk)
        except (httpx.HTTPError, TimeoutError) as error:
            raise ValueError("本机合成服务请求失败，请检查服务、端口和路径") from error
        pcm = await asyncio.to_thread(self._decode, audio)
        for index in range(0, len(pcm), 4800):
            yield pcm[index:index + 4800]
