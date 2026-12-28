# 开发一个渠道插件

要把 Voice 接到自己的聊天平台，先实现文字收发，再逐项开启所需功能。平台账号登录、权限校验、消息收发和编解码由插件处理。无需安装 Discord SDK 或修改 Voice。插件与本机程序权限相同，请只安装可信代码。

## 先在本机跑通

1. 复制 [examples/channel](../examples/channel/voice_room.py) 里的两个文件。用 Plugins.exe 选该文件夹安装，或在源码根目录运行下列命令。源码安装需要构建工具，可能访问包索引。
2. 完全退出并重开 Voice，选择渠道 `example-room`，打开配置，保留示例空间、用户和两个频道，在示例消息填 `!status` 后保存。选择已配置的 Agent，点击连接。也可安装[内存计数器](plugins.md)选 `demo-count`，把示例消息改为 `Voice 123` 测试回复。
3. 示例把发送结果写入内存，断开时清空。点击发送到默认文字频道可验证回执。示例不会连接真实聊天平台。普通对话仍会交给选定的 Agent，测试时建议使用本地计数器并保持扩展关闭。

```powershell
.\.venv\Scripts\python.exe -m pip install .\examples\channel
.\.venv\Scripts\python.exe -B .\tools\check_plugin.py channel example-room
```

检查器只校验入口、字段、能力依赖和签名，不登录。仓库中可运行 `python -B -m unittest discover -s tests -p "test_channel*.py"` 测试真实会话、模拟收发和媒体链路。

## 接到自己的平台

修改 [pyproject.toml](../examples/channel/pyproject.toml) 中的发行包名、模块名和 `voice.v1.channel` 入口名，确保不会与已安装插件重名。保留示例的 `fields()`、`configure(options)` 结构，在 `async start()` 中登录并核对目标，在 `async close()` 中关闭订阅和客户端。只在配置中保存凭据引用，避免将令牌放进表单、日志或事件。

- 接收时用平台 SDK 已验证的空间、账号、频道和消息 ID 调用 `receive`。从其他线程回调时用事件循环的 `call_soon_threadsafe`。过滤机器人回声、陌生人和未授权频道，标注转发消息。接入多个用户前请先设计用户隔离，Voice 默认每个配置频道有一份会话历史。
- 发送时将 `_publish` 换成 SDK 调用，等平台确认所有分段成功才返回消息 ID。按平台规则关闭自动提及，限制重试，避免重复投递。失败时用原请求 `id` 回传 `{"type":"notice","failed":true,"id":"…"}`。部分送达也应提示用户核对。
- 仅单向发送可只提供 `deliver(text)`。最小的双向文字插件提供异步生成器 `events()` 和 `deliver(text)` 即可。多频道使用 `send_event(event)` 读取 `channel`，不要丢掉目的地。详见[基础事件表](plugins.md#渠道)。
- `profiles` 是按顺序排列的配置名到 `ProfileConfig` 的映射。首项是手动发送目标。可直接创建 `ProfileConfig("work", channel_id="team/10")`，或调用 `voice.channel_api.channel_profiles(options)` 解析示例字段。事件中省略 `channel` 会使用首项。未知频道会被忽略。
- `CaptureSource.CHANNEL_TEXT`、`CHANNEL_VOICE`、`PlaybackSink.CHANNEL` 和 `turn.channel_id` 可直接使用。为兼容 v1，枚举序列化值和旧属性保持不变。

## 按需声明能力

在插件类上提供 `capabilities` 集合。旧版基础渠道无需声明。高级功能使用 `events()` 和 `send_event(event)`。需要回执或扩展的插件在核验连接后先发 `{"type":"ready"}`。

| 能力 | 插件承诺和 Voice 行为 |
|---|---|
| `owner` | 只上报经过平台验证的绑定用户输入，包括音频、表情和控制事件。Voice 无法替插件验证账号。 |
| `commands` | 需 `owner`。支持 `!status`、`!stop`、`!new`、`!channel`、`!model`、`!provider`、`!effort`、`!asr`、`!bargein` 和 `!outdoor`。默认用普通文字反馈。转发和附件不执行文字指令。仅接收模式不执行命令。 |
| `panel` | 配合 `commands`，改收 `panel` 事件，含摘要 `text`、选项和 `scope`。交互时把原 `scope` 随文字命令回传，过期面板只刷新。可用 `voice.channel_settings.fields()` 生成设置项，再用 `PanelSettings` 加载别名和快捷档位。第三方远程选择只在当前连接生效。 |
| `post` | 连接期间支持面板发往默认频道。等平台确认后回传 `{"type":"sent","id":"原请求编号"}`。60 秒未确认会提示核对，不自动重发。 |
| `extensions` | 需 `owner`、用户单独授权和带目标的回执。见[陪伴接入](channel-companion.md)。 |
| `barge` | 处理 `{"type":"barge","enabled":true}` 以同步插话设置。 |
| `ready` | 有明确就绪握手。仅实现基础收发的旧插件可以省略。 |

自动连接按插件独立保存，默认关闭。扩展授权绑定当前渠道配置。修改受众后请重新核对授权并重连。不要沿用示例中的能力声明，除非已在真实 SDK 中实现相应校验。尤其要在发送前再次检查主动投递授权，取消排队的旧通知，并按平台规则处理幂等性。

平台如支持实时通话可直接实现[音频事件](plugins.md#渠道)。按条发送语音可以用 [VoiceMessages 和附件接口](channel-media.md)。控制卡片、通话加入与离开、富文本、权限恢复等平台原生交互由插件实现。
