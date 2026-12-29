"""Loopback client and process owner for Breeze-TTS-2.cpp v0.1.7."""
from __future__ import annotations

import atexit
import hashlib
import http.client
import json
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator

if TYPE_CHECKING:
    import numpy as np

from .audio import floats
from .breeze_protocol import BREEZE_CHAT_DELIVERY
from .environment import data_root, profile_name
from .win_process import ABOVE_NORMAL_PRIORITY_CLASS, ManagedProcess, WindowsJob

DEFAULT_BREEZE_PORT = 28088
CHAT_SPLIT_CHARS = 4096
CHAT_SAMPLING = dict(cfg_scale=1.0, temperature=0.78, top_k=50, top_p=1.0, split_chars=CHAT_SPLIT_CHARS)
DEFAULT_BREEZE_MAX_NEW_TOKENS = 1000  # 80s per piece safety ceiling (avoids 60s cutoff)
MIN_YIELD_BYTES = 2400  # 50 ms at 24 kHz mono s16le (even byte count)
BUSY_RETRY_TIMEOUT_SEC = 10.0
HOST = "127.0.0.1"
SAMPLE_RATE = 24000


class BreezeHTTPError(RuntimeError):
    def __init__(self, endpoint: str, status: int, detail: str):
        self.status = status
        super().__init__(f"Breeze {endpoint} HTTP {status}: {detail}")


class _RequestAborted(RuntimeError):
    pass


class _ActiveRequest:
    def __init__(self, tag: object | None = None):
        self.tag = tag
        self.aborted = threading.Event()
        self.connection: http.client.HTTPConnection | None = None
        self.sock: socket.socket | None = None

    def check(self):
        if self.aborted.is_set():
            raise _RequestAborted("Breeze 请求已取消")


