from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

import wx

from cliente_xmpp.accessibility.speaker import NvdaSpeaker
from cliente_xmpp.audio.player import MpvAudioPlayer, MpvPlaybackError
from cliente_xmpp.formatting import format_call_body
from cliente_xmpp.media.downloads import (
    audio_description,
    format_duration,
    has_media,
    humanize_reply_quote,
    local_media_path,
    media_description,
)
from cliente_xmpp.media.links import is_link_preview
from cliente_xmpp.media.sound_stickers import (
    is_sound_sticker_message,
    sound_audio_candidates,
    sound_sticker_audio_path,
)
from cliente_xmpp.models.assistants import (
    MAX_ASSISTANT_SUGGESTIONS,
    AssistantApproval,
    assistant_approval,
    assistant_suggestions,
)
from cliente_xmpp.models.chat import Chat, Message, Poll, poll_display_text
from cliente_xmpp.models.names import display_label_from_jid
from cliente_xmpp.ui.emoticons import EmoticonTextCtrl
from cliente_xmpp.ui.theme import (
    INCOMING_MESSAGE_BLUE,
    OUTGOING_MESSAGE_BLUE,
    SECTION_BLUE,
    UNREAD_BLUE,
    YELLOW,
    apply_theme,
)

DATE_SEPARATOR_PREFIX = "date:"
UNREAD_MARKER_ROW = "unread"
MESSAGE_ROW_TEXT_LIMIT = 500
MESSAGE_ROW_READ_MORE_HINT = "Pulsa Enter para leer el mensaje completo."
MESSAGE_ROW_REPLY_LIMIT = 240
MONTH_NAMES = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)


