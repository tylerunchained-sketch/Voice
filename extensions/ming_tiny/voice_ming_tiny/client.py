"""Managed loopback HTTP client and child-process owner for Ming-3.0-tts-tiny."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Callable, Iterator

if TYPE_CHECKING:
    import numpy as np

from .protocol import ContinuousResampler, MING_SAMPLE_RATE, VOICE_PLAY_RATE

HOST = "127.0.0.1"
DEFAULT_PORT = 28096
STARTUP_TIMEOUT_SEC = 240.0
STARTUP_PROBE_SEC = 0.25
REQUEST_TIMEOUT_SEC = 180.0

_STAGES = {
    "starting": "启动服务", "imports": "导入依赖", "weights": "加载模型",
    "retry": "重试加载", "warmup": "准备预热", "reference": "处理参考音频",
    "prefill": "预热语言模型",
    "flow": "预热语音生成", "decode": "预热音频解码",
}

# Never forward free-form errors from the model environment or an external server.
_ERROR_HINTS = {
    "FileNotFoundError": "请检查模型或参考音频文件",
    "PermissionError": "请检查文件访问权限",
    "ImportError": "请检查独立 Python 环境的依赖和源码目录",
    "MemoryError": "请检查内存和显存余量",
    "ValueError": "请检查合成参数和参考音频设置",
    "FloatingPointError": "推理产生了无效数值",
}


def _server_environment():
    from voice import environment

    env = getattr(environment, "audio_environment", environment.plain_environment)()
    root = environment.managed_root() if hasattr(environment, "managed_root") else None
    if root is not None:
        # Compiled kernels outlive one process. Keep them out of the system
        # temp directory without changing other applications or explicit overrides.
        cache = root / "MingTiny" / "Cache"
        env.setdefault("TORCHINDUCTOR_CACHE_DIR", str(cache / "torch"))
        env.setdefault("TRITON_CACHE_DIR", str(cache / "triton"))
    return env


def _http_error(stage: str, response: http.client.HTTPResponse) -> RuntimeError:
    message = f"Ming {stage}失败 HTTP {response.status}"
    try:
        data = json.loads(response.read(4096))
    except (OSError, http.client.HTTPException, ValueError):
        data = None
    code = data.get("error") if isinstance(data, dict) else None
    phase = data.get("stage") if isinstance(data, dict) else None
    if isinstance(phase, str) and phase in _STAGES:
        message += f"（{_STAGES[phase]}）"
    if isinstance(code, str) and code in _ERROR_HINTS:
        message += "，" + _ERROR_HINTS[code]
    return RuntimeError(message)


def _pcm16_to_float(raw: bytes) -> np.ndarray:
    import numpy as np

    # The polyphase filter operates in float64. Every s16 / 2**15 value
    # is exact in both precisions, so skip the intermediate float32 block.
    return np.multiply(np.frombuffer(raw, dtype="<i2"), 1.0 / 32768.0, dtype=np.float64)


def _float_to_pcm16(samples: np.ndarray) -> bytes:
    import numpy as np

    if not samples.size:
        return b""
    scaled = samples * 32768.0
    np.rint(scaled, out=scaled)
    np.clip(scaled, -32768, 32767, out=scaled)
    return scaled.astype("<i2").tobytes()


class MingServerClient:
    """Spawn (or attach to) the local Ming-3.0-tts-tiny HTTP server and stream 24 kHz PCM."""

    def __init__(
        self,
        *,
        python_executable: str = "",
        model_dir: str = "",
        upstream_dir: str = "",
        port: int = DEFAULT_PORT,
        device: str = "cuda:0",
        compile_flow: bool = True,
        external: bool = False,
        warmup_ref_audio: str = "",
        warmup_ref_text: str = "",
        warmup_speaker_audio: str = "",
        warmup_instruction: str = "",
        warmup_mode: str = "",
        warmup_target_language: str = "Chinese",
        log_path: str | Path | None = None,
    ) -> None:
        self.python_executable = str(python_executable or "").strip()
        self.model_dir = str(model_dir or "").strip()
        self.upstream_dir = str(upstream_dir or "").strip()
        self.port = int(port)
        if not 1 <= self.port <= 65535:
            raise ValueError("Ming 端口必须在 1–65535 之间")
        self.device = str(device or "cuda:0").strip()
        self.compile_flow = bool(compile_flow)
        self.external = bool(external)
        self.warmup_ref_audio = str(warmup_ref_audio or "").strip()
        self.warmup_ref_text = str(warmup_ref_text or "").strip()
        self.warmup_speaker_audio = str(warmup_speaker_audio or "").strip()
        self.warmup_instruction = str(warmup_instruction or "").strip()
        self.warmup_mode = warmup_mode
        self.warmup_target_language = warmup_target_language

        if log_path is None:
            from voice import environment

            if hasattr(environment, "data_root"):
                root = environment.data_root()
            else:  # The plugin can also be installed on older Voice hosts.
                root = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "VoiceFramework"
            storage = root / "MingTiny"
            if profile := environment.profile_name():
                storage /= "Voice-" + profile
            log_path = storage / "ming_server.log"
        self.log_path = Path(log_path)

        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._job = None
        self._instance = self._token = ""
        self._log_file = None
        self._ready = False
        self.startup_stage = ""
        self._health_socket: socket.socket | None = None
        self._active_lock = threading.Lock()
        self._active_conn: http.client.HTTPConnection | None = None
        self._active_req_id: str | None = None
        self._active_tag: object | None = None

    def is_running(self) -> bool:
        proc = self._proc
        return self._ready and (self.external or (proc is not None and proc.poll() is None))

    def _check_managed_process(self) -> None:
        # A stale shared owner must not send speech to a replacement on the same port.
        if not self.external and not self.is_running():
            raise RuntimeError("Ming 服务进程未运行，请重新加载语音合成引擎")

    def abort_start(self) -> None:
        # start() owns _lock. Wake its blocking read without waiting on that
        # same lock or shutting down a separately managed server.
        sock = self._health_socket
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _health(self, timeout: float = 3.0, *, cancelled=lambda: False) -> dict | None:
        conn = http.client.HTTPConnection(HOST, self.port, timeout=STARTUP_PROBE_SEC)
        try:
            # Bound the connect attempt separately. While CUDA is warming up
            # the server can take longer to schedule its HTTP response.
            conn.connect()
            conn.auto_open = False
            self._health_socket = conn.sock
            if cancelled():
                return None
            conn.sock.settimeout(timeout)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            if resp.status >= 500:
                raise _http_error("服务加载", resp)
            data = json.loads(resp.read(4096).decode("utf-8"))
            if not self.external and (not isinstance(data, dict) or not self._instance
                                      or data.get("instance") != self._instance):
                raise RuntimeError("Ming 端口不属于本次启动的服务，请检查端口设置")
            return data if resp.status == 200 and isinstance(data, dict) else None
        except (OSError, http.client.HTTPException, ValueError):
            return None
        finally:
            self._health_socket = None
            conn.close()

    def _post(self, conn: http.client.HTTPConnection, path: str, body: bytes) -> None:
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if not self.external:
            # Pin the connection before checking ownership again. A replacement
            # process on the same port must never receive a previous turn.
            proc, token = self._proc, self._token
            if proc is None or not token:
                raise RuntimeError("Ming 服务进程未运行，请重新加载语音合成引擎")
            conn.connect()
            conn.auto_open = False
            if self._proc is not proc or proc.poll() is not None:
                raise RuntimeError("Ming 服务进程已退出，请重新加载语音合成引擎")
            headers["Authorization"] = "Bearer " + token
        conn.request("POST", path, body=body, headers=headers)

    def _control(self, path: str, body: bytes) -> None:
        conn = http.client.HTTPConnection(HOST, self.port, timeout=2.0)
        try:
            self._post(conn, path, body)
            conn.getresponse().read(4096)
        finally:
            conn.close()

    def start(self, *, cancelled: Callable[[], bool] = lambda: False) -> None:
        with self._lock:
            if self.is_running():
                return
            started = time.monotonic()
            self.stop()
            if self.external:
                self.startup_stage = "连接本机服务"
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    if cancelled():
                        raise RuntimeError("Ming 连接已取消")
                    info = self._health(timeout=3.0, cancelled=cancelled)
                    if cancelled():
                        raise RuntimeError("Ming 连接已取消")
                    if info and info.get("ready") is True:
                        self._ready = True
                        return
                    time.sleep(0.25)
                raise RuntimeError(f"无法连接外部 Ming 服务 http://{HOST}:{self.port}/health")

            py = Path(self.python_executable)
            self.startup_stage = _STAGES["starting"]
            if not py.is_file():
                raise FileNotFoundError("找不到 Ming 专用 Python 解释器，请检查设置")
            if not Path(self.model_dir).is_dir():
                raise FileNotFoundError("找不到 Ming 模型目录，请检查设置")
            if not Path(self.upstream_dir).is_dir():
                raise FileNotFoundError("找不到 Ming-3.0-tts 源码目录，请检查设置")
            if self.warmup_mode in ("hybrid", "paralinguistic") and not Path(self.warmup_ref_audio).is_file():
                raise FileNotFoundError("找不到 Ming 克隆模式的参考音频，请检查音色设置")

            # A refused loopback connection on Windows can otherwise take
            # longer than the desktop's cancellation grace period.
            if cancelled():
                raise RuntimeError("Ming 启动已取消")
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(STARTUP_PROBE_SEC)
                if probe.connect_ex((HOST, self.port)) == 0:
                    raise RuntimeError(f"端口 {self.port} 已被占用，请更换端口或勾选「连接已有本机服务」")
            if cancelled():
                raise RuntimeError("Ming 启动已取消")

            server_script = Path(__file__).resolve().with_name("server.py")
            cmd = [
                str(py),
                "-u",
                str(server_script),
                "--model-dir",
                self.model_dir,
                "--upstream-dir",
                self.upstream_dir,
                "--host",
                HOST,
                "--port",
                str(self.port),
                "--device",
                self.device,
            ]
            if not self.compile_flow:
                cmd.append("--no-compile-flow")
            from voice.win_process import CREATE_NO_WINDOW, CREATE_SUSPENDED, WindowsJob

            # No reference transcript, reference path or session secret in argv.
            cmd.append("--managed")
            self._instance = secrets.token_hex(16)
            self._token = secrets.token_urlsafe(32)
            startup = dict(instance=self._instance, token=self._token,
                           mode=self.warmup_mode, target_language=self.warmup_target_language)
            if self.warmup_ref_audio and Path(self.warmup_ref_audio).is_file():
                startup.update(ref_audio=self.warmup_ref_audio, ref_text=self.warmup_ref_text)
            if self.warmup_speaker_audio and Path(self.warmup_speaker_audio).is_file():
                startup["speaker_ref_audio"] = self.warmup_speaker_audio
            if self.warmup_instruction:
                startup["instruction"] = self.warmup_instruction

            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                self._log_file = self.log_path.open("ab")
            except OSError:
                raise RuntimeError("无法打开 Ming 服务日志，请检查配置目录的写入权限") from None
            try:
                self._job = WindowsJob()
                self._proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=self._log_file,
                    stderr=subprocess.STDOUT,
                    creationflags=CREATE_NO_WINDOW | CREATE_SUSPENDED,
                    env=_server_environment(),
                )
                try:
                    self._job.adopt_suspended(self._proc.pid)
                    self._proc.stdin.write(json.dumps(startup, ensure_ascii=False).encode("utf-8"))
                finally:
                    self._proc.stdin.close()
            except (OSError, ValueError, RuntimeError):
                self.stop()
                raise RuntimeError("无法启动 Ming 服务进程，请检查 Python 解释器和执行权限") from None

            outcome = "failed"
            try:
                deadline = time.monotonic() + STARTUP_TIMEOUT_SEC
                while time.monotonic() < deadline:
                    if cancelled():
                        outcome = "cancelled"
                        raise RuntimeError("Ming 启动已取消")
                    if (code := self._proc.poll()) is not None:
                        raise RuntimeError(f"Ming 服务进程提前退出（退出码 {code}），请检查独立 Python 环境和模型设置")
                    info = self._health(timeout=2.0, cancelled=cancelled)
                    if cancelled():
                        outcome = "cancelled"
                        raise RuntimeError("Ming 启动已取消")
                    phase = info.get("stage") if info else None
                    if isinstance(phase, str) and phase in _STAGES:
                        self.startup_stage = _STAGES[phase]
                    if info and info.get("ready") is True and self._proc.poll() is None:
                        self._ready = True
                        outcome = "ready"
                        return
                    time.sleep(0.2)
                outcome = "timeout"
                raise TimeoutError(f"Ming {self.startup_stage}超时（{int(STARTUP_TIMEOUT_SEC)}s），请检查模型加载和显存余量")
            finally:
                # Include interpreter startup and the health handshake. Only
                # record fixed labels, never arguments or remote error text.
                try:
                    line = f"[ming-tiny] startup={outcome} elapsed={time.monotonic() - started:.2f}s\n"
                    self._log_file.write(line.encode("ascii"))
                    self._log_file.flush()
                except OSError:
                    pass
                if not self._ready:
                    self.stop()

    def cancel_active(self, *, request_tag: object | None = None) -> bool:
        with self._active_lock:
            if request_tag is not None and self._active_tag != request_tag:
                return False
            req_id = self._active_req_id
            conn = self._active_conn
        if req_id is None and conn is None:
            return False
        # Notify server to stop GPU decoding immediately.
        if req_id:
            try:
                body = json.dumps({"request_id": req_id}).encode("utf-8")
                self._control("/cancel", body)
            except Exception:
                pass
        if conn is not None:
            try:
                if conn.sock is not None:
                    conn.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except Exception:
                pass
        return True

    def stream_pcm24k(
        self,
        payload: dict,
        *,
        request_tag: object | None = None,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> Iterator[bytes]:
        """Request streaming 44.1 kHz PCM from the server and yield continuous 24 kHz mono s16le chunks."""
        self._check_managed_process()
        req_id = f"ming-{time.monotonic_ns()}"
        body = json.dumps({**payload, "request_id": req_id}, ensure_ascii=False).encode("utf-8")
        conn = http.client.HTTPConnection(HOST, self.port, timeout=REQUEST_TIMEOUT_SEC)
        with self._active_lock:
            self._active_conn = conn
            self._active_req_id = req_id
            self._active_tag = request_tag

        try:
            if cancelled():
                return
            self._post(conn, "/synthesize_stream", body)
            # Prepare the standard NumPy filter while the server generates
            # audio. Only a nonstandard external rate needs scipy.signal.
            resampler = ContinuousResampler()
            resp = conn.getresponse()
            if resp.status != 200:
                raise _http_error("合成", resp)

            src_rate = int(resp.getheader("X-Sample-Rate") or MING_SAMPLE_RATE)
            if src_rate != MING_SAMPLE_RATE:
                resampler = ContinuousResampler(src_rate=src_rate, dst_rate=VOICE_PLAY_RATE)
            carry = b""

            while not cancelled():
                # read(n) waits across HTTP chunks to fill n bytes. A short
                # refill would then wait for the next inference block.
                raw = resp.read1(16_384)
                if not raw:
                    break
                buf = carry + raw
                if len(buf) % 2:
                    carry = buf[-1:]
                    buf = buf[:-1]
                else:
                    carry = b""
                if not buf:
                    continue
                out_f = resampler.process(_pcm16_to_float(buf), final=False)
                out_b = _float_to_pcm16(out_f)
                if out_b and not cancelled():
                    yield out_b

            if not cancelled():
                if carry:
                    raise ValueError("Ming 返回了不完整的 PCM 音频")
                tail_f = resampler.process(_pcm16_to_float(b""), final=True)
                tail_b = _float_to_pcm16(tail_f)
                if tail_b and not cancelled():
                    yield tail_b
        except (OSError, http.client.HTTPException):
            if cancelled():
                return
            raise
        finally:
            with self._active_lock:
                if self._active_conn is conn:
                    self._active_conn = None
                    self._active_req_id = None
                    self._active_tag = None
            try:
                conn.close()
            except Exception:
                pass

    def synthesize_wav(self, payload: dict) -> bytes:
        """Fetch a complete 44.1 kHz PCM WAV (for Voice worker / whole-WAV compatibility)."""
        self._check_managed_process()
        req_id = f"ming-wav-{time.monotonic_ns()}"
        body = json.dumps({**payload, "request_id": req_id}, ensure_ascii=False).encode("utf-8")
        conn = http.client.HTTPConnection(HOST, self.port, timeout=REQUEST_TIMEOUT_SEC)
        try:
            self._post(conn, "/synthesize", body)
            resp = conn.getresponse()
            if resp.status != 200:
                raise _http_error("合成", resp)
            return resp.read()
        finally:
            conn.close()

    def stop(self) -> None:
        with self._lock:
            ready, self._ready = self._ready, False
            self.cancel_active()
            proc = self._proc
            pending_job = False
            try:
                if proc is not None and not self.external and proc.poll() is None:
                    if ready:
                        try:
                            self._control("/shutdown", b"{}")
                            proc.wait(timeout=5.0)
                        except (OSError, RuntimeError, http.client.HTTPException, subprocess.TimeoutExpired):
                            pass
                # A venv launcher can exit before its Python child gives up
                # the port. Wait for the job before killing the launcher.
                if self._job is not None and (terminate := getattr(self._job, "terminate_and_wait", None)):
                    try:
                        terminate(timeout=3.0)
                    except TimeoutError:
                        pending_job = True
                        raise
                # Older hosts and processes that failed adoption still need
                # a direct stop. Preserve unconfirmed handles across a retry.
                if proc is not None and not self.external and proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3.0)
            finally:
                self._instance = self._token = ""
                if self._log_file is not None:
                    try:
                        self._log_file.close()
                    except OSError:
                        pass
                    self._log_file = None
                if self._job is not None and not pending_job:
                    self._job.close()
                    self._job = None
            self._proc = None
