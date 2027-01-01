"""Local, empty-by-default workspaces. Nothing here is packaged as user data."""
from .clock import bound, localized, resolve
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
import time

from .books import Books
from .books.files import check_directory
from .memory import Memory
from .reminders import ReminderStore
from .settings import Bindings, digest, normalize
from .solitude import Solitude
from .turn_journal import TurnJournal


def _create(path, text):
    try:
        with path.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except FileExistsError:
        if not path.is_file() or path.is_symlink():
            raise ValueError("资料路径已被其他文件或链接占用。")


class Account:
    """Validated local account shared by file controls, profile access and full workspaces."""

    def __init__(self, options, identity, *, active=False):
        self.options = normalize(options)
        self.zone = resolve(self.options["timezone"])
        self.binding = binding = Bindings(self.options, identity)
        if active and not binding.mapped:
            raise ValueError("请核对日常、读书频道与渠道已选用户。")
        self.base = binding.base
        self.audience = binding.audience
        self.root = self.base / "accounts" / self.audience
        self.active = active
        try:
            check_directory(self.root, create=True)
        except ValueError as error:
            raise ValueError("请为陪伴扩展选择独立的本机目录。") from error


@localized
def _sync_profile(ws):
    if not ws.binding.mapped:
        return
    # A saved setting can change while disconnected. Avoid a write lock on ordinary queries.
    from .memory.storage import policy
    cfg = ws.options
    enabled = bool(cfg["enabled"] and cfg["facts"] and cfg["dialogue"])
    with ws.memory.store.connect() as db:
        saved = db.execute("SELECT enabled FROM profile_state WHERE audience=?", (ws.audience,)).fetchone()
        previous = policy(db, ws.audience)
    if bool(saved and saved[0]) != enabled or enabled and not previous.dialogue:
        ws.memory.configure(audience=ws.audience, facts=enabled, dialogue=cfg["dialogue"])


@contextmanager
def profile_workspace(options, identity):
    ws = Account(options, identity)
    ws.memory = bound(ws.zone, Memory)(ws.root)
    with closing(ws.memory):
        _sync_profile(ws)
        yield ws


