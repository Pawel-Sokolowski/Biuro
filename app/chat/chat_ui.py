# app/chat/chat_ui.py
import os
import re
from copy import deepcopy
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QPushButton, QTextEdit, QLineEdit, QMessageBox,
    QScrollArea, QSizePolicy, QFrame, QDialog, QDialogButtonBox, QFormLayout,
    QApplication, QFileDialog
)

from PyQt6.QtGui import QFont, QColor
from PyQt6.QtCore import Qt, QDateTime, QTimer, QSignalBlocker, pyqtSignal
from app.utils.background import TaskRunner, CommandRunner
from typing import Optional

from app.chat.chat_model import (
    get_conversations, get_messages, add_message, create_conversation,
    get_conversation, get_participant_ids, get_active_employees,
    update_conversation, can_manage_conversation, is_participant,
    get_direct_conversations, get_latest_message_ids, get_unread_counts,
    mark_conversation_read, delete_conversation,
    add_message_with_attachments, get_attachments, get_attachment_data, MAX_ATTACHMENT_BYTES,
    read_chat_page,
)

import psycopg
from app.utils.view_state import ItemViewState


def _format_size(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n} B"


class ChatMessageEdit(QTextEdit):
    send_requested = pyqtSignal()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)
            else:
                self.send_requested.emit()
            return
        super().keyPressEvent(event)


def _format_date_header(dt_str: str) -> str:
    """
    Format date string from DB to 'YYYY-MM-DD'. Accepts common SQLite datetime formats.
    """
    if not dt_str:
        return ""
    dt = QDateTime.fromString(dt_str, "yyyy-MM-dd HH:mm:ss")
    if not dt.isValid():
        dt = QDateTime.fromString(dt_str, Qt.DateFormat.ISODate)
    if not dt.isValid():
        # fallback: take date part
        return dt_str.split(" ")[0]
    return dt.toString("yyyy-MM-dd")


def _can_read_chat_page():
    from app.remote.state import client
    connection = client()
    return connection is None or 'chat_page_snapshot' in connection.server_features


def _message_order(message):
    timestamp = message.get('data_wysylki')
    return timestamp is None, timestamp or '', message['id']