class ConversationPanel(wx.Panel):
    def __init__(
        self,
        parent: wx.Window,
        resolve_display_name: Callable[[str], str],
        initial_audio_speed: float = 1.0,
        on_audio_speed_changed: Callable[[float], None] | None = None,
        on_audio_download_requested: Callable[[Message], None] | None = None,
        on_video_download_requested: Callable[[Message], None] | None = None,
        on_go_to_quoted_message: Callable[[Message], None] | None = None,
        can_go_to_quoted_message: Callable[[Message], bool] | None = None,
        on_vote_in_poll: Callable[[Message], None] | None = None,
        on_forward_selected_messages: Callable[[], None] | None = None,
        on_copy_selected_messages: Callable[[], None] | None = None,
        on_delete_selected_messages: Callable[[], None] | None = None,
        can_answer_voice_message: Callable[[Message], bool] | None = None,
        on_voice_message_action: Callable[[str, Message], None] | None = None,
        on_assistant_suggestion: Callable[[Message, str], None] | None = None,
        on_assistant_approval: Callable[[Message, AssistantApproval, int], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.resolve_display_name = resolve_display_name
        self.on_audio_speed_changed = on_audio_speed_changed
        self.on_audio_download_requested = on_audio_download_requested
        self.on_video_download_requested = on_video_download_requested
        self.on_go_to_quoted_message = on_go_to_quoted_message
        self.can_go_to_quoted_message = can_go_to_quoted_message
        self.on_vote_in_poll = on_vote_in_poll
        self.on_forward_selected_messages = on_forward_selected_messages
        self.on_copy_selected_messages = on_copy_selected_messages
        self.on_delete_selected_messages = on_delete_selected_messages
        self.can_answer_voice_message = can_answer_voice_message
        self.on_voice_message_action = on_voice_message_action
        self.on_assistant_suggestion = on_assistant_suggestion
        self.on_assistant_approval = on_assistant_approval
        self._suggestion_prompts: tuple[str, ...] = ()
        self._shown_approval: AssistantApproval | None = None
        self.current_chat: Chat | None = None
        self._messages: list[Message] = []
        self._message_rows: list[Message | str] = []
        self._message_row_indexes: dict[int, int] = {}
        self._unread_marker_count = 0
        self._unread_marker_index: int | None = None
        self._focus_target_index: int | None = None
        self._focused_message_row_index: int | None = None
        self._replying = False
        self._editing = False
        self._remote_actions_enabled = False
        self._voice_component = ""
        self._audio_durations_by_url: dict[str, float] = {}
        self._thumbnail_indexes_by_path: dict[str, int] = {}
        self._thumbnail_images = wx.ImageList(48, 48)
        self._message_column_resize_pending = False
        self._audio_player = MpvAudioPlayer(speed=initial_audio_speed)
        self._video_player = MpvAudioPlayer(video=True)
        self._speaker = NvdaSpeaker()
        self._audio_autoplay_timer = wx.Timer(self)
        self._current_audio_row_index: int | None = None
        self._current_audio_source = ""
        self._pending_audio_message: Message | None = None
        self._pending_audio_row_index: int | None = None
        self._pending_video_message: Message | None = None
        self._contact_avatar_bitmap: wx.Bitmap | None = None
        self._message_selection_mode = False
        self._selected_message_keys: set[tuple[object, ...]] = set()

        self.load_older_button = wx.Button(self, label="&Cargar mensajes anteriores...")
        self.back_button = wx.Button(self, label="Volver")
        # El botón ya presenta el avatar junto al nombre. Mantener una segunda
        # imagen aquí duplicaba el retrato y no aportaba ninguna acción.
        self.contact_avatar = wx.StaticBitmap(self, bitmap=wx.Bitmap())
        self.contact_avatar.Hide()
        self.contact_info_button = wx.Button(self, label="Información del contacto")
        self.call_button = wx.Button(self, label="&Llamar")
        self.call_button.Hide()
        self.search_button = wx.Button(self, label="Buscar...")
        self.search_button.SetName("Buscar mensajes en este chat")
        self.search_button.SetToolTip(
            "Busca mensajes solamente en este chat. Atajo: Control+Mayús+F."
        )
        self.messages = wx.ListCtrl(
            self,
            style=wx.LC_REPORT | wx.LC_NO_HEADER | wx.BORDER_NONE,
        )
        self.messages.SetName("Historial de mensajes")
        self.messages.SetToolTip(
            "Historial de mensajes. Pulsa Enter para leer el mensaje completo. "
            "Pulsa L para abrir el enlace del mensaje enfocado."
        )
        self.go_to_quoted_button = wx.Button(self, label="Ir a mensaje citado")
        self.go_to_quoted_button.SetName("Ir a mensaje citado")
        self.go_to_quoted_button.Hide()
        self.vote_in_poll_button = wx.Button(self, label="Votar en encuesta")
        self.vote_in_poll_button.SetName("Votar en encuesta")
        self.vote_in_poll_button.SetToolTip(
            "Abre las opciones de la encuesta del mensaje seleccionado."
        )
        self.vote_in_poll_button.Hide()
        self.answer_call_button = wx.Button(self, label="Con&testar llamada")
        self.reject_call_button = wx.Button(self, label="&Rechazar llamada")
        self.answer_call_button.Hide()
        self.reject_call_button.Hide()
        # Muse approval options first: a pending decision matters more than follow-ups.
        self.approval_buttons: list[wx.Button] = []
        for _index in range(MAX_ASSISTANT_SUGGESTIONS):
            button = wx.Button(self, label="Opción de aprobación")
            button.Hide()
            self.approval_buttons.append(button)
        # Assistant follow-ups: created once, right after the history, so Tab from
        # the focused message reaches them without reordering other controls.
        self.suggestion_buttons: list[wx.Button] = []
        for _index in range(MAX_ASSISTANT_SUGGESTIONS):
            button = wx.Button(self, label="Sugerencia")
            button.Hide()
            self.suggestion_buttons.append(button)
        self.compose: wx.TextCtrl
        self.emoji_button: wx.Button
        self.mention_suggestions: wx.ListBox
        self.attach_button: wx.Button
        self.sticker_button: wx.Button
        self.send_button: wx.Button
        self.pause_recording_button: wx.Button
        self.cancel_recording_button: wx.Button
        self.view_once_audio: wx.CheckBox

        self._layout()
        self.Bind(wx.EVT_TIMER, self._on_audio_autoplay_timer, self._audio_autoplay_timer)

    def set_chat(self, chat: Chat) -> None:
        self.current_chat = chat
        self.set_contact_summary(chat.name, "")
        self.set_contact_avatar(None)
        self.messages.DeleteAllItems()
        self._messages = []
        self._message_rows = []
        self._message_row_indexes = {}
        self._unread_marker_count = 0
        self._unread_marker_index = None
        self._focus_target_index = None
        self._focused_message_row_index = None
        self._pending_audio_message = None
        self._pending_audio_row_index = None
        self._pending_video_message = None
        self._replying = False
        self._editing = False
        self._message_selection_mode = False
        self._selected_message_keys.clear()
        self.hide_mention_suggestions()
        self._set_compose_label_for_chat()
        self.set_recording_state(False)
        self.set_remote_actions_enabled(self._remote_actions_enabled)
        self._update_message_action_buttons()

    def set_contact_summary(self, name: str, status: str = "") -> None:
        label = f"{name} | {status}" if status else name
        self.contact_info_button.SetLabel(label)
        if hasattr(self, "call_button"):
            self._refresh_call_button()

    def set_voice_component(self, component: str) -> None:
        self._voice_component = component
        self._refresh_call_button()

    def _refresh_call_button(self) -> None:
        chat = self.current_chat
        valid = bool(chat and not chat.is_group and self._voice_component and "@" in chat.jid
                     and "/" not in chat.jid
                     and chat.jid.rsplit("@", 1)[1] == self._voice_component)
        changed = self.call_button.IsShown() != valid
        self.call_button.Show(valid)
        self.call_button.Enable(valid and self._remote_actions_enabled)
        if valid:
            name = chat.custom_name or chat.name
            self.call_button.SetName("Llamar a " + name[:120])
        if changed:
            self.Layout()

    def set_contact_avatar(self, path: Path | None) -> None:
        """Muestra el avatar cacheado sin quitar el nombre accesible del boton."""
        bitmap = wx.Bitmap()
        self._contact_avatar_bitmap = None
        if path is not None and path.is_file():
            try:
                image = wx.Image(str(path), wx.BITMAP_TYPE_ANY)
                if image.IsOk():
                    image = image.Scale(32, 32, wx.IMAGE_QUALITY_HIGH)
                    bitmap = wx.Bitmap(image)
                    if bitmap.IsOk():
                        self._contact_avatar_bitmap = bitmap
            except Exception:
                bitmap = wx.Bitmap()

        self.contact_info_button.SetBitmap(bitmap)
        self.contact_info_button.SetBitmapPosition(wx.LEFT)
        self.contact_avatar.SetBitmap(bitmap)
        self.contact_avatar.Hide()
        self.Layout()

    def set_messages(self, messages: list[Message], unread_count: int = 0) -> None:
        selected_keys: set[tuple[object, ...]] = set(
            getattr(self, "_selected_message_keys", set())
        )
        if not self._message_selection_mode:
            selected_index = self.messages.GetNextItem(
                -1,
                wx.LIST_NEXT_ALL,
                wx.LIST_STATE_SELECTED,
            )
            while selected_index != wx.NOT_FOUND:
                selected_key = self._row_focus_key(selected_index)
                if selected_key is not None:
                    selected_keys.add(selected_key)
                selected_index = self.messages.GetNextItem(
                    selected_index,
                    wx.LIST_NEXT_ALL,
                    wx.LIST_STATE_SELECTED,
                )
        focused_index = self.messages.GetNextItem(
            -1,
            wx.LIST_NEXT_ALL,
            wx.LIST_STATE_FOCUSED,
        )
        previous_focus_index = (
            focused_index
            if focused_index != wx.NOT_FOUND
            else self.messages.GetFirstSelected()
        )
        previous_focus_key = self._row_focus_key(previous_focus_index)
        had_message_focus = self.messages.HasFocus()
        self.messages.Freeze()
        try:
            self.messages.DeleteAllItems()
            self._messages = list(messages)
            self._message_rows = []
            self._message_row_indexes = {}
            self._unread_marker_count = max(0, unread_count)
            self._unread_marker_index = None
            self._focus_target_index = None
            self._focused_message_row_index = None

            marker_message_index = self._unread_marker_message_index(
                len(self._messages),
                self._unread_marker_count,
            )
            previous_message_date: date | None = None
            for message_index, message in enumerate(self._messages):
                previous_message_date = self._insert_date_separator_if_needed(
                    message,
                    previous_message_date,
                )
                if marker_message_index == message_index:
                    self._insert_unread_marker()
                self._append_message_row(message)

            if marker_message_index == len(self._messages) and self._unread_marker_count > 0:
                self._insert_unread_marker()
        finally:
            self.messages.Thaw()

        available_keys = {
            self._message_focus_key(message)
            for message in self._messages
        }
        self._selected_message_keys = selected_keys & available_keys

        restore_focused_message = bool(selected_keys or had_message_focus)
        if previous_focus_index != wx.NOT_FOUND:
            self._focus_target_index = self._row_index_for_focus_key(
                previous_focus_key,
                fallback_index=previous_focus_index,
            )
        elif had_message_focus:
            if self._unread_marker_index is not None:
                self._focus_target_index = self._unread_marker_index
            elif self._message_rows:
                self._focus_target_index = len(self._message_rows) - 1
        elif self._unread_marker_index is not None:
            self._focus_target_index = self._unread_marker_index
        elif self._message_rows:
            self._focus_target_index = len(self._message_rows) - 1

        self._focused_message_row_index = self._focus_target_index

        if restore_focused_message:
            wx.CallAfter(
                self._restore_message_view_state,
                selected_keys,
                previous_focus_key,
                previous_focus_index,
                had_message_focus,
            )
        self._update_message_action_buttons()

    def prepend_history_messages(self, messages: list[Message], unread_count: int = 0) -> bool:
        """Insert a bounded older page without rebuilding a large native list.

        Keep native selection/focus and scroll anchored to the existing rows.
        Reordered/replaced histories still use the normal reconciliation path.
        """
        added = len(messages) - len(self._messages)
        if (
            len(messages) < 500
            or not self._messages
            or added < 0
            or added > 100
            or unread_count != self._unread_marker_count
            or any(
                old is not new for old, new in zip(self._messages, messages[added:], strict=True)
            )
        ):
            return False
        if added == 0:
            return True

        prefix: list[Message | str] = []
        previous_date: date | None = None
        for message in messages[:added]:
            message_date = self._message_local_datetime(message).date()
            if message_date != previous_date:
                prefix.append(f"{DATE_SEPARATOR_PREFIX}{message_date.isoformat()}")
                previous_date = message_date
            prefix.append(message)
        duplicate_date = bool(
            self._message_rows
            and self._message_rows[0] == f"{DATE_SEPARATOR_PREFIX}{previous_date.isoformat()}"
        )
        removed_header_state = (
            self.messages.GetItemState(0, wx.LIST_STATE_SELECTED | wx.LIST_STATE_FOCUSED)
            if duplicate_date else 0
        )
        header_index = prefix.index(self._message_rows[0]) if duplicate_date else None
        top = self.messages.GetTopItem()
        top_y = self.messages.GetItemRect(top).y if top >= 0 else None
        removed = int(duplicate_date)
        shift = len(prefix) - removed
        self.messages.Freeze()
        try:
            if duplicate_date:
                self.messages.DeleteItem(0)
            self._messages = list(messages)
            self._message_rows = prefix + self._message_rows[removed:]
            self._message_row_indexes = {
                key: index + shift for key, index in self._message_row_indexes.items()
            }
            for name in (
                "_unread_marker_index", "_focus_target_index", "_focused_message_row_index",
                "_current_audio_row_index", "_pending_audio_row_index",
            ):
                index = getattr(self, name, None)
                if index is not None:
                    new_index = header_index if duplicate_date and index == 0 else index + shift
                    setattr(self, name, new_index)
            for index, row in enumerate(prefix):
                if isinstance(row, Message):
                    self._message_row_indexes[id(row)] = index
                    self.messages.InsertItem(
                        index,
                        self._format_message_row_for_list(index, row),
                        self._thumbnail_index_for_message(row),
                    )
                    self._style_message_item(index)
                else:
                    row_date = date.fromisoformat(row.removeprefix(DATE_SEPARATOR_PREFIX))
                    self.messages.InsertItem(index, self._format_date_separator(row_date), -1)
                    self.messages.SetItemTextColour(index, YELLOW)
                    self.messages.SetItemBackgroundColour(index, SECTION_BLUE)
            if removed_header_state:
                self.messages.SetItemState(
                    header_index, removed_header_state,
                    wx.LIST_STATE_SELECTED | wx.LIST_STATE_FOCUSED,
                )
            if top_y is not None:
                self.messages.ScrollList(0, self.messages.GetItemRect(top + shift).y - top_y)
        finally:
            self.messages.Thaw()
        self._update_message_action_buttons()
        return True

    def _restore_message_view_state(
        self,
        selected_keys: set[tuple[object, ...]],
        focused_key: tuple[object, ...] | None,
        fallback_index: int,
        had_message_focus: bool,
    ) -> None:
        self._selected_message_keys = set(selected_keys)
        self._sync_native_message_selection()

        focus_index = self._row_index_for_focus_key(focused_key, fallback_index)
        if (
            self._focus_target_index is not None
            and focus_index is not None
            and self._focus_target_index != focus_index
        ):
            return
        if focus_index is not None:
            self._focused_message_row_index = focus_index
            if not selected_keys and had_message_focus:
                self.messages.Select(focus_index, True)
            self.messages.SetItemState(
                focus_index,
                wx.LIST_STATE_FOCUSED,
                wx.LIST_STATE_FOCUSED,
            )
            if had_message_focus:
                self.messages.EnsureVisible(focus_index)
        if had_message_focus:
            self.messages.SetFocus()
        self._refresh_message_selection_labels()
        self._update_message_action_buttons()

    def append_message(self, message: Message) -> None:
        follow_new_message = self._should_follow_appended_message()
        self._insert_date_separator_if_needed(message, self._last_message_date())
        self._messages.append(message)
        index = self._append_message_row(message)
        if self._unread_marker_index is None:
            self._focus_target_index = index
        if follow_new_message:
            self.messages.EnsureVisible(index)

    def insert_message_sorted(self, message: Message) -> None:
        """Add a message without putting a historical recovery at the end."""

        if not self._messages or self._message_order_key(message) >= self._message_order_key(
            self._messages[-1]
        ):
            self.append_message(message)
            return

        messages = sorted(
            [*self._messages, message],
            key=self._message_order_key,
        )
        self.set_messages(messages, unread_count=self._unread_marker_count)

    @staticmethod
    def _message_order_key(message: Message) -> float:
        try:
            return message.sent_at.timestamp()
        except (AttributeError, OSError, OverflowError, ValueError):
            return 0.0

    def focus_composer(self) -> None:
        self.compose.SetFocus()

    @property
    def remote_actions_enabled(self) -> bool:
        return self._remote_actions_enabled

    def set_remote_actions_enabled(self, enabled: bool) -> None:
        self._remote_actions_enabled = enabled
        if hasattr(self, "call_button"):
            self._refresh_call_button()
        recording = self.pause_recording_button.IsShown()
        self.compose.Enable(enabled and not recording)
        self.emoji_button.Enable(enabled and not recording)
        self.send_button.Enable(enabled)
        self.attach_button.Enable(enabled and not recording)
        self.sticker_button.Enable(enabled and not recording)
        self.load_older_button.Enable(enabled)
        self.view_once_audio.Enable(enabled)

    def focus_default_message_item(self) -> None:
        if self._focus_target_index is None:
            return

        item_count = self.messages.GetItemCount()
        if item_count <= 0:
            return

        index = min(self._focus_target_index, item_count - 1)
        self._focused_message_row_index = index
        if self._message_selection_mode:
            self.messages.SetItemState(index, wx.LIST_STATE_FOCUSED, wx.LIST_STATE_FOCUSED)
            self._sync_native_message_selection(index)
            self._refresh_message_selection_labels(index)
            self.messages.EnsureVisible(index)
            self._update_message_action_buttons(self._message_at_row(index))
            return
        if self.messages.GetFirstSelected() == index:
            return

        self._clear_message_selection()
        self.messages.SetItemState(
            index,
            wx.LIST_STATE_SELECTED | wx.LIST_STATE_FOCUSED,
            wx.LIST_STATE_SELECTED | wx.LIST_STATE_FOCUSED,
        )
        self.messages.EnsureVisible(index)
        self._update_message_action_buttons(self._message_at_row(index))

    def focus_message(self, message: Message) -> None:
        key = self._message_focus_key(message)
        index = self._row_index_for_focus_key(key, fallback_index=len(self._message_rows) - 1)
        if index is None:
            return

        self._focus_target_index = index
        self.focus_default_message_item()
        self.messages.SetFocus()
        self._update_message_action_buttons()

    def find_message_by_id(self, message_id: str) -> Message | None:
        if not message_id:
            return None
        return next(
            (
                message
                for message in self._messages
                if message.message_id == message_id or message.displayed_marker_id == message_id
            ),
            None,
        )

    def focus_quoted_message_button(self) -> bool:
        if not self.go_to_quoted_button.IsShown() or not self.go_to_quoted_button.IsEnabled():
            return False
        self.go_to_quoted_button.SetFocus()
        return True

    def clear_unread_marker(self) -> None:
        if self._unread_marker_index is None:
            return

        marker_index = self._unread_marker_index
        self._unread_marker_index = None
        self._unread_marker_count = 0

        target_row_index: int | None = None
        if (
            0 <= marker_index < len(self._message_rows)
            and self._message_rows[marker_index] == UNREAD_MARKER_ROW
        ):
            target_row_index = marker_index
        elif UNREAD_MARKER_ROW in self._message_rows:
            target_row_index = self._message_rows.index(UNREAD_MARKER_ROW)

        if target_row_index is not None:
            del self._message_rows[target_row_index]
            if hasattr(self.messages, "DeleteItem"):
                item_count_getter = getattr(self.messages, "GetItemCount", None)
                item_count = (
                    item_count_getter()
                    if callable(item_count_getter)
                    else target_row_index + 1
                )
                if item_count > target_row_index:
                    self.messages.DeleteItem(target_row_index)
            indexes = getattr(self, "_message_row_indexes", None)
            if indexes:
                self._message_row_indexes = {
                    msg_id: idx - 1 if idx > target_row_index else idx
                    for msg_id, idx in indexes.items()
                    if idx != target_row_index
                }
            marker_index = target_row_index

        if self._focus_target_index is not None:
            if self._focus_target_index == marker_index:
                self._focus_target_index = None
            elif self._focus_target_index > marker_index:
                self._focus_target_index -= 1

        if self._focused_message_row_index is not None:
            if self._focused_message_row_index == marker_index:
                self._focused_message_row_index = None
            elif self._focused_message_row_index > marker_index:
                self._focused_message_row_index -= 1

        self._update_message_action_buttons()

    def unread_marker_count(self) -> int:
        return self._unread_marker_count

    def consume_composed_message(self) -> str:
        body = self.compose.GetValue().strip()
        if body:
            self.compose.Clear()
            self.hide_mention_suggestions()
            self.update_send_button_state()
        return body

    def show_mention_suggestions(self, labels: list[str]) -> None:
        if not labels:
            self.hide_mention_suggestions()
            return

        self.mention_suggestions.Set(labels)
        self.mention_suggestions.SetSelection(0)
        self.mention_suggestions.Show()
        self.Layout()

    def hide_mention_suggestions(self) -> None:
        if hasattr(self, "mention_suggestions") and self.mention_suggestions.IsShown():
            self.mention_suggestions.Hide()
            self.Layout()

    def has_mention_suggestions(self) -> bool:
        return self.mention_suggestions.IsShown() and self.mention_suggestions.GetCount() > 0

    def selected_mention_suggestion_index(self) -> int:
        return self.mention_suggestions.GetSelection()

    def move_mention_suggestion(self, offset: int) -> int:
        count = self.mention_suggestions.GetCount()
        if count <= 0:
            return wx.NOT_FOUND

        selected = self.mention_suggestions.GetSelection()
        if selected == wx.NOT_FOUND:
            selected = 0
        selected = (selected + offset) % count
        self.mention_suggestions.SetSelection(selected)
        return selected

    def mention_insertion_point(self) -> int:
        # wx/MSW offsets include UTF-16 surrogate pairs and CRLF line endings;
        # Python slices and XMPP mention ranges use Unicode code points instead.
        return len(self.compose.GetRange(0, self.compose.GetInsertionPoint()))

    def replace_mention_query(self, start: int, end: int, value: str) -> None:
        text = self.compose.GetValue()
        self.compose.SetValue(f"{text[:start]}{value}{text[end:]}")
        prefix = text[:start] + value
        position = len(prefix)
        if wx.Platform == "__WXMSW__":
            position = len(prefix.encode("utf-16-le")) // 2 + prefix.count("\n")
        self.compose.SetInsertionPoint(position)
        self.compose.SetFocus()
        self.hide_mention_suggestions()

    def has_composed_text(self) -> bool:
        return bool(self.compose.GetValue().strip())

    def update_send_button_state(self, recording: bool = False, paused: bool = False) -> None:
        if recording:
            self.send_button.SetLabel("&Detener y enviar")
            self.pause_recording_button.SetLabel("Reanudar" if paused else "Pausar")
            return

        if self.has_composed_text():
            self.send_button.SetLabel("&Enviar")
        else:
            self.send_button.SetLabel("&Grabar audio")

    def set_recording_state(self, recording: bool, paused: bool = False) -> None:
        actions_enabled = getattr(self, "_remote_actions_enabled", True)
        self.compose.Enable(actions_enabled and not recording)
        self.emoji_button.Enable(actions_enabled and not recording)
        send_button = getattr(self, "send_button", None)
        if send_button is not None:
            send_button.Enable(actions_enabled)
        self.attach_button.Enable(actions_enabled and not recording)
        self.sticker_button.Enable(actions_enabled and not recording)
        self.pause_recording_button.Show(recording)
        self.cancel_recording_button.Show(recording)
        self.view_once_audio.Show(recording)
        self.view_once_audio.Enable(actions_enabled)
        if not recording:
            self.view_once_audio.SetValue(False)
        self.update_send_button_state(recording, paused)
        self.Layout()

    def insert_reply_quote(self, message: Message) -> None:
        sender = "Tú" if message.outgoing else self._sender_label(message)
        self._replying = True
        self.compose_label.SetLabel(f"Respondiendo a {sender}:")
        self.compose.SetFocus()

    def begin_editing(self, message: Message) -> None:
        self._editing = True
        self.compose.SetValue(message.body)
        self.compose.SetInsertionPointEnd()
        recipient = self.current_chat.name if self.current_chat else "el chat"
        self.compose_label.SetLabel(f"Editando mensaje para {recipient}:")
        self.compose.SetFocus()

    def clear_editing(self) -> None:
        self._editing = False
        self._set_compose_label_for_chat()

    def clear_reply_quote(self) -> None:
        self._replying = False
        self._set_compose_label_for_chat()

    def has_reply_context(self) -> bool:
        return self._replying

    def _set_compose_label_for_chat(self) -> None:
        if self.current_chat is None:
            self.compose_label.SetLabel("Escribir un mensaje:")
            return

        self.compose_label.SetLabel(f"Escribir un mensaje para {self.current_chat.name}:")

    def open_selected_message_reader(self) -> bool:
        message = self.selected_message()
        if message is None:
            return False

        return self.open_message_reader(message)

    def open_message_reader(self, message: Message) -> bool:
        dialog = MessageReaderDialog(
            self,
            title="Mensaje",
            body=self._format_message_for_reader(message),
        )
        try:
            dialog.ShowModal()
        finally:
            dialog.Destroy()
        return True

    def selected_message(self) -> Message | None:
        if self._message_selection_mode:
            focused_index = getattr(self, "_focused_message_row_index", None)
            if focused_index is not None:
                message = self._message_at_row(focused_index)
                if message is not None:
                    return message

            focused_index = self.messages.GetNextItem(
                -1,
                wx.LIST_NEXT_ALL,
                wx.LIST_STATE_FOCUSED,
            )
            if focused_index != wx.NOT_FOUND:
                self._focused_message_row_index = focused_index
                message = self._message_at_row(focused_index)
                if message is not None:
                    return message

        index = self.messages.GetFirstSelected()
        if index == wx.NOT_FOUND or index >= len(self._message_rows):
            return None

        row = self._message_rows[index]
        return row if isinstance(row, Message) else None

    def focused_message(self) -> Message | None:
        focused_index = getattr(self, "_focused_message_row_index", None)
        if focused_index is not None:
            message = self._message_at_row(focused_index)
            if message is not None:
                return message

        focused_index = self.messages.GetNextItem(
            -1,
            wx.LIST_NEXT_ALL,
            wx.LIST_STATE_FOCUSED,
        )
        if focused_index != wx.NOT_FOUND:
            self._focused_message_row_index = focused_index
            message = self._message_at_row(focused_index)
            if message is not None:
                return message
        return self.selected_message()

    def selected_messages(self) -> list[Message]:
        if self._message_selection_mode:
            selected_keys = getattr(self, "_selected_message_keys", set())
            return [
                message
                for message in self._messages
                if self._message_focus_key(message) in selected_keys
            ]

        selected_ids: set[int] = set()
        index = self.messages.GetNextItem(-1, wx.LIST_NEXT_ALL, wx.LIST_STATE_SELECTED)
        while index != wx.NOT_FOUND:
            message = self._message_at_row(index)
            if message is not None:
                selected_ids.add(id(message))
            index = self.messages.GetNextItem(index, wx.LIST_NEXT_ALL, wx.LIST_STATE_SELECTED)
        return [message for message in self._messages if id(message) in selected_ids]

    @property
    def message_selection_mode(self) -> bool:
        return self._message_selection_mode

    def begin_message_selection(self) -> bool:
        message = self.focused_message()
        if message is None:
            return False
        self._message_selection_mode = True
        selected_keys = getattr(self, "_selected_message_keys", None)
        if selected_keys is None:
            selected_keys = self._selected_message_keys = set()
        index = self._row_index_for_focus_key(
            self._message_focus_key(message),
            fallback_index=0,
        )
        selected_keys.add(self._message_focus_key(message))
        if index is not None:
            self._focused_message_row_index = index
            self._sync_native_message_selection(index)
        self._refresh_message_selection_labels(index)
        self._update_message_action_buttons(message)
        self._announce_focused_message_selection(
            message,
            "Modo de selección activado",
            index=index,
        )
        return True

    def toggle_focused_message_selection(self) -> bool:
        message = self.focused_message()
        if message is None:
            return False
        self._message_selection_mode = True
        selected_keys = getattr(self, "_selected_message_keys", None)
        if selected_keys is None:
            selected_keys = self._selected_message_keys = set()
        index = self._row_index_for_focus_key(
            self._message_focus_key(message),
            fallback_index=0,
        )
        if index is None:
            return False
        self._focused_message_row_index = index
        message_key = self._message_focus_key(message)
        if message_key in selected_keys:
            selected_keys.remove(message_key)
        else:
            selected_keys.add(message_key)
        if not self.selected_messages():
            self._message_selection_mode = False
            selected_keys.clear()
        self._sync_native_message_selection(index)
        self._refresh_message_selection_labels(index)
        self._update_message_action_buttons(message)
        if self._message_selection_mode:
            self._announce_focused_message_selection(message, index=index)
        else:
            self._speaker.speak(
                f"No seleccionado. {self._format_message_for_reader(message)}. "
                "Modo de selección desactivado"
            )
        return True

    def cancel_message_selection(self) -> bool:
        was_active = self._message_selection_mode or bool(self.selected_messages())
        self._message_selection_mode = False
        self._selected_message_keys = set()
        self._clear_message_selection()
        self._refresh_message_selection_labels()
        self._update_message_action_buttons()
        if was_active:
            self._speaker.speak("Modo de selección cancelado")
        return was_active

    def _announce_focused_message_selection(
        self,
        message: Message,
        prefix: str = "",
        index: int | None = None,
    ) -> None:
        count = (
            len(getattr(self, "_selected_message_keys", set()))
            if self._message_selection_mode
            else len(self.selected_messages())
        )
        if index is None:
            index = getattr(self, "_focused_message_row_index", None)
        if index is None or self._message_at_row(index) is not message:
            index = self._row_index_for_focus_key(
                self._message_focus_key(message),
                fallback_index=0,
            )
        selected = index is not None and (
            self._message_focus_key(message)
            in getattr(self, "_selected_message_keys", set())
        )
        state = "Seleccionado" if selected else "No seleccionado"
        count_text = f"{count} {'mensaje' if count == 1 else 'mensajes'} seleccionado"
        if count != 1:
            count_text += "s"
        parts = [
            part
            for part in (
                prefix,
                state,
                self._format_message_for_reader(message),
            )
            if part
        ]
        if count:
            parts.append(count_text)
        self._speaker.speak(". ".join(parts))

    def _refresh_message_selection_labels(self, index: int | None = None) -> None:
        if index is not None:
            self._refresh_message_selection_label(index)
            return

        for row_index, row in enumerate(self._message_rows):
            if isinstance(row, Message):
                self._refresh_message_selection_label(row_index)

    def _refresh_message_selection_label(self, index: int) -> None:
        row = self._message_at_row(index)
        if row is None:
            return
        row_text = (
            self._format_message_row_for_list(index, row)
            if hasattr(self, "_format_message_row_for_list")
            else self._format_message_row(row)
        )
        self.messages.SetItem(index, 0, row_text)

    def _sync_native_message_selection(self, index: int | None = None) -> None:
        selected_keys = getattr(self, "_selected_message_keys", set())
        if index is not None:
            row = self._message_at_row(index)
            if row is None:
                return
            selected = self._message_focus_key(row) in selected_keys
            current = bool(
                self.messages.GetItemState(index, wx.LIST_STATE_SELECTED)
            )
            if current != selected:
                self.messages.Select(index, selected)
            return

        for index, row in enumerate(self._message_rows):
            if not isinstance(row, Message):
                continue
            selected = self._message_focus_key(row) in selected_keys
            current = bool(
                self.messages.GetItemState(index, wx.LIST_STATE_SELECTED)
            )
            if current != selected:
                self.messages.Select(index, selected)

    def _format_message_row_for_list(self, index: int, message: Message) -> str:
        row = self._format_message_row(message)
        if not self._message_selection_mode:
            return row
        selected_keys = getattr(self, "_selected_message_keys", None)
        if selected_keys is None:
            selected = self.messages.GetItemState(index, wx.LIST_STATE_SELECTED)
        else:
            selected = self._message_focus_key(message) in selected_keys
        state = (
            "Seleccionado"
            if selected
            else "No seleccionado"
        )
        return f"{state}. {row}"

    def refresh_message(self, message: Message) -> None:
        indexes = getattr(self, "_message_row_indexes", None)
        if indexes is None:
            indexes = {}
            self._message_row_indexes = indexes
        index = indexes.get(id(message))
        if (
            index is None
            or index >= len(self._message_rows)
            or self._message_rows[index] is not message
        ):
            index = next(
                (
                    row_index
                    for row_index, current in enumerate(self._message_rows)
                    if current is message
                ),
                None,
            )
            if index is None:
                return
            indexes[id(message)] = index

        row_text = (
            self._format_message_row_for_list(index, message)
            if hasattr(self, "_format_message_row_for_list")
            else self._format_message_row(message)
        )
        self.messages.SetItem(index, 0, row_text)
        self._style_message_item(index)
        image_index = self._thumbnail_index_for_message(message)
        item = self.messages.GetItem(index)
        item.SetImage(image_index)
        self.messages.SetItem(item)

    def speak_selected_text_message(self) -> bool:
        message = self.selected_message()
        if message is None:
            return False

        return self.speak_text_message(message)

    def speak_text_message(self, message: Message) -> bool:
        has_readable_alt_text = bool(
            message.media_alt_text.strip() and (message.media_kind == "image" or message.is_sticker)
        )
        if message.audio_url or (message.media_url and not has_readable_alt_text):
            return False

        self._speaker.speak(self._format_message_for_reader(message))
        return True

    def play_selected_audio(self) -> bool:
        if getattr(self, "_message_selection_mode", False):
            return False
        index = self.messages.GetFirstSelected()
        if index == wx.NOT_FOUND or index >= len(self._message_rows):
            return False

        message = self._message_at_row(index)
        if (
            message is None
            or message.retracted
            or not (message.audio_url or message.media_kind == "audio")
        ):
            return False

        return self._play_audio_message(message, index)

    def play_audio_message(self, message: Message) -> bool:
        return self._play_audio_message(message, None)

    def play_selected_sound_sticker(self) -> bool:
        """Play a sound sticker's audio on demand; like WhatsApp, it never plays by itself."""
        if getattr(self, "_message_selection_mode", False):
            return False
        message = self.selected_message()
        if message is None or message.retracted or not is_sound_sticker_message(message):
            return False
        audio = sound_sticker_audio_path(message)
        if audio is None:
            if message.media_url and self.on_audio_download_requested is not None:
                self.on_audio_download_requested(message)
                self._speaker.speak("Descargando sticker con sonido")
                return True
            return False
        return self._play_audio_message(message, None, source_override=str(audio))

    def _play_audio_message(
        self,
        message: Message,
        row_index: int | None,
        source_override: str = "",
    ) -> bool:
        if message.retracted:
            return False
        sound_sticker = bool(source_override) and is_sound_sticker_message(message)
        if not (message.audio_url or message.media_kind == "audio" or sound_sticker):
            return False

        audio_source = source_override or self._audio_source(message)
        if not audio_source:
            if message.audio_url and self.on_audio_download_requested is not None:
                self._pending_audio_message = message
                self._pending_audio_row_index = row_index
                self.on_audio_download_requested(message)
                self._speaker.speak("Descargando audio")
                return True
            return False

        try:
            status = self._audio_player.play(audio_source)
        except MpvPlaybackError as exc:
            wx.MessageBox(str(exc), "Audio")
        else:
            self._speaker.speak("Pausado" if status == "paused" else "Reproduciendo")
            self._current_audio_source = audio_source
            if row_index is not None:
                self._schedule_audio_duration_update(row_index, audio_source)
            if status == "playing" and row_index is not None:
                self._current_audio_row_index = row_index
                self._audio_autoplay_timer.Start(500)
            else:
                self._current_audio_row_index = None
                self._audio_autoplay_timer.Stop()

        return True

    def audio_download_completed(self, message: Message) -> None:
        if self._pending_audio_message is not message:
            return

        row_index = self._pending_audio_row_index
        self._pending_audio_message = None
        self._pending_audio_row_index = None
        if row_index is not None:
            if self.selected_message() is message:
                self._play_audio_message(message, row_index)
            return
        self.play_audio_message(message)

    def play_media_from_server(self, message: Message) -> bool:
        if message.retracted:
            return False
        if message.audio_url or message.media_kind == "audio":
            source = message.audio_url or message.media_url
            if not source:
                return False
            return self._play_audio_message(message, None, source_override=source)
        if message.media_kind == "video":
            return self.play_video_from_server(message)
        return False

    def video_download_completed(self, message: Message) -> None:
        if self._pending_video_message is not message:
            return

        self._pending_video_message = None
        if local_media_path(message) is not None:
            self.play_video_message(message)

    def discard_message_media(self, message: Message, local_path: str = "") -> None:
        """Stop players that may still have a soon-to-be-deleted file open."""
        if self._pending_audio_message is message:
            self._pending_audio_message = None
            self._pending_audio_row_index = None
        if self._pending_video_message is message:
            self._pending_video_message = None

        source = local_path or self._audio_source(message)
        sources = {source} if source else set()
        if local_path:
            # A sound sticker plays its companion audio, which is deleted with the image.
            sources.update(str(path) for path in sound_audio_candidates(Path(local_path)))
        if self._current_audio_source and self._current_audio_source in sources:
            self._audio_autoplay_timer.Stop()
            self._current_audio_row_index = None
            self._current_audio_source = ""
            self._audio_player.close()
        if message.media_kind == "video":
            self._video_player.close()

    def play_selected_video(self) -> bool:
        if getattr(self, "_message_selection_mode", False):
            return False
        index = self.messages.GetFirstSelected()
        if index == wx.NOT_FOUND or index >= len(self._message_rows):
            return False

        message = self._message_at_row(index)
        if message is None:
            return False

        return self.play_video_message(message)

    def play_video_message(self, message: Message) -> bool:
        if message.retracted or message.media_kind != "video":
            return False

        path = local_media_path(message)
        if path is None:
            if not message.media_url or self.on_video_download_requested is None:
                return False
            self._pending_video_message = message
            self.on_video_download_requested(message)
            path = local_media_path(message)
            source = str(path) if path is not None else message.media_url
        else:
            source = str(path)
        if not source:
            return False

        try:
            status = self._video_player.play(source)
        except MpvPlaybackError as exc:
            wx.MessageBox(str(exc), "Video")
            return True

        if self._pending_video_message is message:
            self._pending_video_message = None
        self._speaker.speak("Pausado" if status == "paused" else "Reproduciendo")
        return True

    def play_video_from_server(self, message: Message) -> bool:
        if message.retracted or message.media_kind != "video" or not message.media_url:
            return False

        try:
            status = self._video_player.play(message.media_url)
        except MpvPlaybackError as exc:
            wx.MessageBox(str(exc), "Video")
            return True

        self._speaker.speak("Pausado" if status == "paused" else "Reproduciendo")
        return True

    def cycle_selected_audio_speed(self) -> float | None:
        index = self.messages.GetFirstSelected()
        if index == wx.NOT_FOUND or index >= len(self._message_rows):
            return None

        message = self._message_at_row(index)
        if (
            message is None
            or message.retracted
            or not (message.audio_url or message.media_kind == "audio")
        ):
            return None

        audio_source = self._audio_source(message)
        if not audio_source:
            return None

        try:
            speed = self._audio_player.cycle_speed(audio_source)
        except MpvPlaybackError as exc:
            wx.MessageBox(str(exc), "Audio")
            return None

        self._speaker.speak(f"Velocidad {speed:g}x")
        if self.on_audio_speed_changed is not None:
            self.on_audio_speed_changed(speed)
        self._schedule_audio_duration_update(index, audio_source)
        return speed

    def seek_selected_audio_percent(self, delta_percent: int) -> int | None:
        index = self.messages.GetFirstSelected()
        if index == wx.NOT_FOUND or index >= len(self._message_rows):
            return None

        message = self._message_at_row(index)
        if (
            message is None
            or message.retracted
            or not (message.audio_url or message.media_kind == "audio")
        ):
            return None

        audio_source = self._audio_source(message)
        if not audio_source:
            return None

        try:
            percent = self._audio_player.seek_percent(audio_source, delta_percent)
        except MpvPlaybackError as exc:
            wx.MessageBox(str(exc), "Audio")
            return None

        self._current_audio_row_index = index
        self._current_audio_source = audio_source
        self._audio_autoplay_timer.Start(500)
        self._speaker.speak(f"{percent} por ciento")
        return percent

    def adjust_selected_media_volume(self, delta: int) -> int | None:
        index = self.messages.GetFirstSelected()
        if index == wx.NOT_FOUND or index >= len(self._message_rows):
            return None

        message = self._message_at_row(index)
        if message is None or message.retracted:
            return None

        if message.media_kind == "audio":
            source = self._audio_source(message)
            player = self._audio_player
        elif message.media_kind == "video":
            source = str(local_media_path(message) or message.media_url)
            player = self._video_player
        else:
            return None
        if not source:
            return None
        if not player.has_current_source(source):
            return None

        try:
            volume = player.adjust_volume(source, delta)
        except MpvPlaybackError as exc:
            wx.MessageBox(str(exc), "Volumen")
            return None

        self._speaker.speak(f"Volumen {volume} por ciento")
        return volume

    def _on_audio_autoplay_timer(self, _event: wx.TimerEvent) -> None:
        index = self._current_audio_row_index
        if index is None or index >= len(self._message_rows):
            self._audio_autoplay_timer.Stop()
            return

        message = self._message_at_row(index)
        if message is None:
            self._audio_autoplay_timer.Stop()
            return

        audio_source = self._current_audio_source or self._audio_source(message)
        if not audio_source:
            self._audio_autoplay_timer.Stop()
            return

        if not self._audio_player.is_finished(audio_source):
            return

        next_index, next_message = self._next_audio_message(index + 1)
        if next_index is None or next_message is None:
            self._audio_autoplay_timer.Stop()
            return

        self._clear_message_selection()
        self.messages.SetItemState(
            next_index,
            wx.LIST_STATE_SELECTED | wx.LIST_STATE_FOCUSED,
            wx.LIST_STATE_SELECTED | wx.LIST_STATE_FOCUSED,
        )
        self.messages.EnsureVisible(next_index)
        next_audio_source = self._audio_source(next_message)
        if not next_audio_source:
            self._audio_autoplay_timer.Stop()
            return
        try:
            self._audio_player.play(next_audio_source)
        except MpvPlaybackError as exc:
            self._audio_autoplay_timer.Stop()
            wx.MessageBox(str(exc), "Audio")
            return

        self._current_audio_row_index = next_index
        self._current_audio_source = next_audio_source
        self._speaker.speak("Reproduciendo")
        self._schedule_audio_duration_update(next_index, next_audio_source)

    def _next_audio_message(self, start_index: int) -> tuple[int | None, Message | None]:
        for index in range(start_index, len(self._message_rows)):
            message = self._message_at_row(index)
            if message is None:
                continue
            if not message.retracted and message.audio_url:
                return index, message
            return None, None

        return None, None

    @staticmethod
    def _audio_source(message: Message) -> str:
        if message.retracted or not (message.audio_url or message.media_kind == "audio"):
            return ""
        path = local_media_path(message)
        if path is not None:
            return str(path)

        return ""

    def close_audio(self) -> None:
        self._audio_autoplay_timer.Stop()
        self._current_audio_source = ""
        self._audio_player.close()
        self._video_player.close()

    def current_audio_speed(self) -> float:
        return self._audio_player.speed

    def _layout(self) -> None:
        header = wx.BoxSizer(wx.HORIZONTAL)
        header.Add(self.back_button, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 8)
        header.Add(self.contact_info_button, 1, wx.TOP | wx.BOTTOM | wx.ALIGN_CENTER_VERTICAL, 8)
        header.Add(self.call_button, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 8)
        header.Add(self.search_button, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 8)
        header.Add(self.load_older_button, 0, wx.ALL | wx.ALIGN_CENTER_VERTICAL, 8)

        box = wx.BoxSizer(wx.VERTICAL)
        box.Add(header, 0, wx.EXPAND)
        self.messages_label = wx.StaticText(self, label="Mensajes")
        box.Add(self.messages_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)
        message_area = wx.BoxSizer(wx.HORIZONTAL)
        message_area.Add(self.messages, 1, wx.ALL | wx.EXPAND, 12)
        message_area.Add(
            self.go_to_quoted_button,
            0,
            wx.TOP | wx.RIGHT | wx.ALIGN_TOP,
            12,
        )
        message_area.Add(
            self.vote_in_poll_button,
            0,
            wx.TOP | wx.RIGHT | wx.ALIGN_TOP,
            12,
        )
        for button in (self.answer_call_button, self.reject_call_button):
            message_area.Add(button, 0, wx.TOP | wx.RIGHT | wx.ALIGN_TOP, 12)
        suggestion_column = wx.BoxSizer(wx.VERTICAL)
        for button in self.approval_buttons + self.suggestion_buttons:
            suggestion_column.Add(button, 0, wx.BOTTOM | wx.EXPAND, 4)
        message_area.Add(suggestion_column, 0, wx.TOP | wx.RIGHT | wx.ALIGN_TOP, 12)
        self.forward_selected_button = wx.Button(self, label="Reenviar selección")
        self.copy_selected_button = wx.Button(self, label="Copiar selección")
        self.delete_selected_button = wx.Button(self, label="Eliminar selección")
        self.forward_selected_button.SetName("Reenviar mensajes seleccionados")
        self.copy_selected_button.SetName("Copiar mensajes seleccionados")
        self.delete_selected_button.SetName("Eliminar mensajes seleccionados")
        for button in (
            self.forward_selected_button,
            self.copy_selected_button,
            self.delete_selected_button,
        ):
            button.Hide()
            message_area.Add(button, 0, wx.TOP | wx.RIGHT | wx.ALIGN_TOP, 12)
        box.Add(message_area, 1, wx.EXPAND)
        self.messages.InsertColumn(0, "Mensajes", width=820)
        self.messages.AssignImageList(self._thumbnail_images, wx.IMAGE_LIST_SMALL)

        self.compose_label = wx.StaticText(self, label="Mensaje:")
        box.Add(self.compose_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 12)

        self.mention_suggestions = wx.ListBox(self, style=wx.LB_SINGLE)
        self.mention_suggestions.SetName("Sugerencias de menciones")
        self.mention_suggestions.SetToolTip(
            "Usa flecha arriba o abajo y Tab o Enter para elegir una mención."
        )
        self.mention_suggestions.Hide()
        box.Add(self.mention_suggestions, 0, wx.LEFT | wx.RIGHT | wx.TOP | wx.EXPAND, 12)

        composer = wx.BoxSizer(wx.HORIZONTAL)
        self.compose = EmoticonTextCtrl(self, style=wx.TE_MULTILINE)
        self.compose.SetToolTip("Escribe el mensaje para el chat seleccionado.")
        composer.Add(self.compose, 1, wx.EXPAND | wx.RIGHT, 8)

        self.emoji_button = wx.Button(self, label="&Emojis…")
        self.emoji_button.SetName("Insertar emoji")
        self.emoji_button.SetToolTip("Busca emojis, favoritos y recientes. Control+Mayús+E.")
        self.emoji_button.Enable(False)
        composer.Add(self.emoji_button, 0, wx.EXPAND | wx.RIGHT, 8)
        self.send_button = wx.Button(self, label="Enviar")
        self.send_button.Enable(False)
        composer.Add(self.send_button, 0, wx.EXPAND | wx.RIGHT, 8)
        self.attach_button = wx.Button(self, label="&Adjuntar")
        self.attach_button.Enable(False)
        self.sticker_button = wx.Button(self, label="Enviar &sticker...")
        self.sticker_button.SetToolTip("Selecciona una imagen para enviarla como sticker.")
        self.sticker_button.Enable(False)
        self.pause_recording_button = wx.Button(self, label="Pausar")
        self.cancel_recording_button = wx.Button(self, label="Cancelar")
        self.view_once_audio = wx.CheckBox(self, label="Audio de una sola escucha")
        self.view_once_audio.SetToolTip(
            "Envía la próxima nota de voz para una sola escucha en WhatsApp."
        )
        self.pause_recording_button.Hide()
        self.cancel_recording_button.Hide()
        self.view_once_audio.Hide()
        composer.Add(self.attach_button, 0, wx.EXPAND | wx.RIGHT, 8)
        composer.Add(self.sticker_button, 0, wx.EXPAND | wx.RIGHT, 8)
        composer.Add(self.pause_recording_button, 0, wx.EXPAND | wx.RIGHT, 8)
        composer.Add(self.cancel_recording_button, 0, wx.EXPAND | wx.RIGHT, 8)
        composer.Add(self.view_once_audio, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)

        box.Add(composer, 0, wx.ALL | wx.EXPAND, 12)
        self.SetSizer(box)
        apply_theme(self)
        self.messages.Bind(wx.EVT_SET_FOCUS, self._on_messages_focus)
        self.messages.Bind(wx.EVT_LIST_ITEM_SELECTED, self._on_message_selected)
        self.messages.Bind(wx.EVT_LIST_ITEM_FOCUSED, self._on_message_focused)
        self.messages.Bind(wx.EVT_SIZE, self._on_messages_size)
        self.go_to_quoted_button.Bind(wx.EVT_BUTTON, self._on_go_to_quoted_message)
        self.vote_in_poll_button.Bind(wx.EVT_BUTTON, self._on_vote_in_poll)
        self.answer_call_button.Bind(
            wx.EVT_BUTTON, lambda _event: self._on_voice_message_action("answer")
        )
        self.reject_call_button.Bind(
            wx.EVT_BUTTON, lambda _event: self._on_voice_message_action("reject")
        )
        for index, button in enumerate(self.suggestion_buttons):
            button.Bind(
                wx.EVT_BUTTON,
                lambda _event, index=index: self._on_assistant_suggestion(index),
            )
        for index, button in enumerate(self.approval_buttons):
            button.Bind(
                wx.EVT_BUTTON,
                lambda _event, index=index: self._on_assistant_approval(index),
            )
        self.forward_selected_button.Bind(
            wx.EVT_BUTTON,
            lambda _event: self.on_forward_selected_messages()
            if self.on_forward_selected_messages is not None
            else None,
        )
        self.copy_selected_button.Bind(
            wx.EVT_BUTTON,
            lambda _event: self.on_copy_selected_messages()
            if self.on_copy_selected_messages is not None
            else None,
        )
        self.delete_selected_button.Bind(
            wx.EVT_BUTTON,
            lambda _event: self.on_delete_selected_messages()
            if self.on_delete_selected_messages is not None
            else None,
        )
        wx.CallAfter(self._fit_message_column)

    def _on_messages_size(self, event: wx.SizeEvent) -> None:
        if not self._message_column_resize_pending:
            self._message_column_resize_pending = True
            wx.CallAfter(self._fit_message_column)
        event.Skip()

    def _fit_message_column(self) -> None:
        self._message_column_resize_pending = False
        if self.messages.GetColumnCount() == 0:
            return

        client_width = self.messages.GetClientSize().width
        if client_width <= 0:
            return

        scrollbar_width = wx.SystemSettings.GetMetric(wx.SYS_VSCROLL_X)
        self.messages.SetColumnWidth(0, max(1, client_width - scrollbar_width - 4))

    def _on_messages_focus(self, event: wx.FocusEvent) -> None:
        if self.messages.GetFirstSelected() == wx.NOT_FOUND:
            wx.CallAfter(self.focus_default_message_item)
        event.Skip()

    def _on_message_selected(self, event: wx.ListEvent) -> None:
        index = getattr(event, "GetIndex", lambda: wx.NOT_FOUND)()
        if index != wx.NOT_FOUND:
            self._focused_message_row_index = index
        message = self._message_at_row(index) if index != wx.NOT_FOUND else None
        if self._message_selection_mode and message is not None:
            self._sync_native_message_selection(index)
        self._update_message_action_buttons(message)
        event.Skip()

    def _on_message_focused(self, event: wx.ListEvent) -> None:
        get_index = getattr(event, "GetIndex", lambda: wx.NOT_FOUND)
        index = get_index()
        if index != wx.NOT_FOUND:
            self._focused_message_row_index = index
        if self._message_selection_mode:
            message_at_row = getattr(self, "_message_at_row", lambda _index: None)
            message = message_at_row(index)
            if message is not None:
                self._sync_native_message_selection(index)
                self._refresh_message_selection_labels(index)
                self._announce_focused_message_selection(message, index=index)
                self._update_message_action_buttons(message)
        event.Skip()

    def _on_go_to_quoted_message(self, _event: wx.CommandEvent) -> None:
        message = self.selected_message()
        if message is None or not self._can_go_to_quoted_message(message):
            self._update_message_action_buttons()
            return
        if self.on_go_to_quoted_message is not None:
            self.on_go_to_quoted_message(message)

    def _on_vote_in_poll(self, _event: wx.CommandEvent) -> None:
        message = self.selected_message()
        if message is None or message.poll is None or message.retracted:
            self._update_message_action_buttons()
            return
        if self.on_vote_in_poll is not None:
            self.on_vote_in_poll(message)

    def _on_voice_message_action(self, action: str) -> None:
        message = self.selected_message()
        can_answer = getattr(self, "can_answer_voice_message", None)
        callback = getattr(self, "on_voice_message_action", None)
        if message is not None and can_answer is not None and can_answer(message):
            if callback is not None:
                callback(action, message)
        self._update_message_action_buttons()

    def refresh_voice_message_actions(self) -> None:
        self._update_message_action_buttons()

    def _update_message_action_buttons(self, message: Message | None = None) -> None:
        selected_count = (
            len(getattr(self, "_selected_message_keys", set()))
            if self._message_selection_mode
            else 0
        )
        show_selection_actions = self._message_selection_mode and selected_count > 0
        message = message or self.selected_message()
        show_quote = (
            not show_selection_actions
            and message is not None
            and self._can_go_to_quoted_message(message)
        )
        show_vote = (
            not show_selection_actions
            and message is not None
            and message.poll is not None
            and not message.retracted
        )
        layout_needed = False
        if self.go_to_quoted_button.IsShown() != show_quote:
            self.go_to_quoted_button.Show(show_quote)
            layout_needed = True
        if self.vote_in_poll_button.IsShown() != show_vote:
            self.vote_in_poll_button.Show(show_vote)
            layout_needed = True
        self.go_to_quoted_button.Enable(show_quote)
        self.vote_in_poll_button.Enable(show_vote)
        can_answer = getattr(self, "can_answer_voice_message", None)
        show_call_actions = bool(
            not show_selection_actions and message is not None
            and can_answer is not None and can_answer(message)
        )
        call_buttons = (
            getattr(self, "answer_call_button", None),
            getattr(self, "reject_call_button", None),
        )
        focus = wx.Window.FindFocus() if not show_call_actions and all(call_buttons) else None
        for button in call_buttons:
            if button is None:
                continue
            if button.IsShown() != show_call_actions:
                if not show_call_actions and focus is button:
                    self.messages.SetFocus()
                button.Show(show_call_actions)
                layout_needed = True
            button.Enable(show_call_actions)
        for button in (
            self.forward_selected_button,
            self.copy_selected_button,
            self.delete_selected_button,
        ):
            if button.IsShown() != show_selection_actions:
                button.Show(show_selection_actions)
                layout_needed = True
            button.Enable(show_selection_actions)
        approval = None if show_selection_actions else assistant_approval(message)
        if self._update_approval_buttons(approval):
            layout_needed = True
        prompts = () if show_selection_actions else assistant_suggestions(message)
        if self._update_suggestion_buttons(prompts):
            layout_needed = True
        if show_selection_actions:
            self.forward_selected_button.SetLabel(f"Reenviar ({selected_count})")
            self.copy_selected_button.SetLabel(f"Copiar ({selected_count})")
            self.delete_selected_button.SetLabel(f"Eliminar ({selected_count})")
        if layout_needed:
            self.Layout()

    def _update_suggestion_buttons(self, prompts: tuple[str, ...]) -> bool:
        """Show one button per assistant suggestion; return True if layout changed."""
        buttons = getattr(self, "suggestion_buttons", [])
        if not buttons:
            return False
        prompts = prompts[: len(buttons)]
        changed = False
        focus = wx.Window.FindFocus()
        for index, button in enumerate(buttons):
            visible = index < len(prompts)
            if visible:
                prompt = prompts[index]
                label = prompt if len(prompt) <= 80 else prompt[:79].rstrip() + "…"
                # "&" would become a mnemonic; escape it so the label reads literally.
                label = label.replace("&", "&&")
                if button.GetLabel() != label:
                    button.SetLabel(label)
                    changed = True
                button.SetName(f"Sugerencia {index + 1} de {len(prompts)}: {prompt}")
            if button.IsShown() != visible:
                if not visible and focus is button:
                    self.messages.SetFocus()
                button.Show(visible)
                changed = True
            button.Enable(visible)
        self._suggestion_prompts = prompts
        return changed

    def _update_approval_buttons(self, approval: AssistantApproval | None) -> bool:
        """Show one button per option of a pending approval; return True if layout changed."""
        buttons = getattr(self, "approval_buttons", [])
        if not buttons:
            return False
        options = approval.options[: len(buttons)] if approval is not None else ()
        changed = False
        focus = wx.Window.FindFocus()
        for index, button in enumerate(buttons):
            visible = index < len(options)
            if visible:
                option = options[index]
                label = option if len(option) <= 80 else option[:79].rstrip() + "…"
                label = label.replace("&", "&&")
                if button.GetLabel() != label:
                    button.SetLabel(label)
                    changed = True
                button.SetName(
                    f"Aprobación de Muse, opción {index + 1} de {len(options)}: {option}"
                )
            if button.IsShown() != visible:
                if not visible and focus is button:
                    self.messages.SetFocus()
                button.Show(visible)
                changed = True
            button.Enable(visible)
        self._shown_approval = approval if options else None
        return changed

    def _on_assistant_approval(self, index: int) -> None:
        message = self.selected_message()
        approval = assistant_approval(message)
        callback = getattr(self, "on_assistant_approval", None)
        # Act only on the approval the buttons were built for, never a stale one.
        if (
            message is not None
            and approval is not None
            and callback is not None
            and approval == getattr(self, "_shown_approval", None)
            and index < len(approval.options)
        ):
            callback(message, approval, index)
        self._update_message_action_buttons()

    def _on_assistant_suggestion(self, index: int) -> None:
        message = self.selected_message()
        prompts = assistant_suggestions(message)
        callback = getattr(self, "on_assistant_suggestion", None)
        # Send only what the focused message still offers, never a stale label.
        if (
            message is not None
            and callback is not None
            and index < len(prompts)
            and prompts == self._suggestion_prompts
        ):
            callback(message, prompts[index])
        self._update_message_action_buttons()

    def _can_go_to_quoted_message(self, message: Message) -> bool:
        callback = getattr(self, "can_go_to_quoted_message", None)
        if callback is not None:
            return callback(message)
        return self.find_message_by_id(message.reply_to_id) is not None

    def _message_at_row(self, index: int) -> Message | None:
        if index < 0 or index >= len(self._message_rows):
            return None

        row = self._message_rows[index]
        return row if isinstance(row, Message) else None

    def _row_focus_key(self, index: int) -> tuple[object, ...] | None:
        if index == wx.NOT_FOUND or index < 0 or index >= len(self._message_rows):
            return None

        row = self._message_rows[index]
        if isinstance(row, Message):
            return self._message_focus_key(row)
        if isinstance(row, str):
            return ("row", row)
        return None

    def _row_index_for_focus_key(
        self,
        key: tuple[object, ...] | None,
        fallback_index: int,
    ) -> int | None:
        if not self._message_rows:
            return None

        if key is not None:
            for index, row in enumerate(self._message_rows):
                if isinstance(row, Message) and key == self._message_focus_key(row):
                    return index
                if isinstance(row, str) and key == ("row", row):
                    return index

        return min(fallback_index, len(self._message_rows) - 1)

    @staticmethod
    def _message_focus_key(message: Message) -> tuple[object, ...]:
        if message.message_id:
            return ("id", message.message_id)

        return (
            "message",
            message.sent_at.isoformat(),
            message.sender_name,
            message.sender_jid,
            message.body,
            message.outgoing,
            message.media_url,
            message.reply_quote,
        )

    def _should_follow_appended_message(self) -> bool:
        if not self.messages.HasFocus():
            return True

        selected = self.messages.GetFirstSelected()
        if selected == wx.NOT_FOUND:
            return False

        return selected >= self.messages.GetItemCount() - 1

    def _append_message_row(self, message: Message) -> int:
        index = self.messages.GetItemCount()
        self._message_rows.append(message)
        indexes = getattr(self, "_message_row_indexes", None)
        if indexes is None:
            indexes = {}
            self._message_row_indexes = indexes
        indexes[id(message)] = index
        image_index = self._thumbnail_index_for_message(message)
        row_text = (
            self._format_message_row_for_list(index, message)
            if hasattr(self, "_format_message_row_for_list")
            else self._format_message_row(message)
        )
        self.messages.InsertItem(index, row_text, image_index)
        self._style_message_item(index)

        return index

    def _insert_date_separator_if_needed(
        self,
        message: Message,
        previous_message_date: date | None,
    ) -> date:
        message_date = self._message_local_datetime(message).date()
        if message_date != previous_message_date:
            self._insert_date_separator(message_date)
        return message_date

    def _insert_date_separator(self, message_date: date) -> None:
        index = self.messages.GetItemCount()
        self._message_rows.append(f"{DATE_SEPARATOR_PREFIX}{message_date.isoformat()}")
        self.messages.InsertItem(index, self._format_date_separator(message_date), -1)
        self.messages.SetItemTextColour(index, YELLOW)
        self.messages.SetItemBackgroundColour(index, SECTION_BLUE)

    def _last_message_date(self) -> date | None:
        for message in reversed(self._messages):
            return self._message_local_datetime(message).date()

        return None

    def _insert_unread_marker(self) -> None:
        self._unread_marker_index = self.messages.GetItemCount()
        self._message_rows.append(UNREAD_MARKER_ROW)
        self.messages.InsertItem(self._unread_marker_index, "No leídos", -1)

        self._style_message_item(self._unread_marker_index)

    def _clear_message_selection(self) -> None:
        selected = self.messages.GetFirstSelected()
        while selected != wx.NOT_FOUND:
            self.messages.Select(selected, False)
            selected = self.messages.GetFirstSelected()

    @staticmethod
    def _unread_marker_message_index(message_count: int, unread_count: int) -> int | None:
        if unread_count <= 0:
            return None

        return max(0, message_count - unread_count)

    def _format_message_row(self, message: Message) -> str:
        timestamp = "" if message.call is not None else self._format_message_time(message)
        body = self._truncate_row_text(
            self._format_message_body(message),
            read_more_hint=not has_media(message) or is_link_preview(message),
        )
        starred = "Destacado. " if message.starred else ""
        edited = "Editado. " if message.edited else ""
        forwarded = "Reenviado. " if message.is_forwarded else ""
        reactions = f" Reacciones: {' '.join(message.reactions)}." if message.reactions else ""
        reply = self._truncate_row_text(
            self._format_reply_summary(message),
            MESSAGE_ROW_REPLY_LIMIT,
        )
        if message.outgoing:
            delivery = self._format_delivery_state(message)
            if reply:
                if timestamp:
                    return (
                        f"{starred}{edited}{forwarded}Tú, {body}, {reply}, "
                        f"{timestamp} {delivery}.{reactions}"
                    )
                return f"{starred}{edited}{forwarded}Tú, {body}, {reply}, {delivery}.{reactions}"
            if timestamp:
                return f"{starred}{edited}{forwarded}Tú {body} {timestamp} {delivery}.{reactions}"
            return f"{starred}{edited}{forwarded}Tú {body} {delivery}.{reactions}"

        sender = self._sender_label(message)
        if reply:
            if timestamp:
                return (
                    f"{starred}{edited}{forwarded}{sender}, {body}, {reply}, "
                    f"{timestamp}.{reactions}"
                )
            return f"{starred}{edited}{forwarded}{sender}, {body}, {reply}.{reactions}"

        if timestamp:
            return f"{starred}{edited}{forwarded}{sender} {body} {timestamp}.{reactions}"
        return f"{starred}{edited}{forwarded}{sender} {body}.{reactions}"

    @staticmethod
    def _truncate_row_text(
        text: str, max_length: int = MESSAGE_ROW_TEXT_LIMIT, *, read_more_hint: bool = False,
    ) -> str:
        normalized = " ".join(text.split())
        if len(normalized) <= max_length:
            return normalized

        suffix = f"... {MESSAGE_ROW_READ_MORE_HINT}" if read_more_hint else "..."
        return normalized[:max(0, max_length - len(suffix))] + suffix

    @staticmethod
    def _format_delivery_state(message: Message) -> str:
        if message.retracted:
            return "Eliminado"
        if message.upload_id:
            if message.upload_state == "failed":
                return (
                    "Archivo no enviado. Pulsa Enter o haz doble clic para reintentar. "
                    + message.upload_detail
                )
            if message.upload_state == "uncertain":
                return message.upload_detail
            if message.upload_state == "queued":
                return "En cola para subir, 0 %"
            if message.upload_state == "sending":
                return "Subido, 100 %. Enviando"
            return f"Enviando archivo, subiendo {message.upload_percent} %"
        if message.delivery_state == "pending":
            return "Enviando"
        if message.delivery_state == "failed":
            return "No enviado"
        if message.delivery_state in {"delivered", "received"}:
            return "Entregado"
        if message.delivery_state in {"displayed", "read"}:
            return "Leído"
        return "Enviado"

    def _format_message_for_reader(self, message: Message) -> str:
        sender = "Tú" if message.outgoing else self._sender_label(message)
        timestamp = "" if message.call is not None else self._format_message_time(message)
        body = self._format_message_body(message)
        metadata = sender
        if message.starred:
            metadata = f"Destacado. {metadata}"
        if message.edited:
            metadata = f"Editado. {metadata}"
        if message.is_forwarded:
            metadata = f"Reenviado. {metadata}"

        reply = self._format_reply_summary(message)
        if reply:
            parts = [metadata, body, timestamp]
            if message.reactions:
                parts.append(f"Reacciones: {' '.join(message.reactions)}")
            parts.append(reply)
            return "\n\n".join(parts)

        metadata = f"{metadata} {timestamp}"
        if message.reactions:
            metadata = f"{metadata}\nReacciones: {' '.join(message.reactions)}"

        return f"{metadata}\n\n{body}"

    def _format_reply_summary(self, message: Message) -> str:
        quote = humanize_reply_quote(message.reply_quote.strip())
        if not quote and message.reply_to_id:
            quote = "mensaje citado"
        if not quote:
            return ""

        return f"respondiendo a: {' '.join(quote.split())}"

    def _sender_label(self, message: Message) -> str:
        sender_jid = message.sender_jid
        if message.call is not None and not message.outgoing and message.call.peer_jid:
            sender_jid = message.call.peer_jid

        if message.chat_is_group and sender_jid and "/" not in sender_jid:
            resolved = self.resolve_display_name(sender_jid)
            fallback = display_label_from_jid(sender_jid)
            if resolved and resolved not in {sender_jid, fallback}:
                return resolved

        if message.call is not None and not message.outgoing:
            if not message.chat_is_group and self.current_chat is not None:
                chat_name = self.current_chat.name.strip()
                chat_fallback = display_label_from_jid(self.current_chat.jid)
                if chat_name and chat_name not in {self.current_chat.jid, chat_fallback}:
                    return chat_name
            resolved = self.resolve_display_name(sender_jid)
            return resolved or message.sender_name or display_label_from_jid(sender_jid)
        return message.sender_name or self.resolve_display_name(sender_jid)

    def _format_row_for_tooltip(self, index: int) -> str:
        row = self._message_rows[index]
        if row == UNREAD_MARKER_ROW:
            return "No leídos"
        if isinstance(row, str) and row.startswith(DATE_SEPARATOR_PREFIX):
            return self.messages.GetItemText(index)
        if not isinstance(row, Message):
            return ""

        return self._format_message_row(row)

    def _format_message_body(self, message: Message) -> str:
        if message.retracted:
            return "Eliminaste este mensaje" if message.outgoing else "Este mensaje fue eliminado"

        if message.poll is not None:
            return self._format_poll(message.poll)

        if message.call is not None:
            return format_call_body(
                message.body,
                call=message.call,
            )

        if is_link_preview(message):
            return media_description(message)

        if message.media_url and message.media_kind != "audio":
            return media_description(message)

        if not message.audio_url:
            return self._body_without_reply_fallback(message)

        if message.media_duration_seconds > 0:
            return audio_description(message)

        duration = self._audio_durations_by_url.get(message.audio_url)
        if duration is None:
            return "Mensaje de voz"

        return f"Mensaje de voz, {format_duration(duration)}"

    @staticmethod
    def _format_poll(poll: Poll) -> str:
        return poll_display_text(poll)

    @staticmethod
    def _body_without_reply_fallback(message: Message) -> str:
        if not message.reply_quote or not message.body.lstrip().startswith(">"):
            return message.body

        lines = message.body.splitlines()
        body_start = 0
        while body_start < len(lines):
            line = lines[body_start].strip()
            if not line or line.startswith(">"):
                body_start += 1
                continue
            break

        clean_body = "\n".join(lines[body_start:]).strip()
        return clean_body or message.body

    def _thumbnail_index_for_message(self, message: Message) -> int:
        if message.media_kind != "image":
            return -1

        path = local_media_path(message)
        if path is None:
            return -1

        return self._thumbnail_index_for_path(path)

    def _thumbnail_index_for_path(self, path: Path) -> int:
        if not path.is_file():
            return -1

        key = str(path)
        if key in self._thumbnail_indexes_by_path:
            return self._thumbnail_indexes_by_path[key]

        try:
            no_log = wx.LogNull()
            try:
                image = wx.Image(key)
            finally:
                del no_log
            if not image.IsOk():
                return -1
            image = image.Scale(48, 48, wx.IMAGE_QUALITY_HIGH)
            index = self._thumbnail_images.Add(wx.Bitmap(image))
        except Exception:
            return -1

        self._thumbnail_indexes_by_path[key] = index
        return index

    def _format_message_time(self, message: Message) -> str:
        sent_at = self._message_local_datetime(message)
        hour = sent_at.hour
        minute = sent_at.minute
        suffix = "a. m." if hour < 12 else "p. m."
        hour_12 = hour % 12 or 12
        return f"{hour_12}:{minute:02d} {suffix}"

    @staticmethod
    def _message_local_datetime(message: Message) -> datetime:
        if message.sent_at.tzinfo is None:
            return message.sent_at

        return message.sent_at.astimezone()

    @classmethod
    def _format_date_separator(cls, message_date: date) -> str:
        today = date.today()
        if message_date == today:
            return "Hoy"
        if (today - message_date).days == 1:
            return "Ayer"

        label = f"{message_date.day} de {MONTH_NAMES[message_date.month - 1]}"
        if message_date.year != today.year:
            return f"{label} de {message_date.year}"
        return label

    def _schedule_audio_duration_update(
        self,
        index: int,
        audio_url: str,
        attempts_left: int = 12,
    ) -> None:
        if audio_url in self._audio_durations_by_url:
            return

        wx.CallLater(250, self._update_audio_duration, index, audio_url, attempts_left)

    def _update_audio_duration(self, index: int, audio_url: str, attempts_left: int) -> None:
        if index >= len(self._message_rows):
            return

        message = self._message_at_row(index)
        if message is None:
            return

        duration = self._audio_player.current_duration_seconds(audio_url)
        if duration is None:
            if attempts_left > 0:
                self._schedule_audio_duration_update(index, audio_url, attempts_left - 1)
            return

        self._audio_durations_by_url[audio_url] = duration
        message.media_duration_seconds = duration
        row_text = (
            self._format_message_row_for_list(index, message)
            if hasattr(self, "_format_message_row_for_list")
            else self._format_message_row(message)
        )
        self.messages.SetItem(index, 0, row_text)
        self._style_message_item(index)

    def _style_message_item(self, index: int) -> None:
        self.messages.SetItemTextColour(index, YELLOW)
        row = self._message_at_row(index)
        if row is not None:
            background = OUTGOING_MESSAGE_BLUE if row.outgoing else INCOMING_MESSAGE_BLUE
        elif index < len(self._message_rows) and self._message_rows[index] == UNREAD_MARKER_ROW:
            background = UNREAD_BLUE
        else:
            background = SECTION_BLUE
        self.messages.SetItemBackgroundColour(index, background)

    @staticmethod
    def _format_duration(duration_seconds: float) -> str:
        total_seconds = max(0, round(duration_seconds))
        minutes, seconds = divmod(total_seconds, 60)
        return f"{minutes}:{seconds:02d}"


class MessageReaderDialog(wx.Dialog):
    def __init__(self, parent: wx.Window, title: str, body: str) -> None:
        super().__init__(parent, title=title, size=(720, 520))

        text = wx.TextCtrl(
            self,
            value=body,
            style=wx.TE_MULTILINE | wx.TE_READONLY,
        )
        text.SetInsertionPoint(0)

        close_button = wx.Button(self, wx.ID_OK, "Cerrar")

        box = wx.BoxSizer(wx.VERTICAL)
        box.Add(text, 1, wx.ALL | wx.EXPAND, 12)
        box.Add(close_button, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.ALIGN_RIGHT, 12)
        self.SetSizer(box)
        apply_theme(self)
        self.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK), close_button)
        wx.CallAfter(text.SetFocus)
