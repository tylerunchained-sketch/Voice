"""Extension configuration and explicit role to channel bindings."""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from .channel_ids import ChannelIds


SITES = ("bilibili", "youtube", "xiaohongshu", "reddit", "x")


def data_root():
    from voice import environment

    if hasattr(environment, "data_root"):
        return environment.data_root()
    # Standalone Companion packages can run on older Voice hosts.
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "VoiceFramework"


def fields():
    def flag(key, label, default=False, **more):
        return dict(key=key, type="bool", label=label, default=default, **more)

    return [
        flag("enabled", "启用陪伴扩展", section="基本", hint="应用于所选渠道的指定用户。首次使用自动创建空白资料。"),
        dict(key="name", label="助手称呼", default="助手"),
        dict(key="timezone", format="timezone", label="时区（留空使用系统设置）",
             hint="使用 IANA 名称，例如 Europe/London。日记、提醒和联系时间按此设置计算。"),
        dict(key="persona", section="资料", label="人格与说话习惯", type="text"),
        dict(key="portrait", label="自画像和背景资料", type="text"),
        flag("reuse_persona", "连续语音时复用人格与自画像", True,
             hint="适用于仅使用已启用工具的 Codex 日常语音。首次、重连或资料变化时照常提供全文。关闭后每轮都直接提供全文。"),
        dict(key="profile_topics", label="本人资料所用的主题（每行一个）", type="text",
             hint="只取最新、未撤回的版本。例如「平时口味」。开启原话与资料后用于日常和读书，暂停自动记忆时停用。"),
        dict(key="background", format="topics", label="按话题补充的背景资料（可选）", type="text",
             hint='填写 JSON 数组，例如 [{"terms":["帆船"],"text":"周末练习航海"}]。留空时读取本机账号的 background.json。'),
        dict(key="directory", section="会话", label="资料目录（留空自动创建）", type="directory", absolute=True),
        dict(key="daily_profile", label="日常频道名称（留空使用默认频道）"),
        dict(key="reading_profile", label="读书频道名称（留空使用名为 reading 的频道）",
             hint="日常与读书可共享原话和长期记忆。其他频道保留独立会话，不加入记忆。"),
        dict(key="workspace", label="日常与读书工作目录（留空使用独立目录）", type="directory", absolute=True),
        dict(key="technical_workspace", label="技术讨论工作目录（留空跟随对话引擎）", type="directory", absolute=True),
        dict(key="codex_home", label="日常与读书的 Codex 主目录（不复制登录信息）", type="directory", absolute=True),
        dict(key="technical_home", label="技术讨论的 Codex 主目录（留空跟随本机客户端）", type="directory", absolute=True),
        dict(key="previous_workspace", label="日常和读书的原工作目录（仅恢复已有会话）", type="directory", absolute=True,
             hint="已有会话最后一次使用其他目录时填写。恢复时切回上方日常目录。"),
        flag("native_memories", "日常和读书启用 Codex 原生记忆",
             hint="由 Codex 自行存储、整理和检索。与本机陪伴记忆独立，暂停或撤回本机记忆不会清除客户端历史。"),
        flag("controlled", "日常与阅读仅使用已启用的工具", True,
             hint="限定 Codex 可用的本机工具。独处和私下回顾始终使用专属工具。"),
        dict(key="computer_binding", label="日常电脑授权码（留空关闭）",
             hint="仅供本人私用。允许读取本机文件和诊断、打开非系统文件或程序。不能直接写入文件。读取内容可能交给模型。详见陪伴说明。"),
        flag("search", "允许日常 Codex 会话使用公开搜索"),
        flag("dialogue", "本机保留日常原文与已送达的回复", True, section="记忆与书库"),
        flag("facts", "从本人的日常陈述中整理个人档案",
             hint="需开启日常原文。可在日常提议，日常与读书共用当前事实。开启回顾后空闲三分钟按批整理，会使用模型额度。"
                  "启用前的原文需从陪伴面板另行选择整理。"),
        flag("profile_bridge", "允许已绑定的本机桌面助手查阅和补充个人档案",
             hint="需开启个人档案并核对本机绑定。桌面助手只提交个人事实，不读取完整日常对话。"),
        flag("quotes", "保留自己指定或助手选留的原话与资料", True),
        flag("notes", "允许助手留下长期记忆并回顾上下文", True),
        flag("review", "空闲时在主会话进行私下回顾", True),
        flag("reading", "读书频道可阅读授权目录中的书", True),
        dict(key="library", label="书库目录（留空使用新建书库）", type="directory", absolute=True),
        flag("afterimage", "接入 Afterimage", section="影视记忆",
             hint="在日常和读书对话中允许模型按观看进度查询影视索引、字幕和画面。"),
        dict(key="afterimage_program", label="Afterimage 程序", type="file", absolute=True,
             hint="选择可信的 Afterimage-CLI.exe 或源码根目录的 Afterimage.cmd。"),
        dict(key="afterimage_home", label="影视资料库（留空用 Afterimage 默认目录）", type="directory", absolute=True,
             hint="选择包含 catalog.sqlite3 的目录，无需选择影片或模型。"),
        flag("reminders", "允许本人指令设置提醒并在对应频道提醒我",
             hint="到点会在所选日常或读书频道提及你。在线且空闲时也会轻声朗读。"),
        flag("view", "允许本人主动展示屏幕或当前窗口", section="陪看",
             hint="只在明确要求时把选定画面交给所选模型。可从陪伴面板随时停止。"),
        flag("screen_watch", "允许限时屏幕陪看与游戏模式",
             hint="主屏陪看每次一小时。游戏模式只看原窗口。无语音时在原频道发出开始和到期通知。"),
        dict(key="game_capture_interval", type="int", min=3, max=600, default=30, label="游戏模式截图间隔（秒）",
             hint="按此间隔采集游戏窗口并缓存在内存，相似画面自动去重。"),
        dict(key="game_send_interval", type="int", min=10, max=600, default=60, label="游戏模式批量发送间隔（秒）",
             hint="自动批量发送缓存画面的最短间隔，避免频繁打断对话。"),
        dict(key="screen_capture_interval", type="int", min=3, max=600, default=60, label="屏幕陪看截图间隔（秒）",
             hint="按此间隔采集主屏画面并缓存在内存，相似画面自动去重。"),
        dict(key="screen_send_interval", type="int", min=10, max=600, default=60, label="屏幕陪看批量发送间隔（秒）",
             hint="自动批量发送缓存画面的最短间隔，避免频繁打断对话。"),
        flag("watch_silent", "陪看自动发图时静默观察（不主动插话）", True,
             hint="开启后定时送达的画面只静默进入助手记忆，等你说话时自然接续。"),
        dict(key="game_exe", type="file", absolute=True, label="指定游戏程序（可选）",
             hint="选择后只允许文字指定的短时陪玩，不允许语音选择其他窗口。"),
        flag("worker_enabled", "允许空闲时独处和探索", section="独处"),
        dict(key="daily_topics", type="int", min=1, max=5, default=5, label="每日探索主题数"),
        flag("reflect", "独处时允许回顾已选留的原话"),
        flag("books", "独处时允许阅读本机书库"),
        dict(key="named_books", type="text", label="独处可用的指定材料（每行一个文件名）",
             hint="放在当前账号 reading 目录首层，UTF-8 纯文本，每份最多 256 KiB。"),
        flag("web", "允许独处时查阅公开百科"),
        flag("open_web", "允许独处时检索其他公开网页"),
        dict(key="browser_sites", type="text", allowed_lines=SITES, label="独处时允许的站点（每行一个）",
             hint="可选 bilibili、youtube、xiaohongshu、reddit、x。使用专用浏览器资料。"),
        dict(key="consult_sites", type="text", allowed_lines=SITES, label="本人对话可委托查阅的站点（每行一个）",
             hint="与独处站点分开。只在本人要求时检索，可查看正文、图文和评论。"),
        flag("recall_enabled", "日常会话可想起独处感想", True),
        flag("continuity_enabled", "延续已送达联系及对它的回复", True),
        flag("questions", "允许考虑主动联系、保留与放弃草稿"),
        flag("flexible_contact", "允许延迟联系与独立随想"),
        flag("delivery_enabled", "允许在日常频道主动联系我",
             hint="限已选服务器、本人和日常频道。该频道的其他成员也可能看见。"),
    ]


