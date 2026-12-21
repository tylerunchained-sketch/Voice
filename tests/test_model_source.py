"""Tiny synthetic archives. No real network, model weights or user paths."""
import hashlib
from io import BytesIO
from pathlib import Path
from ssl import SSLEOFError
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from voice import model_source as models


class Response(BytesIO):
    def __init__(self, body, *, content_range=None, disconnect=False):
        super().__init__(body)
        self.status = 206 if content_range else 200
        self.headers = {"Content-Range": content_range} if content_range else {}
        self.disconnect = disconnect

    def read1(self, size):
        block = super().read1(size)
        if self.disconnect and not block:
            raise ConnectionResetError()
        return block


class ModelSourceTests(unittest.TestCase):
    files = {
        "decoder.int8.onnx": b"demo weights",
        "tokenizer/vocab.json": b"{}",
        "README.md": b"upstream details",
    }

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.parent = self.root / "中文 路径"
        self.destination = self.parent / models.MODEL_DIR
        self.path = self.root / "模型 压缩包.tar.bz2"
        self.body = self.make_archive()
        self.path.write_bytes(self.body)
        self.enterContext(patch.multiple(
            models, SIZE=len(self.body), SHA256=hashlib.sha256(self.body).hexdigest(),
            _FILES={name: len(data) for name, data in self.files.items()},
        ))
        self.opener = self.enterContext(patch.object(models, "build_opener"))
        self.enterContext(patch.object(models.time, "sleep"))

    def make_archive(self, *, omit=None, duplicate=None, link=None):
        output = BytesIO()
        with tarfile.open(fileobj=output, mode="w:bz2") as archive:
            items = list(self.files.items())
            if duplicate:
                items.append((duplicate, self.files[duplicate]))
            items += [
                ("test_wavs/clip.wav", b"dummy"),
                ("prepare.py", b"do not run"),
                ("../../../outside", b"no"),
                ("tokenizer/../../other", b"no"),
                ("file:alternate", b"no"),
            ]
            for name, data in items:
                if name == omit:
                    continue
                member = tarfile.TarInfo(f"{models.MODEL_DIR}/{name}")
                if name == link:
                    member.type = tarfile.SYMTYPE
                    member.linkname = "../../outside"
                else:
                    member.size = len(data)
                archive.addfile(member, BytesIO(data))
        return output.getvalue()

    def assert_model(self, output):
        self.assertEqual(output, self.destination)
        actual = {p.relative_to(output).as_posix(): p.read_bytes() for p in output.rglob("*") if p.is_file()}
        self.assertEqual(actual, self.files)
        self.assertEqual(list(self.parent.iterdir()), [output])
        self.assertEqual(set(self.root.iterdir()), {self.path, self.parent})

    def assert_clean(self):
        self.assertEqual(list(self.root.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), self.body)

    def test_import_is_local_and_only_selected_members_are_written(self):
        progress = []
        self.assert_model(models.install(
            self.parent, archive=self.path, progress=lambda *event: progress.append(event)))
        self.opener.assert_not_called()
        self.assertEqual(self.path.read_bytes(), self.body)
        self.assertEqual([stage for stage, pos, total in progress if pos == total],
                         ["正在校验模型", "正在解压模型"])
        self.assertTrue(all(0 <= pos <= total for _, pos, total in progress))

    def test_bad_digest_or_truncation_never_reaches_the_unpacker(self):
        with patch.object(models, "_extract") as unpack:
            for data in (self.body[:-1], bytes(len(self.body))):
                self.path.write_bytes(data)
                with self.assertRaises(ValueError):
                    models.install(self.parent, archive=self.path)
                self.assertEqual(self.path.read_bytes(), data)
                self.assertFalse(self.parent.exists())
            unpack.assert_not_called()
        self.opener.assert_not_called()

    def test_approved_names_must_be_complete_unique_regular_files(self):
        for variant in ("omit", "duplicate", "link"):
            data = self.make_archive(**{variant: "decoder.int8.onnx"})
            self.path.write_bytes(data)
            with self.subTest(variant=variant), patch.multiple(
                models, SHA256=hashlib.sha256(data).hexdigest(), SIZE=len(data)
            ), self.assertRaises(ValueError):
                models.install(self.parent, archive=self.path)
            self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_existing_file_or_directory_is_preserved_without_download(self):
        self.parent.mkdir()
        self.destination.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            models.install(self.parent)
        self.assertEqual(self.destination.read_bytes(), b"keep")
        self.destination.unlink()
        self.destination.mkdir()
        marker = self.destination / "existing"
        marker.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            models.install(self.parent)
        self.assertEqual(marker.read_bytes(), b"keep")
        self.opener.assert_not_called()

    def test_late_concurrent_install_cannot_be_replaced(self):
        self.parent.mkdir()

        def race(stage, done, total):
            if stage == "正在解压模型" and done == total:
                self.destination.mkdir()
                (self.destination / "winner").write_bytes(b"already installed")

        with self.assertRaises(FileExistsError):
            models.install(self.parent, archive=self.path, progress=race)
        self.assertEqual(list(self.parent.iterdir()), [self.destination])
        self.assertEqual(list(self.destination.iterdir()), [self.destination / "winner"])
        self.assertEqual((self.destination / "winner").read_bytes(), b"already installed")

    def test_cancellation_during_each_phase_cleans_staging(self):
        with self.assertRaises(models.Cancelled):
            models.install(self.parent, cancelled=lambda: True)
        self.opener.assert_not_called()
        for phase in ("正在下载模型", "正在校验模型", "正在解压模型"):
            self.opener.return_value.open.return_value = Response(self.body)
            stop = []

            def progress(stage, done, total):
                if stage == phase and done:
                    stop.append(True)

            with self.subTest(phase=phase), self.assertRaises(models.Cancelled):
                models.install(self.parent, progress=progress, cancelled=lambda: bool(stop))
            self.assert_clean()

    def test_resume_after_network_failure_uses_verified_range(self):
        size = len(self.body)
        self.opener.return_value.open.side_effect = [
            URLError("offline"), Response(self.body[:17], disconnect=True),
            Response(self.body[17:], content_range=f"bytes 17-{size - 1}/{size}"),
        ]
        self.assert_model(models.install(self.parent))
        calls = self.opener.return_value.open.call_args_list
        self.assertEqual(len(calls), 3)
        for call in calls:
            request = call.args[0]
            self.assertEqual(request.full_url, models.URL)
            self.assertFalse(request.has_header("Authorization"))
            self.assertFalse(request.has_header("Cookie"))
        self.assertEqual(calls[-1].args[0].get_header("Range"), "bytes=17-")

    def test_resume_after_tls_disconnect_preserves_the_existing_prefix(self):
        size = len(self.body)
        self.opener.return_value.open.side_effect = [
            Response(self.body[:14]), SSLEOFError(),
            Response(self.body[14:], content_range=f"bytes 14-{size - 1}/{size}"),
        ]
        self.assert_model(models.install(self.parent))
        self.assertEqual(self.opener.return_value.open.call_args.args[0].get_header("Range"), "bytes=14-")

    def test_full_response_after_short_read_restarts_at_zero(self):
        self.opener.return_value.open.side_effect = [Response(self.body[:10]), Response(self.body)]
        self.assert_model(models.install(self.parent))

    def test_untrusted_or_incomplete_downloads_leave_no_partial_model(self):
        for responses, error in [
            ([Response(self.body + b"extra")], ValueError),
            ([Response(bytes(len(self.body)))], ValueError),
            ([Response(self.body[:5]), Response(self.body, content_range="bytes 9-10/11")], ValueError),
            ([TimeoutError(), URLError("offline"), Response(self.body[:4])], OSError),
            ([HTTPError(models.URL, 404, "not found", {}, BytesIO())], OSError),
        ]:
            self.opener.return_value.open.side_effect = responses
            with self.subTest(error=error), self.assertRaises(error):
                models.install(self.parent)
            self.assert_clean()
