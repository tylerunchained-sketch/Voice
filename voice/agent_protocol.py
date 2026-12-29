"""Visible answer framing and typed agent tool responses."""
import json
import tomllib
from typing import Any


def argument_list(raw):
    """Validate the same arguments in the panel, VoiceCtl and the launcher."""
    try:
        args = json.loads(raw or "[]")
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise ValueError
    except (ValueError, TypeError) as error:
        raise ValueError("附加参数必须是 JSON 字符串数组") from error
    return args


def cli_arguments(provider, raw):
    args = argument_list(raw)
    return args, split_codex_window(args)[0] if provider == "codex" else None


def split_codex_window(args):
    """Return the effective window and all unrelated options in original order."""
    window, rest = None, []
    tokens = iter(args)
    for token in tokens:
        rest.append(token)
        if token == "--":
            rest.extend(tokens)
            break
        paired = token in ("-c", "--config")
        if paired:
            assignment = next(tokens, None)
            if assignment is None:
                break
            rest.append(assignment)
        elif token.startswith("--config="):
            assignment = token[len("--config="):]
        elif token.startswith("-c"):
            assignment = token[2:].removeprefix("=")
        else:
            continue
        key, _, value = assignment.partition("=")
        if key.strip() != "model_context_window":
            continue
        try:
            parsed = tomllib.loads("window=" + value.strip())
            window = parsed["window"]
            if len(parsed) != 1 or type(window) is not int or not 0 < window < 2**63:
                raise ValueError
        except ValueError:
            raise ValueError("Codex 的 model_context_window 需要正整数。") from None
        del rest[-2 if paired else -1:]
    return window, rest


class CodexAnswer:
    """Only a declared final message can stream. Legacy replies wait for turn success."""

    def __init__(self):
        self._pending: dict[str, list[str]] = {}
        self._excluded: set[str] = set()
        self._completed: set[str] = set()
        self._last: str | None = None
        self._final: str | None = None
        self._sent: list[str] = []

    def boundary(self) -> None:
        # A tool or compaction after an unlabelled message disproves its terminal position.
        self._last = None
        self._pending.pop("", None)

    def _classify(self, key: str, phase: str | None) -> None:
        if phase is None:
            return
        if phase != "final_answer":
            self._excluded.add(key)  # commentary, partial_answer and future unknown phases
            self._pending.pop(key, None)
        elif key and key not in self._excluded and self._final is None:
            self._final = key

    def delta(self, params: dict[str, Any]) -> str:
        # Old delta-only servers omitted itemId. Never associate such text with a phased item.
        key = params.get("itemId", "")
        text = params.get("delta")
        if not isinstance(key, str) or key in self._completed:
            return ""
        self._classify(key, params.get("phase"))
        if key in self._excluded or not isinstance(text, str) or not text:
            return ""
        if key == self._final:
            if key in self._pending:
                text = "".join(self._pending.pop(key)) + text
            self._sent.append(text)
            return text
        if self._final is None:
            self._last = key
            self._pending.setdefault(key, []).append(text)
        return ""

    def item(self, item: dict[str, Any], *, completed: bool) -> str:
        if item.get("type") != "agentMessage":
            if item.get("type") not in ("reasoning", "userMessage"):
                self.boundary()
            return ""
        key = item.get("id", "")
        if not isinstance(key, str):
            return ""
        self._classify(key, item.get("phase"))
        if not key or key in self._excluded:
            return ""
        if completed:
            self._completed.add(key)
        text = item.get("text") if completed else None
        if self._final is None:
            self._last = key
            if isinstance(text, str) and text:
                self._pending[key] = [text]
            return ""
        if key != self._final:
            return ""
        # A completion snapshot can duplicate all deltas or supply a missing suffix.
        buffered = self._pending.pop(key, [])
        if not isinstance(text, str) or not text:
            text = "".join(buffered)
        if not text:
            return ""
        sent = "".join(self._sent)
        if not text.startswith(sent):
            return ""  # Never replay a divergent snapshot over text already delivered.
        suffix = text[len(sent):]
        self._sent.append(suffix)
        return suffix

    def legacy_reply(self) -> str:
        if self._final is not None or self._excluded or self._last is None:
            return ""
        return "".join(self._pending.get(self._last, ()))


