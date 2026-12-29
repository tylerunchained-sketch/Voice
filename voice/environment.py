"""Profile selection and the process environment for local Voice components."""
from codecs import BOM_UTF8
from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import re
import stat
import sys

CHAT_KEY = "VOICE_CHAT_API_KEY"
DISCORD_KEY = "VOICE_DISCORD_TOKEN"
KEYS = (CHAT_KEY, DISCORD_KEY)
_access = ContextVar("voice_adapter_keys", default=None)
_blas_keys = ("OPENBLAS_NUM_THREADS", "OPENBLAS_DEFAULT_NUM_THREADS", "GOTO_NUM_THREADS", "OMP_NUM_THREADS")
_worker_default = False


def configure_audio_worker():
    """Before NumPy/SciPy start their separate pools, avoid per-core buffers for short PCM blocks."""
    global _worker_default
    if not any(key in os.environ for key in _blas_keys):
        os.environ["OPENBLAS_NUM_THREADS"] = "1"
        _worker_default = True


def plain_environment():
    env = {key: value for key, value in os.environ.items() if key.upper() not in KEYS}
    # Agent commands and their descendants don't process our audio buffers.
    if _worker_default and env.get("OPENBLAS_NUM_THREADS") == "1":
        env.pop("OPENBLAS_NUM_THREADS")
    return env


def audio_environment():
    env = plain_environment()
    if not any(key in env for key in _blas_keys):
        env["OPENBLAS_NUM_THREADS"] = "1"
    return env


def requested_keys(message):
    """Called in the GUI process, just before writing an explicit request to its private pipe."""
    result = {}
    action = message["action"]
    agent = message.get("agent")
    agent = agent if isinstance(agent, dict) else {}
    options = agent.get("options")
    channel = message.get("channel")
    if (action in ("chat", "live", "connect") and agent.get("name") == "chat_api"
            and isinstance(options, dict) and options.get("auth") is True):
        result[CHAT_KEY] = os.environ.get(CHAT_KEY)
    if action in ("connect", "deliver") and isinstance(channel, dict) and channel.get("name") == "discord":
        selected = channel.get("options")
        if not isinstance(selected, dict) or not selected.get("token_file"):
            result[DISCORD_KEY] = os.environ.get(DISCORD_KEY)
    return result


@contextmanager
def selected_access(keys, *, component=None):
    # asyncio tasks inherit their own context. Never write a token into engine options
    # or change global os.environ while desktop and channel turns run concurrently.
    values = dict(keys) if isinstance(keys, dict) else {}
    if component is not None:
        key = {("agent", "chat_api"): CHAT_KEY, ("channel", "discord"): DISCORD_KEY}.get(component)
        values = {key: values[key]} if key in values else {}
    token = _access.set(values)
    try:
        yield
    finally:
        _access.reset(token)


def access_key(name):
    keys = _access.get()
    return os.environ.get(name) if keys is None else keys.get(name)


def _runtime_app() -> Path | None:
    runtime = Path(sys.executable).resolve().parent
    return runtime.parent if runtime.name.casefold() == "runtime" else None


def managed_root(app: Path | None = None) -> Path | None:
    """Inspect a package explicitly, or only the running embedded interpreter's package."""
    app = _runtime_app() if app is None else app.resolve()
    if app is None:
        return None
    marker = app / "Voice.home"
    # Only a missing marker means legacy mode. A broken link or failed read must
    # never send an installation back to the user's existing profile.
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Voice.home 必须是普通文件。")
    token = b"parent-v1"
    with marker.open("rb") as stream:
        value = stream.read(len(BOM_UTF8 + token + b"\r\n") + 1).removeprefix(BOM_UTF8)
    if value not in (token, token + b"\n", token + b"\r\n"):
        raise ValueError("Voice.home 只能包含 UTF-8 文本 parent-v1。")
    return app.parent


def data_root() -> Path:
    """Base for Voice-owned files, independent of other programs' user directories."""
    return managed_root() or Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "VoiceFramework"


def profile_name(app: Path | None = None):
    """A distribution may opt into a separate local profile without modifying any source."""
    app = _runtime_app() if app is None else app
    if app is None:
        return ""
    marker = app / "Voice.profile"
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return ""
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("Voice.profile 必须是普通文件。")
    name = marker.read_text(encoding="utf-8-sig").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError("Voice.profile 需要一个仅含字母、数字、下划线或短横线的名称")
    return name
