"""No Windows focus changes, keyboard events or access to the user's actual clipboard."""
import ctypes
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from voice import text_input


class Clipboard:
    def __init__(self):
        self.data = {13: "before"}
        self.stamp = 5
        self.open = False

    def OpenClipboard(self, owner):
        assert not self.open
        self.open = True

    def CloseClipboard(self):
        assert self.open
        self.open = False

    def EmptyClipboard(self):
        assert self.open
        self.data.clear()
        self.stamp += 1

    def EnumClipboardFormats(self, previous):
        assert self.open
        return next((key for key in sorted(self.data) if key > previous), 0)

    def GetClipboardData(self, fmt):
        assert self.open
        return self.data[fmt]

    def SetClipboardData(self, fmt, value):
        assert self.open
        self.data[fmt] = value
        self.stamp += 1

    def SetClipboardText(self, value, fmt):
        self.SetClipboardData(fmt, value)

    def GetClipboardSequenceNumber(self):
        return self.stamp

    def RegisterClipboardFormat(self, fmt):
        return {
            "ExcludeClipboardContentFromMonitorProcessing": 40000,
            "CanIncludeInClipboardHistory": 40001,
            "CanUploadToCloudClipboard": 40002,
            "CanUploadClipboardDataToCloud": 40003,
        }.get(fmt, 40099)


