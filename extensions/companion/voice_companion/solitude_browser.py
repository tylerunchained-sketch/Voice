"""A dedicated Edge reader with a per-workspace profile and a revocable process tree."""
import asyncio
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unicodedata

from voice.agents import pipe_process, read_message, write_message
from .browser_text import title_preview, valid_query as valid_query
from .solitude._journal import SITES, digest


class ReadFailure(Exception):
    """A fixed local reason code, never raw page data."""


def _clean(value, limit=None):
    if not isinstance(value, str) or (limit is not None and len(value) > limit):
        return ""
    value = "".join(c for c in value if unicodedata.category(c) != "Cf").strip()
    if not value.isprintable() or re.search(r"https?://|www\.|@|[\w.-]+\.(?:com|net|cn)/",
                                           unicodedata.normalize("NFKC", value), re.I):
        return ""
    return value


def card_title(value):
    return title_preview(_clean(value))


def summarize(site, term, response):
    if site not in SITES or not isinstance(response, dict) or set(response) != {"results"}:
        return None
    cards = response["results"]
    if type(cards) is not list or len(cards) > 3:
        return None
    results = []
    for card in cards:
        if type(card) is not dict or set(card) != {"title", "description"}:
            continue
        title = card_title(card["title"])
        if title:
            results.append(dict(title=title, description=_clean(card["description"], 180)))
    if not results:
        return None
    text = json.dumps(results, ensure_ascii=False, sort_keys=True)
    return digest(site + "\n" + text), term, text


_root = ContextVar("companion_reader_directory")


@contextmanager
def workspace(root):
    token = _root.set(root)
    try:
        yield
    finally:
        _root.reset(token)


def edge_exe():
    locations = [Path(os.environ[k]) / "Microsoft/Edge/Application/msedge.exe"
                 for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if os.environ.get(k)]
    return next((p for p in locations if p.is_file()), None)


def installation():
    base = Path(sys.executable).resolve().parent.parent
    node = base / "app/voice/bridge/node.exe"
    binary = str(node) if node.is_file() else shutil.which("node.exe")
    package = base / "addons/companion/browser/package.json"
    if not package.is_file():
        package = Path(__file__).resolve().parents[1] / "browser" / "package.json"
    if not binary or not (package.parent / "node_modules/playwright-core/package.json").is_file():
        return None
    return binary, package


def available():
    return bool(edge_exe() and installation())


@contextmanager
def reader_lock():
    from PySide6.QtCore import QLockFile

    lock = QLockFile(str(_root.get() / "reader.lock"))
    lock.setStaleLockTime(0)
    primary = lock.tryLock(0)
    try:
        yield SimpleNamespace(primary=primary)
    finally:
        if primary:
            lock.unlock()


@asynccontextmanager
async def helper(script, check):
    runtime, edge = installation(), edge_exe()
    if not runtime or not edge:
        raise ReadFailure("reader_unavailable")
    node, package = runtime
    root = _root.get()
    profile = root / "edge"
    if profile.resolve() != profile:
        raise ReadFailure("browser_busy")
    script = script.resolve(strict=True)
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "WINDIR", "LOCALAPPDATA", "APPDATA", "USERPROFILE", "PROGRAMDATA",
        "PROGRAMFILES", "PROGRAMFILES(X86)", "SYSTEMDRIVE", "COMSPEC", "PATH"}}
    with tempfile.TemporaryDirectory(dir=root, prefix="reader-", ignore_cleanup_errors=True) as tmp:
        env.update(TMP=tmp, TEMP=tmp, VOICE_READER_PROFILE=str(profile),
                   VOICE_READER_EDGE=str(edge), VOICE_READER_PACKAGE=str(package))
        check()
        async with pipe_process([node, str(script)], tmp, env=env) as child:
            try:
                yield child
            except TimeoutError:
                raise ReadFailure("browser_timeout") from None
            except (BrokenPipeError, ConnectionResetError):
                raise ReadFailure("browser_error") from None
            finally:
                child.stdin.close()
                if child.returncode is None:
                    try:
                        await asyncio.wait_for(child.wait(), 4)
                    except TimeoutError:
                        pass


async def exchange(child, payload, check):
    check()
    async with asyncio.timeout(45):
        await write_message(child, payload)
        response = asyncio.create_task(read_message(child))
        try:
            while not response.done():
                await asyncio.wait({response}, timeout=0.4)
                check()
            return response.result()
        except (EOFError, ValueError, RuntimeError):
            raise ReadFailure("browser_error") from None
        finally:
            if not response.done():
                response.cancel()
            await asyncio.gather(response, return_exceptions=True)


async def run_edge(script, payload, check):
    async with helper(script, check) as child:
        answer = await exchange(child, payload, check)
        async with asyncio.timeout(5):
            if await child.wait() != 0:
                raise ReadFailure("browser_error")
        check()
        return answer