def normalize(options):
    merged = {spec["key"]: spec.get("default", "") for spec in fields()}
    merged.update(options)
    for name in ("browser_sites", "consult_sites", "named_books"):
        raw = merged[name]
        if isinstance(raw, str):
            merged[name] = list(dict.fromkeys(line.strip() for line in raw.splitlines() if line.strip()))
    if set(merged["browser_sites"] + merged["consult_sites"]).difference(SITES):
        raise ValueError("独处站点名称无效，请查看可选站点。")
    for name in ("directory", "workspace", "technical_workspace", "previous_workspace", "codex_home", "technical_home",
                 "library", "afterimage_program", "afterimage_home"):
        if merged[name] and not Path(merged[name]).is_absolute():
            raise ValueError("请使用完整本机目录。")
    return merged


def digest(values):
    return sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode("utf8")).hexdigest()


@dataclass
class Bindings:
    options: dict
    identity: dict

    def __post_init__(self):
        from voice.channel_settings import pairs

        if "channel" in self.identity:
            from voice.models import valid_channel_id
            cfg = self.identity["channel"]
            if ("discord" in self.identity or not valid_channel_id(cfg.get("name"))
                    or cfg["name"] == "discord"):
                raise ValueError("渠道身份无效。")
            self.ids = ChannelIds(cfg["name"])
        else:
            cfg = self.identity["discord"]
            self.ids = ChannelIds()
        self.cfg = cfg
        default = cfg.get("default_profile", "").strip() or "default"
        self.channels = {default: cfg.get("channel", "").strip()}
        if cfg.get("mode") != "voice":
            for name, channel in pairs(cfg.get("profiles", ""), "文字频道").items():
                if name in self.channels or channel in self.channels.values():
                    raise ValueError("请先核对渠道的频道映射。")
                self.channels[name] = channel
        else:
            self.channels[default] = ""
        # QQ has one owner DM. Keep the saved multi-room choices for other channels.
        if (self.ids.name == "qq" and cfg.get("channel") == "c2c"
                and cfg.get("mode", "") in ("", "text", "both") and not cfg.get("profiles")
                and not cfg.get("voice") and all(self.ids.valid(cfg.get(k)) for k in ("guild", "user"))
                and self.ids.valid(default)):
            self.daily, self.reading = default, ""
        else:
            self.daily = self.options["daily_profile"].strip() or default
            self.reading = self.options["reading_profile"].strip() or (
                "reading" if "reading" in self.channels and self.daily != "reading" else "")
        if self.daily == self.reading:
            raise ValueError("日常和读书必须选择不同的频道。")
        self.guild, self.user = (cfg.get(k, "").strip() for k in ("guild", "user"))
        self.target = dict(guild_id=self.guild, user_id=self.user, channel_id=self.channels.get(self.daily, ""))
        # Keep existing Discord workspaces and computer grants byte-for-byte.
        scope = [self.identity.get("profile", ""), self.target, cfg.get("voice") if
                 not self.target["channel_id"] else ""]
        if not self.ids.discord:
            scope.insert(0, self.ids.name)
        self.audience = digest(scope)
        self.mapped = bool(self.user and self.guild and self.daily in self.channels
                           and (not self.reading or self.reading in self.channels)
                           and (self.target["channel_id"] or cfg.get("voice")))
        if not self.ids.discord and self.mapped:
            recipients = [self.guild, self.user, *self.channels.values()]
            if cfg.get("mode") == "voice":
                recipients = [self.guild, self.user, cfg.get("voice")]
            self.mapped = all(map(self.ids.valid, recipients))

    def role(self, key):
        return "daily" if key == self.daily else "reading" if key == self.reading else "technical"

    @property
    def computer_code(self):
        if not self.mapped:
            return ""
        cfg = self.cfg
        # A rollback must never interpret a read/open grant as permission to write.
        return digest(["local-computer-read-open-v2", self.audience, self.daily, cfg.get("voice", ""), cfg.get("mode", "")])

    @property
    def computer_enabled(self):
        code = self.options.get("computer_binding")
        return bool(code and code == self.computer_code and self.options["controlled"])

    def slot(self, key):
        return self.role(key) + "-" + digest([key, self.channels[key]])[:24]

    @property
    def base(self):
        if self.options["directory"]:
            return Path(self.options["directory"])
        profile = self.identity.get("profile") or "default"
        if not re.fullmatch(r"[A-Za-z0-9_-]+", profile):
            raise ValueError("配置名称无效。")
        return data_root() / "Companion" / profile