class BreezeTTSClient:
    def __init__(
        self,
        breeze_dir: str | Path,
        port: int = DEFAULT_BREEZE_PORT,
        cpu: bool = False,
        *,
        ws_port: int | None = None,
        voices_dir: str | Path | None = None,
        log_path: str | Path | None = None,
        executable: str | Path | None = None,
        model: str | Path | None = None,
        external: bool = False,
        sampling: dict | None = None,
    ):
        self.root = Path(breeze_dir).resolve()
        self.executable = Path(executable).resolve() if executable else self.root / "runtime/breeze-tts-2-v0.1.7-windows-x64-vulkan/breeze-server.exe"
        self.model_path = Path(model).resolve() if model else self.root / "models/breeze-tts-2-q8_0.gguf"
        self.external = external
        self.sampling = {**CHAT_SAMPLING, **(sampling or {})}
        storage = data_root() / "Breeze"
        if profile := profile_name():
            storage = storage / ("Voice-" + profile)
        self.voices_dir = Path(voices_dir).resolve() if voices_dir is not None else storage / "voices"
        self.log_path = Path(log_path) if log_path is not None else storage / "breeze_server.log"
        self.port = int(port)
        if not 1 <= self.port <= 65535:
            raise ValueError("Breeze 端口必须在 1–65535 之间")
        self.ws_port = self.port + 1 if ws_port is None else int(ws_port)
        if self.ws_port != -1 and (not 1 <= self.ws_port <= 65535 or self.ws_port == self.port):
            raise ValueError("Breeze WebSocket 端口必须与 HTTP 端口不同，取 1–65535 或 -1")
        self.cpu = cpu
        self._start_lock = threading.Lock()
        self._process_lock = threading.RLock()
        self._request_lock = threading.Lock()
        self._request_cond = threading.Condition(self._request_lock)
        self._proc: ManagedProcess | None = None
        self._job: WindowsJob | None = None
        self._ready = False
        self._log = None
        self._log_offset = 0
        self._active: _ActiveRequest | None = None
        self._voices: dict[str, str] = {}

    def is_available(self) -> bool:
        return self.executable.is_file() and self.model_path.is_file()

    def is_running(self) -> bool:
        proc = self._proc
        return self._ready and (self.external or (proc is not None and proc.poll() is None))

    def _log_tail(self) -> str:
        with self.log_path.open("rb") as log:
            log.seek(max(self._log_offset, log.seek(0, 2) - 4096))
            return "\n".join(log.read().decode("utf-8", errors="replace").splitlines()[-10:])

    def start(self, *, cancelled: Callable[[], bool] = lambda: False) -> None:
        with self._start_lock:
            if self.is_running():
                return
            self.stop()
            if self.external:
                conn = http.client.HTTPConnection(HOST, self.port, timeout=5)
                try:
                    conn.request("GET", "/health")
                    with conn.getresponse() as response:
                        try:
                            payload = json.load(response) if response.status == 200 else None
                        except ValueError:
                            payload = None
                        if (not isinstance(payload, dict) or payload.get("status") != "ok"
                                or payload.get("sample_rate") != SAMPLE_RATE):
                            raise RuntimeError("请检查所选 Breeze 服务的状态和采样率")
                    if cancelled():
                        raise RuntimeError("Breeze 连接已取消")
                    self._ready = True
                finally:
                    conn.close()
                return
            if not self.is_available():
                raise FileNotFoundError("Breeze 缺少运行程序或 模型，请检查程序和模型路径")
            if cancelled():
                raise RuntimeError("Breeze 启动已取消")

            ports = (self.port, self.ws_port) if self.ws_port != -1 else (self.port,)
            for port in ports:
                with socket.socket() as listener:
                    listener.settimeout(0.3)
                    if listener.connect_ex((HOST, port)) == 0:
                        raise RuntimeError(f"Breeze 端口 {port} 已被占用")
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            self.voices_dir.mkdir(parents=True, exist_ok=True)
            command = [
                str(self.executable), str(self.model_path), "--host", HOST, "--port", str(self.port),
                "--ws-port", str(self.ws_port), "--parallel", "1", "--voices-dir", str(self.voices_dir),
            ]
            if self.cpu:
                command.extend(("--cpu", "--no-warmup"))

            with self._process_lock:
                if cancelled():
                    raise RuntimeError("Breeze 启动已取消")
                self._log = self.log_path.open("ab")
                job = None
                try:
                    job = WindowsJob()
                    proc = job.spawn(
                        command, cwd=self.executable.parent, log=self._log,
                        priority_class=ABOVE_NORMAL_PRIORITY_CLASS,
                    )
                    self._log_offset = proc.log_offset
                except BaseException:
                    if job is not None:
                        job.close()
                    self._log.close()
                    self._log = None
                    raise
                self._job = job
                self._proc = proc
                atexit.register(self.stop)

            try:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    if cancelled() or self._proc is not proc:
                        raise RuntimeError("Breeze 启动已取消")
                    if proc.poll() is not None:
                        raise RuntimeError(f"Breeze 进程已退出（{proc.returncode}）\n{self._log_tail()}")
                    conn = http.client.HTTPConnection(HOST, self.port, timeout=0.5)
                    try:
                        conn.request("GET", "/health")
                        with conn.getresponse() as response:
                            payload = json.load(response) if response.status == 200 else None
                            healthy = (
                                isinstance(payload, dict)
                                and payload.get("status") == "ok"
                                and payload.get("sample_rate") == SAMPLE_RATE
                            )
                    except (OSError, http.client.HTTPException, ValueError):
                        healthy = False
                    finally:
                        conn.close()
                    if healthy:
                        with self._process_lock:
                            if cancelled() or self._proc is not proc:
                                raise RuntimeError("Breeze 启动已取消")
                            if proc.poll() is None:
                                self._ready = True
                                return
                    time.sleep(0.1)
                raise RuntimeError(f"Breeze 健康检查超时\n{self._log_tail()}")
            except BaseException:
                with self._process_lock:
                    if self._proc is proc:
                        self.stop()
                raise

    def stop(self) -> None:
        with self._process_lock:
            self._ready = False
            self.abort_active_request()
            try:
                if self._job is not None:
                    self._job.close()
                    self._job = None
                if self._proc is not None:
                    # Keep the process handle across a timeout. The next
                    # unload must still observe the actual exit.
                    self._proc.wait(timeout=5)
                    self._proc.close()
                    self._proc = None
            finally:
                self._voices = {}
                if self._log is not None:
                    self._log.close()
                    self._log = None
                if self._proc is None:
                    atexit.unregister(self.stop)

    def abort_active_request(self, *, request_tag: object | None = None) -> bool:
        with self._request_lock:
            active = self._active
            if active is None or (request_tag is not None and active.tag != request_tag):
                return False
            active.aborted.set()
            if active.sock is not None:
                try:
                    active.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                active.sock.close()
            self._request_cond.notify_all()
            return True

    @contextmanager
    def _session(self, cancelled: Callable[[], bool] | None = None, *, request_tag: object | None = None):
        deadline = time.monotonic() + BUSY_RETRY_TIMEOUT_SEC
        with self._request_lock:
            while True:
                if cancelled is not None and cancelled():
                    raise _RequestAborted("Breeze 请求已取消")
                if not self.is_running():
                    raise RuntimeError("Breeze 服务未运行")
                if self._active is None or self._active.aborted.is_set():
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("Breeze 正在处理另一个请求")
                self._request_cond.wait(timeout=min(0.1, remaining))
            active = self._active = _ActiveRequest(request_tag)
        try:
            yield active
        finally:
            with self._request_lock:
                if self._active is active:
                    self._active = None
                    self._request_cond.notify_all()

    @contextmanager
    def _request(self, active, method, endpoint, body=None, headers=None, *, retry_409: bool = True):
        deadline = time.monotonic() + (BUSY_RETRY_TIMEOUT_SEC if retry_409 else 0.0)
        while True:
            active.check()
            conn = http.client.HTTPConnection(HOST, self.port, timeout=5)
            try:
                conn.connect()
                with self._request_lock:
                    active.check()
                    active.connection = conn
                    # HTTPConnection can detach its socket on Connection: close.
                    active.sock = conn.sock
                    active.sock.settimeout(90)
                conn.request(method, endpoint, body=body, headers=headers or {})
                with conn.getresponse() as response:
                    active.check()
                    if response.status >= 400:
                        detail = response.read(1024).decode("utf-8", errors="replace")
                        raise BreezeHTTPError(endpoint, response.status, detail or response.reason)
                    yield response
                    return
            except BreezeHTTPError as exc:
                if retry_409 and exc.status == 409 and time.monotonic() < deadline:
                    active.aborted.wait(0.1)
                    continue
                raise
            except (OSError, http.client.HTTPException):
                active.check()
                raise
            finally:
                with self._request_lock:
                    active.connection = None
                    active.sock = None
                conn.close()

    def ensure_voice(
        self, ref_audio: str, ref_text: str, *, cancelled: Callable[[], bool] | None = None,
        request_tag: object | None = None,
    ) -> str:
        with self._session(cancelled, request_tag=request_tag) as active:
            return self._ensure_voice(active, ref_audio, ref_text)

    def _ensure_voice(self, active, ref_audio: str, ref_text: str) -> str:
        cleaned_audio = (ref_audio or "").strip().strip('"').strip("'")
        cleaned_text = (ref_text or "").strip()
        if not cleaned_audio:
            raise ValueError("请先在面板里指定有效的参考音频 (.wav) 路径")
        path = Path(cleaned_audio).resolve()
        if not path.is_file():
            raise ValueError("请先在面板里指定有效的参考音频 (.wav) 路径")
        if not cleaned_text:
            raise ValueError("请填写参考音频的对应文本")
        stat = path.stat()
        key = json.dumps([str(path), stat.st_size, stat.st_mtime_ns, cleaned_text], ensure_ascii=False)
        name = "voice_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
        voices = self._voices
        if name in voices:
            return voices[name]

        with self._request(active, "GET", "/v1/voices") as response:
            existing = json.load(response)
        if isinstance(existing, list):
            for voice in existing:
                if isinstance(voice, dict) and (voice.get("id") == name or voice.get("name") == name):
                    vid = voice.get("id") or name
                    voices[name] = vid
                    return vid

        boundary = uuid.uuid4().hex
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"name\"\r\n\r\n{name}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"ref_text\"\r\n\r\n{cleaned_text}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"ref_audio\"; filename=\"reference.wav\"\r\n"
            "Content-Type: audio/wav\r\n\r\n"
        ).encode("utf-8") + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("ascii")
        with self._request(
            active, "POST", "/v1/voices", body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        ) as response:
            voice_id = json.load(response).get("id")
        if not isinstance(voice_id, str) or not voice_id:
            raise RuntimeError("Breeze 未返回参考音色 ID")
        voices[name] = voice_id
        return voice_id

    def stream_piece(self, piece, ref_audio, ref_text, *, seed=42, **options):
        return self.stream_speech(
            piece.text, ref_audio, ref_text, direction=piece.direction or BREEZE_CHAT_DELIVERY,
            seed=piece.cue_seed if piece.cue_seed is not None else seed + max(0, piece.index),
            **options,
        )

    def stream_speech(
        self, text: str, ref_audio: str, ref_text: str, *, seed: int = 42, direction: str = BREEZE_CHAT_DELIVERY,
        cancelled: Callable[[], bool] | None = None, request_tag: object | None = None,
    ) -> Iterator[tuple[np.ndarray, int, dict]]:
        """Stream a single parser-delimited piece with the same profile as the WebSocket."""
        try:
            with self._session(cancelled, request_tag=request_tag) as active:
                voice_id = self._ensure_voice(active, ref_audio, ref_text)
                if cancelled is not None and cancelled():
                    return
                payload = {
                    "model": "breeze-tts-2", "input": text, "voice": voice_id,
                    "instructions": direction, **self.sampling,
                    "seed": seed, "response_format": "pcm", "stream_format": "audio",
                    "max_new_tokens": DEFAULT_BREEZE_MAX_NEW_TOKENS,
                }
                yield from self._stream_pcm(active, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        except _RequestAborted:
            return

    def _stream_pcm(self, active, body):
        with self._request(active, "POST", "/v1/audio/speech", body, {
            "Content-Type": "application/json",
        }) as response:
            buf = bytearray()
            while True:
                active.check()
                data = response.read1(4096)
                active.check()
                if not data:
                    if len(buf) & 1:
                        raise RuntimeError("Breeze 返回了不完整的 PCM 样本")
                    if buf:
                        audio = floats(buf)
                        yield audio, SAMPLE_RATE, {}
                    return
                buf.extend(data)
                if len(buf) >= MIN_YIELD_BYTES:
                    end = len(buf) & ~1
                    audio = floats(memoryview(buf)[:end])
                    del buf[:end]
                    yield audio, SAMPLE_RATE, {}
