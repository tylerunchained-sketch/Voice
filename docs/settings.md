# VoiceCtl 设置和试运行

在 Windows 便携包里，从 `Voice.exe` 同级目录运行 `VoiceCtl.exe`。它和桌面面板使用同一份本机配置，面板开着时也能读写。首次接入可以先读[给 Agent 的快速指引](agent-quickstart.md)。

## 独立安装目录

需要让两份便携包各自保存数据时，为每份包准备一个单独、可写的安装根目录，把程序放在它的 `app` 子目录里。完全退出 Voice 后，在 `Voice.exe` 旁创建 UTF-8 纯文本文件 `Voice.home`，只写 `parent-v1`。可以带 BOM 和一个末尾换行。此文件不接受自定义路径，内容无效时会报错，避免打开旧配置。

例如程序位于 `D:\语音 助手\app\Voice.exe`，配置就保存在 `D:\语音 助手\Profiles\Voice.ini`。如果 `Voice.exe` 旁的 `Voice.profile` 写着 `trial`，则用 `Profiles\Voice-trial.ini`。默认下载的模型、Breeze 音色和日志、Ming 日志、陪伴资料分别放在安装根目录的 `Models`、`Breeze`、`MingTiny`、`Companion` 下。自己指定的模型、资料和凭据路径保持原样。

独立安装中的 Ming 会把 Torch 和 Triton 编译缓存写入 `MingTiny/Cache`。如果手动指定了编译缓存位置，仍按指定位置保存。

切换模式不会自动复制或删除原有数据。没有 `Voice.home` 的便携包和开发环境沿用原来的设置与数据位置。多份安装仍共用全局热键，切换前请先退出正在运行的那份。

## 后台管理