def tool_failure(message="本次会话未允许这个工具或当前请求已失效。"):
    return dict(success=False, contentItems=[dict(type="inputText", text=message)])


async def invoke_tool(context, name, arguments):
    if not context:
        return tool_failure()
    if context.wait_for_input:
        await context.wait_for_input()
    context.validate()
    if (not context.tool or not isinstance(arguments, dict)
            or not any(t["name"] == name for t in context.tools)):
        return tool_failure()
    try:
        result = _tool_result(await context.tool(name, arguments))
    except Exception:
        result = tool_failure("这次调用未能完成，请核对当前会话、授权和参数。")
    # A revoked turn must end even when the tool itself failed. Sending an
    # ordinary tool error would let the model start another round.
    context.validate()
    return result


def _tool_result(value):
    if not isinstance(value, dict):
        return tool_failure()
    value = dict(value)
    if set(value) == {"success", "contentItems"} and all(
            isinstance(item, dict) and (
                item.get("type") == "inputText" and isinstance(item.get("text"), str)
                or item.get("type") == "inputImage" and str(item.get("imageUrl")).startswith("data:image/"))
            for item in value["contentItems"]):
        return value
    image = value.pop("_image", None)
    images = value.pop("_images", ())
    items = [dict(type="inputText", text=json.dumps(value, ensure_ascii=False, allow_nan=False))]
    for frame in ([image] if image else []) + list(images):
        if isinstance(frame, str) and frame.startswith("data:image/"):
            items.append(dict(type="inputImage", imageUrl=frame))
    return dict(success=value.get("ok") is not False and not value.get("error"), contentItems=items)


async def tool_response(event, interaction, thread, turn_id, calls):
    """Check ownership even for requests racing turn/start and duplicate call IDs."""
    data = event.get("params")
    if (not interaction or not isinstance(data, dict) or data.get("threadId") != thread
            or data.get("turnId") != turn_id or data.get("namespace")):
        return tool_failure()
    key = data.get("callId")
    if not isinstance(key, str) or not key or key in calls:
        return tool_failure()
    calls.add(key)
    return await invoke_tool(interaction, data.get("tool"), data.get("arguments"))


def check_workspace(response, directory, *, metadata=False):
    """Check an existing remote ID before applying or sending a prompt to its workspace."""
    from pathlib import Path

    thread = response.get("thread", {})
    for value in ([thread.get("cwd")] if metadata else [thread.get("cwd"), response.get("cwd")]):
        if not isinstance(value, str) or Path(value) != directory:
            raise ValueError("Codex 会话对应的工作目录已变化，请核对扩展的工作目录与会话关联。")
    environments = thread.get("environments")
    local = [dict(environmentId="local", cwd=str(directory), runtimeWorkspaceRoots=[str(directory)])]
    if environments not in (None, [], local):
        raise ValueError("Codex 会话还关联了其他工作目录。")


def memory_arguments(enabled):
    value = "true" if enabled else "false"
    return ["--enable" if enabled else "--disable", "memories",
            "-c", "memories.generate_memories=" + value, "-c", "memories.use_memories=" + value,
            "-c", "memories.dedicated_tools=" + value]


def controlled_arguments(*, native=False):
    inactive = ("apps", "plugins", "hooks", "shell_tool", "unified_exec", "tool_suggest",
                "view_image", "image_generation", "multi_agent", "multi_agent_v2")
    return [token for name in inactive for token in ("--disable", name)] + memory_arguments(native) + [
        "--enable", "skip_host_skill_discovery", "-c", "project_doc_max_bytes=0", "-c", "mcp_servers={}",
    ]
