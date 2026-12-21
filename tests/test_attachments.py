import asyncio
from pathlib import Path
import tempfile
import unittest

import httpx

from voice.attachments import prepare


class AttachmentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.url = "https://cdn.discordapp.com/attachments/42/9/sample.txt?example=test"
        self.event = dict(type="text", channel="42", text="sample",
                          attachments=[dict(name="sample.txt", description="A test", size=4, url=self.url)])
        self.requests = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.reply))
        self.addAsyncCleanup(self.client.aclose)

    def reply(self, request):
        self.requests.append(request)
        return httpx.Response(200, content=b"file")

    async def test_default_and_explicit_link_never_download(self):
        for mode in ("summary", "links"):
            text, paths, warnings = await prepare(self.event, mode, self.folder, client=self.client)
            self.assertIn("sample.txt", text)
            self.assertEqual(self.url in text, mode == "links")
            self.assertFalse(paths or warnings)
        self.assertEqual(self.requests, [])
        self.assertEqual(list(self.folder.iterdir()), [])

    async def test_local_files_have_unique_names_and_do_not_replace_existing_content(self):
        source = self.folder / "sample.txt"
        source.write_bytes(b"unchanged")
        self.event["attachments"][0]["name"] = r"../..\sample.txt"
        files = []
        for _ in range(2):
            text, paths, warnings = await prepare(self.event, "local", self.folder, client=self.client)
            self.assertNotIn("https:", text)
            self.assertFalse(warnings)
            path = Path(paths[0])
            self.assertEqual(path.parent, self.folder)
            self.assertEqual(path.read_bytes(), b"file")
            self.assertNotIn(path, files)
            files.append(path)
        self.assertEqual(source.read_bytes(), b"unchanged")
        self.assertTrue(all("authorization" not in req.headers for req in self.requests))

    async def test_link_outside_selected_channel_or_host_is_not_fetched(self):
        self.event["text"] = "https://example.invalid/text-only"
        for url in (self.url.replace("/42/", "/25/"), self.url.replace("cdn.discordapp.com", "example.invalid"),
                    self.url.replace("https:", "http:"), self.url.replace("com/", "com:8080/")):
            self.event["attachments"][0]["url"] = url
            text, paths, warnings = await prepare(self.event, "local", self.folder, client=self.client)
            self.assertEqual(len(warnings), 1)
            self.assertFalse(paths)
            self.assertIn(self.event["text"], text)
        self.assertFalse(self.requests)

    async def test_cdn_rendition_size_differs_from_message_but_must_be_complete(self):
        for fmt, data in (("jpeg", b"\xff\xd8\xff" + bytes(30) + b"\xff\xd9"),
                          ("png", b"\x89PNG\r\n\x1a\n" + bytes(30) + b"\0\0\0\0IEND\xaeB`\x82"),
                          ("webp", b"RIFF\x0e\0\0\0WEBP" + bytes(10))):
            mime = "image/" + fmt
            for body, size, content_type, accepted in (
                    (data, len(data), mime, True), (data[:-1], len(data) - 1, mime, False),
                    (data, len(data) + 1, mime, False), (data, len(data), "text/plain", False)):
                headers = {"content-type": content_type, "content-length": str(size)}
                transport = httpx.MockTransport(lambda _: httpx.Response(200, headers=headers, content=body))
                async with httpx.AsyncClient(transport=transport) as client:
                    _, paths, warnings = await prepare(self.event, "local", self.folder, client=client)
                self.assertEqual(bool(paths), accepted, fmt)
                self.assertEqual(bool(warnings), not accepted)
                if accepted:
                    self.assertEqual(Path(paths[0]).read_bytes(), data)

    async def test_truncated_download_or_cancellation_never_leaves_a_partial_file(self):
        self.event["attachments"][0]["size"] = 500000
        _, paths, warnings = await prepare(self.event, "local", self.folder, client=self.client)
        self.assertFalse(paths)
        self.assertTrue(warnings)
        self.assertFalse(list(self.folder.iterdir()))
        started = asyncio.Event()

        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield bytes(131072)
                started.set()
                await asyncio.Event().wait()

        transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=Stream()))
        async with httpx.AsyncClient(transport=transport) as client:
            pending = asyncio.create_task(prepare(self.event, "local", self.folder, client=client))
            await asyncio.wait_for(started.wait(), 1)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        self.assertFalse(list(self.folder.iterdir()))
