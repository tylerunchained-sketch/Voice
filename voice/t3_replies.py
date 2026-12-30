"""Read new T3 replies from the local activity feed or selected projects' CLI listings."""

import logging
import os
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

from .t3_activity import FINAL_TTL_S, PROJECTION_WAIT_S
from .t3_integration import CLI


LOGGER = logging.getLogger(__name__)

IN_PROGRESS = frozenset({"pending", "preparing", "queued", "starting", "running"})
LIST_INTERVAL_S = 30.0        # own listing for enabled projects the monitors do not cover
NARRATED_POLL_S = 3.0         # running thread, process narration on
QUIET_POLL_S = 15.0           # running thread, finals only (listings usually report completion sooner)
NARRATION_TTL_S = 30.0        # stale process narration is pointless
MAX_PENDING = 6
MAX_AUTO_PENDING = 64
MAX_AUTO_RECHECK = 4
MAX_NARRATIONS_PER_POLL = 2
MAX_FAILURES = 3
SHOW_MESSAGES = 20
MAX_FINISHED = 512


def project_key(path):
    return os.path.normcase(os.path.normpath(path))


def waiting(status):
    return "wait" in status


def speakable(status):
    return status == "completed" or waiting(status)


@dataclass
class _Run:
    project: str
    key: str
    thread_id: str
    run_id: str
    skip_existing: bool = False
    seen: set[str] = field(default_factory=set)
    spoken: set[str] = field(default_factory=set)
    spoken_messages: dict[str, str] = field(default_factory=dict)
    candidate: str = ""
    last_waiting: str = ""
    failures: int = 0
    next_poll: float = 0.0
    final_deadline: float = 0.0


@dataclass
class _Speech:
    run: _Run
    text: str
    final: bool
    created: float
    message_id: str = ""
    prompt: bool = False

    def still_current(self, reply):
        if self.run.run_id != reply.run_id:
            return True
        if self.final and self.message_id:
            expected = "waiting" if self.prompt else "completed"
            return (reply.status == expected and not reply.commentary
                    and reply.message_ids == (self.message_id,))
        if self.final:
            return self.text == reply.texts[-1]
        if self.message_id:
            return (self.message_id, self.text) in zip(reply.message_ids, reply.texts)
        return self.text in reply.texts


