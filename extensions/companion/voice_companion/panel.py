"""Local administration for an installed Companion. Opening it never starts an agent or a channel."""
from .clock import bound, time_label, localized
from datetime import timedelta
import json
import time

from PySide6.QtCore import QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QFrame, QLineEdit, QMessageBox, QPlainTextEdit, QScrollArea, QVBoxLayout, QWidget,
)

from voice.widgets import STYLE, _Segmented, _button, _caption, _label, _row

from .management import manage
from .profile_admin import overview
from .solitude import local_datetime
from .view import status
from .workspace import Workspace


SECTIONS = (("home", "工作区"), ("memory", "记忆"), ("books", "书库"),
            ("diary", "独处日记"), ("drafts", "待联系"), ("reminders", "提醒"))
VIEWS = (("notes", "长期记忆"), ("facts", "个人档案"), ("quotes", "原话与资料"), ("dialogue", "日常交流"),
         ("experience", "独处经历"))
LABELS = dict(topic="主题", quote="原话", version="版本", id="编号", time="时间", thought="感想", site="来源",
              query="题目", text="原文", refs="依据", titles="阅读", reason="缘由", detail="记录", source="来源")


class CompanionPanel(QWidget):
    def __init__(self, options, identity):
        super().__init__(objectName="central")
        self.setWindowTitle("Voice · 陪伴")
        font = QFont()
        font.setFamilies(["Segoe UI", "Microsoft YaHei UI"])
        font.setPointSize(10)
        self.setFont(font)
        self.setStyleSheet(STYLE)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.resize(650, 725)
        self.setMinimumSize(500, 440)
        self.ws = Workspace(options, identity)
        self.section, self.view = "home", "notes"
        self.page = 1
        self.offsets = [1]
        self.day = bound(self.ws.zone, local_datetime)(time.time()).date()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(12)
        identity = self.ws.options["name"] or "助手"
        head = _label(identity + "  ·  陪伴", "title")
        self.state = _caption()
        _row(layout, head, self.state, _button("刷新", self.refresh, "ghost"), expand=self.state)
        self.nav = _Segmented(SECTIONS, self.select, name="nav")
        layout.addWidget(self.nav.widget)
        self.scope = _Segmented(VIEWS, self.select_memory)
        layout.addWidget(self.scope.widget)
        self.search = QWidget()
        self.filter = QLineEdit(clearButtonEnabled=True)
        self.filter.returnPressed.connect(self.query)
        search = QVBoxLayout(self.search)
        search.setContentsMargins(0, 0, 0, 0)
        _row(search, self.filter, _button("查找", self.query), expand=self.filter)
        layout.addWidget(self.search)
        self.bar = QWidget()
        bar = QVBoxLayout(self.bar)
        bar.setContentsMargins(0, 0, 0, 0)
        self.previous = _button("上一页", lambda: self.move(-1))
        self.next = _button("下一页", lambda: self.move(1))
        self.indicator = _label("", "headline")
        self.indicator.setAlignment(Qt.AlignmentFlag.AlignCenter)
        _row(bar, self.previous, self.indicator, self.next, expand=self.indicator)
        layout.addWidget(self.bar)
        self.banner = _caption()
        layout.addWidget(self.banner)
        self.scroll = QScrollArea(widgetResizable=True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self.scroll, 1)
        self.watch = _caption()
        self.stop = _button("停止陪看", lambda: self.change("stop-view"), "danger")
        _row(layout, self.watch, self.stop, expand=self.watch)
        self.poll = QTimer(self)
        self.poll.timeout.connect(self.update_status)
        self.poll.start(1000)
        self.select("home")

    def update_status(self):
        item = status(self.ws.root)
        self.watch.setText(item["description"] if item["active"] else "未在陪看  ·  只有本人主动展示时才读取画面")
        self.stop.setVisible(item["active"])

    def select(self, key):
        self.section = key
        self.nav.update(key)
        self.scope.widget.setVisible(key == "memory")
        self.search.setVisible(key in ("memory", "books"))
        self.bar.setVisible(key in ("memory", "books", "diary"))
        self.filter.setPlaceholderText("按书名筛选" if key == "books" else "按主题、编号、日期或原文查找")
        self.filter.clear()
        self.query()

    def select_memory(self, key):
        self.view = key
        self.filter.clear()
        self.filter.setPlaceholderText("按主题、分类、内容或 F 编号查找" if key == "facts" else "按主题、编号、日期或原文查找")
        self.query()

    def query(self):
        self.page = 1
        self.offsets = [1]
        self.refresh()

    def move(self, shift):
        if self.section == "diary":
            self.day += timedelta(days=shift)
        else:
            self.page = max(1, self.page + shift)
        self.refresh()

    def card(self, title, body="", *, note="", buttons=()):
        frame = QFrame(objectName="card")
        layout = QVBoxLayout(frame)
        layout.setSpacing(8)
        layout.setContentsMargins(15, 13, 15, 13)
        heading = _label(title, "cardTitle")
        heading.setWordWrap(True)
        layout.addWidget(heading)
        if body:
            if len(body) > 1800:
                box = QPlainTextEdit(readOnly=True)
                box.setPlainText(body)
                box.setFixedHeight(215)
            else:
                box = _label(body)
                box.setWordWrap(True)
                box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(box)
        if note:
            layout.addWidget(_caption(note))
        if buttons:
            _row(layout, *[_button(text, action) for text, action in buttons])
        self.content.addWidget(frame)

    def _ask(self, text, operation, **data):
        box = QMessageBox(self)
        box.setWindowTitle("Voice · 核对操作")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(text)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        if box.exec() == QMessageBox.StandardButton.Yes:
            self.change(operation, **data)

    def change(self, operation, **data):
        try:
            result = manage(self.ws, operation, data)
            self.refresh()
            if result.get("message"):
                self.banner.setText(result["message"])
            elif "changed" in result and not result["changed"]:
                self.banner.setText("记录已变化，请刷新后核对。")
        except Exception as error:
            self.banner.setText("操作未完成。" + str(error))

    @localized
    def refresh(self):
        page = QWidget(objectName="page")
        self.content = QVBoxLayout(page)
        self.content.setContentsMargins(0, 0, 8, 0)
        self.content.setSpacing(10)
        self.scroll.setWidget(page)
        self.scope.update(self.view)
        self.update_status()
        self.indicator.setText(str(self.day) if self.section == "diary" else f"第 {self.page} 页")
        self.previous.setEnabled(self.section == "diary" or self.page > 1)
        self.next.setEnabled(self.section == "diary" and self.day < local_datetime(time.time()).date())
        self.previous.setText("前一天" if self.section == "diary" else "上一页")
        self.next.setText("后一天" if self.section == "diary" else "下一页")
        self.banner.clear()
        try:
            info = self.ws.status()
            self.state.setText("扩展已启用" if info["enabled"] else "扩展未启用")
            if self.section == "home":
                self.home(info)
            else:
                getattr(self, "show_" + self.section)()
        except Exception as error:
            self.banner.setText("暂时无法读取，稍后可刷新。" + str(error))
        self.content.addStretch()

    def home(self, info):
        memory = info["memory"]
        self.banner.setText("此面板只管理本机资料。启用或更改人格、模型和频道，请在 Voice 设置里配置。")
        self.card("对话范围" if info["mapped"] else "先绑定自己的频道",
                  (f"日常  ·  {info['daily']}\n读书  ·  {info['reading'] or '未选择'}\n其余频道独立，不读写日常记忆。"
                   if info["mapped"] else "在渠道设置中选择服务器和用户，填写频道。再到陪伴扩展配置里启用。"),
                  note="首次连接会创建这个账号独立的空白资料。打开本面板不会登录或发送消息。")
        self.card("资料与书库", "人格和自画像可在配置中编辑。留空时分别读取 persona.md 和 portrait.md。",
                  buttons=[("打开资料目录", lambda: self.folder(self.ws.base)),
                           ("打开书库", lambda: self.folder(self.ws.books.library))])
        paused = info["background_paused"]
        self.card("自动记忆已暂停" if memory["paused"] else "记忆与回顾",
                  "  ·  ".join(name + (" 开" if memory[key] else " 关") for key, name in
                               (("dialogue", "日常交流"), ("quotes", "原话与资料"), ("notes", "长期记忆"))),
                  note=f"等待回顾 {memory['review_pending']} 项。恢复自动记忆请在日常文字频道单发「恢复自动记忆」。",
                  buttons=[] if memory["paused"] else [("暂停自动记忆", lambda: self.change("memory-pause"))])
        self.card("后台已暂停" if paused else "后台活动",
                  "独处、回顾和主动联系可以一起暂停。已有提醒继续按时生效。",
                  buttons=[("恢复后台资格" if paused else "暂停后台活动",
                            lambda: self.change("resume" if paused else "pause"))])

    def folder(self, path):
        if not path.is_dir() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.banner.setText("不能打开此目录，请核对设置。")

    def show_diary(self):
        info = manage(self.ws, "diary", {"day": self.day.isoformat()})
        self.banner.setText(f"{info['state']}  ·  当天主题 {info['used']} / {info['limit']}  ·  {time_label()}")
        for row in info["entries"]:
            key = row["id"]
            titles = "\n".join(row["titles"])
            detail = "\n\n".join(filter(None, (titles, row["detail"])))
            self.card(f"{row['time']}   {row['site']}  ·  {row['query']}", detail,
                      note="  ·  ".join(filter(None, (row["status"], row["origin"], f"{row['calls']} 次调用"))),
                      buttons=[("隐藏这段经历", lambda _, code=key: self._ask(
                          "停止后续召回和联系，保留历史记录与已使用的份额。继续吗？", "hide", id=code))])
        if not info["entries"]:
            self.card("当天没有公开阅读记录", "选择其他日期查看。书库和私人交流不会在这里展示。")

    def show_memory(self):
        result = manage(self.ws, "memory", dict(kind=self.view, topic=self.filter.text(), page=self.page))
        entries = result.get("items") or []
        self.next.setEnabled(result.get("more", bool(entries)))
        self.banner.setText("已撤回的内容不参与后续召回，已进入模型历史的内容可能仍在。")
        if self.view == "facts":
            return self.show_profile(result)
        for row in entries:
            text = []
            for key, value in row.items():
                if key in ("id", "时间", "topic") or value in ("", None, [], {}):
                    continue
                if isinstance(value, (list, dict)):
                    value = json.dumps(value, ensure_ascii=False)
                text.append(f"{LABELS.get(key, key)}  ·  {value}")
            self.card("  ·  ".join(filter(None, (row.get("id"), row.get("topic"), row.get("时间")))),
                      "\n".join(text))
        if not entries:
            self.card("没有更多可用的记录", result.get("message", "可以更换关键词，或检查自动记忆的开关。"))

    def show_profile(self, result):
        state = overview(self.ws)
        if not result["ok"] or not state["enabled"]:
            self.card("个人档案暂不可用", "请开启日常原文和个人档案，连接本人的频道，并检查自动记忆是否已暂停。")
            return
        self.banner.setText("只有有效事实会带入聊天。核对待确认项的原话，语音转写可能有误。")
        if self.page == 1 and not self.filter.text():
            notes = [f"还有 {state['waiting']} 条日常记录待检查。"]
            if state["history_until"]:
                notes.append("历史整理已结束。" if state["history_cursor"] >= state["history_until"]
                             else "正在分批整理历史记录。")
            if state["snapshot_pending"]:
                notes.append("本机快照尚未更新，请核对文件占用。")
            if state["muted"]:
                notes.append("暂停建档  ·  " + "、".join(state["muted"]))
            buttons = [("打开资料目录", lambda: self.folder(self.ws.root))]
            if state["can_import"]:
                buttons.append(("整理以前的交流", lambda: self._ask(
                    "把启用前仍可用的日常本人发言分批交给日常模型整理？会消耗模型额度，只生成待核实项。",
                    "profile-admin", action="backfill")))
            self.card("本人的资料", " ".join(notes), note="撤回有效事实会停用同一主题的所有版本。"
                      "仅打回待核实项会保留已生效的资料。", buttons=buttons)
        for row in result["items"]:
            fid, status = row["id"], row["状态"]
            buttons = []
            if status == "待核实":
                buttons.append(("确认", lambda _, k=fid: self._ask(
                    "确认 " + k + " 并将它作为该主题的当前事实？", "profile-admin", action="confirm", id=k)))
                buttons.append(("不采纳", lambda _, k=fid: self.change("profile-admin", action="withdraw", id=k)))
            elif status == "有效":
                buttons.append(("撤回", lambda _, k=fid: self._ask(
                    "停用 " + k + " 所属主题的全部版本及其引用？已进入模型历史的内容仍可能存在。",
                    "profile-admin", action="withdraw", id=k)))
            note = "  ·  ".join(filter(None, (fid, row["分类"], row["性质"], row["来源"], row.get("依据"),
                                              row["依据时间"], row.get("说明"))))
            self.card(f"{status}  ·  {row['topic']}　{row['内容']}", row["原话"], note=note, buttons=buttons)
        if not result["items"]:
            self.card("没有匹配的条目", "本人明确说过的稳定事实会在对话结束或空闲整理后出现在这里。")

    def show_books(self):
        data = manage(self.ws, "books", dict(query=self.filter.text(), number=self.offsets[self.page - 1]))
        if data.get("next"):
            self.offsets[self.page:] = [data["next"]]
            self.next.setEnabled(True)
        self.banner.setText(f"可用书籍 {data.get('total', 0)} 本  ·  在读书频道询问章节、页码或原句。")
        for row in data.get("books", []):
            progress = "已读完" if row["finished"] else f"下次从第 {row['number']} 页或段继续"
            self.card(row["title"], progress, note="当前选书" if row["selected"] else "")
        if not data.get("books"):
            self.card("没有匹配的书", "把 PDF、EPUB、DOCX、Markdown 或文本放到书库首层，再刷新。",
                      buttons=[("打开书库", lambda: self.folder(self.ws.books.library))])

    def show_drafts(self):
        drafts = manage(self.ws, "drafts", {})
        self.banner.setText("这里只显示尚可放弃的待发内容。草稿没有送达回执。")
        for key, text in drafts.items():
            self.card("尚未发送", text, buttons=[("放弃草稿", lambda _, k=key, original=text: self._ask(
                "放弃这条草稿后，它不会再被主动发送。继续吗？", "decline", id=k, text=original))])
        if not drafts:
            self.card("没有待联系的草稿", "可以在陪伴扩展配置中分别选择是否允许拟写和主动发送。")

    def show_reminders(self):
        entries = manage(self.ws, "reminders", {})
        self.banner.setText(f"可在所属频道直接说「明晚七点提醒我读书」。时间按{time_label()}计算。")
        for row in entries:
            buttons = []
            if row["status"] == "待响":
                buttons.append(("取消提醒", lambda _, item=row: self._ask(
                    f"取消 {item['profile']} 的提醒 #{item['id']} 吗？", "cancel-reminder",
                    id=item["id"], profile=item["profile"])))
            self.card(f"#{row['id']}  ·  {row['due'][:16].replace('T',' ')}  ·  {row['profile']}", row["text"],
                      note=row["status"] + ("  ·  每天" if row["daily"] else ""), buttons=buttons)
        if not entries:
            self.card("没有待响提醒", "到点会在设置提醒的频道通知你。未确认送达的消息不会重发。")

    def closeEvent(self, event):
        self.poll.stop()
        self.ws.close()
        super().closeEvent(event)
