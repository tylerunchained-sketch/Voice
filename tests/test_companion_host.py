"""A real Runtime, ChannelSession, controller, extension registries and SQLite stores."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from companion_fixtures import DAILY, DISCORD, READING, TECH, SessionTest
from turn_fixtures import eventually
from voice_companion.workspace import Workspace


class HostTests(SessionTest):
    async def test_session_lookup_does_not_take_a_writer_or_rescan_history(self):
        import sqlite3
        from contextlib import closing
        await self.connect()
        await self.respond("从这里开始。")
        journal = self.ws.journal
        slot = self.ws.binding.slot("home")
        remote = journal.get_session(slot, "codex")
        self.assertTrue(remote)
        with closing(sqlite3.connect(self.ws.root / "turns.sqlite3")) as other:
            other.execute("BEGIN IMMEDIATE")
            self.assertEqual(journal.get_session(slot, "codex"), remote)
        epoch = journal.current_epoch(slot)
        path = self.ws.root / "turns.sqlite3"
        await self.disconnect()
        # A previous version's !new only deleted the provider binding.
        with closing(sqlite3.connect(path)) as legacy, legacy:
            legacy.execute("DELETE FROM sessions WHERE profile_id=?", (slot,))
        await self.connect()
        self.assertGreater(self.ws.journal.current_epoch(slot), epoch)
        self.assertIsNone(self.ws.journal.get_session(slot, "codex"))
        await self.respond("新对话。")
        self.assertIsNone(self.calls[-1][3].prior)

    async def test_private_only_thread_cannot_be_reused_after_reset(self):
        from voice.extension_host import Interaction
        await self.connect()
        ctx = Interaction(private=True, purpose="observation")
        self.ext._binding("home", ctx)
        ctx.thread("image-only")
        self.assertEqual(self.ws.journal.connection.execute("SELECT count(*) FROM turns").fetchone()[0], 0)
        self.ext.reset("home")
        replacement = Interaction()
        self.ext._binding("home", replacement)
        with self.assertRaises(RuntimeError):
            replacement.thread("image-only")
        self.assertIsNone(self.ws.journal.get_session(self.ws.binding.slot("home"), "codex"))

    async def test_contract_check_neither_opens_a_workspace_nor_connects(self):
        from tools.check_plugin import check_contract
        report = check_contract("extension", "companion")
        self.assertEqual(report["methods"], ["open", "manage", "panel"])
        self.assertIn("timezone", report["fields"])
        self.assertFalse(list(self.home.iterdir()))
        self.assertFalse(self.runtime.bridge)

    async def test_legacy_astra_window_covers_private_turns_but_not_other_backends(self):
        from voice.extension_host import Interaction

        await self.connect(daily_astra_544k=True)
        for profile in ("home", "reading", "tech"):
            for purpose in ("review", "observation"):
                ctx = Interaction(private=True, purpose=purpose)
                self.ext._binding(profile, ctx)
                self.assertEqual(ctx.model_window, ("gpt-6.3-astra", 544000))
            for provider in ("claude", "agy", "chat_api", "custom"):
                with patch.object(self.host.provider(profile), "provider", provider):
                    ctx = Interaction()
                    self.ext._binding(profile, ctx)
                    self.assertIsNone(ctx.model_window)

    async def test_only_daily_controlled_codex_registers_persona_and_standard_prompts_keep_it(self):
        from voice.extension_host import Interaction

        await self.connect(persona="", portrait="")
        for filename, text in (("persona", "喜欢在码头画画。\n" * 16), ("portrait", "戴一顶深绿色的帽子。")):
            (self.ws.base / (filename + ".md")).write_text(text, encoding="utf-8")

        def bind(profile="home", *, private=False):
            ctx = Interaction(private=private)
            self.ext._binding(profile, ctx)
            self.assertEqual(self.ws.persona() in ctx.prompt("问候"), profile != "tech")
            return ctx.reusable_prefix

        original = bind()
        self.assertEqual(dict(original.parts)["portrait_02"], "戴一顶深绿色的帽子。")
        self.assertIn("喜欢在码头画画。", original.full)
        self.assertNotIn("喜欢在码头画画。", original.brief())
        legacy = SimpleNamespace(prefix=[], private=False, purpose="dialogue")
        self.ext._binding("home", legacy)
        self.assertIn(self.ws.persona(), legacy.prefix)
        await self.respond("第一条文字。")
        await self.respond("第二条文字。")
        for _, _, prompt, _ in self.calls:
            self.assertIn(self.ws.persona(), prompt)
        self.assertIsNone(bind(private=True))
        self.assertIsNone(bind("reading"))
        self.assertIsNone(bind("tech"))
        for provider in ("chat_api", "claude", "agy", "custom"):
            with patch.object(self.host.provider("home"), "provider", provider):
                self.assertIsNone(bind())
        self.ext.opts["controlled"] = False
        self.assertIsNone(bind())
        self.ext.opts["controlled"] = True
        self.ext.opts["reuse_persona"] = False
        self.assertIsNone(bind())
        self.ext.opts["reuse_persona"] = True
        (self.ws.base / "portrait.md").write_text("换了雨衣。", encoding="utf-8")
        self.assertIn("换了雨衣。", bind().full)
        (self.ws.base / "portrait.md").write_text("", encoding="utf-8")
        self.assertIsNone(bind())

    async def test_roles_delivery_reconnect_and_reset(self):
        await self.connect()
        first = await self.respond("我把它命名为纸船。", ack=False)
        self.assertEqual(first["confirm"]["target"]["channel_id"], DAILY)
        key = self.ws.session("home")
        info = dict(audience=self.ws.audience, session=key)
        self.assertFalse(self.ws.memory.recent(**info))
        await self.transport.received.put(self.transport.receipt(first, target={"channel_id": TECH}))
        await self.transport.received.put(self.transport.receipt(first, gen=0))
        await asyncio.sleep(0.03)
        self.assertFalse(self.ws.memory.recent(**info))
        self.assertIn(first["id"], self.host.waiting)
        await self.transport.received.put(self.transport.receipt(first))
        await eventually(lambda: first["id"] not in self.host.waiting)
        self.assertEqual(self.ws.memory.recent(**info)[0]["user"], "我把它命名为纸船。")
        self.assertEqual(self.ws.memory.recent(**info)[0]["assistant"], first["text"])
        self.assertIn("住在灯塔里", self.calls[0][2])
        self.assertNotIn("read_book", {t["name"] for t in self.calls[0][3].tools})
        self.assertIsNone(self.calls[0][3].prior)
        await self.respond("这本书介绍航海。", READING)
        self.assertIn("喜欢航海", self.calls[-1][2])
        self.assertIn("read_book", {t["name"] for t in self.calls[-1][3].tools})
        self.assertNotIn("纸船", self.calls[-1][2])
        await self.respond("讨论单元测试。", TECH)
        self.assertNotIn("灯塔", self.calls[-1][2])
        self.assertFalse(self.calls[-1][3].tools)
        self.assertEqual(len(self.ws.memory.recent(**info)), 1)
        rows = self.ws.journal.connection.execute("SELECT user_input,visible_output FROM turns").fetchall()
        self.assertEqual([tuple(row) for row in rows], [("", "")] * 3)
        await self.disconnect()
        await self.connect()
        await self.respond("还记得吗？")
        previous = self.calls[-1][3].prior
        self.assertIsNotNone(previous)
        self.assertEqual(self.ws.session("home"), key)
        await self.respond("!new")
        self.assertNotEqual(key, self.ws.session("home"))
        await self.respond("从头开始。")
        self.assertIsNone(self.calls[-1][3].prior)
        await self.respond("继续阅读。", READING)
        self.assertNotIn(self.calls[-1][3].prior, (None, previous))

    async def test_unconfirmed_disconnect_cannot_become_delivered_on_reconnect(self):
        await self.connect()
        reply = await self.respond("只收到提问。", ack=False)
        prior = self.transport.receipt(reply)
        await self.disconnect()
        await self.connect()
        await self.transport.received.put(prior)
        await self.respond("新问题。")
        rows = self.ws.memory.recent(audience=self.ws.audience, session=self.ws.session("home"))
        self.assertEqual([r["user"] for r in rows], ["新问题。"])
        self.assertEqual(self.ws.journal.connection.execute("SELECT count(*) FROM confirmations").fetchone()[0], 1)

    async def test_direct_settings_do_not_reach_model_or_leak_after_pause(self):
        await self.connect()
        await asyncio.sleep(0.005)
        msg = await self.respond("记住【饮料】我喜欢柠檬茶。")
        self.assertNotIn("未能", msg["text"])
        self.assertFalse(self.calls)
        hits = []

        async def search(turn, user, prompt, interaction):
            hits.append(await interaction.tool("recall_context", dict(topic="饮料", reread=True)))
            return "我查到以前的原话了。"

        self.step = search
        await self.respond("我喜欢喝什么？", READING)
        self.assertIn("柠檬茶", str(hits[-1]))
        await self.respond("暂停自动记忆")
        await self.respond("紫色咖啡壶。")
        self.assertNotIn("柠檬茶", self.calls[-1][2])
        self.assertFalse(hits[-1]["ok"])
        self.assertFalse(self.ws.memory.recent(audience=self.ws.audience, session=self.ws.session("home")))
        self.assertTrue(self.ws.memory.status(audience=self.ws.audience)["paused"])
        await asyncio.sleep(0.004)
        await self.respond("恢复自动记忆")
        self.assertFalse(self.ws.memory.status(audience=self.ws.audience)["paused"])

    async def test_opening_the_diary_cannot_run_a_second_scheduler(self):
        await self.connect()
        with Workspace(self.options, dict(profile="", discord=DISCORD)) as reader:
            self.assertEqual(reader.audience, self.ws.audience)
            self.assertTrue(Path(reader.status()["books"]).is_dir())
        with self.assertRaisesRegex(RuntimeError, "另一连接"):
            Workspace(self.options, dict(profile="", discord=DISCORD), active=True)
        await self.respond("继续。")

    async def test_interruption_revokes_late_tools_and_prevents_a_false_delivery(self):
        await self.connect()
        entered = asyncio.Event()

        async def step(turn, text, prompt, ctx):
            entered.set()
            await asyncio.Event().wait()

        self.step = step
        await self.emit("第一轮。")
        await asyncio.wait_for(entered.wait(), 2)
        context = self.calls[-1][3]
        self.step = None
        await self.respond("第二轮。")
        self.assertFalse(context.check())
        self.assertEqual(len(self.ws.memory.recent(audience=self.ws.audience, session=self.ws.session("home"))), 1)
        self.assertEqual(self.ws.journal.get_turn(self.calls[0][0].turn_id).status, "interrupted")

    async def test_reminder_and_hidden_directives_are_distinct(self):
        await self.connect(reminders=True)
        msg = await self.respond("十分钟后提醒我出门")
        self.assertIn("已核对提醒", msg["text"])
        self.assertFalse(self.calls)
        msg = await self.respond("我的提醒", READING)
        self.assertNotIn("出门", msg["text"])

        async def invalid(*args):
            return '<!-- v2-reminder: {"action":"cancel","id":"all"} -->刚才的原文。'

        self.step = invalid
        await self.respond("请谈谈另一件事。")
        self.assertEqual(len(self.ws.reminders.pending()), 1)
        await self.respond("取消提醒 #1")
        self.assertFalse(self.ws.reminders.pending())

    async def test_discussing_a_reminder_does_not_swallow_a_question(self):
        await self.connect(reminders=True)
        for question in ("提醒我一下上次聊到哪里了", "提醒我，什么是贝叶斯定理。",
                         "设置闹钟的原理是什么？", "取消提醒是什么意思？", "提醒我喝水",
                         "提醒我明天下午三点是伦敦几点", "十分钟后提醒我喝水只是一个例子",
                         "请帮我设置一个闹钟，顺便讲讲刚才的故事。"):
            with self.subTest(question=question):
                previous = len(self.calls)
                await self.respond(question)
                self.assertEqual(len(self.calls), previous + 1)
                self.assertIn(question, self.calls[-1][2])
                self.assertIn("本轮未新增或取消提醒", self.calls[-1][2])
                self.assertFalse(self.ws.reminders.pending())
        previous = len(self.calls)
        self.assertIn("请单独", (await self.respond("提醒我"))["text"])
        self.assertIn("已核对", (await self.respond("十分钟后提醒我喝水"))["text"])
        self.assertEqual(len(self.ws.reminders.pending()), 1)
        self.assertEqual(len(self.calls), previous)

    async def test_reminder_cancellation_is_always_scoped_to_the_target(self):
        await self.connect(reminders=True)
        await self.respond("十分钟后提醒我喝水")
        item, = self.ws.reminders.pending()
        for profile, rid in ((self.ws.binding.slot("reading"), item.id), (item.profile_id, "all")):
            with self.subTest(profile=profile, rid=rid):
                result, = self.ext.reminders.apply(profile, [dict(action="cancel", id=rid)])
                self.assertFalse(result.ok)
                self.assertEqual(self.ws.reminders.pending(), [item])
        result, = self.ext.reminders.apply(item.profile_id, [dict(action="cancel", id=item.id)])
        self.assertTrue(result.ok)
        self.assertFalse(self.ws.reminders.pending())

    async def test_after_reminder_dispatch_only_a_bound_receipt_settles(self):
        await self.connect(reminders=True)
        scheduler = self.ext.reminders
        await self.respond("十分钟后提醒我出门")
        item, = self.ws.reminders.pending()
        with patch.object(scheduler, "_clock", return_value=item.due_at + 1):
            await scheduler._tick()
            message = await self.pop()
            self.assertEqual(message["confirm"]["purpose"], "reminder")
            self.assertEqual(message["channel"], DAILY)
            await self.transport.received.put(self.transport.receipt(message))
            await eventually(lambda: not self.ws.reminders.pending())
            row = self.ws.journal.connection.execute("SELECT state,message_id FROM reminder_attempts").fetchone()
            self.assertEqual(row["state"], "confirmed")
            self.assertTrue(row["message_id"])
            await scheduler._tick()
            self.assertTrue(self.transport.sent.empty())

    async def test_image_is_from_structured_download_and_caption_stays_separate(self):
        from uuid import uuid4
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("install companion image support")
        folder = self.home / "files"
        folder.mkdir()
        path = folder / (uuid4().hex + "_photo.PNG")
        Image.new("RGB", (7, 5), "green").save(path)
        other = self.home / path.name
        other.write_bytes(path.read_bytes())
        cfg = dict(DISCORD, attachment_mode="local", attachment_folder=str(folder))
        await self.connect(discord=cfg, reminders=True)
        with patch("voice.conversation.prepare_attachments", return_value=(
                "看这张图。\n附件 · photo.PNG（十分钟后提醒我出门）", (str(path), str(other)), [])):
            await self.respond("看这张图。", attachments=[{"name": "photo.PNG"}])
        _, _, prompt, interaction = self.calls[-1]
        self.assertIn("是本人发来的附件", prompt)
        self.assertEqual(len(interaction.images), 1)
        self.assertTrue(interaction.images[0].startswith("data:image/png;base64,"))
        self.assertFalse(self.ws.reminders.pending())
        recent = self.ws.memory.recent(audience=self.ws.audience, session=self.ws.session("home"))
        self.assertEqual(recent[0]["user"], "看这张图。")
        self.assertNotIn("photo", str(recent))
        await self.respond(f"请帮我看这张图 {path}")
        self.assertFalse(self.calls[-1][3].images)

    async def test_forwarding_a_command_is_neither_a_reminder_nor_a_reset(self):
        await self.connect(reminders=True)
        session = self.ws.session("home")
        await self.respond("十分钟后提醒我出门", forwarded=True)
        await self.respond("!new", forwarded=True)
        self.assertIn("转发内容", self.calls[-1][2])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(session, self.ws.session("home"))
        self.assertFalse(self.ws.reminders.pending())
        self.assertFalse(self.ws.memory.recent(audience=self.ws.audience, session=session))

    async def test_unverified_control_claim_does_not_become_a_receipt(self):
        await self.connect(view=True)
        initial = self.ws.session("home")

        async def step(*_):
            return "已新开日常对话。你提到的是一条河。"

        self.step = step
        event = await self.respond("你觉得哪里好玩？")
        self.assertEqual(event["text"], "你提到的是一条河。")
        self.assertEqual(self.ws.session("home"), initial)

    async def configure_extension(self, enabled=True, **changes):
        self.options.update(changes)
        await self.runtime.receive(dict(id=1, action="extensions",
                                        extensions={"companion": dict(self.options)} if enabled else {}))

    async def test_live_change_reuses_binding_and_retires_pending_effects(self):
        await self.connect(reminders=True, view=True, screen_watch=True)
        await self.respond("我的纸船放在桌边。")
        key = self.ws.session("home")
        info = dict(audience=self.ws.audience, session=key)
        answered = await self.respond("未收到送达确认。", ack=False)
        original = self.ext
        old_thread = self.calls[-1][3]
        self.assertIn("reminder", self.transport.grants)
        await self.configure_extension(reminders=False, screen_watch=False, persona="短句，语气平和。")
        self.assertTrue(original.closed)
        self.assertNotIn("reminder", self.transport.grants)
        self.assertNotIn("screen", self.transport.grants)
        self.assertIs(self.bridge, self.runtime.bridge)
        self.assertIsNone(old_thread.tool)
        self.assertFalse(old_thread.check())
        await self.transport.received.put(self.transport.receipt(answered))
        await self.respond("今天的风大吗？")
        self.assertIn("短句，语气平和", self.calls[-1][2])
        self.assertEqual(self.calls[-1][3].session_key, key)
        recent = self.host.active[0].ws.memory.recent(**info)
        self.assertIn("放在桌边", str(recent))
        self.assertNotIn("未收到送达确认", str(recent))
        await self.configure_extension(False)
        self.assertFalse(self.host.active)
        self.assertFalse(self.transport.grants)
        await self.configure_extension(reminders=True)
        self.assertIn("reminder", self.transport.grants)
        await self.respond("我又回到了这里。")
        self.assertEqual(self.calls[-1][3].session_key, key)

    async def test_failed_extension_setting_leaves_no_stale_access_and_can_be_corrected(self):
        await self.connect(view=True, screen_watch=True)
        await self.configure_extension(workspace=str(self.home / "absent"))
        self.assertTrue(self.host.failure)
        self.assertFalse(self.transport.grants)
        self.assertFalse(self.host.active)
        self.assertFalse(self.transport.closed)
        await self.configure_extension(workspace="")
        self.assertFalse(self.host.failure)
        self.assertIn("screen", self.transport.grants)
        await self.respond("已经回来。")
        self.assertIn("已经回来。", self.calls[-1][2])

    async def test_reply_restores_only_the_confirmed_part_in_the_same_conversation(self):
        from companion_fixtures import snowflake

        await self.connect()
        first = "你说过湖上有一艘纸船。" + "🌊" * 800 + "\n"
        second = "另一艘小船靠岸了。" + "风" * 500

        async def step(*_):
            return first + second

        self.step = step
        reply = await self.respond("说个故事。", READING, ack=False)
        self.assertEqual(reply["text"], first + second)
        self.step = None
        one, two = snowflake(), snowflake()
        actual = self.transport.receipt(reply, message_id=one, message_ids=[one, two],
                                        spans=[[0, len(first)], [len(first), len(second)]])
        await self.transport.received.put(actual)
        await eventually(lambda: reply["id"] not in self.host.waiting)
        await self.respond("这句指的是什么？", READING, reply_id=two)
        prompt = self.calls[-1][2]
        self.assertNotIn("你说过湖上", prompt)
        self.assertIn("另一艘小船靠岸", prompt)
        self.assertIn("对方引用", prompt)
        await self.respond("换个话题。", DAILY, reply_id=two)
        self.assertNotIn("对方引用", self.calls[-1][2])
        await self.respond("!new", READING)
        await self.respond("还记得吗？", READING, reply_id=one)
        self.assertNotIn("对方引用", self.calls[-1][2])

    async def test_late_receipt_hidden_dialogue_and_invalid_spans_are_not_quotes(self):
        from companion_fixtures import snowflake

        await self.connect()
        reply = await self.respond("湖上有一艘纸船。", ack=False)
        one = snowflake()
        await self.transport.received.put(self.transport.receipt(reply, message_id=one, spans=[[1, 2]]))
        await eventually(lambda: reply["id"] not in self.host.waiting)
        await self.respond("那句话", reply_id=one)
        self.assertNotIn("对方引用", self.calls[-1][2])
        reply = await self.respond("一只猫。", ack=False)
        event = self.transport.receipt(reply)
        await self.transport.received.put(event)
        await eventually(lambda: reply["id"] not in self.host.waiting)
        ident = self.ws.memory.recent(audience=self.ws.audience, session=self.ws.session("home"))[-1]["id"]
        await self.respond("看这里。", reply_id=event["message_id"])
        self.assertIn("对方引用", self.calls[-1][2])
        await self.respond("撤回回忆 " + ident)
        await self.respond("看看这一句。", reply_id=event["message_id"])
        self.assertNotIn("对方引用", self.calls[-1][2])

    async def test_direct_choice_uses_channel_scope_with_relative_effort_and_custom_profile_names(self):
        await self.connect(agent=dict(name="cli", options=dict(provider="codex", effort="low",
                           models="gpt-6.3-astra\ntiny", model="tiny")),
                           discord={**DISCORD, "shared_models": True})
        def options(key):
            return self.bridge.agent_specs[key]["options"]

        answer = await self.respond("把推理强度调高一点", READING)
        self.assertIn("medium", answer["text"])
        self.assertEqual(options("home")["effort"], "low")
        self.assertEqual(options("reading")["effort"], "medium")
        await self.respond("把思考等级调成高", READING)
        self.assertEqual(options("reading")["effort"], "high")
        await self.respond("模型切换到 Astra")
        self.assertTrue(all(options(key)["model"] == "gpt-6.3-astra" for key in self.bridge.agent_specs))
        await self.respond("切换到读书频道")
        self.assertEqual(self.host.controller.selected_profile, "reading")
        await self.respond("切回日常聊天")
        self.assertEqual(self.host.controller.selected_profile, "home")
        self.assertFalse(self.calls)
        await self.respond("昨天我说过「切换到读书频道」。")
        self.assertEqual(self.host.controller.selected_profile, "home")
        self.assertEqual(len(self.calls), 1)

    async def test_technical_workspace_can_use_a_separate_account_with_no_persona_or_reading_tools(self):
        technical = self.home / "development"
        technical.mkdir()
        home = self.home / "local-agent"
        home.mkdir()
        tech_home = self.home / "technical-client"
        tech_home.mkdir()
        await self.connect(technical_workspace=str(technical), codex_home=str(home), technical_home=str(tech_home))
        for key in (DAILY, READING, TECH):
            await self.respond("继续刚才的话题。", key)
            interaction = self.calls[-1][3]
            self.assertEqual(interaction.home, tech_home if key == TECH else home)
            self.assertEqual(interaction.cwd, technical if key == TECH else self.ws.cwd)
            self.assertEqual(bool(interaction.tools), key != TECH)
            self.assertEqual("航海" in self.calls[-1][2], key != TECH)

    async def test_shared_custom_engine_remembers_only_model_and_channel_effort(self):
        from voice.discord import Discord
        config = dict(name="cli", options=dict(provider="custom", model="first", models="first\ngpt-6.3-astra",
                                               effort="low", executable="original.exe", args='["launch"]'))
        saved = {**DISCORD, "shared_models": True}
        await self.connect(agent=config, discord=saved)
        await self.respond("模型切换到 Astra")
        await self.respond("把推理强度调高一点", READING)
        for event in self.events:
            if event["event"] == "channel_settings":
                self.assertNotIn("launch", str(event))
                self.assertNotIn("original", str(event))
                saved.update(event["fields"])
        self.assertEqual(saved["panel_models"], "custom=gpt-6.3-astra")
        self.assertEqual(saved["profile_efforts"], "reading.custom=medium")
        reopened = Discord()
        reopened.configure(saved)
        for name in ("reading", "home", "tech"):
            active = self.bridge.agent_specs[name]["options"]
            self.assertEqual(active, reopened.panel.scoped(name, "custom", config["options"]))
            self.assertEqual(active["model"], "gpt-6.3-astra")
            self.assertEqual(active["effort"], "medium" if name == "reading" else "low")


    async def test_profile_quotes_update_and_conditional_background_stays_out_of_technical_chat(self):
        await self.connect(profile_topics="平时口味",
                           background='[{"terms":["帆船","sailing"],"text":"周末的社团在远湾码头集合。"}]')
        await self.respond("记住【平时口味】我更喜欢薄荷茶。")
        await self.respond("晚餐准备什么？", READING)
        self.assertIn("薄荷茶", self.calls[-1][2])
        self.assertNotIn("远湾码头", self.calls[-1][2])
        await self.respond("更正【平时口味】v1我平时更喜欢茉莉茶。")
        await self.respond("今天坐帆船吗？", READING)
        prompt = self.calls[-1][2]
        self.assertIn("远湾码头", prompt)
        self.assertIn("茉莉茶", prompt)
        self.assertNotIn("薄荷茶", prompt)
        await self.respond("坐帆船吗？", TECH)
        self.assertNotIn("远湾码头", self.calls[-1][2])
        self.assertNotIn("茉莉茶", self.calls[-1][2])
        await self.respond("撤回【平时口味】v2")
        await self.respond("今天呢？", READING)
        self.assertNotIn("茉莉茶", self.calls[-1][2])
        await self.respond("暂停自动记忆")
        await self.respond("一起驾驶帆船吧。", READING)
        self.assertNotIn("远湾码头", self.calls[-1][2])


class ChannelHistoryTests(SessionTest):
    def _load(self, kind, name):
        if kind == "agent":
            import httpx
            from voice.agents import ChatAPI

            def api(request):
                import json
                self.calls.append(json.loads(request.content)["messages"])
                answer = dict(message=dict(content="今天是晴天。<!-- tone: 开心 -->明天见。"))
                return httpx.Response(200, json={"choices": [answer]})

            class Local(ChatAPI):
                async def start(self):
                    self.client = httpx.AsyncClient(transport=httpx.MockTransport(api))

            return Local()
        return super()._load(kind, name)

    async def test_next_prompt_contains_only_the_visible_part_of_a_confirmed_reply(self):
        await self.connect(agent=dict(name="chat_api", options=dict(url="http://localhost/test", model="sample")))
        missing = await self.respond("没有回执。", ack=False)
        confirmed = await self.respond("已确认。")
        self.assertFalse([m for m in self.calls[-1] if m["role"] == "assistant"])
        self.assertNotIn("tone", confirmed["text"])
        await self.respond("下一个话题。")
        self.assertEqual([m["content"] for m in self.calls[-1] if m["role"] == "assistant"], [confirmed["text"]])
        self.assertIn(missing["id"], self.host.waiting)
        await self.respond("读书。", READING)
        self.assertFalse([m for m in self.calls[-1] if m["role"] == "assistant"])

    async def test_agent_validation_rejects_invalid_settings_without_opening_any_storage(self):
        from voice.configuration import validate, default
        from voice_companion import Companion

        fields = {f["key"]: {"type": "string", **f, "default": default(f)} for f in Companion.fields()}
        for key, unsupported, valid in (("timezone", "Not/Time", "Europe/London"),
                ("background", '[{"text":"一段说明"}]', '[{"text":"一段说明","terms":[]}]'),
                ("browser_sites", "youtube\nunsupported", "youtube\nreddit"),
                ("directory", "relative/location", str(self.home))):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    validate(fields[key], unsupported)
                self.assertEqual(validate(fields[key], valid), valid)
        self.assertFalse(list(self.home.iterdir()))
