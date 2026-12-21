"""Explicit handling for direct attachments in messages from the selected Discord user."""
import asyncio
from pathlib import Path
import re
import tempfile
import uuid

import httpx


def _link(attachment, channel):
    url = httpx.URL(attachment["url"])
    parts = url.path.split("/")
    if (url.scheme != "https" or url.host not in {"cdn.discordapp.com", "media.discordapp.net"}
            or url.port not in (443, None) or url.userinfo or len(parts) != 5
            or parts[1] not in ("attachments", "ephemeral-attachments")
            or parts[2] != channel or not parts[3].isdigit() or not parts[4]):
        raise ValueError("附件来源与已选择的频道不符")
    return url


def _name(attachment):
    label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(attachment.get("name") or "attachment"))
    label = label.strip(" .") or "attachment"
    # Keep enough room for the ID and Windows' 255 UTF-16 unit filename limit.
    if len(label.encode("utf-16-le")) > 400:
        label = label[:72] + "_" + label[-24:]
    return label


def _complete_image(response, path, written):
    # Discord can report the size of a different rendition in the message.
    # Accept a mismatch only for a complete, independently framed CDN image.
    headers = response.headers
    if (response.status_code != 200 or headers.get("content-length") != str(written)
            or headers.get("content-encoding", "identity") != "identity" or written < 12):
        return False
    mime = headers.get("content-type", "").partition(";")[0].strip().lower()
    with path.open("rb") as stream:
        head = stream.read(12)
        stream.seek(-12, 2)
        tail = stream.read()
    if mime == "image/jpeg":
        return head.startswith(b"\xff\xd8\xff") and tail.endswith(b"\xff\xd9")
    if mime == "image/png":
        return head.startswith(b"\x89PNG\r\n\x1a\n") and tail == b"\0\0\0\0IEND\xaeB`\x82"
    return (mime == "image/webp" and head[:4] == b"RIFF" and head[8:] == b"WEBP"
            and int.from_bytes(head[4:8], "little") + 8 == written)


async def _save(client, url, attachment, directory):
    destination = directory / (uuid.uuid4().hex + "_" + _name(attachment))
    partial = None
    try:
        async with client.stream("GET", url, follow_redirects=False) as response:
            response.raise_for_status()
            written = 0
            with tempfile.NamedTemporaryFile(dir=directory, suffix=".part", delete=False) as file:
                partial = Path(file.name)
                async for packet in response.aiter_bytes(chunk_size=131072):
                    file.write(packet)
                    written += len(packet)
                    await asyncio.sleep(0)
            if (isinstance(attachment.get("size"), int) and written != attachment["size"]
                    and not _complete_image(response, partial, written)):
                raise ValueError("附件大小不符")
        partial.rename(destination)
        partial = None
        return str(destination)
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)


async def prepare(event, mode, folder="", *, client=None):
    """Keep the message useful even if some files expire. Never follow URLs found in message text."""
    files = event.get("attachments") or []
    if not files:
        return event.get("text") or "", (), []
    if mode == "local" and client is None:
        async with httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(45, connect=10)) as local:
            return await prepare(event, mode, folder, client=local)
    paths, warnings = [], []
    lines = [(event.get("text") or "").strip()]
    for item in files:
        name = _name(item)
        description = " ".join(str(item.get("description") or "").split())
        line = f"附件 · {name}" + (f"（{description}）" if description else "")
        try:
            if mode == "links":
                line += " " + str(_link(item, event["channel"]))
            elif mode == "local":
                if not folder or not Path(folder).is_dir():
                    raise ValueError("请先指定附件目录")
                url = _link(item, event["channel"])
                paths.append(await _save(client, url, item, Path(folder).resolve()))
        except (OSError, ValueError, KeyError, TypeError, httpx.HTTPError, httpx.InvalidURL):
            warnings.append(f"未能读取附件「{name}」，已保留说明，请检查目录或链接有效期。")
        lines.append(line)
    return "\n".join(filter(None, lines)), tuple(paths), warnings
