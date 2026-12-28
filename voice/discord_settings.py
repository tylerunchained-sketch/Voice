"""Compatibility imports for the v1 Discord panel."""
from . import channel_settings
from .channel_settings import (EFFORTS, PROVIDERS, PanelSettings, asr_alias_resolution,
                               asr_command_targets, asr_name, pairs, provider_name,
                               unique_asr_aliases)


def fields():
    return channel_settings.fields(model_fields=[
        dict(key="use_presets", section="模型与面板", type="bool", label="频道切换后端时沿用本机命令行配置",
             hint="仅使用内置后端的程序路径和模型选项。自定义后端及附加启动参数不参与切换。"),
        dict(key="shared_models", type="bool", label="所有频道共用模型和后端，并记住面板选择",
             hint="模型、后端同步，思考等级按频道分别记住。只修改 Discord，不改变桌面聊天。"),
        dict(key="panel_provider", label="共享后端（留空跟随桌面）", type="choice", default="",
             choices=[("跟随桌面", ""), ("Codex", "codex"), ("Antigravity", "agy"), ("Claude Code", "claude")]),
        dict(key="panel_models", label="共享模型（每行 后端=模型 ID）", type="text",
             hint="例如 codex=模型名称。留空时使用对应后端的配置。chat_api 表示对话 API。custom 仅调整已选自定义程序的模型。"),
    ])
