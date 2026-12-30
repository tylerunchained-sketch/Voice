"""Persist Voice reminders and deliver due occurrences through the bound channel."""

from .clock import time_label, zone
import asyncio
import logging
import math
import re
import sqlite3
import time
import unicodedata
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime, time as wall_time, timedelta


from .channel_ids import ChannelIds
from .turn_journal import TurnJournal


LOGGER = logging.getLogger(__name__)
MAX_PENDING = 50
REMINDER_MARKERS = (
    '<!-- v2-reminder: {"action":"add","at":"YYYY-MM-DDTHH:MM","text":"Time to start."} -->\n'
    '<!-- v2-reminder: {"action":"add","in_minutes":10,"text":"Time to take a break."} -->\n'
    '<!-- v2-reminder: {"action":"cancel","id":3} -->'
)
_INTENT = re.compile(
    r"提醒|闹钟|定时|叫我|叫醒|催我|倒计时|计时器|(?:分钟|小时|秒钟?)\s*(?:后|之后)|"
    r"\b(?:remind(?:er|ers)?|alarms?|timers?|wake\s+me|in\s+\d+(?:\.\d+)?\s*(?:seconds?|minutes?|hours?))\b", re.I,
)
_WEEKDAYS = "一二三四五六日"


@dataclass(frozen=True, slots=True)
class Reminder:
    id: int
    profile_id: str
    due_at: float
    text: str
    repeat: str | None
    local_time: str | None = None

    def occurrence(self, day: date | None) -> datetime | None:
        due = datetime.fromtimestamp(self.due_at, zone())
        if day is None or due.date() == day:
            return due
        if self.repeat != "daily" or not self.local_time or day < due.date():
            return None
        instant = _local_occurrence(day, wall_time.fromisoformat(self.local_time))
        return datetime.fromtimestamp(instant, zone())

    @property
    def notice_id(self) -> str:
        return f"reminder-{self.id}-{self.due_at}"


@dataclass(frozen=True, slots=True)
class ReminderResult:
    message: str
    ok: bool = True


def _local_occurrence(day: date, local_time: wall_time) -> float:
    # Fold zero selects the first repeated hour and shifts forward through a spring gap.
    return datetime.combine(day, local_time, zone()).timestamp()


def _next_daily(local_time: str, after: float) -> float:
    day = datetime.fromtimestamp(after, zone()).date()
    at = wall_time.fromisoformat(local_time)
    due_at = _local_occurrence(day, at)
    return due_at if due_at > after else _local_occurrence(day + timedelta(days=1), at)