用目标目录中的 `VoiceCtl.exe app status` 查程序状态。原有的 `VoiceCtl.exe status` 仍用于[当前会话](#当前会话)，会话的 `token` 不能用作程序的 `instance`。具体操作见[后台检查与重启](agent-quickstart.md#后台检查与重启)。

| 命令 | 行为 |
| --- | --- |
| `app status` | 只查询。已停止或正在忙也能查询成功。 |
| `app start [--without-tts]` | 后台启动。已运行时保持原状，不唤起面板。 |
| `app stop [--dry-run] [--wait-idle 秒] [--instance ID]` | 请求正常退出。未指定实例且已经停止时无需操作。 |
| `app restart [--dry-run] [--wait-idle 秒] [--instance ID] [--without-tts]` | 退出后后台启动，保留手动卸载合成模型的状态。未指定实例且已经停止时等同启动。 |

`--instance` 使用刚查询到的实例标识，防止误停后来启动的进程。`--dry-run` 只预演，忙时也会拒绝。实际操作仍会重新检查。`--wait-idle` 接受 0 到 300 的整数秒，默认 0，不等待。另为退出和启动各留最多 15 秒，调用方的超时还应计入命令自身开销。`--without-tts` 仅影响新进程，原来的配置和频道自动连接选择仍有效。

便携版 VoiceCtl 不保存或转发临时环境变量 `VOICE_CHAT_API_KEY` 和 `VOICE_DISCORD_TOKEN`。仅靠这些临时凭据运行时，`app restart` 会以 `temporary_credentials` 拒绝重启。请保留当前进程，安排好沿用原启动方式后再退出。启动后按需检查频道是否已连接。

退出码 0 表示成功，1 表示拒绝或失败。读取 UTF-8 JSON 时先检查 `ok`，成功后再核对 `action` 和状态。失败响应只保证包含 `ok: false` 和 `error`。无法解析时先核对目录和命令支持情况。不要把查询失败当成已停止。

- `running`、`instance`、`version` 和 `panel_visible` 用来核对运行情况。停止时 `instance` 为 `null`。`changed` 表示是否发生变化，`dry_run` 表示是否为预演。
- `recording` 表示是否正在录音，`busy` 和 `blockers` 给出忙闲和阻塞原因。检查 `asr`、`tts` 下的 `engine`、`state`、`unloaded`，以及频道入口 `channel` 和连接状态 `channel_state`，再判断需要的功能是否就绪。

| `error` | 如何处理 |
| --- | --- |
| `busy`、`operation_in_progress` | 等待当前活动或另一条管理命令结束，再查状态。草稿交给用户处理。 |
| `instance_changed`、`instance_conflict`、`other_installation` | 核对当前实例和安装目录，保留实例保护。 |
| `control_unavailable`、`exit_timeout`、`start_timeout` | 控制接口无响应或等待超时。先重新查询，避免重复启停。 |
| `lock_error`、`no_tray` | 分别检查配置目录的访问权限、当前桌面会话的系统托盘。 |
| `unsupported` | 保存内容后从托盘退出旧版再升级。旧版命令行也可能不识别 `app`。 |

## 最短路径

在「设置」点「复制给 Agent」，把命令粘贴给能操作本机的 Agent，补充「帮我装 Qwen3-ASR，暂时只听写」。已经知道程序位置的 Agent 也可直接调用 `VoiceCtl.exe`。无需在 Voice 中指定同一个对话引擎。

全新配置不启用 TTS 或陪伴。只接入 ASR 就能听写、录音和转录。以下命令依次查询、预演、下载并验证识别模型。核对具体型号、来源和下载量后再执行第三条。

```powershell
.\VoiceCtl.exe guide --asr Qwen3-ASR
.\VoiceCtl.exe setup qwen3-asr --download --dry-run
.\VoiceCtl.exe setup qwen3-asr --download
```

要语音回复时，可用 `setup tts.windows` 启用本机系统音色，或用 `setup melo-zh-en --download` 下载中英文模型。用 `set engines tts=` 停用语音合成，收起朗读页和播放控件，保留模型文件和参数。已安装第三方合成插件或停用过合成引擎时，可在「设置 → 语音合成」重新选择引擎。首次使用也可从「添加功能…」启用。只需暂停播报时可用静音。

已有模型时可以离线完成。下面的路径是例子。

```powershell
.\VoiceCtl.exe detect "E:\Models"
.\VoiceCtl.exe setup auto --from "E:\Models\LocalVoice"
.\VoiceCtl.exe setup zipformer-en --archive "E:\Packages\zipformer.tar.bz2" --keep-selection
.\VoiceCtl.exe verify asr.transducer --language en --wav "E:\Examples\sample.wav" --expect hello
```

`setup` 先确定模型和参数，再执行实际推理，成功后才更新配置。只做一次选择或修改设置可以用 `set`。两者分别适用于「帮我接入并试一下」和「将已验证的选项切到这里」。

## 单独调整模型空闲时间

打开引擎的「配置 → 资源」，或用 VoiceCtl 查找 `idle_minutes`。只改这个字段会保留其余配置。默认 0 保持加载，1 到 1440 表示最后一次调用结束后等待的分钟数。下一次使用自动恢复，首次响应会慢一些。[适用引擎与操作说明](engines.md#空闲释放)。

```powershell
.\VoiceCtl.exe schema asr.qwen3_asr
.\VoiceCtl.exe set asr.qwen3_asr idle_minutes=10 --dry-run
.\VoiceCtl.exe set asr.qwen3_asr idle_minutes=10
.\VoiceCtl.exe get asr.qwen3_asr idle_minutes
```

改回 0 会停止计时，已释放的模型可在下次使用或点「加载」时恢复。也可以用 `VoiceCtl.exe undo` 和设置回执中的 `undo_id` 撤销。合成模型可独立设置，如 `tts.breeze` 或安装新版插件后的 `tts.ming-tiny`。请先用 `schema` 确认对应版本支持该字段。

## 让不同的 Agent 读取同一份接入计划

```powershell
.\VoiceCtl.exe guide
.\VoiceCtl.exe guide --asr "Qwen3-ASR 0.6B" --tts "MeloTTS"
.\VoiceCtl.exe guide --asr-dir "E:\Models\ASR" --tts-dir "E:\Models\TTS"
```

`guide` 按本机已安装的引擎、配套插件和公开下载项目生成 UTF-8 JSON。它不联网、不运行插件、不加载模型、不更改设置。参数可单独使用，也可把名称与对应目录一起提供。只传目录时按文件结构匹配。传入目录后，缺文件或目录不匹配都不会改用下载。名称按完整匹配处理，忽略大小写和常见的空格、连字符、下划线差异。无法确认的具体型号不会被同系列的其他版本替代。

先检查 `ok` 与 `guide_version`（当前为 1）。`selected` 为当前选择，`engines` 列出可用引擎，`recipes` 给出下载项的准确名称，`plans` 只含本次请求的类别。命令数组包括子命令和参数，调用同一个 VoiceCtl 时请逐项传递，路径和文件名保持为单个参数。

| `plans.asr.status` 或 `plans.tts.status` | 建议动作 |
|---|---|
| `planned` | 核对 `group`、具体型号、`source`、`download_bytes`。先运行 `dry_run`，确认无缺项再执行 `setup`。若已有选择，可先用 `verify_current` 检查是否满足需求 |
| `needs_input` | 查看 `note`、`missing`、`choices` 或 `schema`，补齐目录、运行环境、参考声音等 |
| `ambiguous` | 核对 `candidates`，改用准确的组名、模型短名或更具体的目录 |
| `install_plugin`、`restart_required` | 查看插件来源与所需文件，安装后完全退出并重开面板，再查 `guide` |
| `unknown` | 检查名称、支持的格式和 `entry_point`。另接模型可能需要兼容插件或[开发适配器](plugins.md) |

每次执行 `setup` 都会单独验证并保存。两种模型要分别预演，写入时可带本次预演的 `--if-revision`。成功后再处理另一项，避免复用过期的设置版本。保留每步的 `undo_id`，如果需要整体恢复，按相反顺序撤销。已下载的文件仍留在本机。

`companion.installed` 表示当前安装目录已注册陪伴扩展。`registration_pending` 为真时，面板与磁盘上的注册状态不同，需要重启 Voice。同名扩展更新也要重启，即使注册状态没变。

### 查询和试运行选项

| 命令或选项 | 结果 |
|---|---|
| `catalog` | 当前安装的 ASR、TTS，已有模型和下载来源。短名包括 `qwen3-asr`、`melo-zh-en`、`piper-en`、`zipformer-en` |
| `tts-skill`、`tts-skill 引擎名` | 查询当前选中或指定引擎的语气、标签和 Skill。用 `--known 版本号` 检查已读规则是否更新。见[编写和加载 Skill](plugins.md#给自己的-tts-配一份-skill) |
| `detect 目录` | 检查该目录、直接子目录和 models 层的常见结构。返回候选引擎、可推断参数、缺项和重名文件 |
| `setup 组名 --from 目录` | 从已有文件推断设置。目录型第三方插件可用 `model` 参数。多个权重用 `--option` 指定 |
| `setup 短名 --download` | 下载指定模型并验证。可用 `--models-dir` 选择父目录，已有完整模型优先复用 |
| `setup 短名 --archive 文件` | 按已知包结构离线导入。Piper 另需 `--lexicon 词典文件`。下载和导入均不覆盖已有的不完整目录 |
| `--dry-run` | 返回参数、计划和缺项，不下载、不推理、不写入 |
| `--verify-only` | 运行探测但保留原设置。已经准备的模型文件仍然留在磁盘 |
| `--keep-selection` | 通过验证后保存备用配置，当前引擎选择保持不变 |
| `--option 键=值`、`--options 参数.json` | 可重复传入单项，或传一个只含当前引擎参数的 JSON 对象。使用 `-` 从标准输入读取 |
| `verify asr`、`verify tts` | 用当前选择进行实际推理。也可以直接验证完整的设置组名 |
| `--language zh`、`--language en` | 选择测试语言。合成可以指定 `--text`，识别可以提供 `--wav` 和 `--expect`。耗时模型可调整 `--timeout` 秒数 |

合成探测在内存检查非空音频、采样率、峰值、首段时间和正常结束，不通过扬声器播放。识别探测默认借用 Windows 系统语音在内存生成样音，无需选中 TTS。没有合适的系统音色时，给 `setup` 或 `verify` 加 `--wav` 指定同语言的测试 WAV，即可完全跳过合成。命令只报告识别字数与预期文字是否命中，不回显该文件的转录。第三方引擎仍按自身配置处理输入。

`verification.reused` 表示是否复用了桌面已驻留的内置引擎。如果已有服务不能复用，试运行可能需要独立加载并占用额外资源。引擎的启动与首段延迟在 `load_ms`、`first_audio_ms`、`total_ms` 中记录。核对 `verification.engine` 和测试内容后再确认接入。失败时原选项保持不变。

## 表达规则（TTS Skill）

启用语音合成后，在「设置 → 语音合成 → 表达规则（TTS Skill）」查看所选引擎支持的语气、声音标签、规则来源、版本和正文。只读原文不用安装 Skill。纯文本引擎可以参考措辞和标点，不能靠导入规则增加语气指令或笑声。

1. 点「导入 Markdown…」，选择可信的本地 UTF-8 文件（`.md` 或 `.markdown`，最多 64 KiB）。Voice 只读取文字，不执行文件里的命令。规则会提供给你使用的对话模型，请先检查有无私人信息和无关指令。
2. 核对目标引擎和正文，再确认导入或替换。取消会保留原规则。Voice 按本机配置和引擎入口名保存预览时的副本，重开仍有效。源文件改动后需重新导入。共用同一引擎的模型使用同一份规则。
3. 想撤销自定义内容，点「恢复插件默认」，检查预览再确认。没有附带 Skill 时会显示协议用法或纯文本提示。导入和恢复都不改插件或模型目录。

Voice 中使用该引擎的对话从下一轮回复生效，已在生成的回复不改。频道仍用旧引擎时，点「加载」切换。外部 Agent 请用这里的「复制给 Agent」重新查询，切换引擎后也要重查。剪贴板只含说明和查询命令。

## 参数管理

```powershell
.\VoiceCtl.exe list
.\VoiceCtl.exe schema tts.breeze
.\VoiceCtl.exe tts-skill
.\VoiceCtl.exe tts-skill breeze
.\VoiceCtl.exe asr-skill
.\VoiceCtl.exe asr-skill omni_30b
.\VoiceCtl.exe get tts.breeze temperature cfg_scale top_k top_p seed
.\VoiceCtl.exe setup tts.breeze --option temperature=0.74 --option cfg_scale=1.1 --keep-selection
.\VoiceCtl.exe set desktop speed=1.15 volume=70
.\VoiceCtl.exe devices
```

| 设置组 | 面板里的内容 |
|---|---|
| `desktop` | 右 Alt 开关与按住模式、T3 直聊、过程播报、全局停止、音量、语速、静音、启动预加载、启动时自动连接 Discord（`auto_connect_discord`） |
| `engines` | 当前 ASR、TTS、Agent 和渠道 |
| `audio` | 输入输出设备、称呼别名、VAD、辅助断句、户外模式 |
| `dictation` | 热词、读音替换、简繁、标点、粘贴方式及应用例外 |
| `t3`、`reading` | 启动器、回复朗读范围（`reply_mode`）、手动项目开关（`projects`）和常用朗读文本 |
| `asr.名称`、`tts.名称` | 模型与运行时文件、设备和推理参数 |
| `agent.名称`、`cli.后端` | 对话后端和分开保留的命令行选项 |
| `channel.discord` | 频道、模型共用、思考等级、快捷档位、语音转录、附件和凭据文件位置 |
| `channel.qq` | [QQ 私聊](qq.md)的文字或语音条模式、转录开关和会话名称。机器人和本人身份通过[扫码绑定](qq-setup.md)填写 |
| `channel.名称` | 第三方渠道插件声明的连接参数 |
| `channel_access.名称` | QQ 及第三方渠道的启动自动连接（`auto_connect`）和扩展授权（`extensions`），默认均关闭 |
| `extension.名称` | 已安装扩展声明的设置，包括 `extension.companion` 的角色和留存选项 |

以实际安装的 `list` 输出为准。`schema 组名` 包含字段名、标签、类型、范围、选项和默认值。`get 组名 字段…` 可以只读必要的参数。文件名、项目、参考逐字稿和人格资料可能包含本人信息，请勿直接粘贴到公开日志或工单。

[T3 回复自动朗读](agents.md#t3-回复自动朗读)默认为 `manual`，沿用原有名单。仅在用户希望朗读本机所有项目的新回复时改为 `auto`。以下操作不查询项目路径，也不修改手动名单。选用语音合成引擎后才开始监听。

```powershell
.\VoiceCtl.exe schema t3
.\VoiceCtl.exe get t3 reply_mode
.\VoiceCtl.exe set t3 reply_mode=auto --dry-run
$scope = .\VoiceCtl.exe set t3 reply_mode=auto | ConvertFrom-Json
.\VoiceCtl.exe get t3 reply_mode
if ($scope.undo_id) { .\VoiceCtl.exe undo $scope.undo_id --dry-run }
```

需要撤销时去掉最后一行的 `--dry-run`，或用 `set t3 reply_mode=manual` 切回手动。过程播报仍由 `desktop narrate` 控制。

选择 QQ 或第三方渠道后，在「设置 → 渠道」可单独开启自动连接。每次启动只连接当时选中的渠道。Discord 仍沿用原开关。插件支持时，连接后可从「对话」页手动发送到默认文字频道。

「允许此渠道使用扩展」会让已启用的扩展使用该渠道，包括按扩展设置主动发送消息。请先核对收件人和频道，再授权并连接。也可通过 `VoiceCtl.exe set channel_access.名称 extensions=true` 授权。该开关只适用于当前插件和已保存的渠道配置。修改渠道配置后请重新授权并连接。连接中关闭授权会暂停扩展。渠道插件仍须自身支持扩展协议。第三方渠道远程面板的模型选择只在本次连接中生效。

### Breeze 中英文参考音色

`tts.breeze` 的 `ref_language` 默认是 `zh`。中文沿用原来的 `ref_audio` 与 `ref_text`，英文使用 `ref_audio_en` 与 `ref_text_en`。可用 `apply` 一次写入同一套的音频路径和逐字稿。切换前用 `verify` 临时选用英文核验，成功后再切换。返回的 `undo_id` 可用于撤销。

```powershell
.\VoiceCtl.exe get tts.breeze ref_language
.\VoiceCtl.exe verify tts.breeze --option ref_language=en
.\VoiceCtl.exe set tts.breeze ref_language=en
.\VoiceCtl.exe set tts.breeze ref_language=zh
```

`--language` 只指定试读样句的语言。未指定时，Breeze 使用所选音色对应的语言生成样句。

### 一次修改、验证和恢复

`apply` 使用按组命名的 UTF-8 JSON 对象。下面的例子只改两个组里列出的字段。

```json
{
  "desktop": {"speed": 1.1, "narrate": false},
  "tts.breeze": {"top_k": 48, "temperature": 0.76}
}
```

```powershell
$plan = .\VoiceCtl.exe apply .\settings.json --dry-run | ConvertFrom-Json
if (-not $plan.ok) { throw $plan.error }
$change = .\VoiceCtl.exe apply .\settings.json --if-revision $plan.revision | ConvertFrom-Json
if (-not $change.ok) { throw $change.error }
.\VoiceCtl.exe get tts.breeze top_k temperature
if ($change.undo_id) { .\VoiceCtl.exe undo $change.undo_id --dry-run }
```

确认需要撤销时去掉最后一行的 `--dry-run`。`revision` 是整份设置的版本。如果有人先改过设置，带 `--if-revision` 的操作会拒绝写入。先重新获取当前值，再合并用户需要的字段。`undo` 只复原被该次操作改动的部分，保留同组的其他后续调整。遇到同一字段冲突时不会强行覆盖。

设置回退文件只在本机保存，可能含改动前后的参数。模型下载、插件安装、已传给其他程序的输入、外部动作和扩展数据库都不在设置撤销的范围内。可通过 `plugins rollback` 回退便携版插件环境。更改模型或插件前请保留能正常工作的版本。

日常电脑权限使用 `extension.companion` 的 `computer_binding`，留空关闭。启用前请核对[访问范围、风险与撤销方法](companion.md#日常电脑权限)。

### 当前会话

「设置 → 对话引擎」用同一组控件切换调整范围。「频道会话」和「桌面实时」分别对应 `session channel` 和 `session desktop`。「默认值」对应已保存的 `engines`、`agent.名称` 和 `cli.后端` 等设置。即使面板正在显示另一个范围，仍可用 `status` 查询两个会话。关于哪些改动会保留到下次连接，见[在通话中直接调整](agents.md#在通话中直接调整)。

`status` 会返回正在运行的面板、会话、模型、可选项和本次显示的 `token`。这是实例、会话编号和控件版本构成的短期标识。每次操作前重新获取，可以防止把刚才选的模型用到另一个会话。

```powershell
$live = .\VoiceCtl.exe status | ConvertFrom-Json
$room = $live.sessions.channel
if ($room -and -not $room.pending) {
    .\VoiceCtl.exe session channel effort=high --scope $room.token
}
.\VoiceCtl.exe status
```

会话可以选 `desktop` 或 `channel`。可调整 `profile_id`、`provider`、`model`、`effort`、`asr_engine`、`barge`、`outdoor_enabled`，具体取决于当前后端和连接。`queued` 只说明面板已收到请求。等 `pending` 为假后对照当前值，遇到切换失败时检查面板提示。更改默认配置不会重定向已经连接的渠道。听写期间更改热键和投递方式会在本次听写结束后应用。

QQ 开启语音条时，`status` 中该会话的 `voice` 为真、`realtime` 为假。仍可选择 `asr_engine`，不接受实时通话专用的 `barge` 和 `outdoor_enabled`。

### 插件

陪伴扩展的影视设置属于 `extension.companion`。用 `afterimage` 开关接入，`afterimage_program` 指向可信的程序文件，`afterimage_home` 留空沿用资料库默认位置。陪看频率也可在同一设置组通过 `game_capture_interval`、`game_send_interval`、`screen_capture_interval`、`screen_send_interval` 和 `watch_silent` 查询、预演、应用和撤销。见[影视讨论](companion.md#影视讨论)和[主动展示](companion.md#主动展示)。

```powershell
.\VoiceCtl.exe plugins list
.\VoiceCtl.exe plugins install ".\Downloads\my_voice.whl" --offline
.\VoiceCtl.exe schema tts.my_voice
.\VoiceCtl.exe setup tts.my_voice --from "E:\Models\MyVoice"
.\VoiceCtl.exe verify tts.my_voice --text "你好，今天风很轻。"
```

陪伴扩展是单独下载的 `.voiceaddon` 文件。`guide` 的 `companion` 和 `plugins list` 的 `standalone.companion` 提供与主程序配套的文件名、版本及 SHA-256。核对来源和文件后执行 `plugins install "E:\Downloads\配套文件.voiceaddon" --offline`，再用 `extension companion help` 核验。见[安装、启用与卸载](companion.md)。

随包的 Ming 用 `plugins install ming-tiny` 离线安装。参数用 `schema tts.ming-tiny` 查询，原生表达说明用 `tts-skill ming-tiny` 读取。卸载用 `plugins remove voice-ming-tiny`。

例子里的插件名和参数由实际安装包决定。首次安装后新命令立即可用。已运行的 Voice [重启](#后台管理)后加载新插件。开发自定义后端可参考[插件约定](plugins.md)和[可运行示例](../examples/voice_demo/README.md)。使用者只需告诉 Agent 要接入的模型或希望达到的效果，Agent 可以自己查询各个字段。
