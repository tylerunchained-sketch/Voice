"""Offline Codex contract check. The only model endpoint is an in-process script."""
import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import threading
from unittest.mock import patch
from uuid import uuid4

from voice.agents import CommandAgent
from voice.extension_host import Interaction
from voice.models import CaptureSource, PlaybackSink, TurnEnvelope


@contextmanager
def script(replies=None):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            self.send_error(404)

        def do_POST(self):
            if not self.path.startswith("/v1/responses"):
                return self.send_error(404)
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            assert not self.headers.get("Authorization")
            payload = json.loads(raw)
            calls.append(payload)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            def send(kind, **data):
                event = dict(type=kind, **data)
                self.wfile.write(("event: " + kind + "\ndata: " + json.dumps(event) + "\n\n").encode())
                self.wfile.flush()

            n = len(calls)
            model = payload.get("model", "gpt-5")
            response = dict(id="resp_" + str(n), object="response", status="in_progress",
                            created_at=1700000000, model=model, output=[])
            send("response.created", response=response)
            if replies is None:
                result = (("voice_test_echo", {"say": "hello"}) if n == 1 else
                          "工具回执正确。" if n == 2 else "已经恢复原会话。")
            else:
                result = replies[n-1] if n <= len(replies) else "意外的额外请求。"
            if isinstance(result, tuple):
                tool, arguments = result
                item = dict(type="function_call", name=tool, arguments=json.dumps(arguments),
                            id=f"fc_test_{n}", call_id=f"call_test_{n}", status="completed")
                send("response.output_item.added", output_index=0, item=dict(item, arguments="", status="in_progress"))
            else:
                chunks = [result] if isinstance(result, str) else result
                item = dict(type="message", role="assistant", phase="final_answer", id=f"msg_{n}",
                            status="completed", content=[])
                send("response.output_item.added", output_index=0, item=dict(item, content=[], status="in_progress"))
                text = ""
                for delta in chunks:
                    send("response.output_text.delta", item_id=item["id"], output_index=0, content_index=0, delta=delta)
                    text += delta
                item["content"] = [dict(type="output_text", text=text, annotations=[])]
            send("response.output_item.done", output_index=0, item=item)
            usage = dict(input_tokens=250, output_tokens=20, total_tokens=270,
                         input_tokens_details=dict(cached_tokens=0), output_tokens_details=dict(reasoning_tokens=0))
            send("response.completed", response=dict(response, output=[item], status="completed", usage=usage))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, calls
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def environment(path, port):
    root = Path(path)
    cwd, home, tmp = root / "workspace", root / "codex", root / "temp"
    for d in (cwd, home, tmp):
        d.mkdir()
    config = f'''
model_provider = "voice_fixture"
model = "gpt-5"
check_for_update_on_startup = false
analytics.enabled = false
feedback.enabled = false

[model_providers.voice_fixture]
name = "Voice local test"
base_url = "http://127.0.0.1:{port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
supports_websockets = false
'''
    (home / "config.toml").write_text(config, encoding="utf-8")
    allowed = {k: v for k, v in os.environ.items() if k.upper() in (
        "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "SYSTEMDRIVE", "PROCESSOR_ARCHITECTURE")}
    allowed.update(dict(TEMP=str(tmp), TMP=str(tmp), USERPROFILE=str(root), APPDATA=str(root),
                        LOCALAPPDATA=str(root), HOME=str(root), CODEX_HOME=str(home),
                        HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
                        ALL_PROXY="http://127.0.0.1:1", NO_PROXY="127.0.0.1,localhost"))
    return cwd, home, allowed


async def exercise(exe, path, port, calls):
    cwd, home, allowed = environment(path, port)
    threads, tools, usage = [], [], []

    async def tool(name, args):
        tools.append((name, args))
        return dict(ok=True, ticket="fixture-1234")

    with patch.dict(os.environ, allowed, clear=True):
        for i in range(2):
            engine = CommandAgent()
            engine.configure(dict(executable=exe, cwd=str(cwd), provider="codex", model="gpt-5"))
            ctx = Interaction(cwd=cwd, home=home, controlled=True, thread=threads.append,
                              prior=threads[-1] if threads else None, tool=tool,
                              observe=lambda **info: usage.append(info))
            ctx.tools = [dict(name="voice_test_echo", description="Say a short test phrase.",
                              inputSchema=dict(type="object", additionalProperties=False,
                                               properties={"say": {"type": "string"}}, required=["say"]))]
            turn = TurnEnvelope(uuid4().hex, i + 1, CaptureSource.DISCORD_TEXT, "daily", "channel", PlaybackSink.NONE)
            try:
                async with asyncio.timeout(30):
                    text = "".join([item async for item in engine.stream_context(turn, "仅限模拟。",
                                                                                 interaction=ctx)])
                assert text == ("工具回执正确。" if i == 0 else "已经恢复原会话。")
            finally:
                await engine.close()
    assert len(threads) == 2 and threads[0] == threads[1]
    assert tools == [("voice_test_echo", {"say": "hello"})]
    assert "fixture-1234" in json.dumps(calls[1].get("input"))
    assert all(any(t.get("name") == "voice_test_echo" for t in c["tools"]) for c in calls)
    assert len(usage) >= 2


if __name__ == "__main__":
    app = shutil.which("codex.exe")
    if not app:
        raise SystemExit("请先把 codex.exe 加入 PATH。")
    with TemporaryDirectory() as path, script() as (port, calls):
        asyncio.run(exercise(app, path, port, calls))
        print("Codex 本机协议检查通过，已验证动态工具、用量回调与恢复会话。")
