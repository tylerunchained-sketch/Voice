# 让 Agent 配置 Voice

用户说「接入一个中英双语 TTS」「改用这里的 ASR」「把这把声音调得更稳一些」时，可以直接在 Voice 目录运行 `.\VoiceCtl.exe`。源码环境可以用 `.\.venv\Scripts\python.exe -B -m voice.settings_cli`。输出是 UTF-8 JSON，退出码 0 表示命令成功。先看返回的 `ok`、`error`、`verification` 和 `saved`。

## 初次接入

1. 运行 `list` 看当前配置和选中的引擎，运行 `catalog` 看已装引擎、模型来源、语言和下载大小。`devices` 只列设备。
2. 已有模型时运行 `detect "模型目录"`。只有一个匹配项时用 `setup auto --from "模型目录"`。指定引擎时可用 `setup tts.vits --from "模型目录"`。有多个候选文件时，用 `--option` 明确指定。
3. 需要新模型时，例如 `setup melo-zh-en --download`、`setup qwen3-asr --download`。按用户需要选择语言和许可，提前说明下载量。已有完整模型会复用。使用 `--archive` 可从本机导入。
4. 上述 `setup` 可以先加 `--dry-run` 查看计划和缺项。正式执行会试跑，成功后才写入并选中。配置备用引擎加 `--keep-selection`，单独试跑加 `--verify-only`。合成测试不外放，识别默认使用合成样音。
5. 需要插件时先看 `plugins list`。已信任的本地 wheel 用 `plugins install "插件.whl" --offline`，使用者的面板完全退出重开后加载。再用 `schema 类型.名称` 查参数，按普通引擎试跑。安装官方陪伴扩展可用 `plugins install companion`，之后用 `extension companion help` 查管理操作。随包的 Ming 插件用 `plugins install ming-tiny` 离线安装，再用 `schema tts.ming-tiny` 查参数。模型、上游源码和独立推理环境由用户另行准备。

已安装陪伴扩展时，`extension companion afterimage` 可查本机候选程序。用户同意让当前对话模型看到相关片名、字幕、描述和画面后，按 `docs/companion.md` 中的「影视讨论」核对资料库和接入。只读检索按当前聊天中的明确观看进度执行。

## 改参数

- 先运行 `schema tts.breeze` 和 `get tts.breeze temperature top_k cfg_scale seed`。只读取需要的字段。所有面板参数使用同一份定义。
- 需要查看当前启用（或指定）TTS 引擎的原生语气指令与副语言标签用法时，运行 `tts-skill`（或 `tts-skill 引擎名`，传 `--known 版本号` 可核对是否换版），按需读取对应引擎自带的 `SKILL.md`。查看当前或指定 ASR 引擎的能力协议与上下文说明可运行 `asr-skill`（或 `asr-skill 引擎名`）。
- 小改动可以用 `setup tts.breeze --option temperature=0.72 --option top_k=42 --keep-selection`。保留用户的参考声音、逐字稿、模型位置和其他参数。对音色作判断时，要明确区分实际试听与波形检测。
- 只改设置可用 `set desktop speed=1.1`。多组修改使用 `apply 配置.json`。打开面板时会交给它处理。可以先加 `--dry-run`，写入时带上最新的 `--if-revision`。
- 操作后使用 `get` 或 `verify asr`、`verify tts` 核对。记下变更回执的 `undo_id`，必要时执行 `undo 编号`。若设置有冲突，重新读取后再决定。插件回退使用 `plugins rollback`。
- 运行中的会话看 `status`。示例命令 `session channel effort=high --scope 状态标识`。`queued` 表示已提交，等 `pending` 清除后再查询实际值。

## 工作边界

模型目录和配置均属于当前用户。将认证信息留在对应程序或环境变量中。只在用户指定的本机范围查找。日常配置不需要连接账号、访问聊天内容、发送测试消息或写入项目文件。确认实际引擎工作后再报告成功。详细说明见 `docs/settings.md`、`docs/plugins.md` 和 `docs/companion.md`。
