"""Local T3 v2 fixtures. Never connect to a user's CLI, profile, or speech engine."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from voice.t3_activity import PROJECTION_WAIT_S, T3Activity
from voice.t3_replies import FINAL_TTL_S, MAX_AUTO_PENDING, MAX_PENDING, T3ReplyWatcher


SCHEMA = """
    PRAGMA journal_mode = WAL;
    CREATE TABLE orchestration_events (
        sequence INTEGER PRIMARY KEY, event_id TEXT, aggregate_kind TEXT DEFAULT 'thread',
        stream_id TEXT, event_type TEXT, occurred_at TEXT, application_event_version INTEGER DEFAULT 2,
        payload_json TEXT);
    CREATE TABLE projection_projects (project_id TEXT PRIMARY KEY, deleted_at TEXT, archived_at TEXT);
    CREATE TABLE orchestration_v2_projection_threads (
        thread_id TEXT PRIMARY KEY, project_id TEXT, deleted_at TEXT, archived_at TEXT, payload_json TEXT);
    CREATE TABLE orchestration_v2_projection_runs (
        run_id TEXT PRIMARY KEY, thread_id TEXT, status TEXT, payload_json TEXT, completed_at TEXT);
    CREATE TABLE orchestration_v2_projection_messages (
        message_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, role TEXT, created_at TEXT, payload_json TEXT,
        updated_at TEXT);
    CREATE TABLE orchestration_v2_projection_turn_items (
        thread_id TEXT, run_id TEXT, ordinal INTEGER, type TEXT, status TEXT, payload_json TEXT,
        PRIMARY KEY (run_id, ordinal));