class T3ReplyWatcher:
    def __init__(self, projects, *, narrate, speak, ready,
                 launcher=None, cli_factory=CLI, clock=time.monotonic, tick=1.0, include_project=False,
                 activity=None, report=None, generation=0):
        self._projects = projects
        self._activity = activity
        self._report = report
        self._offline = False
        self._narrate = narrate
        self._speak = speak
        self._include_project = include_project
        self._ready = ready
        self._launcher = launcher
        self._cli_factory = cli_factory
        self._clock = clock
        self._tick_s = tick
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._wake = threading.Event()
        self._baselined = set()
        self._known = {}
        self._runs = {}
        self._finished = OrderedDict()
        self._listed = {}
        self._pending = deque()
        self._offering = False
        self._generation = generation
        self._activity_epoch = getattr(activity, "epoch", 0)
        self._thread = threading.Thread(target=self._loop, name="Voice T3 replies", daemon=True)

    def start(self):
        self._thread.start()

    def close(self):
        self._cancel.set()
        self._wake.set()
        if self._thread.is_alive():
            self._thread.join(timeout=3)

    def clear_pending(self):
        with self._lock:
            self._generation += 1
            self._pending.clear()

    def blocks_exit(self, *, voice_enabled: bool) -> bool:
        # A muted backlog can resume later. It is not an active delivery.
        with self._lock:
            return self._offering or (voice_enabled and bool(self._pending))

    def refresh(self):
        """A direct message just started or steered a turn in a selected project."""
        with self._lock:
            self._listed.clear()
            for run in self._runs.values():
                run.next_poll = 0.0
        self._wake.set()

    def observe(self, project, threads):
        """Feed a thread listing (from Voice's monitors or our own poll)."""
        if self._activity is not None or not project or threads is None:
            return
        key = project_key(project)
        if key not in self._enabled():
            return
        with self._lock:
            self._ingest(key, project, threads)
        self._wake.set()

    # -- state ---------------------------------------------------------------------------------------

    def _enabled(self):
        enabled = {}
        for path in self._projects() or ():
            if isinstance(path, str) and path:
                enabled.setdefault(project_key(path), path)
        return enabled

    def _finish(self, run_id):
        self._finished[run_id] = None
        self._finished.move_to_end(run_id)
        while len(self._finished) > MAX_FINISHED:
            self._finished.popitem(last=False)

    def _ingest(self, key, project, threads):
        now = self._clock()
        first = key not in self._baselined
        self._baselined.add(key)
        self._listed[key] = now
        for thread in threads:
            run_id = thread.latest_run_id
            # Delegated or agent-created threads are background work, not the user's conversation.
            if not run_id or thread.parent_id or thread.created_by == "agent":
                continue
            state = (key, run_id, thread.status)
            previous = self._known.get(thread.id)
            self._known[thread.id] = state
            if first:
                if thread.status in IN_PROGRESS or waiting(thread.status):
                    self._runs[thread.id] = _Run(project, key, thread.id, run_id,
                                                 skip_existing=True)
                else:
                    self._finish(run_id)
                continue
            if previous == state:
                continue
            tracked = self._runs.get(thread.id)
            if tracked is not None:
                tracked.failures = 0
                tracked.next_poll = 0.0  # the poll settles a superseded run before following the new one
            elif run_id in self._finished:
                continue
            elif thread.status in IN_PROGRESS or speakable(thread.status):
                self._runs[thread.id] = _Run(project, key, thread.id, run_id)
            else:
                self._finish(run_id)  # interrupted, failed or rolled back: nothing to read

    def _forget(self, keys):
        self._baselined &= keys
        self._listed = {key: value for key, value in self._listed.items() if key in keys}
        self._known = {tid: state for tid, state in self._known.items() if state[0] in keys}
        self._runs = {tid: run for tid, run in self._runs.items() if run.key in keys}
        self._pending = deque(item for item in self._pending if item.run.key in keys)

    # -- speech queue --------------------------------------------------------------------------------

    def _queue(self, run, text, final, message_id="", *, prompt=False):
        # Automatic finals and questions are references. Resolve the body
        # from the latest verified snapshot only when it is their turn.
        body = "" if final and message_id else text
        self._pending.append(_Speech(run, body, final, self._clock(), message_id, prompt))
        limit = MAX_PENDING if self._activity is None else MAX_AUTO_PENDING
        excess_narration = not final and sum(not item.final for item in self._pending) > MAX_PENDING
        if len(self._pending) > limit or excess_narration:
            narration = next((item for item in self._pending if not item.final), None)
            self._pending.remove(narration if narration is not None else self._pending[0])

    def _drain(self, *, allow_playback=True, verified=None):
        with self._lock:
            now = self._clock()
            narrate = self._narrate()
            self._pending = deque(
                item for item in self._pending
                if (item.final or narrate) and now - item.created < (FINAL_TTL_S if item.final else NARRATION_TTL_S)
            )
            if not self._pending or not allow_playback:
                return
        if not self._ready():
            return
        with self._lock:
            if not self._pending:
                return
            # The previous head may have expired or been withdrawn. Do
            # not substitute an unchecked successor from the backlog.
            head = self._pending[0]
            reply = verified.get(head.run.run_id) if verified is not None else None
            if reply is None and (verified is not None or not head.text):
                return
            generation = self._generation
            item = self._pending.popleft()
            text = item.text or reply.texts[-1]
            self._offering = True
        try:
            # Pending, expired or evicted narration was never heard. Deduplicate only
            # against the baseline and text actually accepted by desktop playback.
            if item.prompt:
                # Two questions can have identical wording. Only subtract
                # narration already accepted for this particular message.
                prefix = item.run.spoken_messages.get(item.message_id, "")
                part = text.removeprefix(prefix).strip()
            else:
                part = self._unspoken(item.run, text)
            if not part:
                return
            if self._cancel.is_set() or (self._activity is None and item.run.key not in self._enabled()):
                return
            if self._include_project:
                # The GUI must validate the generation at dequeue, even if
                # stop or a watcher replacement precedes the actual offer.
                result = self._speak(part, item.final, item.run.key, generation)
            else:
                result = self._speak(part, item.final)
            if isinstance(result, dict) and result.get("status") == "queued":
                item.run.spoken.add(text)
                if item.message_id:
                    item.run.spoken_messages[item.message_id] = text
            elif isinstance(result, dict) and result.get("status") == "busy":
                with self._lock:
                    if generation == self._generation and not self._cancel.is_set():
                        self._pending.appendleft(item)
            LOGGER.debug("T3 reply offered for playback")
        except Exception:
            LOGGER.warning("T3 reply speech failed")
        finally:
            with self._lock:
                self._offering = False

    # -- polling ---------------------------------------------------------------------------------------

    def _loop(self):
        while not self._cancel.is_set():
            try:
                self._tick()
            except Exception:
                LOGGER.warning("T3 reply watcher tick failed")
            with self._lock:
                busy = bool(self._pending)
            self._wake.wait(0.5 if busy else self._tick_s)
            self._wake.clear()

    def _tick(self):
        if self._cancel.is_set():
            return
        if self._activity is not None:
            self._follow()
            return
        enabled = self._enabled()
        with self._lock:
            generation = self._generation
            self._forget(set(enabled))
        now = self._clock()
        with self._lock:
            stale = [(key, path) for key, path in enabled.items()
                     if now - self._listed.get(key, float("-inf")) >= LIST_INTERVAL_S]
        for key, path in stale:
            if self._cancel.is_set():
                return
            try:
                threads = tuple(self._cli().list(path))
            except (OSError, RuntimeError) as exc:
                LOGGER.debug("T3 reply listing failed (%s)", type(exc).__name__)
                with self._lock:
                    self._listed[key] = self._clock()
                continue
            self.observe(path, threads)
        narrate = bool(self._narrate())
        with self._lock:
            now = self._clock()
            due = [run for run in self._runs.values() if run.next_poll <= now]
        for run in due:
            if self._cancel.is_set():
                return
            self._poll(run, narrate)
        with self._lock:
            if generation != self._generation:
                self._pending.clear()
        self._drain()

    def _follow(self):
        # Follow run IDs independently. Two turns may finish in one poll, even
        # before a new project's first thread could have appeared in a listing.
        with self._lock:
            now = self._clock()
            generation = self._generation
            due = sorted((r for r in self._runs.values() if r.next_poll <= now), key=lambda r: r.next_poll)
            recheck = [(r.thread_id, r.run_id) for r in due[:MAX_AUTO_RECHECK]]
            ready = self._ready()
            if self._pending and ready:
                head = self._pending[0].run
                recheck.append((head.thread_id, head.run_id))
        try:
            replies = self._activity.read(recheck, SHOW_MESSAGES)
        except RuntimeError:
            if not self._offline and self._report:
                self._report(True)
            self._offline = True
            self._drain(allow_playback=False)
            return
        if self._offline and self._report:
            self._report(False)
        self._offline = False
        with self._lock:
            if self._cancel.is_set():
                return
            epoch = getattr(self._activity, "epoch", 0)
            if epoch != self._activity_epoch:
                self._activity_epoch = epoch
                self._runs.clear()
                self._finished.clear()
                self._pending.clear()
            for reply in replies:
                self._update_reply(reply)
            if generation != self._generation:
                # Stop was pressed while the snapshot was in flight. Keep the
                # cursor and deduplication state, discard the pending audio.
                self._pending.clear()
        self._drain(allow_playback=ready, verified={reply.run_id: reply for reply in replies if reply.texts})

    def _update_reply(self, reply):
        rid, status, texts = reply.run_id, reply.status, reply.texts
        if (status not in IN_PROGRESS and not speakable(status)) or not texts:
            if reply.incomplete:
                for item in self._pending:
                    if item.run.run_id == rid and item.prompt:
                        item.run.last_waiting = ""
            self._pending = deque(item for item in self._pending if item.run.run_id != rid)
            if reply.incomplete and rid in self._runs:
                # Keep an accepted prefix while the activity feed retries.
                # It will return either the full reply or an expiry.
                self._runs[rid].next_poll = float("inf")
            else:
                self._runs.pop(rid, None)
            return
        # A queued reply might have been withdrawn while the desktop was
        # busy. Never fall back to reading an earlier process update as final.
        self._pending = deque(item for item in self._pending if item.still_current(reply))
        if rid in self._finished:
            return
        run = self._runs.setdefault(rid, _Run("", "", reply.thread_id, rid))
        if status in IN_PROGRESS:
            narrate = self._narrate()
            if narrate:
                self._narrate_settled(run, texts, reply.message_ids)
            run.next_poll = self._clock() + (NARRATED_POLL_S if narrate else QUIET_POLL_S)
        elif waiting(status):
            mid = reply.message_ids[-1] if reply.message_ids else ""
            if reply.commentary:
                if self._narrate() and texts[-1] not in run.seen:
                    run.seen.add(texts[-1])
                    self._queue(run, texts[-1], final=False, message_id=mid)
            elif (mid or texts[-1]) != run.last_waiting:
                self._final(run, texts, message_id=mid, prompt=True)
                run.last_waiting = mid or texts[-1]
            run.next_poll = self._clock() + QUIET_POLL_S
        else:
            self._final(run, texts if not reply.commentary else (),
                        message_id=reply.message_ids[-1] if reply.message_ids else "")
            self._runs.pop(rid)
            # A queued final only needs accepted prefixes for deduplication.
            run.candidate = ""
            run.seen.clear()
            run.spoken_messages.clear()
            if not reply.commentary:
                self._finish(rid)

    def _cli(self):
        return self._cli_factory(self._launcher, self._cancel)

    def _poll(self, run, narrate):
        try:
            shown = self._cli().show(run.project, run.thread_id, SHOW_MESSAGES)
            if any(shown["thread"].get(k) not in (None, "", run.thread_id) for k in ("id", "threadId")):
                raise RuntimeError("T3 Code 返回了其他对话。")
        except (OSError, RuntimeError) as exc:
            with self._lock:
                run.failures += 1
                if run.failures >= MAX_FAILURES:
                    LOGGER.warning("Paused polling a T3 thread (%s)", type(exc).__name__)
                    # Preserve spoken prefixes while a live run waits for a new listing state.
                    self._pending = deque(item for item in self._pending if item.run is not run)
                    known = self._known.get(run.thread_id)
                    if known and (known[2] in IN_PROGRESS or waiting(known[2])):
                        run.next_poll = float("inf")
                    elif self._runs.get(run.thread_id) is run:
                        del self._runs[run.thread_id]
                else:
                    run.next_poll = self._clock() + NARRATED_POLL_S
            return
        thread = shown["thread"]
        status = str(thread.get("status") or "")
        latest = str(thread.get("latestRunId") or run.run_id)
        messages = [message for message in shown["messages"]
                    if isinstance(message, dict) and message.get("role") == "assistant"
                    and message.get("threadId") in (None, "", run.thread_id)
                    and message.get("runId") == run.run_id]
        texts = [m["text"] for m in messages if isinstance(m.get("text"), str) and m["text"].strip()]
        last = messages[-1] if messages else {}
        incomplete = (not texts or last.get("text") != texts[-1] or last.get("streaming")
                      or last.get("status") not in (None, "", "completed")
                      or last.get("phase") in ("commentary", "partial_answer"))
        with self._lock:
            if self._runs.get(run.thread_id) is not run:
                return
            run.failures = 0
            if run.skip_existing:
                # The listing saw a live run. It may have completed before its first show.
                if latest == run.run_id and (status in IN_PROGRESS or waiting(status)):
                    run.spoken.update(texts)
                    run.seen.update(texts)
                    run.candidate = texts[-1] if texts else ""
                run.skip_existing = False
            if latest != run.run_id:
                # A queued follow-up started straight after this run; an interrupted run would
                # normally have been seen as interrupted first.
                self._final(run, [] if incomplete else texts)
                self._drop(run)
                if latest not in self._finished:
                    follow = _Run(run.project, run.key, run.thread_id, latest)
                    self._runs[run.thread_id] = follow
                return
            if waiting(status):
                # A paused run may resume under the same ID. Keep its prefix and
                # tracking state so its later final is never mistaken for history.
                if texts and texts[-1] != run.last_waiting:
                    if narrate or any(word in status for word in ("approval", "input", "user")):
                        self._final(run, texts)
                    run.last_waiting = texts[-1]
                run.next_poll = self._clock() + QUIET_POLL_S
                return
            if status in IN_PROGRESS:
                run.last_waiting = ""
                if narrate:
                    self._narrate_settled(run, texts)
                run.next_poll = self._clock() + (NARRATED_POLL_S if narrate else QUIET_POLL_S)
                return
            if speakable(status):
                if incomplete:
                    self._final(run, [])
                    now = self._clock()
                    run.final_deadline = run.final_deadline or now + PROJECTION_WAIT_S
                    if now < run.final_deadline:
                        run.next_poll = now + NARRATED_POLL_S
                        return
                else:
                    self._final(run, texts)
            else:
                self._pending = deque(item for item in self._pending if item.run is not run)
            self._drop(run)

    def _drop(self, run):
        self._finish(run.run_id)
        if self._runs.get(run.thread_id) is run:
            del self._runs[run.thread_id]

    def _unspoken(self, run, text):
        if text in run.spoken:
            return ""
        prefix = max((spoken for spoken in run.spoken if text.startswith(spoken)), key=len, default="")
        return text[len(prefix):].strip() if prefix else text

    def _narrate_settled(self, run, texts, message_ids=()):
        settled = list(texts[:-1])
        if texts and texts[-1] == run.candidate:
            settled.append(texts[-1])
        run.candidate = texts[-1] if texts else ""
        fresh = []
        for index, text in enumerate(settled):
            if message_ids and message_ids[index] == run.last_waiting:
                continue
            if text not in run.seen:
                run.seen.add(text)
                fresh.append((text, message_ids[index] if message_ids else ""))
        for text, mid in fresh[-MAX_NARRATIONS_PER_POLL:]:
            self._queue(run, text, final=False, message_id=mid)

    def _final(self, run, texts, message_id="", *, prompt=False):
        """Replace pending narration with one complete final, keeping any spoken prefix."""
        self._pending = deque(item for item in self._pending if item.run is not run)
        if texts and (prompt or texts[-1] not in run.spoken):
            self._queue(run, texts[-1], final=True, message_id=message_id, prompt=prompt)
