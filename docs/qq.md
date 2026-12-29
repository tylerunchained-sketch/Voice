# 在 QQ 私聊里使用本机 Codex 或陪伴助手

Windows 便携包自带 QQ 渠道。电脑要开机、联网并运行 Voice。手机使用自己的 QQ，与绑定的官方机器人单聊。Voice 用机器人凭据建立出站 WebSocket，无需开放本机端口，也不会登录个人 QQ。未配置时不会连接。

## 第一次使用

1. 在「设置 → 渠道」选择「QQ 机器人」，点「配置」，按[扫码绑定说明](qq-setup.md)用本人手机 QQ 确认。已有机器人的用户也可以导入。若提示配对，等窗口显示配对码后，原样私聊发给机器人。不要用群聊、转发或引用。核对绑定信息再保存。
2. 在 Voice 选择[本机 Agent 命令行](agents.md)，选择 Codex，核对程序、工作目录和模型。先在电脑上确认该引擎可用。此处会使用你选定的本机 Agent 及其工作权限，建议先用空白项目。未选引擎时只能接收，命令也只显示为文字。
3. 在「对话」点「连接」。第一次可私聊发 `!status`，应看到会话名称、引擎、模型和思考等级。再发「记住这轮口令是纸船」，下一条问「刚才的口令是什么」。回复会回到这一个 QQ 私聊。电脑的渠道面板也能看到输入和回答。
4. 要和已配置的陪伴助手聊天，另行[安装并启用陪伴扩展](companion.md)。核对收件人后勾选「允许此渠道使用扩展」并重连。切换到 QQ 会沿用日常人格，给本人单聊建立独立的日常会话和记忆。Discord 的日常与读书频道设置原样保留，无需修改。其他渠道的会话、提醒和电脑授权不会自动带过来。

当前只接一名本人、一个单聊，不读取群聊、频道和其他好友的消息。换绑定要重新核对授权。QQ 开放平台的 [OpenID 只在对应机器人下有效](https://github.com/tencent-connect/openclaw-qqbot/blob/main/README.md)，不要改填 QQ 号。消息由 QQ 传递，Agent、识别与合成是否再访问外部服务取决于所选引擎。请保护手机、凭据文件和工作目录。

## 日常操作

- 直接发文字即可多轮聊天。用 `!stop` 停止，`!new` 新开会话，`!status` 或 `!panel` 查看文字摘要。还可以用 `!model 模型名`、`!effort high`、`!provider codex`、`!asr 名称`。可用选项取决于本机已配置的引擎。远程选择只在当前连接生效。不要把别人的指令转发给机器人，平台有时会将单条转发显示成普通文本。
- 「文字与语音条」需要选择语音识别引擎才能听懂录音。选择语音合成引擎并取消静音后，文字或语音提问都可收到文字和整条语音。只想听写时不选 Agent。默认不回发语音转录。每条录音及合成回复最多 60 秒，过长时保留文字回复，语音失败会在本机提示。支持 QQ 提供的 WAV 或 SILK，通过本机编解码。引用中的录音和普通文件不交给 Agent。
- 「语音指令」开关只控制口述指令。关闭后，本人单聊输入的 `!new`、`!asr` 等文字命令仍然有效。仅接收模式下，文字命令按普通消息显示。
- QQ 语音条独立于电脑的实时通话设置。即使电脑开启户外模式，空闲后发来的短答也会按录音处理。QQ 可切换语音识别引擎，不提供插话打断和户外模式。`!bargein`、`!outdoor` 会提示不支持，不会改变电脑设置。
- 语音条要录完再发，连续发来的录音按条排队，每条单独识别和回复。未启用识别时，本机面板会提示。合成完成后一次上传，没有实时通话、逐段播放、通话陪看或远端播放进度。`!stop` 优先停止当前回合，清除排队的录音和未提交的回复分段。面板手动发送和单独授权的通知仍按各自规则处理。已交给 QQ 的请求无法保证撤回。
- 回复关联发起这一轮的消息 ID。按[腾讯参考实现的保护值](https://github.com/tencent-connect/openclaw-qqbot/blob/main/src/outbound/reply-limiter.ts)，一条输入从收到起最多关联一小时内的四次回复。转录、语音和分段文字分别计数，正文每段最多 1900 个 UTF-8 字节。额度不够时不会自动转主动消息。超长回答可分次追问。普通回答在生成完成后发送。
- 面板手动发送、启用后的陪伴提醒与主动联系走[主动消息接口](https://github.com/tencent-connect/qqbot-nodejs/blob/main/USAGE.md#94-主动-push无-msgid)，受 QQ 权限、频率、用户拒收及内容规则限制。回执要求平台返回每一段的消息 ID，只代表平台接收。若提示未确认，先核对私聊是否部分收到，避免重复发送。本次连接内可按 QQ 返回的引用索引关联已确认的答复。
- 短暂断线会自动尝试恢复，并按消息 ID 去重。关闭应用或手动断开后，不保证补收离线消息。若一直连不上，请核对机器人状态、WebSocket 接收方式、IP 白名单、凭据是否已轮换，以及其他客户端是否占用同一机器人。需要开机后恢复连接时可单独启用本渠道的自动连接。

## 本机设置和验证

`channel.qq` 的 `guild`、`user`、`secret_file` 分别是绑定工具填写的 AppID、本人 OpenID 和本机加密凭据文件路径，逻辑频道固定为 `channel=c2c`。只在本机查看。密钥不进入配置项、命令行、环境变量和事件。用 [VoiceCtl](settings.md) 修改前先记录原值，修改后会返回可撤销的编号。渠道选项变更后需重新核对扩展授权并重连。

~~~powershell
.\VoiceCtl.exe schema channel.qq
.\VoiceCtl.exe get channel.qq mode echo default_profile
.\VoiceCtl.exe set channel.qq mode=both echo=false --dry-run
.\VoiceCtl.exe set channel.qq mode=both echo=false
.\VoiceCtl.exe get channel_access.qq
~~~

源码版需要 Node.js 22.12 以上版本，在仓库根目录运行以下命令。安装依赖会访问 npm。测试只连接本机替身，未配置机器人也能跑。可选的真实 Codex 本地回环使用独立工作目录、空白配置和本机 Responses 替身。

~~~powershell
npm.cmd ci --prefix voice/bridge --ignore-scripts --no-audit --no-fund
node.exe --test "tests/qq.test.cjs" "tests/discord*.test.cjs"
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p "test_qq*.py" -v
~~~

协议依据见[腾讯接入指南](https://bot.q.qq.com/wiki/agent-qqbot/)、[单聊事件](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/c2c_message_create.html)、[腾讯官方 Node SDK](https://github.com/tencent-connect/qqbot-nodejs/blob/main/USAGE.md)和[官方参考插件](https://github.com/tencent-connect/openclaw-qqbot/blob/main/README.zh.md)。SDK 处理令牌、心跳、重连和消息请求。接口域名跟随[上游更新](https://github.com/tencent-connect/qqbot-nodejs/blob/main/CHANGELOG.md)。[silk-wasm](https://github.com/idranme/silk-wasm) 及内含编解码器保留各自许可，见安装目录中该模块的 LICENSE 和 NOTICE-SILK.txt。
