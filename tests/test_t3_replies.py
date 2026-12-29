import unittest

from voice.t3_integration import ThreadInfo
from voice import t3_replies
from voice.t3_replies import T3ReplyWatcher


PROJECT = r"X:\Example\Voice"
OTHER = r"X:\Example\Other"


class FakeT3:
    """In-memory T3 Code: threads per project and messages per thread, read-only like the CLI."""

    def __init__(self):
        self.rows = {}
        self.messages = {}
        self.calls = []
        self.fail_show = False

    def factory(self, launcher, cancel):
        return self

    def thread(self, tid, run, status, project=PROJECT, provider="claudeAgent", parent="", created_by="user"):
        self.rows.setdefault(project, {})[tid] = ThreadInfo(
            tid, tid, "2026-12-14", status, "", "", run, parent, provider, created_by)

    def say(self, tid, run, text):
        self.messages.setdefault(tid, []).append({"role": "assistant", "runId": run, "text": text})

    def grow(self, tid, text):
        self.messages[tid][-1]["text"] = text

    def list(self, project):
        self.calls.append(("list", project))
        return list(self.rows.get(project, {}).values())

    def show(self, project, tid, messages=20):
        self.calls.append(("show", tid))
        if self.fail_show:
            raise RuntimeError("T3 Code CLI 未返回有效 JSON。")
        info = self.rows[project][tid]
        return {"thread": {"status": info.status, "latestRunId": info.latest_run_id},
                "messages": [{"role": "user", "runId": info.latest_run_id, "text": "问题"},
                             *self.messages.get(tid, [])][-messages:]}


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.t3 = FakeT3()
        self.now = 1000.0
        self.enabled = [PROJECT]
        self.narrate = True
        self.ready = True
        self.spoken = []
        self.watcher = T3ReplyWatcher(
            lambda: self.enabled, narrate=lambda: self.narrate, speak=self.speak,
            ready=lambda: self.ready,
            cli_factory=self.t3.factory, clock=lambda: self.now,
        )

    def speak(self, text, final):
        self.spoken.append(("final" if final else "narration", text))
        return {"status": "queued"}

    def tick(self, seconds=0.0, times=1):
        for _ in range(times):
            self.now += seconds
            self.watcher._tick()

    def list_now(self, project=PROJECT):
        """A listing delivered by Voice's own T3 monitors (not counted as a watcher CLI call)."""
        self.watcher.observe(project, list(self.t3.rows.get(project, {}).values()))

    def test_baseline_never_reads_old_replies_and_each_final_is_read_once(self):
        self.t3.thread("a", "r1", "completed")
        self.t3.say("a", "r1", "旧回复")
        self.tick()
        self.assertEqual(self.spoken, [])
        self.t3.thread("a", "r2", "completed")
        self.t3.say("a", "r2", "新回复")
        self.list_now()
        self.tick()
        self.tick(5, times=3)
        self.list_now()
        self.tick(31)
        self.assertEqual(self.spoken, [("final", "新回复")])

    def test_narration_reads_settled_process_text_then_final(self):
        self.tick()
        self.t3.thread("a", "r1", "running")
        self.t3.say("a", "r1", "我先看看配置")
        self.list_now()
        self.tick()  # first sight: the last message may still be streaming
        self.t3.grow("a", "我先看看配置文件。")
        self.tick(3)
        self.assertEqual(self.spoken, [])
        self.tick(3)  # unchanged across two polls: settled
        self.assertEqual(self.spoken, [("narration", "我先看看配置文件。")])
        self.t3.say("a", "r1", "改好了，测试全过。")
        self.t3.thread("a", "r1", "completed")
        self.list_now()
        self.tick()
        self.tick(3, times=2)
        self.assertEqual(self.spoken, [("narration", "我先看看配置文件。"), ("final", "改好了，测试全过。")])

    def test_manual_cli_waits_for_late_final_and_stops_retrying_unfinished_text(self):
        self.tick()
        self.t3.thread("a", "r1", "completed")
        self.list_now()
        self.tick(3, times=5)
        self.t3.say("a", "r1", "正文")
        self.t3.messages["a"][-1]["streaming"] = True
        self.tick(3)
        self.assertFalse(self.spoken)
        self.t3.messages["a"][-1].update(streaming=False, text="正文完整")
        self.tick(3)
        self.t3.thread("a", "r2", "completed")
        self.t3.say("a", "r2", "未完成")
        self.t3.messages["a"][-1]["status"] = "running"
        self.list_now()
        self.tick()
        self.tick(t3_replies.PROJECTION_WAIT_S + 1)
        self.assertEqual(self.spoken, [("final", "正文完整")])
        self.assertFalse(self.watcher._runs)

    def test_narration_off_reads_only_final_and_polls_rarely(self):
        self.narrate = False
        self.tick()
        self.t3.thread("a", "r1", "running")
        self.list_now()
        self.tick()
        self.t3.say("a", "r1", "我先看看。")
        self.t3.say("a", "r1", "再看看日志。")
        shows = sum(call[0] == "show" for call in self.t3.calls)
        self.tick(3, times=4)  # 12 s: no fallback poll yet
        self.assertEqual(sum(call[0] == "show" for call in self.t3.calls), shows)
        self.t3.say("a", "r1", "完成。")
        self.t3.thread("a", "r1", "completed")
        self.list_now()  # the listing reports completion; the watcher reads straight away
        self.tick()
        self.assertEqual(self.spoken, [("final", "完成。")])

    def test_streamed_prefix_is_not_repeated(self):
        self.tick()
        self.t3.thread("a", "r1", "running")
        self.t3.say("a", "r1", "第一段。")
        self.list_now()
        self.tick()
        self.tick(3)
        self.t3.grow("a", "第一段。第二段。")
        self.t3.thread("a", "r1", "completed")
        self.tick(3)
        self.assertEqual(self.spoken, [("narration", "第一段。"), ("final", "第二段。")])

    def test_delegated_and_agent_threads_are_ignored(self):
        self.tick()
        self.t3.thread("child", "r1", "completed", parent="a")
        self.t3.thread("delegate", "r2", "completed", created_by="agent")
        self.t3.say("child", "r1", "子线程")
        self.t3.say("delegate", "r2", "委托线程")
        self.list_now()
        self.tick(3, times=3)
        self.assertEqual(self.spoken, [])
        self.assertFalse([call for call in self.t3.calls if call[0] == "show"])

    def test_interrupted_run_drops_its_pending_narration(self):
        self.tick()
        self.t3.thread("a", "r1", "running")
        self.t3.say("a", "r1", "开始。")
        self.t3.say("a", "r1", "继续。")
        self.list_now()
        self.ready = False
        self.tick()
        self.assertEqual(len(self.watcher._pending), 1)
        self.t3.thread("a", "r1", "interrupted")
        self.list_now()
        self.ready = True
        self.tick()
        self.assertEqual(self.spoken, [])
        self.assertEqual(len(self.watcher._pending), 0)

    def test_queue_waits_for_speech_to_finish_and_stop_clears_it(self):
        self.tick()
        self.ready = False
        for tid in ("a", "b"):
            self.t3.thread(tid, "r" + tid, "completed")
            self.t3.say(tid, "r" + tid, f"回复 {tid}")
        self.list_now()
        self.tick()
        self.assertEqual(self.spoken, [])
        self.ready = True
        self.tick()
        self.assertEqual(self.spoken, [("final", "回复 a")])
        self.watcher.clear_pending()
        self.tick()
        self.assertEqual(self.spoken, [("final", "回复 a")])

    def test_stale_narration_expires_but_final_waits(self):
        self.tick()
        self.ready = False
        self.t3.thread("a", "r1", "running")
        self.t3.say("a", "r1", "过程。")
        self.t3.say("a", "r1", "还在跑")
        self.list_now()
        self.tick()
        self.tick(t3_replies.NARRATION_TTL_S + 1)
        self.t3.thread("b", "r2", "completed")
        self.t3.say("b", "r2", "另一个对话的回复")
        self.list_now()
        self.tick()
        self.tick(60)
        self.ready = True
        self.tick()
        self.assertEqual(self.spoken, [("final", "另一个对话的回复")])

    def test_expired_prefix_is_included_in_the_final(self):
        self.tick()
        self.ready = False
        self.t3.thread("a", "r1", "running")
        self.t3.say("a", "r1", "开头。")
        self.list_now()
        self.tick()
        self.tick(3)
        self.tick(t3_replies.NARRATION_TTL_S + 1)
        self.t3.grow("a", "开头。结尾。")
        self.t3.thread("a", "r1", "completed")
        self.list_now()
        self.ready = True
        self.tick()
        self.assertEqual(self.spoken, [("final", "开头。结尾。")])

    def test_narration_off_discards_waiting_progress_but_preserves_final(self):
        self.tick()
        self.ready = False
        self.t3.thread("a", "r1", "running")
        self.t3.say("a", "r1", "进行中。")
        self.t3.say("a", "r1", "准备完成。")
        self.list_now()
        self.tick()
        self.narrate = False
        self.ready = True
        self.tick()
        self.assertEqual(self.spoken, [])
        self.t3.thread("a", "r1", "completed")
        self.list_now()
        self.tick()
        self.assertEqual(self.spoken, [("final", "准备完成。")])

    def test_final_arriving_before_first_show_is_not_a_baseline_reply(self):
        self.t3.thread("a", "r1", "running")
        self.list_now()
        self.t3.thread("a", "r1", "completed")
        self.t3.say("a", "r1", "刚完成。")
        self.tick()
        self.assertEqual(self.spoken, [("final", "刚完成。")])

    def test_temporary_cli_failure_does_not_blacklist_a_running_turn(self):
        self.tick()
        self.t3.thread("a", "r1", "running")
        self.list_now()
        self.t3.fail_show = True
        self.tick(3, times=t3_replies.MAX_FAILURES)
        self.t3.fail_show = False
        self.t3.say("a", "r1", "恢复后完成。")
        self.t3.thread("a", "r1", "completed")
        self.list_now()
        self.tick()
        self.assertEqual(self.spoken, [("final", "恢复后完成。")])

    def test_interruption_after_cli_outage_discards_queued_narration(self):
        self.ready = False
        self.tick()
        self.t3.thread("a", "r1", "running")
        self.t3.say("a", "r1", "第一步。")
        self.list_now()
        self.tick()
        self.tick(3)
        self.assertEqual(len(self.watcher._pending), 1)
        self.t3.fail_show = True
        self.tick(3, times=t3_replies.MAX_FAILURES)
        self.t3.fail_show = False
        self.t3.thread("a", "r1", "interrupted")
        self.list_now()
        self.ready = True
        self.tick(times=2)
        self.assertFalse(self.spoken)
        self.assertFalse(self.watcher._pending)
        self.assertFalse(self.watcher._runs)

    def test_cli_recovery_preserves_only_accepted_prefixes(self):
        for ready in (True, False):
            with self.subTest(ready=ready):
                self.ready = ready
                self.spoken.clear()
                self.tick()
                run = f"run-{ready}"
                self.t3.thread("a", run, "running")
                self.t3.say("a", run, "开头。")
                self.list_now()
                self.tick()
                self.tick(3)
                self.t3.fail_show = True
                self.tick(3, times=t3_replies.MAX_FAILURES)
                self.t3.fail_show = False
                self.ready = True
                self.t3.grow("a", "开头。结尾。")
                self.t3.thread("a", run, "completed")
                self.list_now()
                self.tick(times=2)
                expected = [("narration", "开头。"), ("final", "结尾。")] if ready else [("final", "开头。结尾。")]
                self.assertEqual(self.spoken, expected)

    def test_pending_narration_of_final_text_is_kept_once(self):
        self.tick()
        self.ready = False
        self.t3.thread("a", "r1", "running")
        self.t3.say("a", "r1", "说完了。")
        self.list_now()
        self.tick()
        self.tick(3)  # settled while still running: queued as narration
        self.t3.thread("a", "r1", "completed")
        self.list_now()
        self.tick()
        self.ready = True
        self.tick(times=2)
        self.assertEqual(self.spoken, [("final", "说完了。")])

    def test_disable_forgets_and_reenable_rebaselines(self):
        self.tick()
        self.enabled = []
        self.t3.thread("a", "r1", "completed")
        self.t3.say("a", "r1", "关闭期间的回复")
        self.tick(31)
        self.list_now()  # monitor listings of disabled projects are ignored
        self.assertEqual(self.t3.calls, [("list", PROJECT)])
        self.enabled = [PROJECT]
        self.tick()
        self.tick(3, times=2)
        self.assertEqual(self.spoken, [])

    def test_antigravity_finals_are_read_by_the_watcher(self):
        self.tick()
        self.t3.thread("agy", "r1", "completed", provider="antigravity")
        self.t3.say("agy", "r1", "agy 的回复 <!-- cue: [笑] --> 由 Voice 自己读")
        self.list_now()
        self.tick()
        self.assertEqual(self.spoken, [("final", "agy 的回复 <!-- cue: [笑] --> 由 Voice 自己读")])

    def test_queued_follow_up_reads_previous_final_and_follows_new_run(self):
        self.tick()
        self.t3.thread("a", "r1", "running")
        self.list_now()
        self.tick()
        self.t3.say("a", "r1", "第一轮结果。")
        self.t3.thread("a", "r2", "running")
        self.t3.say("a", "r2", "第二轮开始")
        self.tick(3)
        self.assertEqual(self.spoken, [("final", "第一轮结果。")])
        self.t3.say("a", "r2", "第二轮结果。")
        self.t3.thread("a", "r2", "completed")
        self.tick()
        self.assertEqual(self.spoken[-1], ("final", "第二轮结果。"))

    def test_cold_projects_are_listed_by_the_watcher_itself(self):
        self.enabled = [PROJECT, OTHER]
        self.tick()
        self.assertIn(("list", OTHER), self.t3.calls)
        self.t3.thread("o", "r1", "completed", project=OTHER)
        self.t3.say("o", "r1", "后台项目的回复")
        self.tick(10)
        self.assertEqual(self.spoken, [])
        self.tick(t3_replies.LIST_INTERVAL_S)
        self.tick()
        self.assertEqual(self.spoken, [("final", "后台项目的回复")])

    def test_repeated_show_failures_stop_following_without_speaking(self):
        self.tick()
        self.t3.thread("a", "r1", "completed")
        self.t3.say("a", "r1", "读不到")
        self.t3.fail_show = True
        self.list_now()
        self.tick(3, times=t3_replies.MAX_FAILURES + 2)
        self.assertEqual(self.spoken, [])
        self.assertEqual(sum(call[0] == "show" for call in self.t3.calls), t3_replies.MAX_FAILURES)
        self.assertEqual(self.watcher._runs, {})

    def test_nothing_enabled_means_no_cli_calls(self):
        self.enabled = []
        self.watcher.observe(PROJECT, [ThreadInfo("a", "a", "", "running", latest_run_id="r1")])
        self.tick(100, times=3)
        self.assertEqual(self.t3.calls, [])

    def test_earlier_recording_race_requeues_but_explicit_stop_drops(self):
        self.tick()
        self.t3.thread("a", "r1", "completed")
        self.t3.say("a", "r1", "完成")
        self.watcher.refresh()
        self.watcher._speak = lambda *_: {"status": "busy"}
        self.tick()
        self.assertEqual(len(self.watcher._pending), 1)
        self.watcher._speak = self.speak
        self.tick(times=2)
        self.assertEqual(self.spoken, [("final", "完成")])
        self.t3.thread("a", "r2", "completed")
        self.t3.say("a", "r2", "停止")
        self.watcher.refresh()

        def stop(*_):
            self.watcher.clear_pending()
            return {"status": "busy"}

        self.watcher._speak = stop
        self.tick()
        self.assertFalse(self.watcher._pending)

    def test_waiting_and_resuming_same_id_keeps_final_and_skips_old_prompts(self):
        self.t3.thread("old", "old-run", "waiting_for_approval")
        self.t3.say("old", "old-run", "之前的问题")
        self.tick()
        self.assertFalse(self.spoken)
        self.t3.thread("old", "old-run", "running")
        self.t3.thread("a", "r1", "waiting_for_input")
        self.t3.say("a", "r1", "新的问题")
        self.list_now()
        self.tick()
        self.tick(16, 2)
        self.assertEqual(self.spoken, [("final", "新的问题")])
        self.t3.thread("a", "r1", "running")
        self.list_now()
        self.tick()
        for thread, run in (("a", "r1"), ("old", "old-run")):
            self.t3.thread(thread, run, "completed")
            self.t3.say(thread, run, thread + " 完成")
        self.list_now()
        self.tick(times=3)
        self.assertEqual(self.spoken, [("final", "新的问题"), ("final", "old 完成"), ("final", "a 完成")])

    def test_duplicate_paths_and_nullable_ids_match_only_the_intended_thread(self):
        self.enabled += [PROJECT.swapcase().replace(chr(92), "/")]
        self.tick()
        self.assertEqual(len(self.t3.calls), 1)
        self.t3.thread("a", "r1", "completed")
        self.t3.say("a", "r1", "ok")
        show = self.t3.show

        def nullable(*args):
            data = show(*args)
            data["thread"].update(id="a", threadId=None)
            data["messages"][-1]["threadId"] = None
            data["messages"].append(dict(threadId="other", runId="r1", text="wrong", role="assistant"))
            return data

        self.t3.show = nullable
        self.list_now()
        self.tick(times=2)
        self.assertEqual(self.spoken, [("final", "ok")])

    def test_overflow_drops_narration_ahead_of_finals(self):
        self.ready = False
        self.tick()
        for i in range(t3_replies.MAX_PENDING):
            self.t3.thread(str(i), "r" + str(i), "completed")
            self.t3.say(str(i), "r" + str(i), "done" + str(i))
        self.list_now()
        self.tick()
        self.t3.thread("a", "live", "running")
        self.t3.say("a", "live", "narration")
        self.list_now()
        self.tick(4, 2)
        self.ready = True
        self.tick(times=t3_replies.MAX_PENDING + 1)
        self.assertEqual(self.spoken, [("final", "done" + str(i)) for i in range(t3_replies.MAX_PENDING)])

    def test_thread_lifecycle(self):
        self.watcher.start()
        self.watcher.close()
        self.assertFalse(self.watcher._thread.is_alive())


if __name__ == "__main__":
    unittest.main()
