---
name: voice-development
description: 处理 Voice Framework 的功能迁移、设置、ASR/TTS 扩展、渠道集成与回归验证。
---

# Voice Framework 开发

## 工作树与验收

执行项目根目录 AGENTS.md 的分工。使用 T3 创建独立工作树时，新建选 New worktree，委派用 `isolation: "worktree"`。开发线程核对 `git branch --show-current` 与 `git rev-parse --show-toplevel`，确保分支和目录都独立。可用主仓库的虚拟环境运行测试，工作目录必须在自己的工作树，核实 `voice.__file__`。主仓库尚未提交的更改不会进入分支。

主线程验收前核对 `git rev-parse <分支>` 等于交接提交号，检查 `git diff --check main...<提交号>`、`git diff --stat main...<提交号>` 和内容，复测受影响路径。冲突时保留双方预期行为并复测。合并中检查 `git diff --cached --check` 以及实际暂存内容。已启用本地保护的仓库由主线程用 `git -c voice.integrate=true commit` 确认单个合并，避免设置持久豁免。保护脚本见 `.agents/git-hooks/prepare-commit-msg`，新克隆按需放进默认 Git hooks 目录，保留已有钩子。脚本只防误提交，无法验证线程身份或阻止直接移动分支指针。

同批大改动先在隔离工作树按顺序合并、做联合测试和一次独立复核，确认完成后在主目录按同一顺序逐项合入并对照最终 Git 树。只清理已确认合入、无改动且不再使用的本批工作树和分支。发布时核对公开源码树、构建输入、版本标签和附件摘要。保留无配置的首次启动测试和已有用户的升级测试。

迁移或验收时参考 docs/roadmap.md。对照用户原来的操作和期望结果，给已修复的行为增加能复现问题的回归测试。更新在用软件前确认目标实例，保住录音和草稿，并沿用线程内授权。测试启动的独立进程可自行重启。

## 后台调试与更新

先在隔离目录或离屏环境复现。在用安装的控制命令见 [Agent 快速指引](../../../docs/agent-quickstart.md)。用目标安装目录内的 `VoiceCtl.exe app status` 确认实例、状态及占用原因。记录原本是否运行、频道状态和模型选择，避免让主动卸载的引擎在调试后突然恢复。

- 已获授权并确需重启时，带上当前 `--instance` 做 `app restart --dry-run`。忙时可用 `--wait-idle` 限时等候。遇到草稿、录音、交互或实例变化，保留现场，重新核对后再决定。不要强杀、用按键代替确认或循环弹窗。
- 升级时先用单独解压的新版预检，再用原安装的 `app stop` 安全退出，确认进程结束后升级。如果原来在运行，用升级后的 `app start` 在后台恢复。原来已停用合成时按需加 `--without-tts`。原来关闭的程序在验证后保持关闭。
- 启动后复查实例、模型和所需频道。收到启动回执时模型仍可能在预热。旧版不支持这些命令时，不要把旧 `status` 当成可安全关闭的证明。

## 功能与回归

按任务选读。模型接入和设置见 docs/agent-quickstart.md 与 docs/settings.md，面板与 Agent 共享参数定义，检查查询、更新、验证与撤销。便携包的入口由快速指引生成。扩展接口见 docs/plugins.md 和 examples/vosk/voice_vosk.py。陪伴扩展见 docs/companion.md。渠道测试优先用隔离接收端。

运行相关测试，发布或里程碑可用 .\.venv\Scripts\python.exe -B -m unittest discover -s tests -v。渠道改动同时在有桥依赖的环境用 node.exe --test "tests/discord*.test.cjs"。打包看 docs/packaging.md。检查缺失配置、取消和失败后的恢复。
