"""Read one public document anonymously. Edge receives the HTML, never network access."""
import asyncio
import base64
from http.client import HTTPSConnection, HTTPException
from ipaddress import IPv4Address
from pathlib import Path
import re
import socket
from urllib.parse import urlsplit

from .browser_text import title_preview
from .solitude_browser import ReadFailure, run_edge

SCRIPT = Path(__file__).with_name("public_edge.mjs")
LIMIT = 2 * 1024 * 1024


def destination(candidate):
    # Only public topic pages, not query-bearing links, IP literals, custom ports or userinfo.
    if not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?:/[a-zA-Z0-9_./%~-]*)?", candidate) or len(candidate) > 1024:
        return None
    parts = urlsplit(candidate)
    host = parts.hostname
    if (not host or len(host) > 253 or not re.fullmatch(r"(?:[a-z0-9-]{1,63}\.)+[a-z]{2,63}", host)
            or host.endswith((".localhost", ".internal", ".local", ".home", ".lan", ".arpa", ".onion"))
            or parts.path.startswith("//")):
        return None
    return host, parts.path or "/"


def _document(host, path, address):
    # Pin the numeric address even if DNS changes. TLS and Host still identify the original site.
    ip = IPv4Address(address)
    if not ip.is_global or ip.is_multicast or ip.is_reserved:
        raise ReadFailure("blocked")
    client = HTTPSConnection(host, timeout=8)
    client._create_connection = lambda *a, **kw: socket.create_connection((str(ip), 443), timeout=8)
    try:
        client.request("GET", path, headers={"Accept": "text/html", "User-Agent": "VoiceCompanion/0.2"})
        response = client.getresponse()
        if response.status == 401 or (300 <= response.status < 400 and re.search(
                r"(?i)(?:^|[./])(?:sign[-_]?in|log[-_]?in|passport)(?:[./?#]|$)", response.getheader("Location", ""))):
            raise ReadFailure("login")
        if response.status in (403, 412, 429):
            raise ReadFailure("restricted")
        if (response.status != 200 or response.headers.get_content_type() != "text/html"
                or response.getheader("Content-Encoding", "identity") != "identity"):
            raise ReadFailure("unsupported")
        doc = response.read(LIMIT + 1)
        if not doc or len(doc) > LIMIT:
            raise ReadFailure("unsupported")
        return doc
    finally:
        client.close()


async def article(pages, heading, summary, check):
    target = next((d for page in pages if (d := destination(page))), None)
    if not target:
        return "", heading, summary, "仅联网摘要" if summary else "未取得网页内容"
    host, path = target
    try:
        async with asyncio.timeout(30):
            check()
            info = await asyncio.get_running_loop().getaddrinfo(
                host + ".", 443, family=socket.AF_INET, type=socket.SOCK_STREAM)
            if not info:
                raise ReadFailure("unsupported")
            check()
            doc = await asyncio.to_thread(_document, host, path, info[0][4][0])
            check()
            payload = {"html": base64.b64encode(doc).decode("ascii")}
            result = await run_edge(SCRIPT, payload, check)
            text = result.get("excerpt")
            if result.get("reason") == "login":
                raise ReadFailure("login")
            if not isinstance(text, str) or not 100 <= len(text) <= 2400:
                raise ReadFailure("unsupported")
            name = result.get("title") or host
            return host, title_preview(name), text, "Edge 正文节选 · " + host
    except (ReadFailure, OSError, HTTPException) as exc:
        reason = {"login": "需要登录", "restricted": "站点限制访问",
                  "blocked": "地址不适合公开阅读"}.get(str(exc), "未能提取正文")
        return host, heading, summary, f"{host} · {reason}" + (" · 仅联网摘要" if summary else "")
