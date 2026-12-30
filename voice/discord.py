"""Optional Discord transport. The bot and audio devices have independent lifetimes."""
import asyncio
import base64
from contextlib import asynccontextmanager, suppress
import os
from pathlib import Path
import re
import shutil
import uuid

from . import discord_settings
from .agents import pipe_process, read_message, write_message
from .channel_api import BridgeActivity, ChannelReady
from .environment import DISCORD_KEY, access_key
from .models import ProfileConfig


def _id(value, field):
    value = str(value or "").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,19}", value):
        raise ValueError(f"请输入有效的 Discord {field} ID")
    return value


class Discord:
    platform_label = "Discord"
    capabilities = frozenset({"owner", "commands", "panel", "post", "extensions", "barge", "ready"})
    partial_replies = True

    def __init__(self):
        self.child = None
        self._token = None
        self.profiles = {}
        self.voice_enabled = self.voice_active = False
        self.can_speak = True
        self._notices = []
        self.grants = {}
        self.ready = ChannelReady()
        self._activity = BridgeActivity()
        self._lock = asyncio.Lock()

    @staticmethod
    def fields():
        return [
            dict(key="mode", section="连接", label="接入方式", type="choice", default="text",
                 choices=[("文字", "text"), ("语音", "voice"), ("文字与语音", "both")]),
            dict(key="guild", label="服务器 ID"),
            dict(key="user", label="接收消息和语音的用户 ID"),
            dict(key="channel", label="默认文字频道 ID"),
            dict(key="voice", label="语音频道 ID"),
            *discord_settings.fields(),
            dict(key="echo", section="消息", type="bool", label="将语音转录同步到所选文字频道"),
            dict(key="attachment_mode", label="来自指定用户的附件", type="choice", default="summary",
                 choices=[("仅文件名和说明", "summary"), ("向 Agent 附上临时链接", "links"),
                          ("保存到本机，把路径交给 Agent", "local")],
                 hint="仅处理消息自带附件。链接可访问文件，保存在本机的文件会留在所选目录。"),
            dict(key="attachment_folder", type="directory", label="附件保存目录（本地保存时使用）"),
            dict(key="node", section="程序与账号", type="file", label="Node.js 程序（可留空）"),
            dict(key="token_file", type="file", absolute=True, label="已有机器人 .env 文件（可选）",
                 hint="只填写文件路径。连接或发送时由 Discord 桥读取 VOICE_DISCORD_TOKEN 或 DISCORD_TOKEN。"
                      "留空使用 Voice 进程的 VOICE_DISCORD_TOKEN 环境变量。"),
        ]

    def configure(self, options):
        self.options = options
        mode = options.get("mode", "text")
        if mode not in ("voice", "text", "both"):
            raise ValueError("请选择 Discord 文字、语音或两者")
        self.guild = _id(options.get("guild"), "服务器")
        self.user = _id(options.get("user"), "用户")
        self.voice_enabled = mode != "text"
        self.voice = _id(options.get("voice"), "语音频道") if self.voice_enabled else ""
        self.text_enabled = mode != "voice"
        self.attachment_mode = options.get("attachment_mode", "summary")
        self.attachment_folder = options.get("attachment_folder", "")
        if (self.text_enabled and self.attachment_mode == "local"
                and not (self.attachment_folder and Path(self.attachment_folder).is_dir())):
            raise ValueError("请先指定有效的附件保存目录")
        self.echo = self.text_enabled and bool(options.get("echo"))
        self.barge = True
        self.receive_only = False
        channel = _id(options.get("channel"), "文字频道") if self.text_enabled else ""
        default = options.get("default_profile", "").strip() or "default"
        self.profiles = {default: ProfileConfig(default, channel, self.voice)}
        self.channels = [channel] if channel else []
        if self.text_enabled:
            for name, raw in discord_settings.pairs(options.get("profiles", ""), "文字频道").items():
                value = _id(raw, "文字频道")
                if name in self.profiles or value in self.channels:
                    raise ValueError("频道名称和 ID 不能重复或为空")
                self.profiles[name] = ProfileConfig(name, value, self.voice, name)
                self.channels.append(value)
        self.panel = discord_settings.PanelSettings(self.profiles, options if self.text_enabled else {
            "use_presets": options.get("use_presets", False),
        })

    def start(self):
        self._token = None if self.options.get("token_file") else access_key(DISCORD_KEY)

    @asynccontextmanager
    async def _open(self, *, send_only=False):
        root = Path(__file__).with_name("bridge")
        bundled = root / "node.exe"
        program = self.options.get("node") or (bundled if bundled.is_file() else shutil.which("node.exe"))
        if not program or not Path(program).is_file():
            raise ValueError("请安装 Node.js 22.12 或更高版本，或选择 node.exe")
        if not (root / "node_modules" / "discord.js").is_dir():
            raise ValueError("请先安装 Discord 桥的依赖，详见 Discord 接入说明")
        env = {k: os.environ[k] for k in ("SystemRoot", "PATH", "TEMP", "TMP", "USERPROFILE") if k in os.environ}
        file = (self.options.get("token_file") or "").strip()
        if file:
            path = Path(file)
            if not path.is_absolute() or not path.is_file():
                raise ValueError("请选择本机已有的 .env 文件，使用完整路径。")
            env["VOICE_DISCORD_TOKEN_FILE"] = str(path)
        elif self._token:
            env[DISCORD_KEY] = self._token
        else:
            raise ValueError("请在设置中选择 .env 文件或在本机设置 VOICE_DISCORD_TOKEN 后重新打开 Voice")
        async with pipe_process([str(program), str(root / "bridge.cjs")], root, env=env) as child:
            self.child = child
            try:
                channels = self.channels[:1] if send_only else self.channels
                await write_message(child, dict(type="connect", guild=self.guild, channels=channels,
                                                voice="" if send_only else self.voice, user=self.user,
                                                barge=self.barge, sendOnly=send_only, lifecycle=not send_only,
                                                receiveOnly=self.receive_only and not send_only,
                                                **({"grants": self.grants} if self.grants and not send_only else {})))
                self._notices.clear()
                async with asyncio.timeout(45):
                    while (first := await self._read()).get("type") == "notice":
                        self._notices.append(first)
                if first.get("type") != "ready":
                    raise RuntimeError("Discord 未确认连接")
                self.voice_active = bool(first.get("voiceActive"))
                self.can_speak = first.get("canSpeak", True)
                self.ready.set()
                yield child
            finally:
                self.ready.clear()
                self.voice_active = False
                self.child = None
                # Detach before waiting for the final write. A sender waiting on
                # this lock must never continue on a new connection.
                with suppress(OSError, RuntimeError, TimeoutError):
                    async with asyncio.timeout(1), self._lock:
                        await write_message(child, {"type": "close"})
                with suppress(OSError, RuntimeError, TimeoutError):
                    await asyncio.wait_for(child.wait(), 2)

    async def _read(self):
        event = await read_message(self.child)
        if event.get("type") == "error":
            raise RuntimeError(event.get("message") or "Discord 连接中断")
        if event.get("type") == "audio":
            event["pcm"] = base64.b64decode(event["pcm"], validate=True)
        return event

    async def deliver(self, text):
        if not self.text_enabled:
            raise ValueError("请先选择文字频道")
        message_id = uuid.uuid4().hex
        async with self._open(send_only=True):
            async with asyncio.timeout(60):
                await self.send_event(dict(type="text", channel=self.channels[0], id=message_id, text=text))
                while True:
                    event = await self._read()
                    if event.get("id") == message_id:
                        if event.get("type") == "sent":
                            return
                        if event.get("failed"):
                            raise RuntimeError(event.get("message") or "Discord 发送失败")

    async def events(self):
        async with self._open():
            yield {"type": "ready", "voiceActive": self.voice_active}
            for notice in self._notices:
                yield notice
            while True:
                event = await self._read()
                if self._activity.receive(event):
                    continue
                if event.get("type") == "voice":
                    self.voice_active = bool(event.get("active"))
                    self.can_speak = event.get("canSpeak", True)
                if event.get("type") in ("text", "reaction") and event.get("channel") not in self.channels:
                    continue
                if event.get("type") == "audio" and not self.voice_enabled:
                    continue
                yield event

    async def _confirm_idle(self, token):
        return await self._activity.confirm(self.child, token)

    async def close(self):
        self._token = None

    async def send_event(self, event):
        child = self.child
        data = dict(event)
        if data["type"] in ("text", "panel"):
            if data["channel"] not in self.channels:
                raise ValueError("未选择该 Discord 文字频道")
            data.setdefault("id", uuid.uuid4().hex)
        if data["type"] == "pcm":
            data["pcm"] = base64.b64encode(data["pcm"]).decode("ascii")
        async with self._lock:
            if not child or child is not self.child or not self.ready.is_set():
                raise RuntimeError("Discord 尚未连接")
            await write_message(child, data)
