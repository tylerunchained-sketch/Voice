"""Local management through the extension entry point, using isolated accounts."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from companion_fixtures import Companion, DISCORD
from voice_companion import profile_admin
from voice_companion.clock import zone
from voice_companion.view import stopped


class ManagementTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.options = dict(directory=str(self.base), enabled=True, facts=True, profile_bridge=True,
                            timezone="Asia/Tokyo")
        self.identity = dict(discord=DISCORD, profile="test")
        self.pin = self.call("init")["profile"]["binding"]
        self.root = self.base / "accounts" / self.pin

    def call(self, operation, **data):
        return Companion.manage(operation, data, options=self.options, identity=self.identity)

    def summary(self):
        return self.call("profile", action="summary", binding=self.pin)

    def test_locked_solitude_or_turn_journal_does_not_block_profile_or_stop(self):
        for filename in ("solitude.sqlite", "turns.sqlite3"):
            with closing(sqlite3.connect(self.root / filename)) as db:
                db.execute("BEGIN IMMEDIATE")
                with self.subTest(filename=filename, operation="summary"):
                    self.assertTrue(self.summary()["ok"])
                with self.subTest(filename=filename, operation="stop-view"):
                    before = stopped(self.root)
                    self.assertFalse(self.call("stop-view")["active"])
                    self.assertNotEqual(stopped(self.root), before)

    def test_damaged_books_do_not_block_profile_changes_or_offline_settings(self):
        (self.root / "books.sqlite3").write_bytes(b"damaged")
        fact = dict(topic="出生地", category="基本信息", kind="fixed", change="add",
                    value="星霜城", quote="我是在星霜城出生的")
        previous = zone()
        result = self.call("profile", binding=self.pin, action="propose", event="a" * 64,
                           text=fact["quote"], fact=fact)
        self.assertEqual(result["state"], "active")
        item, = self.summary()["items"]
        self.assertTrue(item["陈述时间"].endswith(" JST"))
        self.assertIs(zone(), previous)
        self.assertEqual(self.call("profile-admin", action="search")["items"][0]["内容"], "星霜城")
        path = Path(self.call("profile-admin", action="export")["path"])
        self.assertIn("星霜城", path.read_text(encoding="utf8"))
        self.options.update(facts=False, dialogue=False)
        self.assertFalse(self.call("memory", kind="facts")["ok"])
        self.assertNotIn("星霜城", path.read_text(encoding="utf8"))
        self.options.update(facts=True, dialogue=True)
        self.assertEqual(self.call("memory", kind="facts")["items"][0]["内容"], "星霜城")
        self.assertTrue(self.call("profile-admin", action="withdraw", id=item["id"])["ok"])
        self.assertEqual(self.summary()["items"], [])
        with self.assertRaises(sqlite3.DatabaseError):
            self.call("books")

    def test_controls_never_connect_and_keep_account_scope(self):
        with patch.object(sqlite3, "connect", side_effect=AssertionError("unexpected database access")):
            self.assertFalse(self.call("view")["active"])
            self.assertFalse(self.call("stop-view")["active"])
            self.assertTrue(stopped(self.root))
            self.assertTrue(self.call("pause")["paused"])
            self.identity["profile"] = "other"
            self.assertFalse(self.call("resume")["paused"])
            self.assertTrue((self.root / "background.pause").exists())
            self.identity["profile"] = "test"
            self.assertFalse(self.call("resume")["paused"])

    def test_memory_failure_is_reported_for_profile_but_does_not_prevent_stop(self):
        (self.root / "memory.sqlite3").write_bytes(b"damaged")
        with self.assertRaises(sqlite3.DatabaseError):
            self.summary()
        self.assertFalse(self.call("stop-view")["active"])
        self.assertTrue(stopped(self.root))

    def test_binding_permissions_and_closed_memory(self):
        with patch.object(profile_admin, "manage", wraps=profile_admin.manage) as action:
            self.assertTrue(self.summary()["ok"])
        ws = action.call_args.args[0]
        with self.assertRaisesRegex(RuntimeError, "Memory closed"):
            profile_admin.view(ws)
        self.assertFalse(self.call("profile", action="summary", binding="wrong")["ok"])
        self.options["profile_bridge"] = False
        self.assertFalse(self.summary()["ok"])
        self.options["profile_bridge"] = True
        self.identity["profile"] = "other"
        self.assertFalse(self.summary()["ok"])
        self.assertTrue(self.call("profile-admin", action="search")["ok"])
        other, = (p for p in self.root.parent.iterdir() if p != self.root)
        self.assertEqual({p.name for p in other.glob("*.sqlite*")}, {"memory.sqlite3"})
        self.identity["discord"] = dict(DISCORD, user="")
        self.assertFalse(self.call("memory", kind="facts")["ok"])

    def test_profile_memory_closes_on_error(self):
        with patch.object(profile_admin, "manage", side_effect=ValueError("failed")) as action:
            with self.assertRaisesRegex(ValueError, "failed"):
                self.summary()
        with self.assertRaisesRegex(RuntimeError, "Memory closed"):
            profile_admin.view(action.call_args.args[0])

    def test_lightweight_operations_reject_unsafe_account_directory(self):
        self.options["directory"] = str(self.base / ".codex")
        with self.assertRaises(ValueError):
            self.call("stop-view")
        with self.assertRaises(ValueError):
            self.summary()

    def test_control_and_profile_reject_linked_account_directory(self):
        link = self.base / "alias"
        try:
            link.symlink_to(self.base, target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                self.skipTest("Creating symlinks requires Windows developer mode or permission")
            raise
        self.options["directory"] = str(link)
        with self.assertRaises(ValueError):
            self.call("stop-view")
        self.assertFalse(stopped(self.root))
        with self.assertRaises(ValueError):
            self.summary()

    def test_init_diary_drafts_and_pause_memory_keep_full_workspace(self):
        for name in ("books.sqlite3", "memory.sqlite3", "solitude.sqlite", "turns.sqlite3"):
            self.assertTrue((self.root / name).is_file())
        self.assertEqual(self.call("diary", day="2026-12-31")["entries"], [])
        self.assertEqual(self.call("drafts"), {})
        self.assertTrue(self.summary()["ok"])
        self.call("memory-pause")
        self.assertFalse(self.summary()["ok"])