"""


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "测试 #1.sqlite"
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.executescript(SCHEMA)
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.spoken, self.errors = [], []
        self.ready = self.narrate = True
        self.thread("existing")
        self.reply("existing", "before", "过去的回复")
        self.now += timedelta(seconds=1)
        self.watch()

    def watch(self):
        self.source = T3Activity(self.path, now=lambda: self.now)
        self.watcher = T3ReplyWatcher(
            lambda: (), narrate=lambda: self.narrate, ready=lambda: self.ready,
            speak=lambda text, final: self.spoken.append((text, final)) or {"status": "queued"},
            activity=self.source, clock=lambda: self.now.timestamp(), report=self.errors.append,
            cli_factory=lambda *_: self.fail("automatic mode must not launch a CLI"),
        )
        self.now += timedelta(seconds=1)

    def tick(self, times=1):
        for _ in range(times):
            self.watcher._tick()
            self.now += timedelta(seconds=3)

    def thread(self, tid, project="first", **attrs):
        self.db.execute("INSERT OR IGNORE INTO projection_projects(project_id) VALUES (?)", (project,))
        self.db.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,NULL,NULL,?)",
                        (tid, project, json.dumps({"createdBy": "user", "lineage": {}, **attrs})))

    def event(self, tid, kind, payload):
        self.db.execute("INSERT INTO orchestration_events(event_id,stream_id,event_type,occurred_at,payload_json) "
                        "VALUES (hex(randomblob(16)), ?, ?, ?, ?)",
                        (tid, kind, self.now.isoformat(), json.dumps(payload)))

    def reply(self, tid, rid, text, status="completed", *, phase="final_answer", ordinal=1,
              role="assistant", item_type="assistant_message", item_status="completed", **attrs):
        mid = f"{rid}-{ordinal}"
        at = self.now.isoformat()
        self.db.execute("INSERT OR REPLACE INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?)",
                        (rid, tid, status, "{}", at if status == "completed" else None))
        self.db.execute("INSERT OR REPLACE INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?)",
                        (mid, tid, rid, role, at, json.dumps(dict(text=text, **attrs)), at))
        item = dict(messageId=mid, runId=rid, type=item_type, phase=phase, text="", textOmitted=True)
        self.db.execute("INSERT OR REPLACE INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?,?)",
                        (tid, rid, ordinal, item_type, item_status, json.dumps(item)))
        self.event(tid, "turn-item.updated", item)
        self.event(tid, "run.updated", dict(id=rid))

    def test_first_reply_before_first_poll_new_projects_background_and_successive_runs(self):
        self.reply("existing", "a", "第一轮")
        self.tick()
        self.thread("another")
        self.thread("new", "later")
        self.reply("new", "b", "新项目首条")
        self.reply("another", "c", "后台新线程")
        self.reply("another", "d", "同线程下一轮")
        self.event("existing", "run.updated", dict(id="before"))
        self.tick(5)
        self.assertEqual(self.spoken, [(s, True) for s in ("第一轮", "新项目首条", "后台新线程", "同线程下一轮")])
        self.watch()
        self.tick(2)
        self.assertEqual(len(self.spoken), 4)

    def burst(self, count, *, waiting=(), narrate=False):
        self.ready = False
        self.narrate = narrate
        for i in range(count):
            tid = f"thread-{i}"
            self.thread(tid, f"project-{i}")
            self.reply(tid, f"run-{i}", f"回复 {i}", "waiting" if i in waiting else "completed")
        self.tick(2)

    def test_twelve_simultaneous_first_replies_survive_busy_desktop_in_order(self):
        self.burst(12)
        self.assertFalse(self.spoken)
        self.ready = True
        with patch.object(self.source, "_reply", wraps=self.source._reply) as lookup:
            self.tick(16)
        self.assertEqual(self.spoken, [(f"回复 {i}", True) for i in range(12)])
        self.assertLessEqual(lookup.call_count, 12)

    def test_burst_rechecks_waits_and_withdrawals_before_each_playback(self):
        self.burst(18, waiting={0, 4, 9, 15})
        self.ready = True
        self.tick(3)
        self.db.execute("UPDATE orchestration_v2_projection_turn_items SET status='cancelled' "
                        "WHERE run_id IN ('run-11', 'run-12')")
        self.db.execute("UPDATE orchestration_v2_projection_runs SET status='running' WHERE run_id='run-9'")
        self.tick(20)
        self.assertEqual(self.spoken, [(f"回复 {i}", True) for i in range(18) if i not in (9, 11, 12)])

    def test_auto_queue_bounds_narration_and_evicts_it_before_finals(self):
        self.ready = False
        for i in range(MAX_PENDING + 3):
            self.reply("existing", f"progress-{i}", f"过程 {i}", "running", phase="commentary")
        self.tick(4)
        self.assertEqual(len(self.watcher._pending), MAX_PENDING)
        self.burst(MAX_AUTO_PENDING + 2, waiting={3, 15}, narrate=True)
        self.reply("existing", "more", "新的过程", "running", phase="commentary")
        self.reply("existing", "more", "还在运行", "running", phase="commentary", ordinal=2)
        self.tick()
        pending = self.watcher._pending
        self.assertEqual(len(pending), MAX_AUTO_PENDING)
        self.assertTrue(all(item.final and item.message_id and not item.text for item in pending))
        self.assertEqual([item.run.run_id for item in pending],
                         [f"run-{i}" for i in range(2, MAX_AUTO_PENDING + 2)])
        self.assertNotIn("回复 ", repr(pending))
        self.ready = True
        self.tick(2)
        self.assertEqual(self.spoken, [("回复 2", True), ("回复 3", True)])

    def test_desktop_busy_requeues_reference_and_rechecks_before_retry(self):
        self.burst(12)
        self.ready = True
        with patch.object(self.watcher, "_speak", return_value={"status": "busy"}) as busy:
            self.tick()
            busy.assert_called_once_with("回复 0", True)
        self.assertFalse(self.watcher._pending[0].text)
        self.db.execute("UPDATE orchestration_v2_projection_threads SET archived_at='yes' WHERE thread_id='thread-0'")
        self.tick(14)
        self.assertEqual(self.spoken, [(f"回复 {i}", True) for i in range(1, 12)])

    def test_expired_burst_never_plays_after_long_pause(self):
        self.burst(16, waiting={5, 6})
        self.now += timedelta(seconds=FINAL_TTL_S + 1)
        self.ready = True
        self.tick(3)
        self.assertFalse(self.watcher._pending)
        self.assertFalse(self.spoken)
        self.reply("existing", "fresh", "新回复")
        self.tick()
        self.assertEqual(self.spoken, [("新回复", True)])

    def test_stop_discards_the_entire_burst_including_waiting_questions(self):
        self.burst(16, waiting={4, 10})
        self.ready = True
        self.tick(2)
        self.watcher.clear_pending()
        for i in range(16):
            self.event(f"thread-{i}", "run.updated", dict(id=f"run-{i}"))
        self.tick(18)
        self.reply("existing", "after", "停止后的新回复")
        self.tick()
        self.assertEqual(self.spoken, [("回复 0", True), ("回复 1", True), ("停止后的新回复", True)])

    def test_first_poll_handles_out_of_order_event_times(self):
        self.reply("existing", "fresh", "新项目首条")
        self.now -= timedelta(seconds=2)
        self.event("other", "thread.visited", {})
        self.now += timedelta(seconds=2)
        self.tick(8)
        self.assertEqual(self.spoken, [("新项目首条", True)])

    def test_missing_database_at_activation_only_seeks_recent_sequences(self):
        self.path = self.path.with_name("not-yet.sqlite")
        self.watch()
        self.assertFalse(self.path.exists())
        self.source.database = Path(self.db.execute("PRAGMA database_list").fetchone()[2])
        self.db.execute("""
            WITH RECURSIVE nums(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM nums WHERE n < 50000)
            INSERT INTO orchestration_events(event_id,stream_id,event_type,occurred_at,payload_json)
            SELECT n,'other','thread.visited',?,'{}' FROM nums
        """, (self.now.isoformat(),))
        self.reply("existing", "first", "新回复")
        self.now -= timedelta(seconds=2)
        self.event("other", "thread.visited", {})
        self.now += timedelta(seconds=2)
        connect = sqlite3.connect
        steps = 0

        def limit_steps():
            nonlocal steps
            steps += 1000
            return steps > 150000

        def bounded(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_progress_handler(limit_steps, 1000)
            return db

        with patch("voice.t3_activity.sqlite3.connect", bounded):
            self.tick()
        self.assertLessEqual(steps, 150000)
        self.assertEqual(self.spoken, [("新回复", True)])

    def test_completed_run_waits_for_final_item_even_while_busy(self):
        for ready in (True, False):
            with self.subTest(ready=ready):
                self.ready = ready
                self.spoken.clear()
                rid = str(ready)
                self.reply("existing", rid, "半句", item_status="running", streaming=True)
                self.tick(5)
                self.assertFalse(self.spoken)
                self.db.execute("UPDATE orchestration_v2_projection_turn_items SET status='completed' WHERE run_id=?",
                                (rid,))
                self.tick()
                self.assertFalse(self.spoken)
                self.db.execute("UPDATE orchestration_v2_projection_messages SET payload_json=? WHERE run_id=?",
                                (json.dumps(dict(text="半句补全", streaming=False)), rid))
                self.ready = True
                self.tick(4)
                self.assertEqual(self.spoken, [("半句补全", True)])

    def test_streaming_flag_and_delayed_completion_preserve_accepted_prefix(self):
        self.db.execute("ALTER TABLE orchestration_v2_projection_messages ADD COLUMN streaming INTEGER DEFAULT 0")
        self.db.execute("UPDATE orchestration_v2_projection_runs SET status='running' WHERE run_id='before'")
        self.db.execute("UPDATE orchestration_v2_projection_messages SET created_at=?, updated_at=?, payload_json=?",
                        (self.now.isoformat(), self.now.isoformat(), json.dumps(dict(text="开头。"))))
        self.event("existing", "run.updated", dict(id="before"))
        self.tick(2)
        self.db.execute("UPDATE orchestration_v2_projection_runs SET status='completed'")
        self.db.execute("UPDATE orchestration_v2_projection_messages SET streaming=1, payload_json=?",
                        (json.dumps(dict(text="开头。结")),))
        self.event("existing", "run.updated", dict(id="before"))
        self.tick(5)
        self.db.execute("UPDATE orchestration_v2_projection_messages SET streaming=0, payload_json=?",
                        (json.dumps(dict(text="开头。结尾。")),))
        self.tick(3)
        self.assertEqual(self.spoken, [("开头。", False), ("结尾。", True)])

    def test_incomplete_projection_expires_without_new_events(self):
        self.reply("existing", "late", "片段", item_status="running")
        self.tick()
        self.now += timedelta(seconds=PROJECTION_WAIT_S)
        self.db.execute("UPDATE orchestration_v2_projection_turn_items SET status='completed'")
        self.tick(2)
        self.assertFalse(self.spoken)
        self.assertFalse(self.source._retry)

    def test_completion_order_within_one_poll(self):
        self.reply("existing", "a", "开始", "running")
        self.reply("existing", "b", "先完成")
        self.now += timedelta(seconds=1)
        self.reply("existing", "a", "后完成")
        self.tick(4)
        self.assertEqual(self.spoken, [("先完成", True), ("后完成", True)])

    def test_replacing_log_forgets_old_ids_as_well_as_pending_replies(self):
        self.reply("existing", "same", "原回复")
        self.tick()
        self.ready = False
        self.reply("existing", "queued", "旧的待播")
        self.tick()
        self.db.execute("DELETE FROM orchestration_events")
        self.event("other", "thread.created", {})
        self.tick()
        self.ready = True
        self.reply("existing", "same", "新库同编号")
        self.tick(3)
        self.assertEqual(self.spoken, [("原回复", True), ("新库同编号", True)])

    def test_only_top_level_assistant_replies_are_read(self):
        self.tick()
        for i, flags in enumerate((
            dict(createdBy="agent"), dict(createdBy="system"), dict(lineage={"parentThreadId": "p"}),
            dict(lineage={"sideChat": True}), dict(lineage={"workflowStep": True}),
            dict(workflowRun={}), dict(delegatedFrom={}),
        )):
            self.thread(str(i), **flags)
            self.reply(str(i), f"child{i}", "子任务")
        for i, flags in enumerate((
            dict(role="user"), dict(role="system"), dict(item_type="reasoning"), dict(item_type="dynamic_tool"),
            dict(senderThreadId="other"), dict(notification={}), dict(item_status="cancelled"),
            dict(status="interrupted"), dict(status="rolled_back"), dict(status="failed"), dict(phase="commentary"),
        )):
            self.reply("existing", f"bad{i}", "忽略", **flags)
        self.thread("archived", "archive")
        self.reply("archived", "hidden", "归档")
        self.db.execute("UPDATE projection_projects SET archived_at = 'yes' WHERE project_id = 'archive'")
        self.reply("existing", "good", "正文")
        self.tick(4)
        self.assertEqual(self.spoken, [("正文", True)])

    def test_running_prefix_waiting_final_and_final_only(self):
        self.reply("existing", "a", "第一步。", "running", phase="commentary")
        self.tick(2)
        self.reply("existing", "a", "第一步。完成。")
        self.tick()
        self.narrate = False
        self.reply("existing", "b", "略过", "running", phase="commentary")
        self.tick(3)
        self.reply("existing", "b", "需要确认", "waiting", ordinal=2)
        self.tick(2)
        self.reply("existing", "b", "已完成", ordinal=3)
        self.tick(2)
        self.assertEqual(self.spoken, [("第一步。", False), ("完成。", True), ("需要确认", True), ("已完成", True)])

    def test_waiting_retries_missing_message_without_reading_earlier_commentary(self):
        self.narrate = False
        for ordinal in (1, 2):
            with self.subTest(ordinal=ordinal):
                rid = f"lag-{ordinal}"
                if ordinal == 2:
                    self.reply("existing", rid, "旧过程", "running", phase="commentary")
                self.reply("existing", rid, "确认继续吗", "waiting", ordinal=ordinal)
                args = (f"{rid}-{ordinal}",)
                message = self.db.execute("SELECT * FROM orchestration_v2_projection_messages "
                                          "WHERE message_id=?", args).fetchone()
                self.db.execute("DELETE FROM orchestration_v2_projection_messages WHERE message_id=?", args)
                self.tick(3)
                self.assertFalse(self.spoken)
                self.db.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?)", message)
                self.tick(2)
                self.assertEqual(self.spoken, [("确认继续吗", True)])
                self.spoken.clear()

    def test_waiting_never_promotes_empty_partial_or_streaming_items(self):
        self.narrate = False
        self.reply("existing", "w", "前面的回复", "running")
        self.reply("existing", "w", "  ", "waiting", ordinal=2)
        self.db.execute("ALTER TABLE orchestration_v2_projection_messages ADD COLUMN streaming INTEGER DEFAULT 0")
        self.tick()
        self.assertFalse(self.spoken)
        for phase, item_stream, message_stream, column_stream, state in (
                ("partial_answer", False, False, 0, "completed"),
                ("final_answer", True, False, 0, "completed"),
                ("final_answer", False, True, 0, "completed"),
                ("final_answer", False, False, 1, "completed"),
                ("final_answer", False, False, 0, "running")):
            self.db.execute("UPDATE orchestration_v2_projection_turn_items SET status=?, "
                            "payload_json=json_set(payload_json,'$.phase',?,'$.streaming',?) WHERE ordinal=2",
                            (state, phase, item_stream))
            self.db.execute("UPDATE orchestration_v2_projection_messages SET payload_json=?, streaming=? "
                            "WHERE message_id='w-2'", (json.dumps(dict(text="半句", streaming=message_stream)),
                                                        column_stream))
            self.tick()
            self.assertFalse(self.spoken)
        self.db.execute("UPDATE orchestration_v2_projection_turn_items SET status='waiting' WHERE ordinal=2")
        self.db.execute("UPDATE orchestration_v2_projection_messages SET payload_json=? WHERE message_id='w-2'",
                        (json.dumps(dict(text="完整提示")),))
        self.tick(3)
        self.assertEqual(self.spoken, [("完整提示", True)])

    def test_waiting_identity_survives_resume_and_distinguishes_identical_questions(self):
        for narrate in (False, True):
            with self.subTest(narrate=narrate):
                self.spoken.clear()
                self.narrate = narrate
                rid = f"ask-{narrate}"
                self.reply("existing", rid, "是否继续？", "waiting")
                self.tick(2)
                for ordinal in (1, 2):
                    self.db.execute("UPDATE orchestration_v2_projection_runs SET status='running' WHERE run_id=?",
                                    (rid,))
                    self.event("existing", "run.updated", dict(id=rid))
                    self.tick(2)
                    self.reply("existing", rid, "是否继续？", "waiting", ordinal=ordinal)
                    self.tick(7)
                    self.assertEqual(self.spoken, [("是否继续？", True)] * ordinal)

    def test_waiting_does_not_repeat_narration_of_the_same_message(self):
        self.reply("existing", "a", "是否继续？", "running")
        self.tick(2)
        self.reply("existing", "a", "是否继续？", "waiting")
        self.tick(2)
        self.assertEqual(self.spoken, [("是否继续？", False)])

    def test_waiting_partial_expires_then_new_event_can_resume(self):
        self.reply("existing", "w", "未完", "waiting", phase="partial_answer")
        self.tick()
        self.assertIn(("existing", "w"), self.source._retry)
        self.now += timedelta(seconds=PROJECTION_WAIT_S)
        self.tick()
        self.assertFalse(self.source._retry)
        self.assertFalse(self.spoken)
        self.reply("existing", "w", "确认吗？", "waiting")
        self.tick(2)
        self.assertEqual(self.spoken, [("确认吗？", True)])

    def test_queued_question_rechecked_after_projection_gap_or_resume(self):
        self.ready = False
        self.reply("existing", "a", "继续吗？", "waiting")
        self.tick()
        self.db.execute("UPDATE orchestration_v2_projection_messages SET payload_json='{}' WHERE run_id='a'")
        self.ready = True
        self.tick()
        self.assertFalse(self.spoken)
        self.db.execute("UPDATE orchestration_v2_projection_messages SET payload_json=? WHERE run_id='a'",
                        (json.dumps(dict(text="继续吗？")),))
        self.tick(2)
        self.assertEqual(self.spoken, [("继续吗？", True)])
        self.ready = False
        self.reply("existing", "a", "下一步？", "waiting", ordinal=2)
        self.tick()
        self.reply("existing", "a", "下一步？", "running", ordinal=2)
        self.ready = True
        self.tick(3)
        self.assertEqual(self.spoken, [("继续吗？", True)])

    def test_waiting_commentary_is_not_a_question_when_narration_is_disabled(self):
        self.ready = False
        self.reply("existing", "w", "仍在检查", "waiting", phase="commentary")
        self.tick()
        self.ready = True
        self.narrate = False
        self.tick(2)
        self.assertFalse(self.spoken)
        self.reply("existing", "w", "确认吗？", "waiting", ordinal=2)
        self.tick(2)
        self.assertEqual(self.spoken, [("确认吗？", True)])

    def test_user_fork_only_reads_its_own_new_turns(self):
        lineage = {"parentThreadId": "existing", "relationshipToParent": "fork"}
        self.thread("fork", lineage=lineage)
        self.thread("side", lineage=dict(lineage, sideChat=True))
        self.thread("child", lineage=dict(lineage, relationshipToParent="subagent"))
        for tid in ("fork", "side", "child"):
            self.event(tid, "run.updated", dict(id="before"))
            self.reply(tid, tid + "-run", tid)
        self.tick(4)
        self.assertEqual(self.spoken, [("fork", True)])

    def test_late_message_projection_and_long_outage(self):
        self.tick()
        self.reply("existing", "late", "晚到")
        message = self.db.execute("SELECT * FROM orchestration_v2_projection_messages WHERE run_id='late'").fetchone()
        self.db.execute("DELETE FROM orchestration_v2_projection_messages WHERE run_id='late'")
        self.tick(6)
        self.db.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?)", message)
        self.tick(4)
        self.reply("existing", "stale", "断开期间过期的回复")
        self.now += timedelta(hours=3)
        self.reply("existing", "recent", "最新")
        self.tick(3)
        self.assertEqual(self.spoken, [("晚到", True), ("最新", True)])

    def test_withdrawn_final_and_archived_thread_are_rechecked_before_playback(self):
        self.thread("other")
        self.ready = False
        self.reply("existing", "a", "过程", phase="commentary")
        self.reply("existing", "a", "撤回", ordinal=2)
        self.reply("other", "b", "归档")
        self.tick()
        self.assertEqual(len(self.watcher._pending), 2)
        self.db.execute("UPDATE orchestration_v2_projection_turn_items SET status='cancelled' WHERE ordinal=2")
        self.db.execute("UPDATE orchestration_v2_projection_threads SET archived_at='yes' WHERE thread_id='other'")
        self.ready = True
        self.tick(2)
        self.assertFalse(self.spoken)

    def test_failed_open_and_reconnect_keep_cursor_and_recheck_busy_queue(self):
        self.source.database = self.path.with_name("missing.sqlite")
        self.tick(2)
        self.assertFalse(self.source.database.exists())
        self.reply("existing", "a", "首次可用")
        self.source.database = self.path
        self.tick()
        self.ready = False
        self.reply("existing", "b", "已撤回")
        self.tick()
        self.ready = True
        self.source.database = self.path.with_name("missing.sqlite")
        self.tick()
        self.db.execute("UPDATE orchestration_v2_projection_runs SET status='interrupted' WHERE run_id='b'")
        self.event("existing", "run.updated", dict(id="a"))
        self.thread("late", "late-project")
        self.reply("late", "c", "重连后的新项目")
        self.source.database = self.path
        self.tick(3)
        self.assertEqual(self.spoken, [("首次可用", True), ("重连后的新项目", True)])
        self.assertEqual(self.errors, [True, False, True, False])

    def test_stop_and_replaced_log_never_replay(self):
        self.ready = False
        self.reply("existing", "a", "停止")
        self.tick()
        self.watcher.clear_pending()
        self.ready = True
        self.tick()
        self.db.execute("DELETE FROM orchestration_events")
        self.reply("existing", "b", "迁入的旧回复")
        self.tick()
        self.reply("existing", "c", "恢复后")
        self.tick(2)
        self.assertEqual(self.spoken, [("恢复后", True)])

    def test_stop_during_read_and_expiry_during_outage(self):
        self.reply("existing", "stop", "已停止")
        read = self.source.read

        def stopped(*args):
            snapshot = read(*args)
            self.watcher.clear_pending()
            return snapshot

        self.source.read = stopped
        self.tick()
        self.source.read = read
        self.event("existing", "run.updated", dict(id="stop"))
        self.tick()
        self.ready = False
        self.reply("existing", "stale", "已过期")
        self.tick()
        self.source.database = self.path.with_name("missing.sqlite")
        self.now += timedelta(hours=1)
        self.tick()
        self.assertFalse(self.watcher._pending)
        self.assertFalse(self.spoken)
