"""One cancellable QQ authorization attempt. Only the panel consumes its events."""
import asyncio
import os
from pathlib import Path
from queue import SimpleQueue
import secrets
import threading
from urllib.parse import urlencode

from .agents import pipe_process, read_message
from .qq_credentials import Binding, Bot


class SetupError(ValueError):
    """Only fixed, locally defined messages may cross the UI boundary."""


async def scan(emit):
    from .qq import node_program

    try:
        node = node_program()
    except (OSError, ValueError, RuntimeError):
        raise SetupError("找不到 Node.js，请安装 22.12 或更高版本，或使用完整便携包。") from None
    root = Path(__file__).with_name("bridge")
    env = {k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP") if k in os.environ}
    async with pipe_process([node, str(root / "qq_setup.cjs")], root, env=env) as child:
        child.stdin.write(b"bind\n")
        await child.stdin.drain()
        async with asyncio.timeout(20):
            first = await read_message(child)
        ticket = first.get("task_id")
        if first.get("type") != "qr" or not isinstance(ticket, str) or not 1 <= len(ticket) <= 1024:
            raise SetupError("获取二维码失败，请检查与 QQ 开放平台的连接后重试。")
        query = urlencode(dict(task_id=ticket, _wv=2, source="voice"))
        emit("qr", "https://q.qq.com/qqbot/openclaw/connect.html?" + query)
        async with asyncio.timeout(300):
            result = await read_message(child)
        if result.get("type") == "expired":
            raise SetupError("二维码已过期，请重新扫码。")
        if result.get("type") != "bound":
            raise SetupError("QQ 未能完成授权，请检查网络并重新扫码。")
        return Bot(result["app_id"], result["secret"]), result.get("open_id")


async def authorize(bot, emit, cancelled):
    if bot is None:
        bot, owner = await scan(emit)
        if cancelled():
            raise asyncio.CancelledError
        if owner is not None and owner != "":
            return Binding(bot, owner)
    from .qq import pair

    emit("pairing", bot)
    code = "Voice-" + secrets.token_hex(8)
    async with asyncio.timeout(180):
        owner = await pair(bot.app_id, bot.secret, code, cancelled=cancelled,
                           on_ready=lambda: emit("code", code))
    return Binding(bot, owner)


class Attempt:
    """A distinct queue per attempt prevents a cancelled result from winning a retry."""
    def __init__(self, bot=None):
        self.events = SimpleQueue()
        self.stopped = threading.Event()
        self.task = None
        self.thread = threading.Thread(target=self._run, args=(bot,), daemon=True)
        self.thread.start()

    def cancel(self):
        self.stopped.set()
        task = self.task
        if task:
            try:
                task.get_loop().call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # loop already closed

    def _emit(self, kind, value):
        if not self.stopped.is_set():
            self.events.put((kind, value))

    async def _execute(self, bot):
        self.task = asyncio.current_task()
        if not self.stopped.is_set():
            binding = await authorize(bot, self._emit, self.stopped.is_set)
            self._emit("bound", binding)

    def _run(self, bot):
        try:
            asyncio.run(self._execute(bot))
        except asyncio.CancelledError:
            self._emit("error", "配对已停止，请重试。")
        except TimeoutError:
            self._emit("error", "等待 QQ 授权或私聊配对超时，请重试。")
        except SetupError as error:
            self._emit("error", str(error))
        except Exception:
            self._emit("error", "绑定失败。请检查网络、机器人凭据、WebSocket 设置和桥依赖，再重试。")
        finally:
            self.task = None
