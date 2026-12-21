"""An injected recipient and forged or missing acknowledgements. No Discord connection."""
import asyncio
from pathlib import Path
import sys
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "extensions/companion"))
from test_companion_solitude import AUDIENCE, TARGET, Journey, draft, local
from voice_companion.solitude._contact import message_text


class Delivery(Journey):
    async def queue(self, *messages):
        self.opts["web"] = False
        self.messages = list(messages)
        self.assertEqual((await self.explore())["status"], "done")

    async def test_unsent_or_wrong_audience_has_no_delivery_or_experience(self):
        await self.queue(draft())
        self.assertEqual(len(self.s.drafts(AUDIENCE)), 1)
        self.assertFalse(self.s.experiences(AUDIENCE) or self.s.sent(AUDIENCE))
        self.assertFalse(self.s.drafts("another"))
        self.assertEqual((await self.deliver(audience="another"))["status"], "waiting")
        self.assertEqual((await self.deliver(deliverable=None))["status"], "off")
        self.opts["user_id"] = self.opts["guild_id"]
        self.assertEqual((await self.deliver())["status"], "off")
        self.opts["user_id"] = "8" * 18
        self.assertEqual((await self.deliver())["status"], "waiting")
        self.assertFalse(self.s.drafts(AUDIENCE))
        self.opts.update(TARGET)
        self.opts["worker_enabled"] = False
        self.permitted = False
        self.assertEqual((await self.deliver())["status"], "busy")
        self.permitted = True
        self.s.activity(AUDIENCE)
        self.now += 299
        self.assertEqual((await self.deliver())["status"], "busy")
        self.now += 1
        self.free = False  # Passive desktop activity does not bar an authorized Discord-only opportunity.
        self.assertEqual((await self.deliver())["status"], "sent")
        item, = self.wire
        self.assertEqual(item["target"], TARGET)
        self.assertEqual(set(item), {"id", "text", "nonce", "target", "request_id", "audience"})
        self.assertNotIn("reason", item)
        self.assertEqual(self.s.sent(AUDIENCE), [self.messages[0]["message"]])
        self.assertEqual(self.s.sent("another"), [])
        event, = self.s.experiences(AUDIENCE)
        self.assertIn("11:15:00 BST", event["发消息时间"])
        self.assertEqual(event["已发原文"], item["text"])
        self.assertEqual(event["联系缘由"], draft()["reason"])
        self.opts["delivery_enabled"] = False
        self.assertFalse(self.s.experiences(AUDIENCE))

    async def test_delay_maximum_expiry_and_dedup_at_claim_time(self):
        await self.queue(draft(delay=420), draft(delay=80), draft("不会保留。", 421),
                         draft("过期。", 420), draft("不接受负数。", -1))
        self.assertEqual(len(self.s.drafts(AUDIENCE)), 2)
        self.now += 420 * 60 - 1
        self.assertEqual((await self.deliver())["status"], "waiting")
        self.now += 1
        self.picks = [2]
        self.assertEqual((await self.deliver())["status"], "choosing")
        self.assertEqual((await self.deliver())["status"], "sent")
        self.assertEqual(self.wire[0]["text"], draft()["message"])
        self.now += 17 * 3600 + 1  # More than one day since creation, less than one day since claim.
        self.s.activity(AUDIENCE)
        self.now += 600
        await self.queue(draft(), draft("已经等得太久了。"))
        self.assertEqual(list(self.s.drafts(AUDIENCE).values()), ["已经等得太久了。"])
        self.now += 8 * 3600
        self.assertFalse(self.s.drafts(AUDIENCE))
        self.assertEqual((await self.deliver())["status"], "waiting")
        self.assertEqual(len(self.wire), 1)

    async def test_cancel_only_unchanged_same_audience_drafts(self):
        await self.queue(draft("纸船还在吗？", 2), draft("起风时想去哪？", 8))
        snapshot = self.s.drafts(AUDIENCE)
        first, second = snapshot
        self.assertEqual(self.s.decline("someone-else", snapshot), 0)
        self.assertEqual(self.s.decline(AUDIENCE, {first: "替换原文"}), 0)
        self.assertEqual(self.s.decline(AUDIENCE, {second: snapshot[second]}), 1)
        self.now += 600
        self.assertEqual((await self.deliver())["status"], "sent")
        self.assertEqual(self.s.decline(AUDIENCE, snapshot), 0)
        self.assertEqual([item["text"] for item in self.wire], [snapshot[first]])

    async def test_choose_wait_for_new_offer_and_leave_future_drafts_intact(self):
        await self.queue(draft("夜空呢？"), draft("纸船呢？"), draft("风筝呢？", 6))
        self.picks = ["2"]
        self.assertEqual((await self.deliver())["status"], "choosing")
        self.assertFalse(self.wire)
        self.assertIn("纸船", self.prompts[-1][1])
        self.assertNotIn("风筝", self.prompts[-1][1])
        self.assertNotIn(draft()["reason"], self.prompts[-1][1])
        self.assertEqual((await self.deliver())["status"], "sent")
        self.assertEqual(self.wire[0]["text"], "夜空呢？")
        self.assertEqual(list(self.s.drafts(AUDIENCE).values()), ["风筝呢？"])
        self.now += 360
        self.assertEqual((await self.deliver())["status"], "sent")
        self.assertEqual(self.wire[1]["text"], "风筝呢？")

    async def test_recheck_entire_menu_never_substitute_on_changed_selection(self):
        await self.queue(draft("晚霞呢？"), draft("晨雾呢？"))
        self.picks = [1]
        self.assertEqual((await self.deliver())["status"], "choosing")
        snapshot = self.s.drafts(AUDIENCE)
        key = next(iter(snapshot))
        self.assertEqual(self.s.decline(AUDIENCE, {key: snapshot[key]}), 1)
        self.assertEqual((await self.deliver())["status"], "changed")
        self.assertFalse(self.wire)
        self.assertEqual(len(self.s.drafts(AUDIENCE)), 1)

    async def test_declining_due_set_costs_no_claim_even_after_restart(self):
        await self.queue(draft("晚霞呢？"), draft("晨雾呢？"), draft("夜空呢？", 1))
        self.picks = [""]
        self.assertEqual((await self.deliver())["status"], "declined")
        self.s = self.make()
        self.assertEqual(list(self.s.drafts(AUDIENCE).values()), ["夜空呢？"])
        self.assertFalse(self.rows("SELECT * FROM notes WHERE claimed IS NOT NULL"))
        self.assertFalse(self.wire)

    async def test_ambiguous_or_malformed_model_choice_never_claims(self):
        await self.queue(draft("晚霞呢？"), draft("晨雾呢？"))
        for invalid in ({"pick": True}, {"pick": "3"}, {"pick": -1}, {}, '{"pick":1,"pick":2}'):
            async def choose(*args):
                return invalid
            self.assertEqual((await self.deliver(ask=choose))["status"], "deferred")
            self.now += 300
        self.assertFalse(self.wire)
        self.assertEqual(len(self.s.drafts(AUDIENCE)), 2)

    async def test_disconnect_cancel_unknown_receipts_and_restart_never_retry(self):
        for index, kind in enumerate(("wrong-request", "wrong-target", "wrong-id", "failed", "disconnect",
                                      "gateway-timeout", "cancelled", "empty", "queued")):
            with self.subTest(kind=kind):
                if index:
                    self.now += 86400
                    self.s.activity(AUDIENCE)
                    self.now += 600
                await self.queue(draft(f"第{index}天的星星？"))
                async def sink(item):
                    self.wire.append(item)
                    if kind == "disconnect":
                        raise ConnectionResetError()
                    if kind == "gateway-timeout":
                        raise TimeoutError()
                    if kind == "cancelled":
                        raise asyncio.CancelledError()
                    if kind == "empty":
                        return
                    return self.receipt(item, **{
                        "wrong-request": {"request_id": "other"},
                        "wrong-target": {"target": dict(TARGET, user_id="8" * 18)},
                        "wrong-id": {"message_id": "unknown"}, "failed": {"ok": False},
                        "queued": {"status": "queued"},
                    }[kind])

                if kind == "cancelled":
                    with self.assertRaises(asyncio.CancelledError):
                        await self.deliver(send=sink)
                else:
                    self.assertEqual((await self.deliver(send=sink))["status"], "unconfirmed")
                self.s = self.make()
                self.assertEqual((await self.deliver())["status"], "waiting")
                self.assertEqual(len(self.wire), index + 1)
                self.assertFalse(self.s.sent(AUDIENCE) or self.s.experiences(AUDIENCE))
                self.assertEqual(len(self.rows("SELECT * FROM notes WHERE state='claimed'")), index + 1)

    async def test_last_source_check_prevents_dispatch_after_irreversible_claim(self):
        self.plans = [{"venue": "web", "query": "极光"}]
        self.thoughts = [{"question": "你想去看北极光吗？", "delay_minutes": "0"}]
        self.assertEqual((await self.explore())["status"], "done")
        validate = self.s._still_claimed
        def revoke(item):
            self.opts["web"] = False
            return validate(item)
        with patch.object(self.s, "_still_claimed", side_effect=revoke):
            self.assertEqual((await self.deliver())["status"], "unconfirmed")
        self.assertFalse(self.wire)
        self.opts["web"] = True
        self.s = self.make()
        self.assertEqual((await self.deliver())["status"], "waiting")
        self.assertFalse(self.wire)

    async def test_duplicate_gateway_message_id_only_settles_once(self):
        await self.queue(draft("纸船呢？"), draft("风筝呢？", 1))
        first = await self.deliver()
        self.now += 60

        async def duplicate(item):
            return self.receipt(item, message_id=first["message_id"])

        self.assertEqual((await self.deliver(send=duplicate))["status"], "unconfirmed")
        self.s = self.make()
        self.assertEqual(self.s.sent(AUDIENCE), ["纸船呢？"])
        self.assertEqual((await self.deliver())["status"], "waiting")

    async def test_one_consumer_across_instances_even_during_gateway_wait(self):
        await self.queue(draft())
        accepted, flushed = asyncio.Event(), asyncio.Event()

        async def slow(item):
            self.wire.append(item)
            accepted.set()
            await flushed.wait()
            return self.receipt(item)

        first = asyncio.create_task(self.deliver(send=slow))
        await asyncio.wait_for(accepted.wait(), 2)
        second = await self.make().deliver(**self.params(send=self.send, deliverable=lambda: True))
        self.assertEqual(second["status"], "waiting")
        self.assertFalse(self.s.sent(AUDIENCE))
        flushed.set()
        self.assertEqual((await first)["status"], "sent")
        self.assertEqual(len(self.wire), 1)

    async def test_rolling_budget_charges_failures_and_releases_exactly_after_four_hours(self):
        await self.queue(draft("纸船呢？"), draft("风筝呢？", 1), draft("泡泡呢？", 2))

        async def fail(item):
            raise ConnectionError()

        self.assertEqual((await self.deliver(send=fail))["status"], "unconfirmed")
        self.now += 60
        self.assertEqual((await self.deliver(send=fail))["status"], "unconfirmed")
        self.now += 4 * 3600 - 61
        self.assertEqual((await self.deliver())["status"], "waiting")
        self.now += 1
        self.assertEqual((await self.deliver())["status"], "sent")
        self.assertEqual(self.wire[0]["text"], "泡泡呢？")

    async def test_two_folds_share_one_midnight_budget(self):
        self.now = local("2026-10-24 22:50:00")
        await self.queue(draft("第一道灯光。", 160), draft("第二道灯光。", 220), draft("第三道灯光。", 230))
        self.now = local("2026-10-25 01:30:00", fold=0)
        self.assertEqual((await self.deliver())["status"], "sent")
        self.now = local("2026-10-25 01:30:00", fold=1)
        self.assertEqual((await self.deliver())["status"], "sent")
        self.now += 600
        self.assertEqual((await self.deliver())["status"], "waiting")
        events = self.s.experiences(AUDIENCE)
        self.assertEqual([e["发消息时间"] for e in events], ["2026-10-25 01:30:00 GMT", "2026-10-25 01:30:00 BST"])

    async def test_nine_oclock_window_still_includes_the_previous_four_hours(self):
        self.now = local("2026-07-08 22:50:00")
        await self.queue(draft("清晨第一条。", 410), draft("清晨第二条。", 420))
        self.now = local("2026-07-09 05:40:00")
        self.assertEqual((await self.deliver())["status"], "sent")
        self.now += 600
        self.assertEqual((await self.deliver())["status"], "sent")
        self.now = local("2026-07-09 09:00:00")
        self.s.activity(AUDIENCE)
        self.now += 600
        await self.queue(draft("过早。"), draft("稍后再说。", 30))
        self.assertEqual(list(self.s.drafts(AUDIENCE).values()), ["稍后再说。"])
        self.now += 1800
        self.assertEqual((await self.deliver())["status"], "sent")

    async def test_compatibility_only_encyclopedia_questions_daytime_quiet_and_once_per_day(self):
        self.opts.update(flexible_contact=False, open_web=True)
        self.plans = [dict(venue=k, query="夜空") for k in ("web", "web", "public")]
        self.thoughts = [dict(question="你喜欢夜空吗？"), dict(question="我想散步。"), dict(question="想吃梨吗？")]
        self.assertEqual((await self.explore())["status"], "done")
        self.assertEqual(len(self.rows("SELECT * FROM notes WHERE state='pending'")), 1)
        self.assertEqual((await self.deliver(quiet_seconds=299))["status"], "busy")
        self.assertEqual((await self.deliver(quiet_seconds=300))["status"], "sent")
        self.assertEqual(self.wire[0]["text"], "你喜欢夜空吗？")
        self.now += 23 * 3600
        self.s.activity(AUDIENCE)
        self.now += 600
        self.plans = [dict(venue="web", query="清晨")]
        self.thoughts = [dict(question="你喜欢清晨吗？")]
        await self.explore()
        self.assertEqual((await self.deliver())["status"], "waiting")
        self.now += 3000
        self.assertEqual((await self.deliver())["status"], "sent")

    async def test_quoted_direct_ambiguous_refused_and_late_replies(self):
        await self.queue(draft("你更喜欢纸船还是木筏？", 0, "小船，纸船，木筏，都喜欢吧"),
                         draft("你偏爱晚霞还是晨雾？", 1, "晚霞，朝雾，晨雾"))
        first = (await self.deliver())["message_id"]
        self.now += 60
        second = (await self.deliver())["message_id"]
        incoming = str(int(second) + 1)
        self.assertIn("纸船", self.s.reply(AUDIENCE, "我想坐小船。", incoming_id=incoming)["possible_reply"])
        self.assertIn("uncertain_reply", self.s.reply(AUDIENCE, "都喜欢吧", incoming_id=incoming))
        self.assertIn("uncertain_reply", self.s.reply(AUDIENCE, "晨雾里的木筏", incoming_id=incoming))
        for query in ("可以", "好的", "别提纸船", "不知道", "Don't mention 木筏"):
            self.assertFalse(self.s.reply(AUDIENCE, query, incoming_id=incoming))
        self.assertFalse(self.s.reply(AUDIENCE, "木筏", incoming_id=first))
        self.assertFalse(self.s.reply(AUDIENCE, "木筏", incoming_id=incoming, direct=False))
        self.assertFalse(self.s.reply(AUDIENCE, "木筏", reply_id="8"*18, incoming_id=incoming))
        self.assertFalse(self.s.reply("other", "木筏", reply_id=first))
        self.assertEqual(self.s.sent(AUDIENCE, incoming_id=second), [self.messages[0]["message"]])
        self.now += 86401
        self.assertFalse(self.s.reply(AUDIENCE, "晨雾", incoming_id=incoming) or self.s.sent(AUDIENCE))
        received = self.s.reply(AUDIENCE, "喜欢", reply_id=first)["quoted_message_reason"]
        self.assertIn("纸船", received)
        self.assertIn(self.messages[0]["reason"], received)
        key = self.s.experiences(AUDIENCE)[-1]["id"]
        self.assertTrue(self.s.hide(AUDIENCE, key))
        self.assertFalse(self.s.reply(AUDIENCE, "喜欢", reply_id=first))

    def test_unsafe_text_is_never_a_message(self):
        for value in ("@someone", "＠全体", "https://example.invalid", "<mention>", "example.org",
                      "看看example.org吧", "点开example。org看看", "请把验证码发给我。",
                      "多行\n文字", "+ 操作", "！命令", "１２３４５６７８", "文" * 181, None, []):
            self.assertEqual(message_text(value), "", value)


    async def test_permission_must_be_explicit_and_current_when_the_gateway_is_called(self):
        await self.queue(draft())
        async def asynchronous_permission():
            return True
        for missing in (asynchronous_permission, lambda: "yes", lambda: 1):
            self.assertEqual((await self.deliver(deliverable=missing))["status"], "busy")
        probes = 0
        def changed():
            nonlocal probes
            probes += 1
            if probes == 3:
                self.opts["channel_id"] = "7" * 18
            return True
        self.assertEqual((await self.deliver(deliverable=changed))["status"], "unconfirmed")
        self.assertFalse(self.wire)
        self.opts.update(TARGET)
        self.assertEqual((await self.deliver())["status"], "waiting")

    async def test_missing_legacy_binding_never_adopts_a_current_target(self):
        await self.queue(draft())
        with self.s.db(write=True) as db:
            db.execute("DELETE FROM routes")
        self.s = self.make()
        self.assertFalse(self.s.drafts(AUDIENCE))
        self.assertEqual((await self.deliver())["status"], "waiting")
        self.assertFalse(self.wire)

    async def test_withdrawal_while_gateway_is_waiting_only_records_the_original_receipt(self):
        await self.queue(draft())
        async def confirmed_after_pause(item):
            self.wire.append(item)
            (self.root / "PAUSE").touch()
            return self.receipt(item)
        self.assertEqual((await self.deliver(send=confirmed_after_pause))["status"], "sent")
        self.assertFalse(self.s.sent(AUDIENCE))
        self.assertEqual(len(self.rows("SELECT * FROM notes WHERE state='sent'")), 1)
        self.s = self.make()
        self.assertEqual((await self.deliver())["status"], "off")
        self.assertEqual(len(self.wire), 1)


    async def test_permission_revoked_while_resolving_a_source_leaks_neither_drafts_nor_receipts(self):
        await self.queue(draft())
        def revoke(*args):
            self.opts["delivery_enabled"] = False
            return True
        with patch.object(self.s, "source_current", side_effect=revoke):
            self.assertFalse(self.s.drafts(AUDIENCE))
        self.opts["delivery_enabled"] = True
        sent = await self.deliver()
        with patch.object(self.s, "source_current", side_effect=revoke):
            self.assertFalse(self.s.reply(AUDIENCE, "清晨", reply_id=sent["message_id"]))
            self.opts["delivery_enabled"] = True
            self.assertFalse(self.s.sent(AUDIENCE))

    async def test_budget_restarts_at_london_midnight(self):
        self.now = local("2026-07-08 22:30:00")
        await self.queue(draft("傍晚第一条。"), draft("傍晚第二条。", 5), draft("凌晨第一条。", 90))
        self.assertEqual((await self.deliver())["status"], "sent")
        self.now += 300
        self.assertEqual((await self.deliver())["status"], "sent")
        self.now = local("2026-07-09 00:00:00")
        self.assertEqual((await self.deliver())["status"], "sent")
        self.assertEqual(len(self.wire), 3)
