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
        return 40000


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
