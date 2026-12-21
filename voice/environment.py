"""Profile selection and the process environment for local Voice components."""
from contextlib import contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import re
import sys

CHAT_KEY = "VOICE_CHAT_API_KEY"
DISCORD_KEY = "VOICE_DISCORD_TOKEN"
KEYS = (CHAT_KEY, DISCORD_KEY)
_access = ContextVar("voice_adapter_keys", default=None)


def plain_environment():
    return {key: value for key, value in os.environ.items() if key.upper() not in KEYS}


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


def profile_name():
    """A distribution may opt into a separate local profile without modifying any source."""
    runtime = Path(sys.executable).resolve().parent
    marker = runtime.parent / "Voice.profile"
    if runtime.name.casefold() != "runtime" or not marker.exists():
        return ""
    name = marker.read_text(encoding="utf-8-sig").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
        raise ValueError("Voice.profile 需要一个仅含字母、数字、下划线或短横线的名称")
    return name