def _parse_due(op: dict, now: float) -> tuple[float, str]:
    if ("at" in op) == ("in_minutes" in op):
        raise ValueError("请只提供一个提醒时间")
    if "at" in op:
        try:
            at = op["at"]
            if not isinstance(at, str) or not re.match(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", at):
                raise ValueError
            when = datetime.fromisoformat(at)
            if when.tzinfo is None:
                when = when.replace(tzinfo=zone())
            due = when.timestamp()
            local = datetime.fromtimestamp(due, zone()) if when.tzinfo is not None else when
        except (ValueError, OSError, OverflowError):
            raise ValueError("时间格式有误，请提供日期和时分") from None
    else:
        minutes = op["in_minutes"]
        if type(minutes) not in (int, float) or not 0 < minutes < math.inf:
            raise ValueError("分钟数必须是有限的正数")
        if minutes > 366 * 24 * 60:
            raise ValueError("提醒时间不能超过 366 天")
        due = now + minutes * 60
        local = datetime.fromtimestamp(due, zone())
    if due < now - 60:
        raise ValueError("这个时间已经过去了")
    if due > now + 366 * 86400:
        raise ValueError("提醒时间不能超过 366 天")
    return due, local.strftime("%H:%M")


def _parse_text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("缺少到点要说的话")
    text = "".join(
        " " if char.isspace() else char
        for char in value if char.isspace() or unicodedata.category(char) not in {"Cc", "Cs"}
    )
    text = " ".join(text.split())
    if not text:
        raise ValueError("到点要说的话不能为空")
    if len(text) > 500:
        raise ValueError("到点要说的话最多 500 字")
    return text


def _display_time(timestamp: float, now: float) -> str:
    when = datetime.fromtimestamp(timestamp, zone())
    days = (when.date() - datetime.fromtimestamp(now, zone()).date()).days
    day = {0: "今天", 1: "明天"}.get(days, when.strftime("%Y-%m-%d"))
    return f"{day} {when:%H:%M}"


class NotDispatched(Exception):
    """The gateway confirmed that no write was attempted. Safe to requeue."""


class ReminderStore:
    def __init__(self, journal: TurnJournal, *, ids=ChannelIds()):
        self.ids = ids
        self._db = journal.connection
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY,
                profile_id TEXT NOT NULL,
                due_at REAL NOT NULL,
                text TEXT NOT NULL,
                repeat TEXT,
                local_time TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                attempted_at REAL,
                text_sent_at REAL,
                delivered_at REAL,
                delivered_due_at REAL,
                delivered_text TEXT,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reminder_attempts (
                reminder_id INTEGER NOT NULL, due_at REAL NOT NULL, attempted_at REAL NOT NULL,
                state TEXT NOT NULL, message_id TEXT, PRIMARY KEY(reminder_id, due_at)
            );
            CREATE INDEX IF NOT EXISTS reminders_pending ON reminders(due_at) WHERE status='pending';
            CREATE INDEX IF NOT EXISTS reminders_delivered ON reminders(delivered_at) WHERE delivered_at IS NOT NULL;
        """)

    def pending(self) -> list[Reminder]:
        return [Reminder(*row) for row in self._db.execute("""
            SELECT id, profile_id, due_at, text, repeat, local_time FROM reminders
            WHERE status='pending' ORDER BY due_at, id
        """)]

    def cancelled(self, profile_id, rid):
        return self._db.execute("SELECT 1 FROM reminders WHERE id=? AND profile_id=? AND status='cancelled'",
                                (rid, profile_id)).fetchone() is not None

    def _add(self, profile_id: str, op: dict, now: float) -> ReminderResult:
        due_at, local_time = _parse_due(op, now)
        text = _parse_text(op.get("text"))
        repeat = op.get("repeat")
        if "repeat" in op and repeat != "daily":
            raise ValueError("重复提醒只支持每天")
        minute = math.floor(due_at / 60) * 60
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            target = (minute, minute + 60, text, profile_id)
            existing = self._db.execute("""
                SELECT id, due_at, repeat FROM reminders
                WHERE status='pending' AND due_at >= ? AND due_at < ? AND text=?
                AND profile_id=? ORDER BY id LIMIT 1
            """, target).fetchone()
            if existing is not None:
                rid, due_at, existing_repeat = existing
                if repeat and not existing_repeat:
                    self._db.execute("UPDATE reminders SET repeat=?, local_time=? WHERE id=?", (repeat, local_time, rid))
                repeat = repeat or existing_repeat
            else:
                delivered = self._db.execute("""
                    SELECT delivered_due_at FROM reminders
                    WHERE delivered_due_at >= ? AND delivered_due_at < ? AND delivered_text=?
                    AND profile_id=? LIMIT 1
                """, target).fetchone()
                if delivered is not None:
                    return ReminderResult(f"提醒已送达：{_display_time(delivered[0], now)} · {text}")
                if self._db.execute("SELECT count(*) FROM reminders WHERE status='pending'").fetchone()[0] >= MAX_PENDING:
                    raise ValueError("待响提醒已满，请先取消几条")
                self._db.execute("""
                    INSERT INTO reminders (profile_id, due_at, text, repeat, local_time, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (profile_id, due_at, text, repeat, local_time if repeat else None, now))
        when = _display_time(due_at, now) + ("（每天）" if repeat else "")
        return ReminderResult(f"已设提醒：{when} · {text}")

    def _cancel(self, value: object, voice_pending: tuple[int, ...], *, profile=None) -> ReminderResult:
        if value != "all" and (type(value) is not int or not 0 < value <= 2**63 - 1):
            raise ValueError("请提供提醒的编号，或指定 all")
        # A one-shot may have already reached the channel while its speech waits for the floor.
        marks = ",".join("?" for _ in voice_pending)
        eligibility = "status='pending'"
        if marks:
            eligibility += f" OR (status='delivered' AND id IN ({marks}))"
        query = f"UPDATE reminders SET status='cancelled' WHERE ({eligibility})"
        with self._db:
            if profile is not None:
                if type(value) is not int or not self._db.execute("""
                    UPDATE reminders SET status='cancelled'
                    WHERE id=? AND profile_id=? AND status='pending' AND attempted_at IS NULL
                """, (value, profile)).rowcount:
                    raise ValueError("提醒已尝试送达或不可取消")
                return ReminderResult(f"已取消提醒：#{value}")
            if value == "all":
                count = self._db.execute(query, voice_pending).rowcount
                return ReminderResult(f"已取消提醒：共 {count} 条")
            if self._db.execute(query + " AND id=?", (*voice_pending, value)).rowcount:
                return ReminderResult(f"已取消提醒：#{value}")
        raise ValueError(f"找不到可取消的提醒 #{value}")

    def apply(self, profile_id: str, ops: list[dict], now: float, *,
              voice_pending: tuple[int, ...] = ()) -> list[ReminderResult]:
        results = []
        for op in ops:
            try:
                if op.get("_invalid_reminder_json") is True:
                    raise ValueError("提醒标记格式有误")
                if op.get("action") == "add":
                    result = self._add(profile_id, op, now)
                elif op.get("action") == "cancel":
                    result = self._cancel(op.get("id"), voice_pending,
                                          profile=profile_id if op.get("_direct") else None)
                else:
                    raise ValueError("提醒操作只支持设置或取消")
            except ValueError as exc:
                result = ReminderResult(str(exc), ok=False)
            except sqlite3.Error:
                LOGGER.exception("Could not save reminder operation")
                result = ReminderResult("保存提醒时出了点问题", ok=False)
            results.append(result)
        return results

    def first_attempt(self, reminder: Reminder, now: float) -> bool:
        with self._db:
            first = self._db.execute("""
                UPDATE reminders SET attempted_at=? WHERE id=? AND due_at=?
                AND status='pending' AND attempted_at IS NULL
            """, (now, reminder.id, reminder.due_at)).rowcount
            if first:
                self._db.execute("INSERT INTO reminder_attempts VALUES(?,?,?,'claimed',NULL)",
                                 (reminder.id, reminder.due_at, now))
            return bool(first)

    def not_dispatched(self, reminder):
        with self._db:
            args = (reminder.id, reminder.due_at)
            removed = self._db.execute(
                "DELETE FROM reminder_attempts WHERE reminder_id=? AND due_at=? AND state='claimed'", args)
            if removed.rowcount:
                self._db.execute("UPDATE reminders SET attempted_at=NULL WHERE id=? AND due_at=?", args)

    def uncertain(self, reminder: Reminder, now: float):
        """A missing acknowledgment is not proof of failure. Never replay this occurrence."""
        with self._db:
            args = (reminder.id, reminder.due_at)
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute("""SELECT attempted_at, local_time FROM reminders
                WHERE id=? AND due_at=? AND status='pending' AND attempted_at IS NOT NULL""", args).fetchone()
            if row is None:
                return
            self._db.execute("""INSERT INTO reminder_attempts VALUES(?,?,?,'uncertain',NULL)
                ON CONFLICT(reminder_id,due_at) DO UPDATE SET state='uncertain' WHERE state='claimed'""",
                             (*args, row[0]))
            if row[1]:
                due = _next_daily(row[1], max(now, reminder.due_at))
                self._db.execute("UPDATE reminders SET attempted_at=NULL,due_at=? WHERE id=? AND due_at=?", (due, *args))
            else:
                self._db.execute("UPDATE reminders SET status='uncertain' WHERE id=? AND due_at=?", args)

    def recover_abandoned(self, now: float):
        """Called only by the exclusive scheduler owner, before it starts."""
        for item in self.pending():
            self.uncertain(item, now)

    def delivered(self, reminder: Reminder, now: float, message_id: str) -> None:
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute("SELECT status, local_time FROM reminders WHERE id=? AND due_at=?",
                                   (reminder.id, reminder.due_at)).fetchone()
            if row is None:
                return
            status, local_time = row
            self._db.execute("""UPDATE reminder_attempts SET state='confirmed',message_id=?
                WHERE reminder_id=? AND due_at=? AND state='claimed'""", (message_id, reminder.id, reminder.due_at))
            due_at = reminder.due_at
            if status == "pending":
                if local_time:
                    due_at = _next_daily(local_time, max(now, due_at))
                else:
                    status = "delivered"
            self._db.execute("""
                UPDATE reminders SET status=?, due_at=?, text_sent_at=?, delivered_at=?,
                delivered_due_at=?, delivered_text=?, attempted_at=NULL WHERE id=? AND due_at=?
            """, (status, due_at, now, now, reminder.due_at, reminder.text, reminder.id, reminder.due_at))

    def voice_text(self, reminder: Reminder) -> str | None:
        row = self._db.execute("""
            SELECT text, delivered_text, due_at FROM reminders WHERE id=? AND status!='cancelled'
        """, (reminder.id,)).fetchone()
        if row is None:
            return None
        return row["text"] if row["due_at"] == reminder.due_at else row["delivered_text"]

    def context(self, transcript: str, now: float, *, profile_id: str | None = None) -> str:
        # "好，设上吧" carries no keyword, so the last few exchanges also count as intent.
        intent = _INTENT.search(transcript) or any(_INTENT.search(row[0]) for row in self._db.execute("""
            SELECT user_input || ' ' || visible_output FROM turns
            WHERE created_at >= datetime(?, 'unixepoch') AND status='completed'
            AND (? IS NULL OR profile_id=?)
            AND rowid > COALESCE((SELECT start_rowid FROM profile_epochs WHERE profile_id=?), 0)
            ORDER BY rowid DESC LIMIT 3
        """, (now - 3600, profile_id, profile_id, profile_id)))
        pending = [item for item in self.pending() if profile_id is None or item.profile_id == profile_id]
        recent = self._db.execute("""
            SELECT id, delivered_due_at, delivered_text FROM reminders
            WHERE delivered_at BETWEEN ? AND ? AND (? IS NULL OR profile_id=?)
            ORDER BY delivered_at DESC, id DESC
        """, (now - 3600, now, profile_id, profile_id)).fetchall()
        if not (intent or pending or recent):
            return ""
        local = datetime.fromtimestamp(now, zone())
        lines = [f"[Voice 提醒状态｜{time_label()} {local:%Y-%m-%d %H:%M} 星期{_WEEKDAYS[local.weekday()]}",
                 "待响提醒："]
        lines.extend(
            f"- #{item.id} {datetime.fromtimestamp(item.due_at, zone()):%Y-%m-%d %H:%M}"
            f"{'（每天）' if item.repeat else '（一次）'} · {item.text}" for item in pending
        )
        if not pending:
            lines.append("无")
        if recent:
            lines.append("最近一小时送达：")
            lines.extend(f"- #{rid} {_display_time(due, now)} · {text}" for rid, due, text in recent)
        if intent or pending:
            destination = " Discord @用户" if self.ids.discord else "绑定的文字频道发送提醒"
            lines.append(
                "Voice 现在已支持可靠提醒，以这里的状态和规则为准。需要设置或取消时，把下面格式的隐藏标记"
                "放在回复最开头，替换示例值。只有输出标记才算提交，Voice 会确认结果。"
                f"上面待响列表里的已经设好，不要重复提交；修改就先取消旧编号再重新添加。不要使用内置 schedule 工具。到点会在{destination}，在语音频道里也会等他空闲后轻声念。"
                "text 直接写到点要对他说的话。支持一次性和每天重复，每天请在 add 里加入 \"repeat\":\"daily\"。"
                "取消时用真实编号，全部取消用 \"id\":\"all\"。\n" + REMINDER_MARKERS
            )
        return "\n".join((*lines, "]"))


@dataclass(frozen=True, slots=True)
class _VoiceNotice:
    reminder: Reminder
    connection: object
    queued_at: float


class ReminderScheduler:
    def __init__(
        self, store: ReminderStore, *, send_text: Callable[[Reminder, str], Awaitable[str]],
        voice_connection: Callable[[], object | None], idle_key: Callable[[], object | None],
        speak: Callable[[str], Awaitable[object | None]], clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        voice_allowed: Callable[[str], bool] = lambda _: True,
        speech_available: Callable[[], bool] = lambda: True,
        lifecycle_changed: Callable[[], None] = lambda: None,
    ):
        self.store = store
        self.lifecycle_changed = lifecycle_changed
        self._speech_available = speech_available
        self.voice_allowed = voice_allowed
        self._send_text, self._speak = send_text, speak
        self._voice_connection, self._idle_key = voice_connection, idle_key
        self._clock, self._monotonic, self._sleep = clock, monotonic, sleep
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._sends: dict[int, asyncio.Task] = {}
        self._retry: dict[str, tuple[float, float]] = {}
        self._voice: deque[_VoiceNotice] = deque()
        self._idle_since: float | None = None
        self._last_idle_key: object | None = None

    @property
    def exit_busy(self):
        # Keep deferred speech for unmute, but always protect undelivered text.
        return bool(self._sends or (self._voice and self._speech_available()))

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    def changed(self) -> None:
        self._wake.set()

    def apply(self, profile_id: str, ops: list[dict]) -> list[ReminderResult]:
        try:
            return self.store.apply(profile_id, ops, self._clock(),
                                    voice_pending=tuple(item.reminder.id for item in self._voice))
        finally:
            self.changed()

    def context(self, transcript: str, *, profile_id: str | None = None) -> str:
        return self.store.context(transcript, self._clock(), profile_id=profile_id)

    async def close(self) -> None:
        tasks = [self._task, *self._sends.values()] if self._task is not None else []
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._task = None
        self._sends.clear()
        self._voice.clear()
        self._retry.clear()
        self._idle_since = self._last_idle_key = None

    async def _send_occurrence(self, reminder: Reminder) -> None:
        try:
            now = self._clock()
            message = reminder.text
            late = now - reminder.due_at
            if late > 120:
                when = _display_time(reminder.due_at, now)
                hours, minutes = divmod(int(late // 60), 60)
                delay = " ".join(part for part in (f"{hours} 小时" if hours else "",
                                                     f"{minutes} 分钟" if minutes else "") if part)
                message += f"（这条是{when}的，迟到了 {delay}）"
            receipt = await self._send_text(reminder, message)
            if not self.store.ids.valid(receipt):
                raise RuntimeError("Channel did not confirm the reminder")
            self.store.delivered(reminder, self._clock(), receipt)
            self._retry.pop(reminder.notice_id, None)
        except NotDispatched:
            self.store.not_dispatched(reminder)
            _, previous = self._retry.get(reminder.notice_id, (0, 2.5))
            delay = min(previous * 2, 60)
            self._retry[reminder.notice_id] = (self._monotonic() + delay, delay)
            LOGGER.warning("Reminder %d not dispatched, retry in %.0fs", reminder.id, delay)
        except (Exception, asyncio.CancelledError) as error:
            self.store.uncertain(reminder, self._clock())
            if isinstance(error, asyncio.CancelledError):
                raise
            LOGGER.warning("Reminder %d has no reliable receipt, delivery suspended", reminder.id)
        finally:
            self._sends.pop(reminder.id, None)
            self.lifecycle_changed()
            self.changed()

    async def _check_voice(self, now: float) -> None:
        connection = self._voice_connection()
        key = self._idle_key() if connection is not None else None
        if key is None or key != self._last_idle_key:
            self._idle_since = now if key is not None else None
        self._last_idle_key = key
        while self._voice:
            notice = self._voice[0]
            if (now - notice.queued_at >= 300 or notice.connection != connection
                    or not self.voice_allowed(notice.reminder.profile_id)
                    or (text := self.store.voice_text(notice.reminder)) is None):
                self._voice.popleft()
                continue
            if self._idle_since is None or now - max(self._idle_since, notice.queued_at) < 3:
                break
            try:
                spoken = await self._speak(text)
            except Exception:
                LOGGER.exception("Could not speak reminder %d", notice.reminder.id)
            else:
                if spoken is None:
                    self._idle_since = None
                    self._last_idle_key = None
                    break
            self._voice.popleft()
            self._idle_since = None
            self._last_idle_key = None
            break

    async def _tick(self) -> float:
        now, monotonic = self._clock(), self._monotonic()
        pending = self.store.pending()
        pending_ids = {item.notice_id for item in pending}
        self._retry = {rid: retry for rid, retry in self._retry.items() if rid in pending_ids}
        delay = 30.0
        for reminder in pending:
            if reminder.id in self._sends:
                continue
            retry_at, _ = self._retry.get(reminder.notice_id, (monotonic, 0))
            wait = max(reminder.due_at - now, retry_at - monotonic)
            if wait > 0:
                delay = min(delay, wait)
                continue
            if not self.store.first_attempt(reminder, now):
                continue
            self._sends[reminder.id] = asyncio.create_task(self._send_occurrence(reminder))
            self.lifecycle_changed()
            if (reminder.notice_id not in self._retry
                    and self.voice_allowed(reminder.profile_id) and now - reminder.due_at <= 600
                    and (connection := self._voice_connection()) is not None):
                self._voice.append(_VoiceNotice(reminder, connection, monotonic))
        queued = bool(self._voice)
        await self._check_voice(monotonic)
        if queued and not self._voice:
            self.lifecycle_changed()
        return min(delay, 0.25) if self._voice else delay

    async def _run(self) -> None:
        while True:
            self._wake.clear()
            try:
                delay = await self._tick()
            except Exception:
                LOGGER.exception("Reminder scheduler could not check due reminders")
                delay = 5.0
            timer = asyncio.ensure_future(self._sleep(delay))
            changed = asyncio.create_task(self._wake.wait())
            try:
                await asyncio.wait((timer, changed), return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in (timer, changed):
                    task.cancel()
                await asyncio.gather(timer, changed, return_exceptions=True)
