"""Optional conversational adapters. Transcripts travel only to the user's selected provider."""
import asyncio
from collections import deque
from contextlib import AsyncExitStack, aclosing, asynccontextmanager, suppress
from dataclasses import dataclass, field
import json
from pathlib import Path
import shutil
import uuid

from .environment import CHAT_KEY, access_key, plain_environment
from .win_process import CREATE_NO_WINDOW, CREATE_SUSPENDED, WindowsJob


def _image_prompt(text, interaction):
    # The controller may have rendered the prompt before a final permissions check.
    change = getattr(interaction, "revoked_image_note", None)
    return text.replace(*change, 1) if change else text


class ChatAPI:
    """Stream a Chat Completions reply, keeping completed history by conversation."""

    provider = "chat_api"

    def __init__(self):
        self.options = {}
        self.history = {}
        self._asr_notes: dict[tuple[str, str], str] = {}
        self._announcing_turns: set[str] = set()
        self._sequence = 0
        self.client = None

    def set_asr_context(self, profile_id: str, session: str, note: str) -> None:
        if note:
            self._asr_notes[(profile_id, session)] = note

    def clear_asr_context(self, profile_id: str | None = None) -> None:
        if profile_id is None:
            self._asr_notes.clear()
        else:
            for key in [k for k in self._asr_notes if k[0] == profile_id]:
                del self._asr_notes[key]

    def begin_asr_announcement(self, turn_id: str) -> None:
        self._announcing_turns.add(turn_id)

    def end_asr_announcement(self, turn_id: str) -> None:
        self._announcing_turns.discard(turn_id)

    @staticmethod
    def fields():
        return [
            dict(key="url", label="完整接口地址", placeholder="http://127.0.0.1:8080/v1/chat/completions"),
            dict(key="model", label="模型 ID"),
            dict(key="auth", type="bool", label="使用 VOICE_CHAT_API_KEY 环境变量"),
            dict(key="system", type="text", label="系统提示词（可选）"),
            dict(key="models", type="text", label="可选模型（每行一个 ID）"),
            dict(key="model_aliases", type="text", label="语音切换模型（每行 称呼=模型 ID）"),
            dict(key="effort", type="choice", label="思考等级", default="",
                 choices=[("服务默认", ""), ("低", "low"), ("中", "medium"), ("高", "high"), ("极高", "xhigh")]),
            dict(key="stream", type="bool", label="流式回复", default=True),
        ]

    def configure(self, options):
        self.options = options

    async def start(self):
        import httpx

        url = self.options.get("url", "").strip()
        if not url or not self.options.get("model"):
            raise ValueError("请设置完整对话接口地址和模型 ID")
        endpoint = httpx.URL(url)
        if not endpoint.host or endpoint.scheme not in ("http", "https") or endpoint.userinfo:
            raise ValueError("请使用不含账号密码的 HTTP 或 HTTPS 地址")
        headers = {}
        if self.options.get("auth"):
            key = access_key(CHAT_KEY)
            if not key:
                raise ValueError("请先设置 VOICE_CHAT_API_KEY，再启动 Voice")
            headers["Authorization"] = f"Bearer {key}"
        self.client = httpx.AsyncClient(headers=headers, trust_env=False, timeout=httpx.Timeout(120, connect=10))

    def stream_turn(self, turn, user_input, *, prompt=None):
        return self.stream_context(turn, user_input, prompt=prompt)

    async def stream_context(self, turn, user_input, *, prompt=None, interaction=None):
        from .agent_protocol import invoke_tool

        options = self.options
        session = interaction.session_key if interaction and interaction.session_key else turn.profile_id
        history = self.history.setdefault(session, {})
        self._sequence += 1
        number = self._sequence
        messages = []
        system_parts = []
        if options.get("system"):
            system_parts.append(options["system"])
        if turn.turn_id not in self._announcing_turns:
            if asr_note := self._asr_notes.get((turn.profile_id, session)):
                system_parts.append(asr_note)
        if system_parts:
            messages.append({"role": "system", "content": "\n\n".join(system_parts)})
        for key in sorted(history):
            messages.extend(history[key])
        question = {"role": "user", "content": prompt or user_input}
        messages.append(question)
        body = dict(model=options["model"], messages=messages, stream=options.get("stream", True))
        if interaction and interaction.tool and interaction.tools:
            body["tools"] = [dict(type="function", function=dict(
                name=t["name"], description=t["description"], parameters=t["inputSchema"])) for t in interaction.tools]
        if options.get("effort"):
            body["reasoning_effort"] = options["effort"]
        reply, requested = [], set()
        while True:
            if interaction:
                interaction.validate()
                # Every tool continuation resends this question. A watch may have
                # been revoked while other attachments and tool images remain valid.
                text = _image_prompt(prompt or user_input, interaction)
                question["content"] = ([{"type": "text", "text": text}, *(
                    dict(type="image_url", image_url={"url": image}) for image in interaction.images)]
                    if interaction.images else text)
            calls = {}
            preamble = []
            async with self.client.stream("POST", options["url"].strip(), json=body) as response:
                if response.status_code != 200:
                    raise RuntimeError(f"对话服务返回 HTTP {response.status_code}，请检查模型和账号配置")
                async for choice in self._choices(response, interaction):
                    delta = choice.get("message") or choice.get("delta") or {}
                    for i, tool in enumerate(delta.get("tool_calls") or []):
                        index = tool.get("index", i)
                        if type(index) is not int or index < 0:
                            raise ValueError("对话服务返回了无效的工具调用序号。")
                        call = calls.setdefault(index, dict(id="", name="", arguments=""))
                        function = tool.get("function") or {}
                        call["id"] += tool.get("id") or ""
                        for key in ("name", "arguments"):
                            call[key] += function.get(key) or ""
                    text = delta.get("content")
                    if isinstance(text, str) and text and not calls:
                        reply.append(text)
                        preamble.append(text)
                        yield text
            if not calls:
                break
            if not interaction or not interaction.tool:
                raise RuntimeError("当前对话未注册工具。")
            # Check the complete batch before any tool can advance a book or create a draft.
            batch = []
            for index in sorted(calls):
                call = calls[index]
                key = call["id"]
                if not key or key in requested:
                    raise ValueError("对话服务的工具调用编号重复或缺失。")
                requested.add(key)
                arguments = json.loads(call["arguments"])
                if not isinstance(arguments, dict):
                    raise ValueError("工具参数应为 JSON 对象。")
                batch.append((call, arguments))
            messages.append(dict(role="assistant", content="".join(preamble) or None, tool_calls=[
                dict(type="function", id=call["id"], function=dict(name=call["name"], arguments=call["arguments"]))
                for call, _ in batch]))
            images = []
            for call, arguments in batch:
                key = call["id"]
                result = await invoke_tool(interaction, call["name"], arguments)
                texts = []
                for item in result["contentItems"]:
                    if item["type"] == "inputImage":
                        images.append(dict(type="image_url", image_url={"url": item["imageUrl"]}))
                    else:
                        texts.append(item["text"])
                messages.append(dict(role="tool", tool_call_id=key, content="\n".join(texts)))
            if images:
                messages.append(dict(role="user", content=images))
            if interaction.answer is not None or interaction.settle and not interaction.include_reply:
                return
        if not reply:
            if interaction and (interaction.settle or interaction.fallback_answer):
                return  # The host supplies the authoritative acknowledgement or fallback.
            raise RuntimeError("对话服务未返回文字")
        def remember(question, answer):
            history[number] = ({"role": "user", "content": question}, {"role": "assistant", "content": answer})

        if interaction and interaction.finish:
            # The channel may sanitize a reply, fail to deliver it, or confirm replies out of order.
            interaction.commit_reply = remember
        elif not interaction or not interaction.ephemeral:
            if interaction and interaction.private:
                user_input = "[私下整理，不是用户发言]\n" + user_input
            remember(user_input, "".join(reply))

    async def _choices(self, response, interaction):
        async def documents():
            if "text/event-stream" not in response.headers.get("content-type", "").lower():
                yield json.loads(await response.aread())
                yield None
                return
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    value = line[5:].strip()
                    if value == "[DONE]":
                        yield None
                        return
                    if value:
                        yield json.loads(value)

        finished = False
        async for event in documents():
            if event is None:
                finished = True
                break
            if event.get("error"):
                raise RuntimeError("对话服务中断了回复")
            if interaction and interaction.observe and isinstance(usage := event.get("usage"), dict):
                interaction.observe(usage={"last": {"totalTokens": usage.get("total_tokens"),
                                                    "inputTokens": usage.get("prompt_tokens")}})
            if not event.get("choices"):
                continue
            choice = event["choices"][0]
            yield choice
            reason = choice.get("finish_reason")
            if reason == "length":
                raise RuntimeError("模型达到输出上限，已保留收到的文字")
            finished |= reason in ("stop", "tool_calls")
        if not finished:
            raise RuntimeError("对话流提前断开，已保留收到的文字")

    async def close(self):
        if self.client:
            await self.client.aclose()
        self.history.clear()
        self._asr_notes.clear()
        self._announcing_turns.clear()


