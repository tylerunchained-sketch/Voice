# 给渠道插件接入语音消息和附件

先按[渠道插件约定](plugins.md#渠道)实现收发文字。下面两种功能可以单独启用。插件负责平台鉴权、发送目标、文件来源和媒体编解码。只接受已绑定用户在所选会话中直接发来的内容，忽略机器人自己的消息、转发和引用中的文件。

## 一次发送整条语音

如果平台要求先上传整段录音，可以使用 [VoiceMessages](../voice/voice_messages.py)。每次连接创建一个实例，绑定一个语音目的地。以下代码展示需要加入渠道类的方法，`self.api` 代表插件自己的平台客户端。

```python
import asyncio
from voice.voice_messages import VoiceMessages

class RecordedChannel:
    voice_enabled = True

    def __init__(self):
        self.voice_active = False
        self.inbox = asyncio.Queue()
        self.clips = VoiceMessages(self.send_clip, self.inbox.put_nowait, max_seconds=60)

    # 在 start() 登录并核验目标后设置 self.voice_active = True。
    # 由平台回调在同一事件循环中调用，pcm 为解码后的录音。
    def received_clip(self, pcm):
        for event in self.clips.incoming(pcm):
            self.inbox.put_nowait(event)

    async def events(self):
        yield {"type": "ready"}
        while True:
            yield await self.inbox.get()

    async def send_event(self, event):
        if await self.clips.handle(event):
            return
        if event["type"] == "text":
            await self.api.send_text(event["text"])

    async def send_clip(self, pcm):
        async with asyncio.timeout(45):
            await self.api.encode_and_upload(pcm, rate=48000, channels=2)

    async def close(self):
        self.voice_active = False
        await self.clips.close()
        await self.api.close()
```

- 输入为 16 kHz 单声道有符号 16 位小端 PCM 字节。助手切成最长 32 毫秒的 `audio` 事件，末尾提交一次 `commit`，沿用当前的语音检测、识别和打断设置。只有静音或人声太短时可能没有转录。插件在解码前应限制输入大小和时长。
- 输出为 48 kHz 双声道有符号 16 位小端 PCM 字节。助手按播放编号收集，在 `end` 后一次交给 `send_clip`。默认最多缓存 180 秒，约 33 MiB，可根据平台上限调整。超长时取消整条语音并报告失败。只想回语音时，可设置 `text_enabled = False`。
- `send_clip` 应等平台接受后才返回，失败时抛出异常。助手用 `buffered` 释放合成缓冲，成功后才发 `drained`。成功只表示平台接收，无法据此判断用户是否听过。暂停时延迟提交，停止或关闭时取消待发送内容及尚在执行的上传。平台已收到的请求无法保证撤回。

实时通话仍按[渠道协议](plugins.md#渠道)直接发送音频并报告实际播放进度。无需经过这个助手。

仅有语音条的渠道可像 [QQ](qq.md) 一样声明 `realtime = False`，保持 `voice_active = False`，就绪后单独声明 `voice_messages_active = True`，断开时清除。这样可使用识别、合成，同时避免把语音条连接当成扩展所需的实时通话。设置 `realtime = False` 会禁用该会话的户外模式和插话打断。旧插件不声明时沿用原行为。

要让连续录音逐条识别和回复，给同一条录音的每个 `audio` 帧和末尾的 `commit` 都加上 `recorded=True` 和相同的消息 `id`。先在插件中限制时长并解码完整录音，再连续交付这些帧，不要交错传入多条录音。Voice 按提交顺序排队，等待上一轮结束后开始下一条，`!stop` 会清除等待中的录音。

## 从已核验的消息读取附件

在 `text` 事件中附上 `attachments`，例如

```python
yield {
    "type": "text", "channel": "room", "id": "msg-5", "text": "看一下",
    "attachments": [{"id": "file-8", "name": "report.png", "size": 8192}],
}
```

在插件的 `fields()` 中提供用户可选的模式，启动时设置实例属性 `attachment_mode` 和 `attachment_folder`。默认 `summary` 只向 Agent 提供文件名和可选的 `description`。仅接收模式始终只显示摘要。另两种模式分别调用下列方法，插件可以只支持其中一种。

```python
async def attachment_chunks(self, event, item):
    # local 模式。必须确认文件属于本次消息。
    async for block in self.api.file_bytes(event["channel"], event["id"], item["id"]):
        yield block  # bytes

async def attachment_link(self, event, item):
    # links 模式。仅当用户同意将临时链接交给 Agent 时使用。
    return await self.api.signed_url(event["channel"], event["id"], item["id"])
```

- `local` 要求用户指定现有目录。插件提供异步生成器，Voice 为每个文件生成独立文件名，核对字节数并在写完后提供本机路径。单个插件附件最大 32 MiB，已知长度时将整数 `size` 设为预期字节数，未知则省略。中断会删除未完成的临时文件，已保存文件保留在目录里。
- `links` 仅接受不带用户名和密码的 HTTPS 地址。获得临时链接的一方可能可以直接访问文件。应由插件核验文件归属并向平台申请链接，不能透传正文里的网址。
- 每个插件附件的处理限时 45 秒。缺少相应方法、超时或处理失败时，Voice 会保留摘要并提示用户。框架不会自行下载第三方事件里的 `url`。Discord 仍沿用原有频道和 CDN 校验。

运行 `python -B -m unittest tests.test_channel_media tests.test_attachments` 可在本地验证缓冲、取消、失败恢复和附件处理，无需连接平台。
