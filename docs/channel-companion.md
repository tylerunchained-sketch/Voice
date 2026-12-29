# 为第三方渠道接入陪伴扩展

普通聊天只需要[渠道插件接口](plugins.md#渠道)。接入陪伴扩展还需要平台验证发言者身份，且能确认哪条消息已经发给哪个收件人。只能获得群聊文本、无法可靠区分用户时，请不要声明这些能力。

## 绑定身份

渠道实例可用以下配置方式。插件应在 `fields()` 公开对应字段，供连接和离线管理使用。

```python
from voice.channel_api import channel_profiles

class Chat:
    capabilities = {"owner", "extensions"}
    voice_active = False

    def configure(self, options):
        self.guild = options["guild"]
        self.user = options["user"]
        self.profiles = channel_profiles(options)
```

| 字段 | 用途 |
| --- | --- |
| `guild` | 稳定的服务器或租户标识。私聊可使用绑定账号所在的独立命名空间 |
| `user` | 经过平台验证的对话人 ID |
| `channel`、`default_profile` | 默认文字频道 ID 和本地会话名，名称默认为 `default` |
| `profiles` | 其他文字频道，每行一个 `名称=频道 ID`，如 `reading=room:books` |
| `mode`、`voice` | 纯语音使用 `mode="voice"`，填写语音频道 ID。仅文字可用 `mode="text"` |

使用字符串 ID，长度 1 到 256 个可打印字符，首尾不能有空白。不要使用会变动的显示名称或登录凭据。每个频道内的消息 ID 必须唯一，允许非数字和无序标识。

连接前，用户需在渠道设置中勾选「允许此渠道使用扩展」，同时启用陪伴扩展并选择对话引擎。更改渠道配置后需重新授权并连接。插件必须在发出 `ready` 前核实目标，只转交来自所选空间、频道和用户的输入，包括语音和表情。转发消息需标记 `forwarded=True`，引用用 `reply_id` 指向同频道消息，普通文字带原始消息 `id`。

## 发送和回执

插件实现 `events()` 与 `send_event(event)`。连接时读取实例上的 `grants`，收到 `type="grants"` 后用新的 `grants` 整体替换。主动联系、提醒、陪看通知分别检查 `initiative`、`reminder`、`screen` 对应的频道列表。撤销授权或收到 `cancel_notice` 时取消待发项。普通回复不应触发额外提及。

发送含 `confirm` 的文字前，核对其中的 `target` 与实际发送对象一致，包括 `guild_id`、`user_id` 和 `channel_id`，同时核对 `purpose`。存在 `nonce` 时可用它去重。平台确认整条正文送达后，再通过 `events()` 回传以下事件。这里的 `message_id` 来自平台实际回执。

```python
receipt = dict(event["confirm"], type="sent", id=event["id"], message_id=message_id)
if "gen" in event:
    receipt["gen"] = event["gen"]
yield receipt
```

多段回复可补充有序的 `message_ids` 和 `spans`，前者首项等于 `message_id`，后者按 Python 字符下标提供每段的 `[起点, 长度]`。扩展只引用同一会话内已确认的正文。发送失败用 `{"type": "notice", "id": event["id"], "failed": True}`，无法确认时不要伪造回执或自动重发。

## 资料和兼容性

内置 QQ 获准使用扩展后，绑定本人的唯一私聊（`c2c`）使用 QQ 的会话名称，作为日常对话。无需修改 Discord 的日常和读书频道名称。切回 Discord 时原设置仍生效。QQ 不单设读书频道，仍可共用人格、偏好和书库。更换机器人或对话人会切换到各自的会话、记忆和提醒，电脑权限也需单独授权。

第三方渠道的会话、记忆、提醒及本机控制授权按平台及绑定受众隔离。相同用户和频道 ID 在不同插件中对应不同的资料。用户配置的助手人格、背景文字、书库及自选工作目录仍可能共用。Discord 保留原来的资料路径、授权码和数字消息校验。

源码仓库提供 `tests/test_companion_channels.py` 离线集成测试，用内存收件人验证回复确认、引用、跨平台隔离、提醒和主动联系。