@asynccontextmanager
async def pipe_process(args, cwd, *, env=None):
    """Scope the client's lifetime, including any helpers created by the selected CLI."""
    process = None
    job = WindowsJob()
    try:
        process = await asyncio.create_subprocess_exec(
            *args, cwd=cwd, env=plain_environment() if env is None else env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW | CREATE_SUSPENDED,
            limit=16 * 1024 * 1024,
        )
        job.adopt_suspended(process.pid)
        yield process
    finally:
        job.close()
        if process is not None:
            if process.returncode is None:
                with suppress(ProcessLookupError, PermissionError):
                    process.kill()
            with suppress(TimeoutError, OSError):
                await asyncio.wait_for(process.communicate(), 5)


async def write_message(child, message):
    child.stdin.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
    await child.stdin.drain()


class _AgentExited(RuntimeError):
    pass


async def read_message(child):
    while line := await child.stdout.readline():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if isinstance(message, dict):
            return message
    raise _AgentExited("Agent 已退出，请检查程序、工作目录、模型或登录状态")


class _ReconnectCodex(Exception):
    """Only raised by the read-only check *before* turn/start."""


@dataclass
class _VoiceConnection:
    scope: tuple
    child: asyncio.subprocess.Process
    stack: AsyncExitStack
    thread: str | None = None
    expiry: asyncio.TimerHandle | None = None
    supports_context: bool = False
    previous_parts: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def prepare_text(self, interaction, text, params):
        """Only an unchanged section on this checked, live connection can use the short cue."""
        previous, self.previous_parts = self.previous_parts, ()
        block = getattr(interaction, "reusable_prefix", None)
        if not self.supports_context or interaction.ephemeral or not block or block.full is not text:
            return text
        # This client truncates a value in the middle above 4,000 UTF-8
        # bytes. Leave room and fall back as a unit instead of clipping it.
        if not block.parts or any(not part or len(part.encode("utf-8")) > 3600 for _, part in block.parts):
            return text
        self.previous_parts = block.parts
        if previous != block.parts:
            return text
        brief = block.brief()
        if not brief or len(brief) >= len(text):
            return text
        # Send every part every turn. Codex retains unchanged entries across
        # compaction, including when a tool call is still in flight.
        params["additionalContext"] = {
            name: {"kind": "untrusted", "value": part} for name, part in block.parts
        }
        return brief


