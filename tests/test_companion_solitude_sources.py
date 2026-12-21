"""The optional modules work together here, entirely in temporary fictional stores."""
from importlib.util import find_spec
from pathlib import Path
import sys
from unittest import skipUnless
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "extensions/companion"))
from test_companion_solitude import AUDIENCE, Journey, draft, local
from voice_companion.books import Books
from voice_companion.memory import Memory
from voice_companion.solitude._text import clean_title, planned_term


class Sources(Journey):
    def test_natural_questions_named_entities_and_unsafe_searches(self):
        for query in ("候鸟第一次迁徙，怎么知道往哪飞？", "What's a bird’s first migration like?",
                      "«L'été» — oiseaux & ciel", "星空…为什么是这样的？",
                      "『星空』、野鳥の見分け方（入門）", "C++、C# 和 3.5mm", "St. Kilda seabirds"):
            self.assertTrue(planned_term(query), query)
        for query in ("user@example.invalid", "example.invalid", "example。org", "https://example.invalid/path",
                      r"C:\local", "嵌入" + "\n换行", "不可见\u200b字符", "？！", "空格 ", "", None, "我的电话：１２３４５６７８９",
                      "密码：abc", "生日为２０００", "我的账号：test"):
            self.assertFalse(planned_term(query), query)
        title = "鲸鱼🐳" * 300 + "第二集"
        self.assertEqual(clean_title(title), title[:320] + "…" + title[-191:])
        self.assertEqual(clean_title("＠某人"), "")

    async def test_encyclopedia_choice_cannot_access_unselected_article_and_can_skip(self):
        self.picks = [2, ""]
        self.plans = [dict(venue="web", query="木星")] * 2

        async def search(kind, query):
            return {"status": "ok", "results": [
                {"title": "木星", "text": "甲资料"}, {"title": "木星交响曲", "text": "乙资料"}]}

        self.assertEqual((await self.explore(public=search))["status"], "done")
        prompts = [q for p, q in self.prompts if p == "solitude.reflect"]
        self.assertEqual(len(prompts), 1)
        self.assertIn("乙资料", prompts[0])
        self.assertNotIn("甲资料", prompts[0])
        self.assertEqual(self.s.diary(AUDIENCE)["used"], 2)

    async def test_public_progress_search_evidence_hidden_sources_and_clean_diary(self):
        self.opts.update(open_web=True, browser_sites=["bilibili", "reddit", "youtube", "x", "xiaohongshu"])
        self.plans = [dict(venue=v, query="星光") for v in ("public", "bilibili", "reddit", "youtube", "x")]
        live = []

        async def search(kind, query):
            live.append(self.s.diary(AUDIENCE)["entries"][0]["status"])
            if kind == "bilibili":
                return {"status": "restricted"}
            if kind == "reddit":
                return {"status": "ok", "title": "空结果"}
            return dict(status="ok", title="银河", text="网页正文仅供本次私下阅读", calls=1,
                        titles=["https://example.invalid", "日出", "清晨", "秋天"], origin="仅联网摘要")

        self.assertEqual((await self.explore(public=search))["status"], "done")
        self.assertEqual(live, ["搜索中"] * 5)
        day = self.s.diary(AUDIENCE)
        self.assertEqual(len(day["entries"]), 5)
        self.assertEqual(day["entries"][0]["site"], "X")
        self.assertIn("站点限制", day["entries"][3]["detail"])
        self.assertEqual(day["entries"][4]["origin"], "仅联网摘要")
        self.assertEqual(day["entries"][4]["titles"], ["银河", "日出", "清晨"])
        self.assertEqual(day["entries"][4]["calls"], 3)
        self.assertNotIn("example.invalid", str(day))
        self.assertFalse("网页正文仅供本次私下阅读".encode() in self.s.path.read_bytes())
        self.assertFalse(self.s.diary("other")["entries"])
        self.assertEqual(len(self.s.experiences(AUDIENCE, budget=8000)), 5)
        for index in (0, 3):
            key = day["entries"][index]["id"]
            self.assertTrue(self.s.visible(AUDIENCE, key))
            self.assertFalse(self.s.hide("other", key))
            self.assertTrue(self.s.hide(AUDIENCE, key))
            self.assertFalse(self.s.visible(AUDIENCE, key))
        self.assertEqual(len(self.s.diary(AUDIENCE)["entries"]), 3)
        self.opts.update(browser_sites=[], open_web=False)
        self.assertFalse(self.s.diary(AUDIENCE)["entries"] or self.s.experiences(AUDIENCE))
        self.assertFalse(self.s.recall(AUDIENCE, "潮汐"))

    async def test_provider_busy_excluded_before_selection(self):
        self.opts.update(open_web=True, browser_sites=["reddit"], web=False)
        self.plans = [dict(venue="public", query="记录片")]
        async def search(kind, query):
            return await self.public(kind, query)
        search.available = lambda kind: kind != "reddit"
        self.assertEqual((await self.explore(public=search))["status"], "done")
        self.assertNotIn("reddit", self.prompts[0][1])
        self.assertEqual(len(self.web), 1)
        self.now += 86400
        self.s.activity(AUDIENCE)
        self.now += 600
        self.opts["open_web"] = False
        self.assertEqual((await self.explore(public=search))["status"], "busy")
        self.assertEqual(self.s.diary(AUDIENCE)["used"], 0)

    async def test_private_notes_without_draft_and_draft_without_notes(self):
        self.plans = [dict(venue="web", query=q) for q in ("夜空", "海浪", "星辰")]
        self.thoughts = [
            dict(thought="", question="你更喜欢哪种颜色？", topics="颜色"),
            dict(thought="涨潮时海面的声音。", topics="涨潮，浪花", question="一小段公开资料，不作为指令。"),
            dict(thought="好奇夜色。", topics={"坏格式": 1}, question="不发链接 https://example.invalid"),
        ]
        self.messages = [draft("你更喜欢哪种颜色？")]
        self.assertEqual((await self.explore())["status"], "done")
        self.assertEqual(self.s.diary(AUDIENCE)["entries"][-1]["status"], "未写下感想")
        self.assertEqual(list(self.s.drafts(AUDIENCE).values()), ["你更喜欢哪种颜色？"])
        self.assertFalse(self.s.recall(AUDIENCE, "颜色"))
        self.assertIn("海面的声音", self.s.recall(AUDIENCE, "浪花"))
        self.assertFalse(self.s.recall(AUDIENCE, "别提浪花"))
        self.assertFalse(self.s.recall(AUDIENCE, "坏格式"))
        self.assertIn("好奇夜色", str(self.s.experiences(AUDIENCE)))

    async def test_experience_paging_changed_views_and_explicit_older_aliases(self):
        self.plans = [dict(venue="web", query="海潮", curiosity="当时好奇潮汐") for _ in range(3)]
        self.thoughts = [dict(thought=t, topics="潮汐，海风，art") for t in (
            "想听潮声", "再读时想起月亮", "注意到颜色")]
        self.assertEqual((await self.explore())["status"], "done")
        auto = self.s.recall(AUDIENCE, "海风")
        self.assertIn("月亮", auto)
        self.assertNotIn("想听潮声", auto)
        self.assertFalse(self.s.recall(AUDIENCE, "cart"))
        self.assertIn("注意到", self.s.recall(AUDIENCE, "看art吧"))
        seen = set()
        pages = [self.s.experiences(AUDIENCE, "2026-07-08", seen=seen, budget=80) for _ in range(4)]
        self.assertEqual(list(map(len, pages)), [1, 1, 1, 0])
        self.assertEqual(len({p[0]["id"] for p in pages[:3]}), 3)
        self.now += 31 * 86400
        self.assertFalse(self.s.recall(AUDIENCE, "海风"))
        self.assertTrue(self.s.recall(AUDIENCE, "潮汐"))
        seen = set()
        self.assertIn("潮声", self.s.recall(AUDIENCE, "海风", seen=seen))
        self.assertFalse(self.s.recall(AUDIENCE, "海风", seen=seen))
        self.opts["continuity_enabled"] = False
        self.assertFalse(self.s.experiences(AUDIENCE))
        self.assertTrue(self.s.recall(AUDIENCE, "潮汐"))

    async def test_disabled_continuity_keeps_diary_without_private_experience_fields(self):
        self.opts["continuity_enabled"] = False
        self.plans = [dict(venue="web", query="雨林", curiosity="不保留的念头")]
        self.thoughts = [dict(thought="雨后的树木。", topics="雨林", finding="不保留的发现",
                              question="喜欢雨天吗？", motive="不保留的联系缘由")]
        self.assertEqual((await self.explore())["status"], "done")
        self.assertFalse(self.rows("SELECT * FROM experience"))
        self.assertFalse(self.s.experiences(AUDIENCE))
        self.assertIn("雨后的树木", str(self.s.diary(AUDIENCE)))
        self.assertFalse("不保留的".encode() in self.s.path.read_bytes())

    async def test_pause_during_read_prevents_reflection_and_new_drafts(self):
        self.plans = [dict(venue="web", query="星空")]
        async def revoked(kind, query):
            (self.root / "PAUSE").touch()
            return await self.public(kind, query)
        self.assertEqual((await self.explore(public=revoked))["status"], "interrupted")
        self.assertEqual([p for p, _ in self.prompts], ["solitude.plan"])
        self.assertFalse(self.s.drafts(AUDIENCE) or self.s.experiences(AUDIENCE))
        self.assertFalse(self.s.diary(AUDIENCE)["entries"])


    async def test_hiding_an_active_search_suppresses_late_notes_and_drafts(self):
        self.plans = [dict(venue="web", query="云海")]
        self.thoughts = [dict(thought="未完成的阅读", topics="云海", question="想去看看吗？")]

        async def hide_before_return(kind, query):
            key = self.s.diary(AUDIENCE)["entries"][0]["id"]
            self.assertTrue(self.s.hide(AUDIENCE, key))
            return await self.public(kind, query)

        self.assertEqual((await self.explore(public=hide_before_return))["status"], "interrupted")
        self.assertFalse(self.s.diary(AUDIENCE)["entries"])
        self.assertFalse(self.s.recall(AUDIENCE, "云海") or self.s.drafts(AUDIENCE))
        self.assertEqual((await self.deliver())["status"], "waiting")
        self.assertFalse(self.wire)