class InputTests(unittest.TestCase):
    def setUp(self):
        self.clip = Clipboard()
        fake_gui = SimpleNamespace(CreateWindow=Mock(return_value=51), DestroyWindow=Mock())
        self.enterContext(patch.dict(sys.modules, win32gui=fake_gui, win32clipboard=self.clip))
        self.paste = self.enterContext(patch("voice.text_input._paste_shortcut"))
        self.enterContext(patch("voice.text_input.time.sleep"))
        self.fallback = Mock()

    def test_one_batch_contains_utf16_keyup_pairs_and_no_virtual_enter(self):
        win = Mock()
        win.GetForegroundWindow.return_value = 7
        with patch("voice.text_input.C.WinDLL", return_value=win):
            value = "中🌱\r\nHi"
            win.SendInput.side_effect = lambda n, data, size: n
            text_input.type_unicode(value, 7)
            size, keys, stride = win.SendInput.call_args.args
            self.assertEqual(stride, 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
            self.assertEqual([k.key.flags for k in keys], [4, 6] * (size // 2))
            self.assertEqual(set(k.key.vk for k in keys), {0})
            self.assertEqual([k.key.scan for k in keys[::2]],
                             list(memoryview("中🌱\nHi".encode("utf-16-le")).cast("H")))
            with self.assertRaises(OSError):
                text_input.type_unicode("wrong window", 8)
            win.SendInput.assert_called_once()

    def test_paste_restores_plain_text_after_one_shortcut(self):
        def check(hwnd):
            self.assertEqual(hwnd, 1)
            self.assertFalse(self.clip.open)
            self.assertEqual(self.clip.data[13], "after")
            self.assertIn(40000, self.clip.data)

        self.paste.side_effect = check
        text_input.paste_text("after", 1, lambda: True, self.fallback)
        self.paste.assert_called_once()
        self.fallback.assert_not_called()
        self.assertEqual(self.clip.data, {13: "before"})

    def test_simultaneous_copy_is_preserved_and_never_pasted_by_voice(self):
        def replaced():
            self.clip.data = {13: "newer"}
            self.clip.stamp += 1
            return True

        with self.assertRaises(OSError):
            text_input.paste_text("after", 1, replaced, self.fallback)
        self.paste.assert_not_called()
        self.assertEqual(self.clip.data, {13: "newer"})
        self.fallback.assert_not_called()

    def test_drop_focus_or_rich_formats_never_overwritten(self):
        with self.assertRaises(OSError):
            text_input.paste_text("after", 1, lambda: False, self.fallback)
        self.assertEqual(self.clip.data, {13: "before"})
        self.clip.data[980] = "rich"
        text_input.paste_text("after", 1, lambda: True, self.fallback)
        self.assertEqual(self.clip.data, {13: "before", 980: "rich"})
        self.paste.assert_not_called()
        self.fallback.assert_called_once_with("after", 1)

    def test_paste_retries_transient_clipboard_lock_and_preserves_policy_markers(self):
        attempts = {"count": 0}
        real_open = self.clip.OpenClipboard

        def flaky_open(owner):
            attempts["count"] += 1
            if attempts["count"] <= 2:
                raise OSError("clipboard busy")
            real_open(owner)

        self.clip.data[40001] = b"\x01\x00\x00\x00"
        self.clip.data[40002] = b"\x01\x00\x00\x00"
        self.clip.OpenClipboard = flaky_open
        text_input.paste_text("after", 1, lambda: True, self.fallback)
        self.assertGreaterEqual(attempts["count"], 3)
        self.paste.assert_called_once_with(1)
        self.fallback.assert_not_called()
        self.assertEqual(self.clip.data, {
            13: "before",
            40001: b"\x01\x00\x00\x00",
            40002: b"\x01\x00\x00\x00",
        })

    def test_delayed_paste_never_reads_protected_clipboard_text(self):
        # A target may process Ctrl+V after the restoration delay. Do not queue
        # that shortcut, read the protected text or replace any of its formats.
        for fmt, marker in ((40000, b"any"), (40001, bytes(4)), (40002, bytes(4)),
                            (40003, bytes(4)), (40001, b""), (40002, b"\x02\0\0\0")):
            with self.subTest(fmt=fmt, marker=marker):
                self.clip.data = {13: "private", fmt: marker}
                original = self.clip.data.copy()
                stamp = self.clip.stamp
                self.fallback.reset_mock()
                self.paste.reset_mock()
                with patch.object(self.clip, "GetClipboardData", wraps=self.clip.GetClipboardData) as read:
                    text_input.paste_text("after", 1, lambda: True, self.fallback)
                    self.assertNotIn(13, [call.args[0] for call in read.call_args_list])
                self.paste.assert_not_called()
                self.fallback.assert_called_once_with("after", 1)
                self.assertEqual(self.clip.data, original)
                self.assertEqual(self.clip.stamp, stamp)
        self.fallback.reset_mock()
        with self.assertRaises(OSError):
            text_input.paste_text("after", 1, lambda: False, self.fallback)
        self.fallback.assert_not_called()

    def test_cannot_mark_staged_text_private_falls_back_without_access(self):
        with patch.object(self.clip, "RegisterClipboardFormat", return_value=0):
            text_input.paste_text("after", 1, lambda: True, self.fallback)
        self.assertEqual(self.clip.stamp, 5)
        self.paste.assert_not_called()
        self.fallback.assert_called_once_with("after", 1)

    def test_stage_rollback_and_unreadable_policy_marker_preserve_clipboard(self):
        self.clip.data[40001] = b"\x01\x00\x00\x00"
        real_set = self.clip.SetClipboardText

        def fail_once(value, fmt):
            if value == "after":
                raise OSError("write failed")
            return real_set(value, fmt)

        self.clip.SetClipboardText = fail_once
        with self.assertRaises(OSError):
            text_input.paste_text("after", 1, lambda: True, self.fallback)
        self.assertEqual(self.clip.data, {13: "before", 40001: b"\x01\x00\x00\x00"})

        # Consecutive transient failures during stage + first rollback attempt still restore clipboard.
        rollback_fails = {"count": 0}

        def fail_stage_and_first_rollback(value, fmt):
            if value == "after":
                raise OSError("stage write failed")
            if value == "before" and rollback_fails["count"] < 1:
                rollback_fails["count"] += 1
                raise OSError("first rollback write failed")
            return real_set(value, fmt)

        self.clip.SetClipboardText = fail_stage_and_first_rollback
        with self.assertRaises(OSError):
            text_input.paste_text("after", 1, lambda: True, self.fallback)
        self.assertEqual(rollback_fails["count"], 1)
        self.assertEqual(self.clip.data, {13: "before", 40001: b"\x01\x00\x00\x00"})

        # Non-bytes marker cannot be restored losslessly -> fall back without touching clipboard.
        self.clip.SetClipboardText = real_set
        self.clip.data[40001] = "unexpected-type"
        text_input.paste_text("after", 1, lambda: True, self.fallback)
        self.paste.assert_not_called()
        self.fallback.assert_called_once_with("after", 1)
        self.assertEqual(self.clip.data, {13: "before", 40001: "unexpected-type"})

    def test_restore_retries_after_partial_write_failure_and_still_yields_to_user_copy(self):
        self.clip.data[40001] = b"\x01\x00\x00\x00"
        real_set_data = self.clip.SetClipboardData
        failed = {"once": False}

        def fail_first_marker_restore(fmt, value):
            if fmt == 40001 and not failed["once"]:
                failed["once"] = True
                raise OSError("transient marker write failure")
            return real_set_data(fmt, value)

        self.clip.SetClipboardData = fail_first_marker_restore
        text_input.paste_text("after", 1, lambda: True, self.fallback)
        self.assertTrue(failed["once"])
        self.assertEqual(self.clip.data, {13: "before", 40001: b"\x01\x00\x00\x00"})

        # If a user copies new text between restore retries (after CloseClipboard), restore yields.
        self.clip.SetClipboardData = real_set_data
        interrupted = {"done": False}

        def fail_once(fmt, value):
            if fmt == 40001 and not interrupted["done"]:
                interrupted["done"] = True
                raise OSError("interrupted")
            return real_set_data(fmt, value)

        def user_copy_between_retries(delay):
            if delay == 0.02 and interrupted["done"]:
                self.clip.data = {13: "user-new"}
                self.clip.stamp += 10

        self.clip.SetClipboardData = fail_once
        with patch("voice.text_input.time.sleep", side_effect=user_copy_between_retries):
            text_input.paste_text("after", 1, lambda: True, self.fallback)
        self.assertEqual(self.clip.data, {13: "user-new"})

        # Persistent marker write failure must surface as OSError rather than silently returning empty.
        self.clip.data = {13: "before", 40001: b"\x01\x00\x00\x00"}
        self.clip.SetClipboardData = lambda fmt, value: (_ for _ in ()).throw(OSError("always")) if fmt == 40001 else real_set_data(fmt, value)
        with self.assertRaises(OSError):
            text_input.paste_text("after", 1, lambda: True, self.fallback)