class CommandAgent:
    """Selected local CLI, one provider session per profile, no shell interpolation of input."""

    VOICE_IDLE_SECONDS = 180

    def __init__(self):
        self.options = {}
        self.sessions = {}
        self.active = {}
        self.on_compacted = None
        self.lock = asyncio.Lock()
        self._idle: _VoiceConnection | None = None
        self._closing: set[asyncio.Task] = set()
        self._closed = False

    @staticmethod
    def fields():
        return [
            dict(key="provider", label="模型后端", type="choice", default="codex",
                 choices=[("Codex", "codex"), ("Antigravity", "agy"), ("Claude Code", "claude"),
                          ("自定义 JSON 行协议", "custom")]),
            dict(key="executable", type="file", label="程序（留空从 PATH 查找）"),
            dict(key="cwd", type="directory", label="Agent 工作目录"),
            dict(key="model", label="模型 ID（留空使用默认模型）"),
            dict(key="models", type="text", label="可选模型（每行一个 ID）"),
            dict(key="model_aliases", type="text", label="语音切换模型（每行 称呼=模型 ID）"),
            dict(key="effort", type="choice", label="思考等级", default="",
                 choices=[("默认", ""), ("低", "low"), ("中", "medium"), ("高", "high"), ("极高", "xhigh")]),
            dict(key="args", label="附加参数（JSON 字符串数组）", default="[]",
                 hint="Codex 的 model_context_window 由上下文长度栏编辑，各会话共用。"),
        ]

    def configure(self, options):
        self.options = options
        self.provider = options.get("provider") or "codex"
        self.cwd = Path(options.get("cwd") or Path.home()).resolve()
        if not self.cwd.is_dir():
            raise ValueError("请选择有效的工作目录")
        executable = options.get("executable") or shutil.which(self.provider + ".exe")
        if not executable or not Path(executable).is_file():
            raise FileNotFoundError("请在设置中指定本机 Agent 的可执行文件")
        from .agent_protocol import cli_arguments
        args, self._configured_window = cli_arguments(self.provider, options.get("args"))
        self.command = [str(Path(executable).resolve()), *args]

    def _arguments(self, prior):
        args = list(self.command)
        if self.provider == "codex":
            return [*args, "app-server"]  # The default transport is newline-delimited stdio.
        if self.provider == "custom":
            return args
        if self.provider == "claude":
            args.extend(["-p", "--verbose", "--include-partial-messages"])
        args.extend(["--input-format", "stream-json", "--output-format", "stream-json"])
        for option in ("model", "effort"):
            if self.options.get(option):
                value = self.options[option]
                args.extend(["--" + option + "=" + value] if value.startswith("-") else ["--" + option, value])
        if prior:
            flag = "--conversation" if self.provider == "agy" else "--resume"
            args.extend([flag + "=" + prior] if prior.startswith("-") else [flag, prior])
        return args

    def stream_turn(self, turn, user_input, *, prompt=None):
        return self.stream_context(turn, user_input, prompt=prompt)

    def _voice_scope(self, turn, interaction, command, options):
        from .models import LIVE_SOURCES

        if not (self.provider == "codex" and interaction and interaction.controlled
                and interaction.thread and interaction.cwd and interaction.home
                and not interaction.private and interaction.purpose == "dialogue"
                and turn.capture_source in LIVE_SOURCES):
            return None
        # A different login, configuration or tool grant needs a fresh, fully
        # checked server even when its journal still points at the same thread.
        stamps = []
        for path in (interaction.home / "auth.json", interaction.home / "config.toml",
                     interaction.cwd / ".codex" / "config.toml"):
            try:
                stat = path.stat()
                stamps.append((stat.st_ino, stat.st_mtime_ns, stat.st_size))
            except FileNotFoundError:
                stamps.append(None)
            except OSError:
                return None
        return (turn.profile_id, interaction.session_key, interaction.cwd, interaction.home,
                tuple(command), tuple(stamps), options.get("model"), options.get("effort"),
                interaction.model_window, interaction.search, interaction.ephemeral,
                json.dumps(interaction.tools, sort_keys=True, ensure_ascii=False))

    def _expire(self, link):
        if self._idle is link:
            self._idle = None
            link.expiry.cancel()
            closing = asyncio.create_task(link.stack.aclose())
            self._closing.add(closing)
            closing.add_done_callback(self._closing.discard)

    async def stream_context(self, turn, user_input, *, prompt=None, interaction=None):
        from .agent_protocol import controlled_arguments

        async with self.lock:
            profile = turn.profile_id
            prior = self.sessions.get(profile)
            cwd = self.cwd
            env = {}
            if interaction:
                interaction.validate()
                if interaction.thread:
                    prior = interaction.prior
                cwd = interaction.cwd or cwd
                if interaction.home and self.provider == "codex":
                    env["env"] = dict(plain_environment(), CODEX_HOME=str(interaction.home))
                if interaction.images and self.provider not in ("custom", "codex"):
                    raise ValueError("当前模型后端无法接收屏幕画面。")
            command = self._arguments(prior)
            if interaction and self.provider == "codex":
                if interaction.controlled:
                    command[-1:-1] = controlled_arguments(native=interaction.native_memories)
                elif interaction.native_memories:
                    from .agent_protocol import memory_arguments
                    command[-1:-1] = memory_arguments(True)
            # Settings can change while retiring or starting a server. Keep the
            # reuse key and all Codex attempts on the same turn's settings.
            options = self.options.copy()
            scope = self._voice_scope(turn, interaction, command, options)
            cached, self._idle = self._idle, None
            if cached:
                cached.expiry.cancel()
                if (scope != cached.scope or not prior or cached.thread != prior
                        or cached.child.returncode is not None):
                    await cached.stack.aclose()
                    cached = None
            for reuse in ([cached, None] if cached else [None]):
                if self._closed:
                    raise RuntimeError("对话引擎已关闭")
                async with (reuse.stack if reuse else AsyncExitStack()) as stack:
                    child = reuse.child if reuse else await stack.enter_async_context(pipe_process(command, cwd, **env))
                    link = reuse or (_VoiceConnection(scope, child, stack) if scope else None)
                    self.active[turn.turn_id] = child
                    try:
                        args = (child, profile, prior, prompt or user_input, interaction)
                        if self.provider == "codex":
                            stream = self._codex(*args, link=link, options=options)
                        else:
                            stream = self._lines(*args)
                        async with aclosing(stream) as deltas:
                            async for text in deltas:
                                yield text
                    except _ReconnectCodex:
                        if self.active.get(turn.turn_id) is not child:
                            raise asyncio.CancelledError
                        continue
                    finally:
                        self.active.pop(turn.turn_id, None)
                    # Failed, cancelled and partially consumed generators always
                    # leave via the stack. Only a completed turn can be reused.
                    if link and not self._closed and child.returncode is None:
                        interaction.validate()
                        link.stack = stack.pop_all()
                        link.expiry = asyncio.get_running_loop().call_later(self.VOICE_IDLE_SECONDS, self._expire, link)
                        self._idle = link
                    return

    async def _codex(self, child, profile, prior, text, interaction=None, *, link=None, options=None):
        from .agent_protocol import CodexAnswer, check_workspace, tool_response

        if options is None:
            options = self.options.copy()
        queue = deque()
        cwd = interaction.cwd if interaction and interaction.cwd else self.cwd
        controlled = bool(interaction and interaction.controlled)

        async def receive():
            event = await read_message(child)
            if event.get("method") and "id" in event:
                if interaction and event["method"] == "item/tool/call":
                    return event
                await write_message(child, {"jsonrpc": "2.0", "id": event["id"],
                                             "error": {"code": -32601, "message": "Unavailable in Voice"}})
                raise RuntimeError("Agent 需要交互确认，请在原客户端处理")
            return event

        async def request(number, method, params):
            if interaction:
                interaction.validate()
                if method == "turn/start":
                    current = link.prepare_text(interaction, text, params) if link else text
                    params["input"][0]["text"] = _image_prompt(current, interaction)
                    params["input"].extend(dict(type="image", url=image) for image in interaction.images)
            await write_message(child, dict(jsonrpc="2.0", id=number, method=method, params=params))
            while True:
                event = await receive()
                if not event.get("method") and event.get("id") == number:
                    if "error" in event:
                        if method == "config/read" and event["error"].get("code") in (-32600, -32601, -32602):
                            return {}  # Older app servers only support the thread override.
                        raise RuntimeError(f"Codex 请求失败（{method}），请检查模型、工作目录和登录状态。")
                    return event["result"]
                if number == 3:
                    queue.append(event)
                elif "id" in event and event.get("method") == "item/tool/call":
                    await write_message(child, dict(jsonrpc="2.0", id=event["id"],
                                                     result=await tool_response(event, None, None, None, set())))

        warm = bool(link and link.thread)
        if not warm:
            init = {"clientInfo": {"name": "voice", "version": "1.0.0"}}
            if interaction:
                init["capabilities"] = {"experimentalApi": True}
            hello = await request(1, "initialize", init)
            if link:
                # Unknown optional fields can be silently ignored. Only use
                # the wire format for a client verified end to end.
                agent = hello.get("userAgent") if isinstance(hello, dict) else None
                link.supports_context = isinstance(agent, str) and agent.partition(" ")[0] == "voice/0.172.0"
            await write_message(child, {"jsonrpc": "2.0", "method": "initialized"})
        params = {"threadId": prior, "excludeTurns": True} if prior else {"cwd": str(cwd)}
        if interaction and interaction.cwd and prior:
            try:
                async with asyncio.timeout(2 if warm else None):
                    meta = await request(10, "thread/read", dict(threadId=prior, includeTurns=False))
            except (OSError, _AgentExited) as error:
                if not warm:
                    raise
                interaction.validate()
                raise _ReconnectCodex from error
            if meta.get("thread", {}).get("id") != prior:
                raise ValueError("Codex 返回了其他会话")
            previous = None if warm else interaction.previous_cwd
            stored = meta["thread"].get("cwd")
            check_workspace(meta, previous if previous and stored and Path(stored) == previous else cwd, metadata=True)
            status = (meta["thread"].get("status") or {}).get("type")
            if warm and status not in (None, "idle"):
                interaction.validate()
                raise _ReconnectCodex
        if interaction and interaction.cwd:
            params.update(cwd=str(cwd), runtimeWorkspaceRoots=[str(cwd)])
        if controlled:
            params.update(approvalPolicy="never", sandbox="read-only",
                          config={"web_search": "live" if interaction.search else "disabled"})
            if not prior:
                params.update(environments=[], selectedCapabilityRoots=[])
        if interaction and interaction.ephemeral and not prior:
            params["ephemeral"] = True
        if interaction and interaction.tools and not prior:
            params["dynamicTools"] = [dict(tool, type="function") for tool in interaction.tools]
        if options.get("model"):
            params["model"] = options["model"]
            if (not warm and not self._configured_window and interaction and interaction.model_window
                    and interaction.model_window[0] == params["model"]):
                # An old Companion request must not override the user's CLI,
                # profile or workspace config. Ask the same server that will
                # open the thread so its own configuration precedence applies.
                config = {}
                with suppress(TimeoutError):
                    async with asyncio.timeout(2):
                        config = await request(11, "config/read", dict(cwd=str(cwd), includeLayers=False))
                effective = config.get("config") if isinstance(config, dict) else None
                if not isinstance(effective, dict) or effective.get("model_context_window") is None:
                    params.setdefault("config", {})["model_context_window"] = interaction.model_window[1]
        if warm:
            thread = link.thread
        else:
            opened = await request(2, "thread/resume" if prior else "thread/start", params)
            thread = opened["thread"]["id"]
            if not isinstance(thread, str) or not thread or prior and thread != prior:
                raise RuntimeError("Codex 返回了其他会话")
            if interaction and interaction.cwd:
                check_workspace(opened, cwd)
            if controlled:
                sandbox = opened.get("sandbox") or {}
                if (opened.get("approvalPolicy") != "never" or sandbox.get("type") != "readOnly"
                        or sandbox.get("networkAccess") is not False):
                    raise RuntimeError("Codex 未确认所选会话的只读工作环境。")
            if link:
                link.thread = thread
        if interaction:
            interaction.mark("thread_ready_ms")
            if interaction.metrics is not None:
                interaction.metrics["codex_reused"] = warm
        if interaction and interaction.thread:
            interaction.validate()
            interaction.thread(thread)
        else:
            self.sessions[profile] = thread
        params = {"threadId": thread, "input": [{"type": "text", "text": text}]}
        if controlled:
            params["environments"] = []
        params.update({k: options[k] for k in ("model", "effort") if options.get(k)})
        turn_id = (await request(3, "turn/start", params))["turn"]["id"]
        if interaction:
            interaction.mark("turn_accepted_ms")
        if not isinstance(turn_id, str) or not turn_id:
            raise RuntimeError("Codex 未确认本轮编号")
        answer = CodexAnswer()
        calls = set()
        compacted = False
        while True:
            event = queue.popleft() if queue else await receive()
            method, data = event.get("method"), event.get("params") or {}
            if "id" in event and method == "item/tool/call":
                if data.get("threadId") == thread and data.get("turnId") == turn_id:
                    answer.boundary()
                result = await tool_response(event, interaction, thread, turn_id, calls)
                await write_message(child, dict(jsonrpc="2.0", id=event["id"], result=result))
                continue
            if data.get("threadId", thread) != thread:
                continue
            if method == "turn/completed" and data["turn"]["id"] == turn_id:
                if data["turn"]["status"] != "completed":
                    raise RuntimeError("Codex 未完成本轮对话")
                if delta := answer.legacy_reply():
                    yield delta
                return
            compaction = method == "thread/compacted" and data.get("threadId") == thread
            if data.get("turnId", turn_id if compaction else None) != turn_id:
                continue
            if interaction and method == "item/completed" and data["item"].get("type") == "userMessage":
                interaction.mark("agent_input_ms")
            if compaction:
                answer.boundary()
            if interaction and interaction.progress:
                if method == "item/started" and data["item"].get("type") == "contextCompaction":
                    interaction.progress("compacting")
                elif compaction or (method == "item/completed" and data["item"].get("type") == "contextCompaction"):
                    interaction.progress("resuming")
            if interaction and interaction.dialogue and not controlled and method == "item/completed":
                item = data.get("item") or {}
                if item.get("status") == "completed" and (
                        item.get("type") == "commandExecution" and item.get("exitCode") == 0
                        or item.get("type") == "fileChange"
                        or item.get("type") == "mcpToolCall" and not item.get("error")
                        and not (item.get("result") or {}).get("isError")):
                    interaction.dialogue.live = True
            if (interaction and interaction.search and interaction.web_actions is not None
                    and method == "item/completed" and data["item"].get("type") == "webSearch"):
                action = data["item"].get("action") or {}
                if action.get("type") in ("search", "openPage", "findInPage"):
                    interaction.web_actions.append(action)
            if interaction and interaction.observe:
                if method == "item/started" and data["item"].get("type") in (
                        "dynamicToolCall", "mcpToolCall", "webSearch", "commandExecution"):
                    interaction.mark("first_tool_ms")
                if method == "item/started" and data["item"].get("type") == "reasoning":
                    interaction.mark("first_reasoning_ms")
                if method == "item/started" and data["item"].get("type") == "contextCompaction":
                    interaction.mark("compaction_start_ms")
                if method == "thread/tokenUsage/updated":
                    window = (data.get("tokenUsage") or {}).get("modelContextWindow")
                    if interaction.metrics is not None and isinstance(window, int):
                        interaction.metrics["model_context_window"] = window
                    interaction.observe(usage=data.get("tokenUsage"))
            if not compacted and (compaction or (
                    method == "item/completed" and data["item"].get("type") == "contextCompaction")):
                compacted = True
                answer.boundary()
                if interaction and interaction.observe:
                    interaction.observe(compacted=True)
                    interaction.mark("compaction_done_ms")
                if callable(self.on_compacted):
                    self.on_compacted(profile)
            if method == "item/agentMessage/delta":
                if delta := answer.delta(data):
                    yield delta
            elif method in ("item/started", "item/completed"):
                if delta := answer.item(data["item"], completed=method == "item/completed"):
                    yield delta

    async def _lines(self, child, profile, prior, text, interaction=None):
        if interaction:
            interaction.validate()
            text = _image_prompt(text, interaction)
        if self.provider == "agy":
            body = {"event": "user", "message": {"content": text}}
        elif self.provider == "claude":
            body = {"type": "user", "uuid": str(uuid.uuid4()), "parent_tool_use_id": None,
                    "message": {"role": "user", "content": text}}
        else:
            body = {"text": text, "session": prior, "model": self.options.get("model"),
                    "effort": self.options.get("effort")}
            if interaction and interaction.images:
                body["images"] = interaction.images
        await write_message(child, body)
        emitted = ""
        while True:
            event = await read_message(child)
            delta = result = session = None
            if self.provider == "agy":
                name = event.get("event")
                payload = event.get(name) or {}
                session = event.get("conversation_id") or payload.get("conversation_id")
                if name == "step_update" and payload.get("step_type") == "agent_response":
                    delta = payload.get("text_delta")
                if name == "result":
                    if payload.get("status") != "SUCCESS":
                        raise RuntimeError("Antigravity 未完成本轮对话")
                    result = payload.get("response") or ""
            elif self.provider == "claude":
                session = event.get("session_id")
                if event.get("type") == "stream_event" and not event.get("parent_tool_use_id"):
                    part = event.get("event", {}).get("delta", {})
                    if part.get("type") == "text_delta":
                        delta = part.get("text")
                elif event.get("type") == "result":
                    if event.get("is_error") or event.get("subtype") != "success":
                        raise RuntimeError("Claude Code 未完成本轮对话")
                    result = event.get("result") or ""
            else:
                if event.get("error"):
                    raise RuntimeError(str(event["error"]))
                session, delta = event.get("session"), event.get("delta")
                if event.get("done"):
                    result = event.get("text", "")
            if session:
                if not isinstance(session, str) or prior and prior != session:
                    raise RuntimeError("Agent 在对话中途更换了会话")
                if interaction and interaction.thread:
                    interaction.validate()
                    interaction.thread(session)
                else:
                    self.sessions[profile] = session
                prior = session
            if delta:
                emitted += delta
                yield delta
            if result is not None:
                if result.startswith(emitted) and result != emitted:
                    yield result[len(emitted):]
                return

    async def interrupt_turn(self, turn_id):
        child = self.active.pop(turn_id, None)
        if child and child.returncode is None:
            with suppress(ProcessLookupError, PermissionError):
                child.kill()
            return True
        return False

    async def close(self):
        self._closed = True
        try:
            for key in list(self.active):
                await self.interrupt_turn(key)
            if self._idle:
                self._expire(self._idle)
            if self._closing:
                await asyncio.gather(*self._closing)
        finally:
            self.sessions.clear()