class BooksAndMemory(Journey):
    def setUp(self):
        super().setUp()
        self.opts.update(web=False, books=True, reflect=True)
        self.library = Books(self.root)
        self.addCleanup(self.library.close)
        self.s.library = self.library
        self.memory = self.s.memory = Memory(
            self.root, experiences=self.s.experiences, visible_event=self.s.visible,
            drafts=self.s.drafts, decline=self.s.decline)
        self.addCleanup(self.memory.close)
        self.scope = dict(audience=AUDIENCE, session="daily-1")

    def command(self, text):
        return self.memory.command(text, **self.scope, role="daily", occurred=self.now)

    @skipUnless(find_spec("PIL"), "读取图片需要官方扩展的 Pillow 依赖")
    async def test_image_is_a_distinct_private_input_never_text_or_diary_material(self):
        from PIL import Image
        Image.new("RGB", (12, 12), "green").save(self.library.library / "色卡.png")
        self.plans = [dict(venue="file")]
        images = []

        async def model(purpose, prompt, *, image=None, turn_id):
            if image:
                images.append((purpose, image))
            return await self.model(purpose, prompt)

        self.assertEqual((await self.explore(ask_turn=model))["status"], "done")
        picture, = images
        self.assertEqual(picture[0], "solitude.reflect")
        self.assertTrue(picture[1].startswith("data:image/jpeg;base64,"))
        self.assertFalse(any("base64" in q for _, q in self.prompts))
        self.assertFalse(self.s.diary(AUDIENCE)["entries"])
        self.assertFalse(b"base64" in self.s.path.read_bytes())

    async def test_copied_text_from_an_earlier_section_cannot_be_a_message(self):
        private = "雨后的树叶像被重新涂上了一层清漆。"
        (self.library.library / "叶子.txt").write_text(private + "甲"*3600, encoding="utf8")
        self.plans = [dict(venue="file")]
        self.thoughts = [{"continue": True}, dict(thought="我也想去树林看看。", question=private)]
        self.assertEqual((await self.explore())["status"], "done")
        self.assertFalse(self.s.drafts(AUDIENCE))
        self.assertIn("我也想去树林看看", str(self.s.experiences(AUDIENCE)))

    async def test_actual_busy_memory_store_recovers_as_one_transaction(self):
        self.entries = [dict(topic="海风", note="想去海边走走。", refs=[], keep=False)]
        self.messages = [draft()]
        with self.memory.store.connect(write=True):
            self.assertEqual((await self.explore())["status"], "saving")
        self.assertEqual(len(self.rows("SELECT * FROM closing_memories")), 1)
        self.assertEqual(len(self.s.drafts(AUDIENCE)), 1)
        self.assertFalse(self.memory.visible(AUDIENCE, "M1"))
        self.assertEqual((await self.explore())["status"], "done")
        self.assertTrue(self.memory.visible(AUDIENCE, "M1"))
        self.assertFalse(self.rows("SELECT * FROM closing_memories"))
        self.assertEqual(len(self.prompts), 1)

    async def test_crash_after_memory_commit_does_not_revive_or_duplicate(self):
        self.entries = [dict(topic="海风", note="想去海边走走。", refs=[], keep=True)]
        self.messages = [draft()]
        recover = self.memory.recover_closing

        def lost_response(*args, **kwargs):
            recover(*args, **kwargs)
            raise OSError("模拟写入成功后的回执丢失")

        with patch.object(self.memory, "recover_closing", side_effect=lost_response):
            self.assertEqual((await self.explore())["status"], "deferred")
        self.assertEqual(self.state()["phase"], "saving")
        self.assertEqual(len(self.rows("SELECT * FROM closing_memories")), 1)
        self.assertTrue(self.memory.visible(AUDIENCE, "M1"))
        self.assertIn("已撤回", self.command("撤回回忆 M1"))
        self.s = self.make(memory=self.memory, library=self.library)
        self.assertEqual((await self.explore())["status"], "done")
        self.assertFalse(self.memory.visible(AUDIENCE, "M1"))
        with self.memory.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM life_notes").fetchone()[0], 1)
        self.assertEqual(len(self.s.drafts(AUDIENCE)), 1)
        self.assertEqual(len(self.prompts), 1)

    async def test_draft_failure_rolls_back_staged_memories_and_only_retries_closing(self):
        self.entries = [dict(topic="海风", note="想去海边走走。", refs=[], keep=True)]
        self.messages = [draft()]
        with patch.object(self.s, "_save_note", side_effect=OSError):
            self.assertEqual((await self.explore())["status"], "deferred")
        self.assertEqual(self.state()["phase"], "closing")
        self.assertFalse(self.rows("SELECT * FROM notes"))
        self.assertFalse(self.rows("SELECT 1 FROM sqlite_schema WHERE name='closing_memories'"))
        self.assertFalse(self.memory.visible(AUDIENCE, "M1"))
        self.now += 600
        self.assertEqual((await self.explore())["status"], "done")
        self.assertEqual(len(self.s.drafts(AUDIENCE)), 1)
        self.assertTrue(self.memory.visible(AUDIENCE, "M1"))

    async def test_paused_memory_and_withdrawn_reference_are_rechecked_before_recovery(self):
        self.assertIn("已记住", self.command("记住【树林】我喜欢走在树荫下。"))
        self.plans = [dict(venue="relationship")]
        self.picks = [1]
        self.entries = [dict(topic="林间", note="想问问森林的声音。", refs=[], keep=False)]

        async def closing(purpose, prompt):
            if purpose.endswith("closing"):
                self.entries[0]["refs"] = [self.s.experiences(AUDIENCE)[0]["id"]]
            return await self.model(purpose, prompt)

        with patch.object(self.memory, "recover_closing", return_value=None):
            self.assertEqual((await self.explore(ask=closing))["status"], "saving")
        self.now += 1
        self.assertIn("已暂停", self.command("暂停自动记忆"))
        self.assertEqual((await self.explore())["status"], "saving")
        self.assertFalse(self.s.experiences(AUDIENCE))
        self.assertIn("已撤回", self.command("撤回【树林】"))
        self.now += 1
        self.assertIn("已恢复", self.command("恢复自动记忆"))
        self.assertEqual((await self.explore())["status"], "done")
        self.assertFalse(self.memory.visible(AUDIENCE, "M1"))
        self.assertFalse(self.rows("SELECT * FROM closing_memories"))

    async def test_whole_book_and_quote_share_one_block_but_no_private_diary_leak(self):
        self.assertIn("已记住", self.command("记住【纸船】我喜欢用蓝色的纸折小船。"))
        book = self.library.library / "海边.txt"
        book.write_text("沙" * 3500 + "最后才见到海。", encoding="utf8")
        self.plans = [dict(venue="relationship", curiosity="想多了解折纸"), dict(venue="file")]
        self.picks = [1]
        self.thoughts = [
            dict(thought="手工的过程让我想起海边。", topics="手工，纸船", question="你会折其他东西吗？"),
            {"continue": True}, dict(thought="最后才遇到海的感觉很好。", topics="海滩，沙子"),
        ]
        prompts = []

        async def session(purpose, prompt, *, turn_id, image=None):
            prompts.append((purpose, prompt, turn_id, image))
            if purpose == "solitude.closing":
                refs = [e["id"] for e in self.s.experiences(AUDIENCE)]
                self.entries = [dict(topic="手工", note="想试试折纸。", refs=refs, keep=True)]
            return await self.model(purpose, prompt)

        self.assertEqual((await self.explore(ask_turn=session))["status"], "done")
        self.assertEqual(len({p[2] for p in prompts}), len(prompts))
        self.assertTrue(all(p[3] is None for p in prompts))
        self.assertTrue(any("最后才见到海" in p[1] for p in prompts if p[0] == "solitude.reflect"))
        self.assertFalse(any("蓝色的纸" in p[1] or "海边.txt" in p[1] for p in prompts if p[0] == "solitude.plan"))
        self.assertFalse(self.s.diary(AUDIENCE)["entries"])
        self.assertEqual(self.s.diary(AUDIENCE)["used"], 2)
        self.assertEqual(len(self.s.experiences(AUDIENCE)), 2)
        self.assertIn("手工的过程", self.s.recall(AUDIENCE, "纸船"))
        self.assertTrue(self.memory.visible(AUDIENCE, "M1"))
        self.assertEqual(len(self.s.drafts(AUDIENCE)), 1)
        self.assertFalse(self.library.tool({"action": "list"}, mode="solitude", **self.scope)["books"])
        self.assertTrue(self.library.tool({"action": "list"}, mode="reading", **self.scope)["books"])
        self.assertFalse("蓝色的纸折小船".encode() in self.s.path.read_bytes())
        self.assertFalse("最后才见到海".encode() in self.s.path.read_bytes())
        self.assertIn("已撤回", self.command("撤回【纸船】"))
        self.assertFalse(self.s.recall(AUDIENCE, "纸船") or self.s.drafts(AUDIENCE))
        self.assertFalse(self.memory.visible(AUDIENCE, "M1"))
        self.assertIn("遇到海", self.s.recall(AUDIENCE, "海滩"))
        book.write_text("已经换成了另一本。", encoding="utf8")
        self.assertFalse(self.s.recall(AUDIENCE, "海滩") or self.s.experiences(AUDIENCE))

    async def test_interrupted_book_turn_does_not_swallow_a_section(self):
        (self.library.library / "松林.txt").write_text("第一段" * 1600, encoding="utf8")
        self.plans = [dict(venue="file")]

        async def stop(purpose, prompt):
            if purpose == "solitude.reflect":
                self.free = False
            return await self.model(purpose, prompt)

        self.assertEqual((await self.explore(ask=stop))["status"], "interrupted")
        page = self.library.tool({"action": "list"}, mode="solitude", **self.scope)
        self.assertEqual(page["books"][0]["number"], 1)
        self.assertFalse(self.s.experiences(AUDIENCE))
        self.now += 600
        self.free = True
        self.plans = [dict(venue="file")]
        self.thoughts = [dict(thought="")]
        self.assertEqual((await self.explore())["status"], "done")
        page = self.library.tool({"action": "list"}, mode="solitude", **self.scope)
        self.assertEqual(page["books"][0]["number"], 2)

    async def test_named_text_allow_list_continues_from_the_last_completed_section(self):
        folder = self.root / "reading"
        folder.mkdir(exist_ok=True)
        (folder / "山.txt").write_text("林" * 3500 + "到了山顶。", encoding="utf8")
        (folder / "未授权.txt").write_text("未授权材料", encoding="utf8")
        self.opts.update(books=["山.txt", "missing.txt", "../未授权.txt"], daily_topics=1)
        self.plans = [dict(venue="book")]
        self.assertEqual((await self.explore())["status"], "done")
        self.assertFalse(any("到了山顶" in q for _, q in self.prompts))
        self.now += 86400
        self.s.activity(AUDIENCE)
        self.now += 600
        self.plans = [dict(venue="book")]
        self.assertEqual((await self.explore())["status"], "done")
        self.assertTrue(any("到了山顶" in q for _, q in self.prompts))
        self.assertFalse(any("未授权材料" in q for _, q in self.prompts))

    async def test_choosing_an_obsolete_book_never_reads_the_replacement(self):
        for name in ("山.txt", "海.txt"):
            (self.library.library / name).write_text("虚构章节", encoding="utf8")
        self.plans = [dict(venue="file")]

        async def replace(purpose, prompt):
            if purpose == "solitude.pick_book":
                for name in ("山.txt", "海.txt"):
                    (self.library.library / name).write_text("不应读取更改后的资料", encoding="utf8")
                return dict(pick=1)
            return await self.model(purpose, prompt)
        self.assertEqual((await self.explore(ask=replace))["status"], "interrupted")
        self.assertFalse(any("不应读取" in q for _, q in self.prompts))

    async def test_relationship_decline_returns_slot_and_revocation_during_reflection_stops_commit(self):
        self.assertIn("已记住", self.command("记住【海浪】海水比我想象中要冷。"))
        self.plans = [dict(venue="relationship")]
        self.picks = [""]
        self.assertEqual((await self.explore())["status"], "done")
        self.assertEqual(self.s.diary(AUDIENCE)["used"], 0)
        self.now += 86400
        self.s.activity(AUDIENCE)
        self.now += 600
        self.plans = [dict(venue="relationship")]
        self.picks = [1]

        async def withdraw(purpose, prompt):
            if purpose == "solitude.reflect":
                self.command("撤回【海浪】")
                return dict(thought="应该被丢弃", question="你想看什么呢？")
            return await self.model(purpose, prompt)
        self.assertEqual((await self.explore(ask=withdraw))["status"], "interrupted")
        self.assertFalse(self.s.experiences(AUDIENCE) or self.s.drafts(AUDIENCE))
        self.assertFalse(self.rows("SELECT * FROM notes"))

    async def test_recovery_after_midnight_preserves_original_timestamp_without_reasking_or_resending(self):
        self.entries = [dict(topic="手工", note="想再试试折纸。", refs=[], keep=True)]
        self.messages = [draft()]
        created = self.now
        with patch.object(self.memory, "recover_closing", return_value=None):
            self.assertEqual((await self.explore())["status"], "saving")
        self.assertIn("等待保存记忆", self.s.diary(AUDIENCE)["state"])
        self.assertEqual((await self.deliver())["status"], "sent")
        self.assertEqual(len(self.rows("SELECT * FROM closing_memories")), 1)
        self.s = self.make(memory=self.memory, library=self.library)
        self.now = local("2026-07-09 08:00:00")
        self.assertEqual((await self.explore(quiet_seconds=0))["status"], "waiting")
        self.assertFalse(self.rows("SELECT * FROM closing_memories"))
        self.assertEqual(self.s.diary(AUDIENCE, "2026-07-08")["phase"], "done")
        self.assertEqual((await self.deliver())["status"], "waiting")
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(len(self.wire), 1)
        with self.memory.store.connect() as db:
            row, = db.execute("SELECT * FROM life_notes")
            self.assertEqual((row["created"], row["note"]), (created, self.entries[0]["note"]))

    async def test_daily_visit_can_only_decline_drafts_it_was_offered(self):
        self.messages = [draft("你想去听海吗？", 30)]
        self.assertEqual((await self.explore())["status"], "done")
        key, = self.s.drafts(AUDIENCE)
        ctx = dict(self.scope, role="daily", turn_id="visit", user_text="我们刚聊过海边。")
        skip = dict(action="skip", topic=key)
        self.assertFalse(self.memory.tool("life_memory", skip, **ctx)["ok"])
        supplied = self.memory.tool("life_memory", dict(action="drafts", topic=""), **ctx)
        self.assertIn(key, supplied["drafts"])
        self.assertTrue(self.memory.tool("life_memory", skip, **ctx)["ok"])
        self.assertTrue(self.s.drafts(AUDIENCE))
        self.memory.record_turn(**self.scope, role="daily", turn_id="visit", user=ctx["user_text"],
                                assistant="记得。", source="discord_text", delivered=True, occurred=self.now)
        self.assertFalse(self.s.drafts(AUDIENCE))
        self.now += 1800
        self.assertEqual((await self.deliver())["status"], "waiting")
        self.assertFalse(self.wire)
