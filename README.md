# Voice Framework

[下载 Windows x64 正式版](https://github.com/tylerunchained-sketch/Voice/releases/latest) · [版本说明与升级](docs/release.md) · [给 Agent 的快速指引](docs/agent-quickstart.md)

## 有什么用

Voice Framework 给你的语音模型提供一个 Windows 图形界面。用语音识别（ASR）把说的话输入到光标所在的位置，用语音合成（TTS）朗读文字或 Agent 的回复。

**识别、合成、对话和渠道都是独立模块。** 你可以只装一个 ASR 做听写，也可以接上自己的 Agent，再用喜欢的声音听回复。更换合成引擎时，原来的听写模型、热词和对话设置都能保留。要连接其他聊天平台，可以从[渠道插件开发指南](docs/channels.md)和可运行的离线示例开始。

## 怎么用

下载文件名含 `windows-x64` 的主程序 ZIP，完整解压到可写目录，双击 **Voice.exe**。关闭窗口会收进托盘。普通听写不需要 Agent、账号或 TTS。

**已经在使用 Voice？** 把新版解压到单独的空目录，双击新版的 **Upgrade.exe**，选择原安装目录并预检。退出旧版后确认升级，沿用原来的配置、插件选择和快捷方式。详见[升级与回退](docs/packaging.md#升级和回退)。

| 想做什么 | 从这里开始 |
| --- | --- |
| 在输入框听写 | 点「控制 → 设置本地听写」，选择已有的 Qwen3-ASR 目录、导入离线包或下载模型（约 838 MiB）。把光标放回目标输入框，按右 Alt 开始，再按一次结束。 |
| 只要转录结果 | 在「控制」里点「开始录音」或「选择 WAV 文件」，结果留在面板，按需复制。 |
| 朗读一段文字 | 点「设置 → 添加功能… → Windows 系统语音」，无需下载合成模型。切到「朗读」，输入文字后按 Ctrl+Enter。 |
| 和 Agent 对话 | 在「设置」里选[对话引擎](docs/agents.md)。可直接打字，也可在接好 ASR 后点「实时对话」。启用 TTS 后可以听回复。 |
| 使用其他渠道或扩展 | 可选用 [T3 直聊和项目朗读](docs/agents.md)、[QQ 本人私聊与语音条](docs/qq.md)或 [Discord](docs/discord.md)。需要记忆、读书或提醒时，另取同一发布页的 [陪伴扩展](docs/companion.md)（`.voiceaddon`），交给 Agent 或用 `Plugins.exe` 安装，完全退出后重开 Voice。 |

### 让自己的 Agent 帮忙配置

日常调试时，Agent 可在安装目录运行 `.\VoiceCtl.exe app status` 检查状态，并在授权范围内[后台启动、退出或重启](docs/agent-quickstart.md#后台检查与重启)。默认不弹出面板，无需反复操作托盘。

在「设置」里点「复制给 Agent」，粘贴给能操作本机的 Agent，再补上你的要求。已有模型时附上目录。

> 识别用 Qwen3-ASR，合成用 MeloTTS。请先检查已有模型，分别试跑，成功后再保存。

Windows 系统语音和当前的 MeloTTS、Piper 接口只需普通文本。用 Breeze 或 Ming 时，如果你希望 **Agent 控制语气、笑声或叹气**，可以把下面这句话交给它。

> 请用这份 Voice 的 `VoiceCtl.exe tts-skill` 读取当前引擎的表达规则。需要朗读的回复按这份规则写，换引擎时重新检查。不支持的标签不要用。

这份写给 Agent 的表达说明叫 **TTS Skill**。在 Voice 里对话并启用播报时，Voice 会按当前引擎提供指引，无需手动安装 Skill。若用 T3 项目自动朗读，回复在 Voice 收到之前就已经写好，请把上面的要求交给**生成回复的那个 Agent**。自制引擎可参考[如何编写和加载 Skill](docs/plugins.md#给自己的-tts-配一份-skill)。

启用语音合成后，打开「设置 → 语音合成 → 表达规则（TTS Skill）」，可以看当前引擎支持的语气和标签、复制给 Agent，或[导入自己的 Markdown 规则](docs/settings.md#表达规则tts-skill)。规则只能指导怎么说，不能让模型学会新声音。

还没有适配器时，可让 Agent 参考[独立 TTS 插件制作指南](docs/tts-plugin.md)，按目标引擎的实际接口制作、安装和验证插件。若识别时经常听错人名或产品名，使用 Qwen 混合推理的用户可试试[按读音复听专名](docs/engines.md#让-qwen-按读音复听专名)。

<details>
<summary>更多设置、数据保存和源码运行</summary>

[语音引擎和设备](docs/engines.md) · [听写文字校正](docs/dictation-text.md) · [VoiceCtl 设置与撤销](docs/settings.md) · [打包与插件管理](docs/packaging.md) · [插件示例](examples/voice_demo/README.md)

基础版的最近转录和面板对话只保留在本次运行的内存中。偏好、模型位置、常用文本、设置备份和选择留存的陪伴资料保存在本机。右 Alt 的[诊断日志](docs/engines.md#右-alt长录音和文件)不含录音、转录正文或窗口标题。外部引擎、Agent 和渠道会按各自配置处理数据。插件拥有当前用户的权限，请只安装可信来源的插件。

从源码运行需 Windows x64 和 Python 3.12 或更高版本。在源码根目录打开 PowerShell。源码版的 Discord 和 QQ 渠道另需[安装 Node.js 依赖](docs/qq.md#本机设置和验证)。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe -B -m voice
```

运行回归测试时，渠道测试需先装好桥接依赖。

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
node.exe --test "tests/discord*.test.cjs"
```

</details>

## 使用经验

- **先把听写单独试通。** 用同一段 WAV 测识别，再到输入框试右 Alt，容易分清问题出在识别还是文字投递。停录后看到「识别中」时，先别切换输入框。到五分钟自动停录或焦点变化时，先到「历史」找回文字。
- **带着笑意说话和真的笑出声，写法不同。** 比如同一句「你还是来了。」在 Breeze 里用 `<!-- tone: 忍笑 -->` 表达笑意，想笑出声才用 `<!-- cue: [笑] -->`。换成 Ming，前者可以写成 `<!-- tone: 忍住笑，句尾轻一点 -->`，后者用 `<!-- cue: [Laughter] -->`。先听普通文本，再单独加一个标记对比。
- **按需停用播报。** 暂时不想听就点「静音」，模型仍在内存里。想释放显存，在「语音合成」里点「卸载」，识别和文字回复继续。长期只用听写，可以选「不启用」，收起朗读页、播放控件和相关托盘菜单，音色参数会保留。
- **空闲时给其他软件腾出内存和显存。** 在「设置 → 语音识别 / 语音合成 → 配置 → 资源」填写空闲分钟数，两种引擎可分别设置。默认 0，保持原有加载习惯。开启后下次使用要等模型重新加载，详见[空闲释放](docs/engines.md#空闲释放)。

[验收记录](docs/roadmap.md) · Voice 自有代码采用 [MIT 许可](LICENSE)，第三方依赖和模型沿用各自许可。
