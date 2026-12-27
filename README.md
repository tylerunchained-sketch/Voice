# Voice

Windows 桌面语音工具。打开一个 Voice，就可以朗读文字、用右 Alt 听写、和自己的 Agent 对话。识别、合成、对话和渠道可以分别启用。系统语音开箱可用，首次启动无需账号、Python 环境或模型下载。

## 第一次使用

**[下载 Voice 0.4.0 · Windows x64](https://github.com/tylerunchained-sketch/Voice/releases/tag/v0.4.0)**，选择文件名含 `windows-x64` 的 ZIP。随包提供可选的陪伴扩展 0.3.0 和 Ming 语音合成插件 0.2.3。升级时请解压到新目录，保留旧版和设置备份。详见[版本说明](docs/release.md)。

下载 Windows x64 便携包，完整解压，双击 **Voice.exe**。关闭窗口会收进系统托盘，单击托盘图标可再次打开。要完全退出，在托盘菜单选择「退出 Voice」。

- **听朗读**。切到「朗读」，输入一段话，按 Ctrl+Enter。音量可调至 150%，语速可在 0.8 到 1.6 倍之间调节。Alt + 反引号可在其他窗口停止播报。常用的几段话可以点「存为常用」。
- **用右 Alt 听写**。在「控制」点「设置本地听写」，选择已有的 Qwen3-ASR 目录、导入离线压缩包，或主动下载约 838 MiB 的模型。加载完成后，在目标输入框按一次右 Alt，屏幕顶部出现「● 录音中 00:00 / 05:00 · 右 Alt 停止」。再按一次，文字会填到原来的位置。无需启动 CapsWriter。
- **直接发给 T3 Code**。完成听写设置后，打开「T3 直聊」，把光标放到本机 T3 主对话的输入框。第二次按右 Alt 后，Voice 等待 T3 的发送回执。Side Chat 和新对话草稿只填入文字。关闭直聊时只输入。还可以在「设置」里按项目选择是否朗读新回复。
- **只做转录**。「控制」的「开始录音」和「选择 WAV 文件」只在面板显示文字。右 Alt 的五分钟保护不适用于面板长录音。最近转录可以复制，或从「历史」找回。
- **交给 Agent 配置**。让 Agent 在解压目录阅读 `AGENTS.md`，再按需要选模型、试跑或调音。也可以自行运行 `VoiceCtl.exe catalog`。详见[设置与试运行](docs/settings.md)。
- **连接 Discord**。在「设置」选择 Discord，按[接入说明](docs/discord.md)配置文字或语音频道。首次请手动连接。需要开机后随 Voice 连接时，勾选「启动时自动连接 Discord」。手动断开后，本次运行保持断开。
- **可选的陪伴功能**。从设置安装随包提供的扩展，填写自己的助手资料，选择哪些话要记住、读哪本书、是否启用独处、主动联系、提醒和陪看。详见[陪伴扩展](docs/companion.md)。
- **实时对话**。在「设置」里选择识别引擎和 Agent，在「对话」里点「实时对话」。可以用「说完了」手动提交，也可等自动断句。启用合成后可以听回复、插话和打断。只用键盘时不必配置识别引擎。实时对话或渠道连接期间，「设置」顶部会显示当前会话的模型、思考等级和语音控制。

停止录音后，如果顶部显示「识别中」，请保持原输入框的焦点。可以接着录下一条，上一条的完成状态和文字可从「历史」找回。到五分钟、录音丢帧、输入位置变化或识别只完成一部分时，Voice 会保留可用文字，不自动投递。T3 明确没有发出时可点「重试发送」，目标仍为原对话。结果不明确时，请先核对原对话，避免重复。

## 配置与扩展

| 想做什么 | 说明 |
| --- | --- |
| 告诉 Agent 想用的声音或模型，让它配置和验证 | [Agent 快速指引](docs/agent-quickstart.md) · [VoiceCtl](docs/settings.md) |
| 启用助手资料、记忆、书库、日记、提醒与画面展示 | [陪伴扩展](docs/companion.md) |
| 选音色、自备识别模型、调整断句、接入 Breeze、Ming 或 Qwen3-Omni | [语音引擎和设备](docs/engines.md) |
| 改正热词、简繁转换、控制短句标点 | [听写文字校正](docs/dictation-text.md) |
| 接入本机 Agent、API 或 T3，使用语音指令 | [对话与 T3](docs/agents.md) |
| 连接自己的文字和语音频道 | [Discord 接入](docs/discord.md) |
| 安装、更新和恢复插件，构建便携版 | [Windows 打包与插件管理](docs/packaging.md) |
| 给 Voice 添加新能力 | [插件接口](docs/plugins.md) · [可运行示例](examples/voice_demo/README.md) |

## 数据留在哪里

偏好、模型位置、项目选择、手动保存的常用文本及音色参数存放在当前 Windows 用户的 VoiceFramework 设置中。基础版的最近转录与面板对话保存在本次运行的内存中。设置撤销副本以及启用陪伴扩展后选择留存的原话、记忆、日记、进度和提醒会存入本机。主动选择本地保存的频道附件和交给 Breeze 注册的参考声音可能保留在本机。Voice 不会把日常录音、模型权重或账号密钥打入发行包。

右 Alt 听写会在配置目录的 `logs` 下保留[本机诊断记录](docs/engines.md#右-alt长录音和文件)，包括时间、字数、焦点检查和投递状态。听写日志不保存录音、转录正文或窗口标题。

初次使用只启用 Windows 系统语音。是否下载模型、让 Agent 处理文字、登录 Discord、发送到 T3 或读取所选项目的新回复，由你在面板决定。外部引擎、CLI 和渠道会按各自的配置处理数据和保留记录。插件与普通本机程序拥有相同的用户权限，只安装你信任的插件。

## 从源码运行

在 Windows x64 上准备 Python 3.12 或更高版本，在源码根目录打开 PowerShell。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -B -m voice
```

仅源码版的 Discord 渠道另需安装 Node.js 依赖，见 [Discord 接入](docs/discord.md)。普通桌面听写和朗读无需 Node.js。

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
node.exe --test "tests/discord*.test.cjs"
```

测试默认使用临时配置、离屏面板、内存音频设备和替身接收端。真实模型测试需要另行指定公开测试模型。详见[验收记录](docs/roadmap.md)和[版本说明](docs/release.md)。

## 许可

Voice 自有代码采用 [MIT](LICENSE)。允许使用、修改、再分发及商业集成，请保留版权和许可声明。第三方依赖和模型沿用各自许可。便携版的 `THIRD_PARTY.json` 列出依赖、版本、来源和许可文件。发行包不包含语音模型权重、参考音色或私人配置。
