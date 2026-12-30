"""Optional features of a v1 channel. Basic events/deliver plugins need no declarations."""
import asyncio

from .channel_settings import pairs
from .models import ProfileConfig, valid_channel_id


class ChannelReady(asyncio.Event):
    """Retain Event.wait() for senders and also wake status readers on disconnect."""

    def __init__(self):
        super().__init__()
        self.revision = 0
        self.disconnected = asyncio.Event()
        self.disconnected.set()

    def set(self):
        if not self.is_set():
            self.revision += 1
        self.disconnected.clear()
        super().set()

    def clear(self):
        if self.is_set():
            self.revision += 1
        super().clear()
        self.disconnected.set()


class BridgeActivity:
    """Private Node pipe barrier. The ordinary listener remains the only reader."""

    def __init__(self):
        self.online = True
        self.busy = False
        self.changed = None
        self._token = self._answer = None

    def receive(self, event):
        if event.get("type") != "_activity":
            return False
        self.online = event.get("online") is True
        self.busy = event.get("busy") is not False
        if self.changed:
            self.changed()
        if self._answer and event.get("token") == self._token and not self._answer.done():
            self._answer.set_result(self.online and not self.busy)
        return True

    async def confirm(self, child, token):
        from .agents import write_message

        self._token = token
        self._answer = asyncio.get_running_loop().create_future()
        try:
            await write_message(child, dict(type="_idle_check", token=token))
            return await self._answer
        finally:
            self._answer = self._token = None


def capabilities(channel, name):
    # Built-in registration also applies to an older Discord transport without metadata.
    if name == "discord":
        from .discord import Discord
        return Discord.capabilities
    flags = getattr(channel, "capabilities", ())
    if isinstance(flags, str):
        raise ValueError("渠道 capabilities 应为集合或列表")
    flags = frozenset(flags)
    if flags & {"commands", "extensions"} and "owner" not in flags:
        raise ValueError("远程控制和扩展需要渠道验证绑定用户并声明 owner")
    if flags & {"commands", "extensions", "post", "barge", "panel"}:
        if not all(callable(getattr(channel, key, None)) for key in ("events", "send_event")):
            raise ValueError("高级渠道功能需要 events 和 send_event")
    return flags


def _audience_options(name, options, adapter=None):
    # Resolve built-in defaults only at the audience boundary. Settings and
    # their extension-grant fingerprint must retain exactly the saved fields.
    if "channel" not in options and name in (None, "qq"):
        from .qq import QQ, bound_options
        if name == "qq" or type(adapter) is QQ:
            return bound_options(options) or options
    return options


def extension_identity(name, options, profile):
    """The same allowlist for local management and live sessions. Never pass full options."""
    options = _audience_options(name, options)
    audience = {k: options.get(k, "") for k in
                ("guild", "user", "channel", "profiles", "default_profile", "mode", "voice")}
    if name == "discord":
        return dict(profile=profile, discord=audience)
    fields = {k: v if isinstance(v, str) else "" for k, v in audience.items()}
    return dict(profile=profile, channel=dict(name=name, **fields))


def channel_profiles(options):
    """Build routes from the public audience fields used by the extension manager."""
    if not all(isinstance(options.get(key, ""), str)
               for key in ("default_profile", "channel", "voice", "profiles", "mode")):
        raise ValueError("请使用字符串配置频道映射")
    default = options.get("default_profile", "").strip() or "default"
    voice = options.get("voice", "")
    voice_only = options.get("mode") == "voice"
    routes = {default: "" if voice_only else options.get("channel", "")}
    if not voice_only:
        for key, address in pairs(options.get("profiles", ""), "文字频道").items():
            if key in routes or address in routes.values():
                raise ValueError("频道名称和 ID 不能重复")
            routes[key] = address
    if (not all(valid_channel_id(key) for key in routes)
            or not all(valid_channel_id(voice if voice_only else v) for v in routes.values())):
        raise ValueError("请配置有效的频道名称和 ID")
    return {key: ProfileConfig(key, address, voice) for key, address in routes.items()}


def validate_audience(channel, profiles, options, *, name=None):
    """An extension grant cannot be redirected by different live route bindings."""
    options = _audience_options(name, options, channel)
    expected = channel_profiles(options)
    if not isinstance(getattr(channel, "voice_active", None), bool):
        raise ValueError("支持扩展的渠道需要提供 voice_active，纯文字渠道请设为 False")
    if (not all(valid_channel_id(options.get(k)) and getattr(channel, k, None) == options[k]
                for k in ("guild", "user"))
            or list(profiles) != list(expected)
            or any(p.profile_id != k or p.channel_id != expected[k].channel_id
                   or p.voice_channel_id != expected[k].voice_channel_id for k, p in profiles.items())):
        raise ValueError("渠道绑定用户或频道与扩展授权配置不符")
