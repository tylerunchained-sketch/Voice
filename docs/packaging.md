# Windows 便携版

## 第一次使用

1. 下载 Voice-…-windows-x64-….zip，完整解压到可写目录。Windows 11 x64 已包含启动器使用的 .NET Framework。
2. 双击 Voice.exe。只做听写可直接配置识别引擎。首次使用默认隐藏朗读和语音回复，需要时从「设置」的「添加功能…」选择 Windows 系统语音或其他合成引擎。使用系统音色无需另外安装 Python、Node.js 或 CapsWriter，不需要账号、模型下载或后台服务。
3. 第三方引擎需要的模型、设备选择和账号由使用者自行配置。[QQ 本人私聊](qq.md)和 [Discord](discord.md) 使用包内的 Node.js 和依赖。新配置默认不连接。升级后保留各自的自动连接选择，启动时只连接当前选择的渠道。
4. 已有安装请用新版中的 [Upgrade.exe 升级或回退](#升级和回退)，原快捷方式仍可使用。

便携包中的 `VoiceCtl.exe` 供用户和 Agent 操作同一份设置。根目录有 `AGENTS.md` 快速指引。`VoiceCtl.exe guide` 可查询适用的模型和插件。Windows 主包不含[陪伴扩展](companion.md)及其依赖，只在 `addons/catalog.json` 记录匹配版本和 SHA-256。想要陪伴功能时单独下载对应的 `.voiceaddon` 文件即可。

可选的 [Ming 合成插件](engines.md#可选的-ming-30-tts-tiny)位于 `addons/ming-tiny`。运行 `VoiceCtl.exe plugins install ming-tiny` 即可离线安装，也可在 Plugins.exe 中选择该目录的 wheel。插件使用独立的推理环境，便携包没有模型、参考声音或 CUDA 运行库。安装不会自动选用该引擎。

需要隔离试用设置时，可以在独立的解压目录里创建纯文本文件 `Voice.profile`，写入一个只含字母、数字、短横线和下划线的名称。重开后用 `VoiceCtl.exe list` 核对配置名。设置文件位于 `%LOCALAPPDATA%\VoiceFramework\Profiles`。独立配置仍会使用同一台电脑的全局热键、音频设备和本机端口，请先退出会产生冲突的同类应用。

## 升级和回退

1. 把新版主包完整解压到**单独的空目录**。不要覆盖原目录，也不要先在新目录启动 Voice 或安装插件。双击新目录中的 `Upgrade.exe`。
2. 在「升级 Voice」中选择原安装目录，也就是原快捷方式指向的 `Voice.exe` 所在目录。选择后会自动预检，粘贴路径时可点「预检」。此时可以继续使用 Voice。核对版本、配置名和插件，`default` 表示未指定配置名。
3. 如果提示缺少陪伴扩展，从新版的同一发布页下载所列的 `.voiceaddon`，在「陪伴扩展」一行选中它。已安装的 Ming 会用新版随附的 wheel 更新。其他插件只有兼容时才会保留，遇到不兼容的插件会中止整次升级。
4. 预检通过后，保存录音和草稿。可由获准的 Agent 用[原安装目录的 VoiceCtl 退出](agent-quickstart.md#升级和回退)，也可右键单击系统托盘中的 Voice 图标，选择「退出 Voice」。旧版不支持 `app` 命令时需手动退出一次。关闭面板只会将它收进托盘。点「开始升级…」并确认，等待完成。升级工具不会强制结束进程。
5. 记下结果中的程序备份和设置备份路径。用原快捷方式或原目录中的 `Voice.exe` 启动并验证。升级沿用原来的 `Voice.home` 和 `Voice.profile`（如有），配置仍在原位置。

需要回退时，仍从单独解压的新版目录运行 `Upgrade.exe`，切换到「回退程序」。选择正在使用的安装目录，再选择上次升级结果中的**程序备份目录**。核对预检结果，从托盘退出 Voice 后点「开始回退…」并确认。回退只替换程序，保留之后的设置和用户数据。不要在要替换的安装目录内运行升级工具。

也可使用 [VoiceCtl 命令行](agent-quickstart.md#升级和回退)。保留程序备份和单独解压的新版目录，直到确认不再需要回退。

## 可选的 ASIO 驱动

随附的标准 PortAudio 64 位库支持 MME、DirectSound、WDM/KS 和 WASAPI。使用这些设备时可跳过本节。ASIO 变体受[上游单独条款](https://forums.steinberg.net/t/asio-sdk-proprietary-licensing-faq/1044024)约束，未随包分发。如有需要，可在本机另行安装兼容的驱动和库。

1. 退出 Voice。从 [sounddevice 0.5.6 发行文件](https://pypi.org/project/sounddevice/0.5.6/#files) 下载 sounddevice-0.5.6-py3-none-win_amd64.whl，核对 SHA-256 等于 7f4162f514f007b0bf25a3ccfed3f1705bc2ec311888a90232729eec4f57a4f4。
2. 把下载文件的副本扩展名改为 .zip。将里面 _sounddevice_data/portaudio-binaries/libportaudio64bit-asio.dll 单独解压到 Voice 的 runtime/Lib/site-packages/_sounddevice_data/portaudio-binaries/，与标准库并存。
3. 在 Voice 目录打开一个新的 PowerShell 窗口，执行以下两行。环境变量仅对该窗口及其子进程有效。要切回标准库，完全退出 Voice，关闭这个 PowerShell 窗口，再按平常方式双击 Voice.exe。

~~~powershell
$env:SD_ENABLE_ASIO = "1"
.\Voice.exe
~~~

Voice.exe 启动时如果没有找到可选 DLL，会在自己的子进程中使用标准库。它不会更改 Windows 的环境变量。

## 安装和恢复插件

要接入没有现成插件的语音合成引擎，可把具体型号交给 Agent，按[随包指南](tts-plugin.md)使用 `VoiceCtl.exe tts-plugin` 生成普通 wheel。无需另装打包工具。构建自检也会使用[示例映射](tts-kokoro.json)离线生成、安装、读取规则并移除一个纯文本插件。

双击同目录的 Plugins.exe。可以选择含 pyproject.toml 的本地文件夹、已有的 .voiceaddon 或 .whl 文件，或从 PyPI 按包名安装。安装同名发行包会更新插件，也可以指定 `包名==版本`。点「PyPI…」会按包名查找，即使解压目录中有同名文件夹。命令行使用 `install 包名 --index` 指定这一行为。插件需要兼容包内 CPython 3.15 x64 和随附依赖，并按 [插件约定](plugins.md) 注册入口。

安装陪伴扩展时点「插件文件…」，选择下载的 `.voiceaddon`。也可以让 Agent 运行 `.\VoiceCtl.exe plugins list`，根据 `standalone.companion` 核对文件名和摘要，再执行 `.\VoiceCtl.exe plugins install "文件路径.voiceaddon" --offline`。此格式只接受主包清单内的完整文件，始终离线安装。安装器在临时目录准备所有依赖和网页阅读组件，成功后一起切换。首次安装默认关闭，重开 Voice 后在「设置」中配置。

试用示例插件可以勾选「离线安装」，点击「插件文件…」，选择 examples/voice_demo 下的 .whl。重启后选择 demo-count 和 demo-loopback，即可在本机体验文字收发。示例语音引擎还需要另行准备模型。

- 普通安装按需获取依赖。完全离线时，选择“离线安装”，使用现成的 wheel。把需要的额外依赖 wheel 放在同一文件夹。随附的 NumPy、sherpa-onnx 等包已可复用。源码包在构建时可能需要联网或额外编译工具。使用本地源码文件夹时，插件自己的构建工具可能在源码旁写入构建产物。希望保持该目录不变时可使用已经构建好的 wheel。
- 选择已安装的插件并点“卸载”即可停用整个发行包。安装、更新或卸载后，完全退出 Voice（包括托盘），再重新打开。也可以让 Agent [后台重启](agent-quickstart.md#后台检查与重启)。
- 安装出错时保留之前的配置。“恢复上次配置”可在最近两次配置之间切换。旧文件保留在 extensions 下，避免删除仍在使用的文件。恢复操作只切换启用列表，无法撤回第三方代码已产生的其他影响。
- 请只安装可信插件。安装脚本和使用中的插件拥有当前用户的权限。安装器使用临时用户目录，不继承主机的 PyPI 令牌、已有包管理器配置或应用凭据。插件运行时与其他引擎共用 Voice 的进程环境和依赖，插件目录不提供安全隔离。

在已解压的 Voice 目录也可以使用 PowerShell。命令中的包名和路径仅为示例。

~~~powershell
.\VoiceCtl.exe plugins list
.\VoiceCtl.exe plugins install .\examples\voice_demo\voice_demo_plugins-0.1.0-py3-none-any.whl --offline
.\VoiceCtl.exe plugins remove voice-demo-plugins
.\VoiceCtl.exe plugins rollback
~~~

## 从干净源码构建

在 Windows x64 上使用附带 pip 的 Python 3.12 或更高版本及 Windows 自带的 .NET Framework C# 编译器。构建后的自检需要本机已安装可用的 Windows SAPI 音色。不需要系统 Node.js 或开发虚拟环境内的第三方包。从仓库根目录运行以下命令。

~~~powershell
python -B -X utf8 tools/package.py
~~~

首次构建下载固定版本的运行时、wheel、第三方许可、Qt 对应源码及 npm 依赖。缓存位于系统临时目录下的 Voice-Windows-x64-cache。用 --cache 指向独立空目录可做全新下载。用同一目录加 --offline 可以复用完整缓存。临时构建目录每次新建，不复制本机 .venv、node_modules、配置、录音、模型或已安装的插件。

构建程序从项目的 voice 包、桥的 .cjs 文件及 npm 清单组装应用。仅从经过 SHA-256 校验的官方 Node 压缩包取出 npm 运行 npm ci，禁用安装脚本，按 package-lock.json 的完整性值获取依赖。npm 自身不随应用分发。内嵌 Python 的 python315._pth 只指向包内路径，忽略系统 Python、用户 site 和 PYTHONPATH。桌面进程与语音进程使用同一个 runtime/python.exe，保留 QProcess 的标准输入输出管道及动态插件发现。

每次构建都会核对文件名、构建机路径和逐文件 SHA-256。程序重新解压到另一个带中文和空格的目录，离屏运行 `Voice.exe`、`Plugins.exe` 和 `Upgrade.exe` 的 `--check`，构造升级窗口但不执行升级。自检使用临时设置构造面板，启动独立语音进程、加载系统引擎并在内存合成语音，检查 Node 模块导入，并离线验证示例插件安装、更新、卸载和恢复。还会检查 `VoiceCtl.exe` 的参数转义、跨进程读写、撤销、空白扩展初始化、设置发现和插件回退。自检不会启用桌面集成、注册全局快捷键、开麦、外放、连接 QQ 或 Discord、发送消息。实际硬件、热键和账号体验仍需另行验收。

自检还会核对两个可选包内的模块与对应源码，验证原生 ASR 和 TTS 指引、Ming 选项发现与版本去重、两个插件同时安装、移除和回退。对于陪伴扩展，先检查主包没有插件和专用依赖，再从含中文和空格的路径离线安装独立文件，验证网页阅读组件可载入，并确认损坏的更新文件不会改变原来配置。推理依赖未安装时仍须能完成这些检查。

dist 目录生成 Windows 便携 zip、独立的 `Voice-Companion-…-windows-x64-….voiceaddon`、`Voice-Qt-sources-….zip` 和各自的 .sha256 校验文件。文件名带 SHA-256 前缀。可用 `Get-FileHash -Algorithm SHA256` 检查。便携包和独立扩展各有 SHA256SUMS、THIRD_PARTY.json 和许可文件。发布时将它们作为独立附件放在同一版本下。Windows 自带编译器会生成新的程序集标识，构建过程可复跑，两次主包 zip 的哈希可能不同。

## 可选的后台启停验收

在 Windows 源码目录中，将 `VOICE_TEST_ARCHIVE` 指向刚构建的可信主包 ZIP，保留相邻的 `.zip.sha256` 文件。运行 `python -B -X utf8 -m unittest -v tests.test_portable_lifecycle`。未指定主包时此项跳过。

测试在临时目录解压，使用独立配置和随机命名的单实例互斥锁、唤起事件。真实 VoiceCtl 和桌面启动器在离屏环境中运行，托盘和热键使用替身，禁用语音及频道工作进程。测试检查后台启动、重复启动、预演、重启、旧实例保护和正常退出，并模拟旧面板检查兼容性。此项不验证真实托盘、键盘焦点、音频设备或账号。

## 来源与许可

Voice 自有代码使用 MIT，见根目录 LICENSE。第三方组件保留各自条款。包内 THIRD_PARTY.json 列出运行时、Python wheel、实际安装的 npm 包、上游下载位置、摘要及许可文件位置。另见 runtime/LICENSE.txt、各个 .dist-info、app/voice/bridge/LICENSE-node.txt、各个 npm 组件目录和 licenses。

- [CPython 3.15.2 Windows embeddable package](https://www.python.org/downloads/release/python-3152/) 和 [Node.js 26.15.1 LTS](https://nodejs.org/en/blog/release/v26.15.1) 使用 Windows x64 版本。Node 的摘要可对照 [SHASUMS256.txt](https://nodejs.org/dist/v26.15.1/SHASUMS256.txt)。
- tools/package_lock.py 固定来自 [PyPI](https://pypi.org/) 的 wheel 文件名及摘要、额外声明及源码归档。更新前先对照 pyproject.toml 和对应上游发行版，在空缓存复核目标 Python、ABI、传递依赖及许可，随后从头构建并运行测试。QQ 和 Discord 共用的依赖清单为 voice/bridge/package-lock.json。勿将开发机的已安装目录复制进发行包。
- PySide6、Shiboken6 和所用 Qt 模块按 LGPLv3 动态加载。可在 runtime/Lib/site-packages 中替换兼容的共享库，允许为调试这些修改进行逆向工程。保留 licenses 中的 LGPLv3、GPLv3 和上游声明。发布时请在同一下载位置提供配套的 Qt 源码附件，里面包含对应版本的 Qt Base、Qt SVG、Qt Image Formats 和 Qt for Python（含 Shiboken）。参见 [Qt 开源发行义务](https://www.qt.io/licensing/open-source-lgpl-obligations)。
- 发布前复核所有随附二进制和第三方声明、对应源码可下载性及适用的再分发条款。构建命令只在本地生成文件，不会发布、签名或上传。
