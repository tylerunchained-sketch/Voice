"""Evidence-backed public reading. Neither model-selected URLs nor normal Edge profiles are inputs."""
import asyncio
from contextlib import aclosing
from copy import copy
import json
from uuid import uuid4

from voice.agents import ChatAPI, CommandAgent
from voice.extension_host import Interaction
from voice.models import CaptureSource, PlaybackSink, TurnEnvelope
from . import adaptive_browser, daily_browser, public_reader, solitude_browser as edge, web_sources
from .solitude._journal import SITES
from .solitude._text import planned_term


class PublicSources:
    def __init__(self, workspace, current, engine):
        self.ws = workspace
        self.current = current
        self.engine = engine
        self.closed = False

    def available(self, kind):
        if self.closed or kind not in self.ws.solitude.public_sources():
            return False
        if kind in SITES:
            return edge.available() and not (self.ws.root / "reader.lock").exists()
        return kind == "web" or kind == "public" and isinstance(self.engine, CommandAgent) and self.engine.provider == "codex"

    def check(self):
        if self.closed or not self.current() or (self.ws.root / "PAUSE").exists():
            raise ValueError("阅读已结束。")

    async def _think(self, cwd, prompt, keys, *, reader=None, before_send, web_actions=None):
        """A separate, ephemeral reader cannot encounter the main conversation's tools or send controls."""
        self.check()
        if isinstance(self.engine, CommandAgent) and self.engine.provider == "codex":
            engine = CommandAgent()
            engine.configure(dict(self.engine.options, cwd=str(cwd)))
        elif isinstance(self.engine, ChatAPI):
            engine = copy(self.engine)
            engine.options = dict(engine.options, system="")
            engine.history = {}
        else:
            raise edge.ReadFailure("reader_unavailable")
        ctx = Interaction(cwd=cwd, home=self.ws.home, controlled=True, private=True, ephemeral=True,
                          purpose="reader", web_actions=web_actions, search=web_actions is not None)

        def current():
            self.check()
            before_send()
            return True

        if reader:
            ctx.tools = [reader.tool]

            async def call(name, arguments):
                return await reader.call(arguments)
            ctx.tool = call
        ctx.check = current
        turn = TurnEnvelope(uuid4().hex, 0, CaptureSource.CHANNEL_TEXT, "reader", "", PlaybackSink.NONE)
        schema = {k: "" for k in keys}
        text = prompt + "\n最后只返回这个格式的 JSON，值为字符串。\n" + json.dumps(schema)
        try:
            async with aclosing(engine.stream_context(turn, text, interaction=ctx)) as stream:
                body = "".join([part async for part in stream])
            self.check()
            reply = json.loads(body)
            if not isinstance(reply, dict) or not all(isinstance(reply.get(key), str) for key in keys):
                raise ValueError("阅读结果格式不正确。")
            return reply
        finally:
            if isinstance(engine, CommandAgent):
                await engine.close()

    async def __call__(self, kind, term):
        if not self.available(kind) or not planned_term(term):
            return dict(status="reader_unavailable")
        calls = 0

        def count():
            nonlocal calls
            calls += 1

        self.check()
        with edge.workspace(self.ws.root):
            try:
                if kind == "web":
                    pages = await asyncio.to_thread(web_sources.search, term)
                    self.check()
                    return dict(status="ok", origin="维基百科", results=[
                        dict(title=title, text=text) for _, title, text in pages])
                if kind == "public":
                    count()
                    result = await web_sources.read_public(self.ws.cwd, term, before_send=self.check, think=self._think)
                    if not result:
                        return dict(status="no_evidence", calls=calls)
                    heading, summary, pages = result
                    self.check()
                    try:
                        _, heading, text, label = await public_reader.article(pages, heading, summary, self.check)
                    except (OSError, ValueError, TimeoutError, edge.ReadFailure):
                        self.check()
                        text, label = summary, "仅联网摘要"
                    if not text.strip():
                        return dict(status="no_evidence", calls=calls)
                    return dict(status="ok", title=heading, text=text, origin=label, calls=calls)
                with edge.reader_lock() as lock:
                    if not lock.primary:
                        return dict(status="browser_busy")
                    _, _, data, report = await adaptive_browser.explore(
                        self.ws.cwd, kind, term, self.check, count, think=self._think)
                self.check()
                cards = json.loads(data)
                titles = [card["title"] for card in cards]
                return dict(status="ok", origin=SITES[kind], titles=titles, text=report or data, calls=calls)
            except edge.ReadFailure as error:
                return dict(status=str(error), calls=calls)
            except (OSError, RuntimeError, ValueError, TimeoutError):
                return dict(status="no_evidence", calls=calls)

    async def lookup(self, text, recent, topic=""):
        self.check()
        with edge.workspace(self.ws.root):
            return await daily_browser.lookup(
                self.ws.cwd, self.ws.options["consult_sites"], text, current=self.current,
                claim=lambda: True, requested=True, context=lambda: recent, validate=self.check,
                visual_topic=topic, think=self._think)

    async def close(self):
        self.closed = True
