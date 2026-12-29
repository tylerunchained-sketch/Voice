# 用本人 QQ 绑定 Voice

在 Windows 上打开 Voice，进入「设置 → 渠道」，选择 QQ，点「配置」。如果当前已连接其他渠道，请先断开。切换渠道会保留 Discord 设置。

## 扫码绑定

1. 点「扫码绑定」。用**本人手机 QQ** 扫描窗口内的二维码，在腾讯页面按提示选择或创建机器人并确认。不要把二维码发给其他人。
2. 如果 QQ 同时返回了扫码人的身份，核对机器人 AppID，点「确认本人并填入」。无需复制密钥、AppID 或 OpenID。
3. 如果窗口提示私聊配对，等配对码出现后，在 3 分钟内用本人 QQ **单独发给该机器人**，只发完整的一行 `Voice-…`。不要转发、引用或发进群。收到确认后点「确认本人并填入」。
4. 默认接收文字。需要语音条时选择「文字与语音条」。点「保存」，再到「对话」点「连接」。允许扩展访问的开关独立于绑定，更换绑定后要重新确认。

扫码窗口或配置页点「取消」，本机旧绑定不变。取消无法撤销已在腾讯页面完成的创建或重置操作。二维码过期可重新扫码。配对失败可点「重新配对」获取新码，旧码失效。配对期间只监听指定机器人的单聊，口令不交给对话引擎，Voice 不主动发消息。

## 导入已有机器人

在「配置」点「导入已有机器人…」。仅在本机窗口输入该机器人的 AppID 和 AppSecret，点「开始私聊配对」，按上面的第 3、4 步操作。不要填写 QQ 号或已废弃的 Token。没有机器人时，可通过窗口的「打开 QQ 官方创建页」进入[腾讯快速创建页](https://q.qq.com/qqbot/openclaw/login.html)。已有机器人也可在 [QQ 开放平台](https://q.qq.com/) 管理。重新生成密钥会使使用旧密钥的其他设备断开。

无法配对时检查机器人开发设置中的消息接收方式为 WebSocket、本人可使用该机器人，以及 IP 白名单是否允许当前网络。先停止占用同一机器人连接的其他实例，再重试。参见[腾讯接入指南](https://bot.q.qq.com/wiki/agent-qqbot/)和[单聊事件说明](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/c2c_message_create.html)。

## 本机存储和隔离验证

二维码由 Segno 在内存生成。扫码使用腾讯的机器人授权任务，不读取电脑上的 QQ 登录状态。Voice 按[腾讯官方 SDK 的接入协议](https://github.com/tencent-connect/qqbot-agent-sdk/blob/6163b5dc979a2f12379b1916805009075008c3c3/src/qqbot_agent_sdk/onboard.py)独立实现，使用 Node.js 自带的 AES-GCM 验证并解密响应。直接绑定只认同一次成功响应中的 `bot_appid` 和 `user_openid`。补充配对只认该机器人收到的 `C2C_MESSAGE_CREATE.author.user_openid` 与精确匹配的随机口令。

密钥保存在配置目录下的独立 Windows DPAPI 文件中。配置只含文件引用、机器人和本人标识及渠道偏好。旧文件保留，便于恢复原有配置。换 Windows 账户或换电脑后请重新绑定。不要把密钥、二维码、配对码或凭据文件发给 Agent。DPAPI 不能防止同一 Windows 账户下的恶意程序读取密钥。

完整便携包自带依赖。源码环境先安装项目依赖和 Node.js 22.12 或更高版本，在仓库根目录执行 `npm.cmd ci --ignore-scripts --prefix voice/bridge` 安装桥依赖。

只需单独打开本机绑定窗口时，以下命令在指定的全新目录生成隔离配置。窗口启动时不发起注册。点「获取二维码」才联系腾讯。仅在本人确认保存后生成 `Voice.ini` 和加密文件，不启动桌面服务或连接聊天。取消退出码为 1，成功为 0。程序可从该 INI 的 `options/channel/qq` 读取 JSON 引用，不必通过命令行传递密钥。

```powershell
$target = Join-Path $env:LOCALAPPDATA ("Voice-QQ-" + [guid]::NewGuid().ToString("N"))
.\.venv\Scripts\python.exe -B -m voice.qq_setup_ui --directory $target
```

便携包在其根目录将解释器替换为 `.\runtime\python.exe`。独立窗口不修改日常配置。在正式面板使用时，请从渠道设置绑定。

## 离线回归

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p test_qq_setup.py -v
node.exe --test tests/qq_setup.test.cjs
```

测试使用替身响应、临时目录和离屏窗口，不访问实际机器人。真实扫码、账号权限和送达需要本人另行验收。