class ChatPage(QWidget):
    unread_changed = pyqtSignal(int)

    def __init__(self, pracownik_id: int):
        super().__init__()
        self.pracownik_id = pracownik_id
        self.current_konwersacja: Optional[int] = None
        self.offset = 0
        self.page_size = 100
        self.has_more_history = True
        self.loading_history = False
        self._chat_generation = 0
        self._rendered_messages = None
        self.current_pracownik_id = pracownik_id  # alias used in rendering
        self._seen_ids = {}
        self._unread = {}
        self._pending_files = []
        self._build_ui()
        self._conversation_reads = TaskRunner(self)
        self._message_reads = TaskRunner(self)
        from app.remote.state import client
        self.refresh_async() if client() is not None else self.refresh_chat_conversations()
        self._poll_timer = QTimer(self)
        self._reads = TaskRunner(self)
        self._writes = CommandRunner(self)
        self._acknowledged_ids = {}
        self._poll_busy = False
        self._last_hidden_poll = None
        self._poll_timer.timeout.connect(self._poll_async)
        self._poll_timer.start(3000)
        self._poll_async()

    def _poll_async(self):
        import time
        if not self.isVisible() or self.window().isMinimized():
            now = time.monotonic()
            last = self._last_hidden_poll
            if last is not None and now-last < 30:
                return
            self._last_hidden_poll = now
        if self._poll_busy:
            return
        ids = [self.chat_conversations.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.chat_conversations.count())]
        ids = [i for i in ids if i is not None]
        actor = self.pracownik_id
        conversation = self.current_konwersacja
        visible = self.isVisible() and not self.window().isMinimized()
        limit = self.offset + self.page_size
        current_messages = getattr(self, '_rendered_messages', None)
        rendered = (current_messages is not None and getattr(self, '_rendered_conversation', None) == conversation)
        displayed = max((m['id'] for m in current_messages), default=0) if rendered else 0
        paged = _can_read_chat_page()
        generation = getattr(self, '_chat_generation', 0)
        self._poll_busy = True

        def read():
            latest = get_latest_message_ids(ids, actor_id=actor)
            counts = get_unread_counts(actor)
            newest = latest.get(conversation, {}).get('id', 0)
            if paged and conversation and visible and rendered and newest != displayed:
                try:
                    page = read_chat_page(conversation, actor_id=actor, after_id=displayed, limit=self.page_size)
                except PermissionError:
                    return latest, counts, None, {}, False
                if page['authorized']:
                    return latest, counts, page, {}, True
                return latest, counts, None, {}, False
            authorized = not conversation or is_participant(conversation, actor)
            messages = (get_messages(conversation, limit=limit, offset=0, actor_id=actor)
                        if not paged and conversation and authorized and visible and newest > displayed else None)
            attachments = get_attachments([message['id'] for message in messages], actor_id=actor) if messages else {}
            return latest, counts, messages, attachments, authorized

        def loaded(result):
            self._poll_busy = False
            latest, counts, messages, attachments, authorized = result
            if conversation != self.current_konwersacja or generation != getattr(self, '_chat_generation', 0):
                return
            if not paged and limit != self.offset + self.page_size:
                return
            if conversation and not authorized:
                self._clear_revoked_conversation(conversation)
                return
            if messages is not None and self.isVisible() and not self.window().isMinimized():
                bar = self.scroll_area.verticalScrollBar()
                at_bottom = bar.value() >= bar.maximum() - 40
                if paged and messages['reset']:
                    self.load_messages(scroll_to_bottom=at_bottom)
                    return
                if paged:
                    self._merge_chat_page(messages, scroll_to_bottom=at_bottom)
                else:
                    self._render_grouped_messages(messages, scroll_to_bottom=at_bottom, attachments=attachments)
            self._seen_ids.update({key: value['id'] for key, value in latest.items()})
            if counts != self._unread:
                grew = sum(counts.values()) > sum(self._unread.values())
                self._unread = counts
                self._refresh_unread_marks()
                if grew:
                    QApplication.beep()
            if conversation and self.isVisible() and not self.window().isMinimized():
                self._mark_read(conversation)

        def failed(exc):
            self._poll_busy = False
            self.setToolTip('Nie udało się odświeżyć czatu: ' + str(exc))

        self._reads.submit(read, loaded, failed)

    def open_message_notification(self, target):
        kid = target.get('conversation_id')
        if not kid or not is_participant(kid, self.pracownik_id):
            QMessageBox.information(self, "Czat", "Nie masz już dostępu do tej rozmowy lub została usunięta.")
            return False
        self.refresh_chat_conversations(select_id=kid)
        self.chat_input.setFocus()
        return self.current_konwersacja == kid

    def _mark_read(self, kid):
        if not self.isVisible() or self.window().isMinimized() or getattr(self, '_rendered_conversation', None) != kid:
            return
        watermark = max((m['id'] for m in (self._rendered_messages or [])), default=0)
        previous = self._acknowledged_ids.get(kid, 0)
        if watermark <= previous:
            return
        actor = self.pracownik_id
        self._acknowledged_ids[kid] = watermark

        def failed(exc):
            if self._acknowledged_ids.get(kid) == watermark:
                self._acknowledged_ids[kid] = previous

        self._writes.submit(lambda: mark_conversation_read(kid, actor, through_id=watermark), error=failed)

    def _refresh_unread_marks(self):
        for i in range(self.chat_conversations.count()):
            item = self.chat_conversations.item(i)
            kid = item.data(Qt.ItemDataRole.UserRole)
            if kid is None:
                continue
            text = re.sub(r"  \(\d+\)$", "", item.text())
            n = self._unread.get(kid, 0)
            font = item.font()
            font.setBold(n > 0)
            item.setFont(font)
            item.setText(text + (f"  ({n})" if n else ""))
        self.unread_changed.emit(sum(self._unread.values()))

    def showEvent(self, event):
        super().showEvent(event)
        if self.current_konwersacja and not self.window().isMinimized():
            self._poll_async()
            self._scroll_to_bottom()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)

        title = QLabel("Czat wewnętrzny")
        title.setFont(QFont("Arial", 14, QFont.Weight.Bold))
        layout.addWidget(title)

        # LEFT: conversations list
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(QLabel("Konwersacje:"))

        self.chat_conversations = QListWidget()
        self.chat_conversations.itemSelectionChanged.connect(self.on_chat_selected)
        left_layout.addWidget(self.chat_conversations)

        btn_new = QPushButton("➕ Nowa konwersacja")
        btn_new.clicked.connect(self.create_new_conversation)
        left_layout.addWidget(btn_new)

        self.btn_manage = QPushButton("Zarządzaj dostępem")
        self.btn_manage.setEnabled(False)
        self.btn_manage.clicked.connect(self.manage_access)
        left_layout.addWidget(self.btn_manage)

        self.btn_delete = QPushButton("Usuń konwersację")
        self.btn_delete.setEnabled(False)
        self.btn_delete.clicked.connect(self.delete_current_conversation)
        left_layout.addWidget(self.btn_delete)

        # RIGHT: messages area with scroll
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.messages_container = QWidget()
        self.messages_layout = QVBoxLayout(self.messages_container)
        self.messages_layout.setContentsMargins(6, 6, 6, 6)
        self.messages_layout.setSpacing(6)
        self.messages_container.setLayout(self.messages_layout)
        self.scroll_area.setWidget(self.messages_container)
        self.scroll_area.verticalScrollBar().valueChanged.connect(self._on_scroll_changed)
        right_layout.addWidget(self.scroll_area)

        self.pending_label = QLabel("")
        self.pending_label.setVisible(False)
        right_layout.addWidget(self.pending_label)

        bottom = QHBoxLayout()
        self.chat_input = ChatMessageEdit()
        self.chat_input.setAcceptRichText(False)
        self.chat_input.setFixedHeight(70)
        self.chat_input.setPlaceholderText("Napisz wiadomość...")
        self.chat_input.send_requested.connect(self.send_message)
        bottom.addWidget(self.chat_input)

        self.btn_attach = QPushButton("📎")
        self.btn_attach.setToolTip("Dołącz pliki (kliknij ponownie, aby wyczyścić wybór)")
        self.btn_attach.clicked.connect(self.attach_files)
        bottom.addWidget(self.btn_attach)

        btn_send = QPushButton("Wyślij")
        btn_send.clicked.connect(self.send_message)
        bottom.addWidget(btn_send)

        right_layout.addLayout(bottom)

        # Layout split
        container = QHBoxLayout()
        container.addWidget(left, 1)
        container.addWidget(right, 3)
        layout.addLayout(container)

    # ============================================================
    # CONVERSATIONS
    # ============================================================
    def refresh_async(self):
        actor = self.pracownik_id
        def read():
            return get_conversations(actor),get_direct_conversations(actor)
        def loaded(result):
            self._render_conversations(*result)
            self._poll_async()
        self._conversation_reads.submit(read,loaded,
            lambda exc: self.setToolTip('Nie udało się odświeżyć rozmów: '+str(exc)),key=('conversations',actor))

    def refresh(self):
        current = self.current_konwersacja
        self.refresh_chat_conversations()
        if current is None:
            return
        for i in range(self.chat_conversations.count()):
            item = self.chat_conversations.item(i)
            if item.data(Qt.ItemDataRole.UserRole) == current:
                self.chat_conversations.blockSignals(True)
                if self.chat_conversations.currentItem() is not item:
                    self.chat_conversations.setCurrentItem(item)
                self.chat_conversations.blockSignals(False)
                self.load_messages(scroll_to_bottom=False)
                break

    def refresh_chat_conversations(self, select_id: Optional[int] = None):
        self._render_conversations(get_conversations(self.pracownik_id),
                                   get_direct_conversations(self.pracownik_id),select_id)

    def _render_conversations(self, conversations, directs, select_id=None):
        state = ItemViewState(self.chat_conversations, lambda index: index.data(Qt.ItemDataRole.UserRole))
        self.chat_conversations.blockSignals(True)
        self.chat_conversations.clear()
        rows = [r for r in conversations if r.get('typ') != 'prywatna'] + list(directs)

        def header(text):
            h = QListWidgetItem(text)
            h.setFlags(Qt.ItemFlag.NoItemFlags)
            f = h.font()
            f.setBold(True)
            f.setPointSize(max(f.pointSize() - 1, 7))
            h.setFont(f)
            h.setForeground(QColor("#607d8b"))
            self.chat_conversations.addItem(h)

        def add_item(r, prefix):
            nazwa = r.get("nazwa") or f"Konwersacja {r.get('id')}"
            item = QListWidgetItem(prefix + nazwa)
            item.setData(Qt.ItemDataRole.UserRole, r.get("id"))
            self.chat_conversations.addItem(item)
            if select_id is not None and r.get("id") == select_id:
                self.chat_conversations.setCurrentItem(item)

        header("KANAŁY")
        for r in rows[:len(rows) - len(directs)]:
            add_item(r, "# ")
        header("ROZMOWY")
        for r in directs:
            add_item(r, "● ")
        if select_id is None:
            state.restore()
        self.chat_conversations.blockSignals(False)
        self._refresh_unread_marks()
        if select_id is not None and self.chat_conversations.currentItem():
            self.on_chat_selected()
        elif self.current_konwersacja not in [r.get("id") for r in rows]:
            self.current_konwersacja = None
            self._clear_messages()
            self.btn_manage.setEnabled(False)
            self.btn_delete.setEnabled(False)

    def on_chat_selected(self):
        item = self.chat_conversations.currentItem()
        if not item:
            return
        self.current_konwersacja = item.data(Qt.ItemDataRole.UserRole)
        self.btn_delete.setEnabled(False)
        self.btn_manage.setEnabled(False)
        self.offset = 0
        self.has_more_history = True
        self.loading_history = False
        self._clear_messages()
        self.load_messages()

    # ============================================================
    # MESSAGES LOADING & RENDERING (grouped by sender + date)
    # ============================================================
    def load_messages(self, scroll_to_bottom: bool = True, *, after_send=False):
        self._request_messages(scroll_to_bottom, after_send=after_send)

    def load_more_history(self):
        if self.loading_history or not self.has_more_history or not self._rendered_messages:
            return
        self._request_messages(False, older=True)

    def _request_messages(self, scroll_to_bottom, *, older=False, after_send=False):
        conversation = self.current_konwersacja
        if conversation is None:
            return
        actor_id, page_size = self.pracownik_id, self.page_size
        paged = _can_read_chat_page()
        cached = self._rendered_messages or []
        before = (cached[0].get('data_wysylki'), cached[0]['id']) if older and paged else None
        after = max((message['id'] for message in cached), default=0) if after_send and paged and cached else None
        limit = self.offset + page_size * (2 if older else 1)
        self._chat_generation += 1
        generation = self._chat_generation
        self.loading_history = True

        def read():
            if paged:
                return read_chat_page(conversation, actor_id=actor_id, before=before, after_id=after, limit=page_size)
            if not is_participant(conversation, actor_id):
                return {'authorized': False}
            messages = get_messages(conversation, limit=limit, actor_id=actor_id)
            return {'authorized': True, 'can_manage': not older and can_manage_conversation(conversation, actor_id),
                    'more': len(messages) >= limit, 'messages': messages,
                    'attachments': get_attachments([message['id'] for message in messages], actor_id=actor_id)}

        def current():
            return generation == self._chat_generation and conversation == self.current_konwersacja

        def loaded(page):
            if not current():
                return
            self.loading_history = False
            if not page['authorized']:
                self._clear_revoked_conversation(conversation)
                return
            if page.get('reset'):
                self.load_messages(scroll_to_bottom)
                return
            bar = self.scroll_area.verticalScrollBar()
            old_value, old_maximum = bar.value(), bar.maximum()
            if before is not None or after is not None:
                self._merge_chat_page(page, scroll_to_bottom=scroll_to_bottom)
            else:
                self._render_grouped_messages(page['messages'], scroll_to_bottom, page['attachments'])
            if after is None:
                self.has_more_history = page['more']
            if older:
                self.offset += page_size
                with QSignalBlocker(bar):
                    bar.setValue(old_value + bar.maximum() - old_maximum)
            elif after is None:
                if paged:
                    self.offset = 0
                self.btn_delete.setEnabled(True)
                self.btn_manage.setEnabled(page['can_manage'])
            self._mark_read(conversation)

        def failed(exc):
            if current():
                self.loading_history = False
                if isinstance(exc, PermissionError):
                    self._clear_revoked_conversation(conversation)
                else:
                    self.setToolTip(f'Nie udało się odczytać rozmowy: {exc}')

        self._message_reads.submit(read, loaded, failed)

    def _merge_chat_page(self, page, *, scroll_to_bottom):
        cached = self._rendered_messages or []
        known_ids = {message['id'] for message in cached}
        new = [message for message in page['messages'] if message['id'] not in known_ids]
        messages = sorted([*cached, *new], key=_message_order)
        attachments = {**getattr(self, '_rendered_attachments', {}), **page['attachments']}
        self._render_grouped_messages(messages, scroll_to_bottom, attachments)

    def _on_scroll_changed(self, value: int):
        if value <= 20:
            self.load_more_history()

    def _clear_revoked_conversation(self, conversation):
        self._chat_generation += 1
        self._message_reads.invalidate()
        self.current_konwersacja = None
        self.offset = 0
        self.loading_history = False
        self._rendered_conversation = None
        self._clear_messages()
        self.btn_manage.setEnabled(False)
        self.btn_delete.setEnabled(False)
        self._seen_ids.pop(conversation, None)
        self._unread.pop(conversation, None)
        self._acknowledged_ids.pop(conversation, None)
        blocker = QSignalBlocker(self.chat_conversations)
        for i in reversed(range(self.chat_conversations.count())):
            if self.chat_conversations.item(i).data(Qt.ItemDataRole.UserRole) == conversation:
                self.chat_conversations.takeItem(i)
        del blocker
        self._refresh_unread_marks()

    def _clear_messages(self):
        self._rendered_messages = None
        with QSignalBlocker(self.scroll_area.verticalScrollBar()):
            while self.messages_layout.count():
                item = self.messages_layout.takeAt(0)
                w = item.widget()
                if w:
                    w.hide()
                    w.deleteLater()

    def _render_grouped_messages(self, messages, scroll_to_bottom: bool = True, attachments=None):
        """
        Render messages grouped by date and sender.
        Consecutive messages from same sender on same date are shown under one header.
        """
        try:
            if attachments is None:
                attachments = get_attachments([m["id"] for m in messages if m.get("id")], actor_id=self.pracownik_id)
        except Exception:
            attachments = {}

        previous = getattr(self, "_rendered_messages", None)
        same_chat = getattr(self, "_rendered_conversation", None) == self.current_konwersacja
        old_attachments = getattr(self, "_rendered_attachments", {})
        unchanged_attachments = all(attachments.get(msg.get("id"), []) == old_attachments.get(msg.get("id"), [])
                                    for msg in previous or [])
        append = (same_chat and previous is not None and messages[:len(previous)] == previous
                  and unchanged_attachments)
        prepend = (same_chat and bool(previous) and len(messages) > len(previous)
                   and messages[-len(previous):] == previous and unchanged_attachments)
        if append and len(messages) == len(previous) and attachments == old_attachments:
            if scroll_to_bottom:
                self._scroll_to_bottom()
            return
        scroll = self.scroll_area.verticalScrollBar().value()
        blocker = QSignalBlocker(self.scroll_area.verticalScrollBar())
        insert_pos = 0

        def place(widget):
            nonlocal insert_pos
            if prepend:
                self.messages_layout.insertWidget(insert_pos, widget)
                insert_pos += 1
            else:
                self.messages_layout.addWidget(widget)

        if append:
            self.messages_layout.takeAt(self.messages_layout.count() - 1)  # trailing stretch
            last_date, last_sender_id, group_layout = self._message_group_state
            pending_messages = messages[len(previous):]
        else:
            if not prepend:
                self._clear_messages()
            last_date, last_sender_id, group_layout = None, None, None
            pending_messages = messages[:-len(previous)] if prepend else messages

        for msg in pending_messages:
            sender_id = msg.get("pracownik_id")
            sender_name = (msg.get("imie") or "") + ((" " + msg.get("nazwisko")) if msg.get("nazwisko") else "")
            timestamp = msg.get("data_wysylki") or ""
            date_header = _format_date_header(timestamp)

            # New date header if date changed
            if date_header != last_date:
                date_label = QLabel(date_header)
                date_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
                date_label.setStyleSheet("color: palette(text); font-weight: bold; margin: 8px 0;")
                place(date_label)
                last_date = date_header
                # reset sender grouping on date change
                last_sender_id = None
                group_layout = None

            # New group if sender changed
            if sender_id != last_sender_id:
                # create group frame
                group_frame = QFrame()
                group_frame.setFrameShape(QFrame.Shape.NoFrame)
                group_vlayout = QVBoxLayout()
                group_vlayout.setContentsMargins(6, 4, 6, 8)
                group_vlayout.setSpacing(4)
                group_frame.setLayout(group_vlayout)

                # header with sender name and optional time of first message in group
                time_str = ""
                try:
                    dt = QDateTime.fromString(timestamp, "yyyy-MM-dd HH:mm:ss")
                    if not dt.isValid():
                        dt = QDateTime.fromString(timestamp, Qt.DateFormat.ISODate)
                    if dt.isValid():
                        time_str = dt.toString("HH:mm")
                except Exception:
                    time_str = ""

                header_text = f"{sender_name}" + (f"  {time_str}" if time_str else "")
                header = QLabel(header_text)
                header.setStyleSheet("font-weight: 600; color: palette(text); margin-bottom: 4px;")
                group_vlayout.addWidget(header)

                place(group_frame)
                group_layout = group_vlayout

                last_sender_id = sender_id

            # bąbelek tylko gdy jest tekst
            if (msg.get("tresc") or "").strip():
                text_label = QLabel(msg.get("tresc") or "")
                text_label.setWordWrap(True)
                text_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                text_label.setStyleSheet("""
                    background: palette(alternate-base);
                    border-radius: 8px;
                    padding: 8px;
                    margin-bottom: 4px;
                """)
                max_w = max(400, int(self.scroll_area.viewport().width() * 0.85))
                text_w = max((text_label.fontMetrics().horizontalAdvance(line)
                              for line in (msg.get("tresc") or "").split("\n")), default=0) + 40
                text_label.setMaximumWidth(max_w)
                text_label.setMinimumWidth(min(text_w, max_w))

                wrapper = QHBoxLayout()
                if sender_id == self.current_pracownik_id:
                    wrapper.addStretch()
                    wrapper.addWidget(text_label)
                else:
                    wrapper.addWidget(text_label)
                    wrapper.addStretch()

                group_layout.addLayout(wrapper)
            for att in attachments.get(msg.get("id"), []):
                btn = QPushButton(f"📎 {att['nazwa']} ({_format_size(att['rozmiar'])})")
                btn.setCursor(Qt.CursorShape.PointingHandCursor)
                btn.setToolTip("Kliknij, aby zapisać plik")
                btn.setStyleSheet("text-align: left; padding: 6px 10px;")
                btn.clicked.connect(lambda _=False, a=att: self.download_attachment(a))
                att_wrapper = QHBoxLayout()
                if sender_id == self.current_pracownik_id:
                    att_wrapper.addStretch()
                    att_wrapper.addWidget(btn)
                else:
                    att_wrapper.addWidget(btn)
                    att_wrapper.addStretch()
                group_layout.addLayout(att_wrapper)

        if prepend:
            self._merge_leading_group(insert_pos, previous[0], last_date, last_sender_id, group_layout)
        else:
            self.messages_layout.addStretch()  # push sparse content to the top
            self._message_group_state = last_date, last_sender_id, group_layout
        self._rendered_conversation = self.current_konwersacja
        self._rendered_messages = deepcopy(messages)
        self._rendered_attachments = deepcopy(attachments)
        self.messages_container.adjustSize()
        if scroll_to_bottom:
            self._scroll_to_bottom()
        else:
            self.scroll_area.verticalScrollBar().setValue(scroll)
        blocker.unblock()

    def _merge_leading_group(self, position, previous_first, last_date, last_sender, group):
        if _format_date_header(previous_first.get('data_wysylki') or '') != last_date:
            return
        duplicate_date = self.messages_layout.takeAt(position).widget()
        duplicate_date.hide()
        duplicate_date.deleteLater()
        if previous_first['pracownik_id'] != last_sender:
            return
        old_frame = self.messages_layout.takeAt(position).widget()
        old_group = old_frame.layout()
        old_header = old_group.takeAt(0).widget()
        old_header.hide()
        old_header.deleteLater()
        while old_group.count():
            message_layout = old_group.takeAt(0).layout()
            message_layout.setParent(None)
            group.addLayout(message_layout)
        old_frame.hide()
        old_frame.deleteLater()
        if self._message_group_state[2] is old_group:
            self._message_group_state = last_date, last_sender, group

    def _scroll_to_bottom(self):
        # layout is recalculated lazily, so scroll now and again after it settles
        def go():
            from PyQt6 import sip
            if sip.isdeleted(self) or sip.isdeleted(self.scroll_area):
                return
            bar = self.scroll_area.verticalScrollBar()
            blocked = bar.blockSignals(True)
            bar.setValue(bar.maximum())
            bar.blockSignals(blocked)

        self.messages_container.adjustSize()
        go()
        QTimer.singleShot(0, go)
        QTimer.singleShot(50, go)

    # ============================================================
    # SENDING MESSAGES
    # ============================================================
    def send_message(self):
        text = self.chat_input.toPlainText().strip()
        files = list(self._pending_files)
        if not text and not files:
            return

        if not self.current_konwersacja:
            QMessageBox.warning(self, "Brak konwersacji", "Wybierz lub utwórz konwersację przed wysłaniem wiadomości.")
            return

        if not is_participant(self.current_konwersacja, self.pracownik_id):
            QMessageBox.warning(self, "Brak dostępu", "Nie masz dostępu do tego kanału.")
            return

        try:
            payload = []
            for path in files:
                with open(path, "rb") as fh:
                    payload.append({"nazwa": os.path.basename(path), "dane": fh.read()})
            add_message_with_attachments(self.current_konwersacja, self.pracownik_id, text, payload)
        except Exception as e:
            QMessageBox.critical(self, "Błąd zapisu", f"Nie udało się wysłać wiadomości: {e}")
            return

        self.chat_input.clear()
        self._set_pending_files([])
        # reload messages (keeps grouping)
        self.load_messages(after_send=True)

    def attach_files(self):
        if self._pending_files:
            self._set_pending_files([])
            return
        paths, _ = QFileDialog.getOpenFileNames(self, "Wybierz pliki do wysłania")
        too_big = [os.path.basename(p) for p in paths if os.path.getsize(p) > MAX_ATTACHMENT_BYTES]
        if too_big:
            QMessageBox.warning(
                self, "Za duży plik",
                f"Maksymalny rozmiar pliku to {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB:\n" + "\n".join(too_big))
            paths = [p for p in paths if os.path.basename(p) not in too_big]
        self._set_pending_files(paths)

    def _set_pending_files(self, paths):
        self._pending_files = list(paths)
        self.pending_label.setVisible(bool(paths))
        self.pending_label.setText("📎 " + ", ".join(os.path.basename(p) for p in paths))
        self.btn_attach.setToolTip(
            "Wyczyść wybrane pliki" if paths else "Dołącz pliki")

    def download_attachment(self, att):
        try:
            data = get_attachment_data(att["id"], self.pracownik_id)
        except Exception as e:
            QMessageBox.critical(self, "Błąd", f"Nie udało się pobrać pliku: {e}")
            return
        if not data:
            QMessageBox.warning(self, "Brak pliku", "Załącznik nie istnieje.")
            return
        from app.email.email_helpers import attachment_name, attachment_save_path
        path, _ = QFileDialog.getSaveFileName(self, "Zapisz plik", attachment_name(data["nazwa"],data["dane"]))
        if not path:
            return
        path = attachment_save_path(path,data["dane"])
        try:
            with open(path, "wb") as fh:
                fh.write(data["dane"])
        except OSError as e:
            QMessageBox.critical(self, "Błąd zapisu", f"Nie udało się zapisać pliku: {e}")

    # ============================================================
    # CREATE NEW CONVERSATION
    # ============================================================
    def create_new_conversation(self):
        dlg = ChannelAccessDialog(self, self.pracownik_id)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            new_id = create_conversation(dlg.nazwa(), self.pracownik_id, dlg.selected_ids())
        except Exception as e:
            QMessageBox.critical(self, "Błąd", f"Nie udało się utworzyć konwersacji: {e}")
            return
        self.refresh_chat_conversations(select_id=new_id)

    def delete_current_conversation(self):
        kid = self.current_konwersacja
        if not kid:
            return
        conv = get_conversation(kid)
        if not conv:
            self.refresh_chat_conversations()
            return
        direct = conv.get("typ") == "prywatna"
        text = ("Wyczyścić całą historię tej rozmowy? Wiadomości znikną u obu rozmówców."
                if direct else
                f"Usunąć kanał „{conv['nazwa']}” razem z wszystkimi wiadomościami? Tej operacji nie można cofnąć.")
        if QMessageBox.question(
            self, "Usuń konwersację", text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        try:
            result = delete_conversation(kid, self.pracownik_id)
        except PermissionError as e:
            QMessageBox.warning(self, "Brak uprawnień", str(e))
            return
        except Exception as e:
            QMessageBox.critical(self, "Błąd", f"Nie udało się usunąć konwersacji: {e}")
            return
        self._unread.pop(kid, None)
        if result == "deleted":
            self.current_konwersacja = None
            self._clear_messages()
            self.refresh_chat_conversations()
        else:
            self.offset = 0
            self.load_messages()

    def manage_access(self):
        if not self.current_konwersacja:
            return
        conv = get_conversation(self.current_konwersacja)
        if not conv or not can_manage_conversation(self.current_konwersacja, self.pracownik_id):
            QMessageBox.warning(self, "Brak uprawnień", "Tylko właściciel kanału lub administrator może zarządzać dostępem.")
            return
        dlg = ChannelAccessDialog(
            self, self.pracownik_id, nazwa=conv["nazwa"],
            selected=get_participant_ids(self.current_konwersacja),
            locked_id=conv["pracownik_creator_id"],
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            update_conversation(self.current_konwersacja, dlg.nazwa(), dlg.selected_ids(), self.pracownik_id)
        except Exception as e:
            QMessageBox.critical(self, "Błąd", f"Nie udało się zapisać dostępu: {e}")
            return
        self.refresh_chat_conversations(select_id=self.current_konwersacja)


class ChannelAccessDialog(QDialog):
    """Nazwa kanału + wybór aktywnych pracowników, którzy mają do niego dostęp."""

    def __init__(self, parent, pracownik_id: int, nazwa: str = "",
                 selected=None, locked_id: Optional[int] = None):
        super().__init__(parent)
        self.setWindowTitle("Dostęp do kanału" if nazwa else "Nowa konwersacja")
        self.resize(420, 460)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.nazwa_field = QLineEdit(nazwa)
        form.addRow("Nazwa:", self.nazwa_field)
        layout.addLayout(form)
        layout.addWidget(QLabel("Pracownicy z dostępem do kanału:"))

        self.employees = QListWidget()
        selected = set(selected or [])
        locked_id = locked_id or pracownik_id
        for emp in get_active_employees():
            item = QListWidgetItem(f"{emp['imie']} {emp['nazwisko']}")
            item.setData(Qt.ItemDataRole.UserRole, emp["id"])
            flags = item.flags() | Qt.ItemFlag.ItemIsUserCheckable
            checked = emp["id"] in selected or emp["id"] == locked_id
            if emp["id"] == locked_id:
                flags &= ~Qt.ItemFlag.ItemIsEnabled
                item.setText(item.text() + " (właściciel)")
            item.setFlags(flags)
            item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
            self.employees.addItem(item)
        layout.addWidget(self.employees)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Zapisz")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("Anuluj")
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_accept(self):
        if not self.nazwa():
            QMessageBox.warning(self, "Błąd", "Wpisz nazwę konwersacji")
            return
        self.accept()

    def nazwa(self) -> str:
        return self.nazwa_field.text().strip()

    def selected_ids(self):
        return [
            self.employees.item(i).data(Qt.ItemDataRole.UserRole)
            for i in range(self.employees.count())
            if self.employees.item(i).checkState() == Qt.CheckState.Checked
        ]