class Workspace(Account):
    def __init__(self, options, identity, *, active=False):
        super().__init__(options, identity, active=active)
        self._resources = ExitStack()
        try:
            self._open()
        except BaseException:
            self.close()
            raise

    @localized
    def _open(self):
        cfg, root = self.options, self.root
        if self.active:
            from PySide6.QtCore import QLockFile

            # One active scheduler per workspace. Viewing the diary never replays due entries.
            lock = QLockFile(str(self.base / "active.lock"))
            lock.setStaleLockTime(0)
            if not lock.tryLock(0):
                raise RuntimeError("这个陪伴工作区已在另一连接中使用，请先断开原连接。")
            self._resources.callback(lock.unlock)
        self.cwd = Path(cfg["workspace"]) if cfg["workspace"] else root / "workspace"
        if not cfg["workspace"]:
            self.cwd.mkdir(exist_ok=True)
        if self.active and not self.cwd.is_dir():
            raise ValueError("所选日常工作目录不可用。")
        self.technical = Path(cfg["technical_workspace"]) if cfg["technical_workspace"] else None
        if self.active and self.technical and not self.technical.is_dir():
            raise ValueError("所选技术讨论工作目录不可用。")
        self.home = Path(cfg["codex_home"]) if cfg["codex_home"] else None
        self.technical_home = Path(cfg["technical_home"]) if cfg["technical_home"] else None
        self.previous = Path(cfg["previous_workspace"]) if cfg["previous_workspace"] else None
        if self.active and any(folder and not folder.is_dir() for folder in (self.home, self.technical_home)):
            raise ValueError("所选 Codex 主目录不可用。")
        for name in ("persona", "portrait"):
            _create(self.base / (name + ".md"), "")
        _create(self.base / "README.txt",
                "可在 Voice 的陪伴扩展配置或 persona.md、portrait.md 中填写资料。\n"
                "配置里的非空文字优先。日常和读书按账号绑定。请勿公开或提交这个目录。\n")
        self.books = Books(root, library=Path(cfg["library"]) if cfg["library"] else None)
        self._resources.callback(self.books.close)
        self.solitude = Solitude(root, {**cfg, **self.binding.target}, library=self.books,
                                 ids=self.binding.ids)
        self._resources.callback(self.solitude.close)
        self.memory = Memory(root, experiences=self.solitude.experiences, visible_event=self.solitude.visible,
                             drafts=self.solitude.drafts, decline=self.solitude.decline)
        self._resources.callback(self.memory.close)
        self.solitude.memory = self.memory
        self.background_file = root / "background.json"
        _create(self.background_file, "[]\n")
        self.memory.profile_topics = tuple(dict.fromkeys(line.strip() for line in cfg["profile_topics"].splitlines()
                                                        if line.strip()))
        self.memory.background = self._background() if self.active else ()
        self.journal = TurnJournal(root / "turns.sqlite3")
        self._resources.callback(self.journal.close)
        self.reminders = ReminderStore(self.journal, ids=self.binding.ids)
        self.journal.connection.executescript("""
            CREATE TABLE IF NOT EXISTS pending_resets (
                slot TEXT PRIMARY KEY, room TEXT NOT NULL, previous TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS confirmations (
                turn_id TEXT PRIMARY KEY, message_id TEXT NOT NULL, channel_id TEXT NOT NULL, at REAL NOT NULL
            );
        """)
        if self.active:
            self.memory.configure(audience=self.audience, dialogue=cfg["dialogue"],
                                  quotes=cfg["quotes"], notes=cfg["notes"],
                                  facts=cfg["enabled"] and cfg["dialogue"] and cfg["facts"])
            self.finish_resets()
            self.reminders.recover_abandoned(time.time())
        else:
            _sync_profile(self)

    def session(self, key):
        return self._session(self.binding.slot(key))

    def _session(self, slot):
        return digest([self.audience, slot, self.journal.current_epoch(slot)])

    def reset(self, key):
        slot = self.binding.slot(key)
        role = self.binding.role(key)
        previous = self.session(key)
        self.finish_resets()
        self.journal.start_epoch(slot, before_reset=lambda db: db.execute(
            "INSERT INTO pending_resets VALUES(?,?,?)", (slot, role, previous)))
        self.finish_resets()

    def finish_resets(self):
        db = self.journal.connection
        for slot, room, previous in db.execute("SELECT * FROM pending_resets").fetchall():
            if room in ("daily", "reading"):
                self.memory.reset_session(audience=self.audience, role=room, session=previous,
                                          new_session=self._session(slot))
            with db:
                db.execute("DELETE FROM pending_resets WHERE slot=? AND previous=?", (slot, previous))

    def _background(self):
        raw = self.options["background"].strip()
        if not raw:
            if self.background_file.resolve() != self.background_file:
                raise ValueError("请核对账号的背景资料文件。")
            raw = self.background_file.read_text(encoding="utf-8-sig")
        from voice.configuration import topic_items
        return topic_items(raw)

    def persona_sections(self):
        values = [f"助手称呼为{self.options['name'].strip() or '助手'}。"]
        for name in ("persona", "portrait"):
            text = self.options[name].strip()
            if not text:
                file = self.base / (name + ".md")
                if file.resolve() != file:
                    raise ValueError("助手资料文件发生变化，请核对工作区。")
                text = file.read_text(encoding="utf-8-sig").strip()
            if text:
                values.append(text)
        return values

    def persona(self):
        return "\n\n".join(self.persona_sections())

    @localized
    def status(self):
        policy = self.memory.status(audience=self.audience)
        return dict(directory=str(self.base), books=str(self.books.library), mapped=self.binding.mapped,
                    computer_code=self.binding.computer_code, computer_enabled=self.binding.computer_enabled,
                    background_file=str(self.background_file),
                    timezone=self.zone.key,
                    enabled=self.options["enabled"], daily=self.binding.daily, reading=self.binding.reading,
                    background_paused=(self.root / "background.pause").exists(), memory=policy,
                    sessions={key: self.journal.current_epoch(self.binding.slot(key))
                              for key in self.binding.channels},
                    guide="填写助手资料并选择日常或读书频道。连接期间也可以更改扩展设置。")

    def close(self):
        self._resources.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
