from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree as ET

from cliente_xmpp.models.chat import Chat, Message
from cliente_xmpp.models.reactions import ReactionState, ReactionUpdate, is_supported_reaction
from cliente_xmpp.storage.message_store import MessageStore
from cliente_xmpp.ui.chat_list_panel import ChatListPanel
from cliente_xmpp.ui.main_window import MainWindow
from cliente_xmpp.ui.reaction_dialog import matching_reactions
from cliente_xmpp.xmpp.client import REACTIONS_NS, BridgeXmppClient


class ReactionParsingTests(unittest.TestCase):
    def test_xep_0444_reaction_is_parsed_without_a_body(self) -> None:
        xml = ET.fromstring(
            f"<message xmlns='jabber:client'><reactions xmlns='{REACTIONS_NS}' id='original-id'>"
            "<reaction>❤️</reaction><reaction>👍</reaction></reactions></message>"
        )

        update = BridgeXmppClient._reaction_update_from_xml(
            chat_jid="ari@example.test",
            xml=xml,
            sender_id="ari@example.test",
            sent_at=datetime(2026, 8, 14),
        )

        self.assertIsNotNone(update)
        assert update is not None
        self.assertEqual(update.target_id, "original-id")
        self.assertEqual(update.reactions, ("❤️", "👍"))

    def test_empty_reaction_set_means_the_sender_removed_their_reaction(self) -> None:
        xml = ET.fromstring(
            f"<message xmlns='jabber:client'><reactions xmlns='{REACTIONS_NS}' id='original-id' />"
            "</message>"
        )

        update = BridgeXmppClient._reaction_update_from_xml(
            chat_jid="ari@example.test",
            xml=xml,
            sender_id="ari@example.test",
        )

        self.assertIsNotNone(update)
        assert update is not None
        self.assertEqual(update.reactions, ())


class ReactionMergeTests(unittest.TestCase):
    def test_missing_target_never_quotes_the_chat_summary(self) -> None:
        for is_group in (False, True):
            for previous in ("Otro mensaje reciente", "Ari reaccionó a «un texto» con 👍🏻"):
                for reactions in (("👍🏻",), ()):
                    with self.subTest(is_group=is_group, previous=previous, reactions=reactions):
                        chat = Chat(jid="chat@example.invalid", name="Fixture",
                                    is_group=is_group, last_message_preview=previous)
                        window = SimpleNamespace(
                            _display_name_for_jid=lambda _: "Ari",
                            _visible_chat_by_jid=lambda _, chat=chat: chat,
                            searchable_chats_by_jid={chat.jid: chat},
                        )
                        update = ReactionUpdate(chat_jid=chat.jid, target_id="not-loaded",
                                                sender_id="actor@example.invalid",
                                                reactions=reactions, is_group=is_group)
                        expected = ("Ari reaccionó a un mensaje con 👍🏻" if reactions
                                    else "Ari quitó su reacción de un mensaje")
                        for _ in range(3):
                            preview = MainWindow._reaction_preview(window, update, None)
                            self.assertEqual(preview, expected)
                            chat.last_message_preview = preview

    def test_pending_group_reaction_uses_original_text_once_history_arrives(self) -> None:
        chat = Chat(jid="group@example.invalid", name="Fixture group", is_group=True,
                    last_message_preview="Ari reaccionó a «otro texto» con 👍🏻")

        def summary(_jid, **kwargs):
            chat.last_message_preview = kwargs["preview"]

        window = SimpleNamespace(
            messages_by_chat={}, pending_reaction_updates_by_chat={},
            _display_name_for_jid=lambda _: "Ari", _visible_chat_by_jid=lambda _: chat,
            searchable_chats_by_jid={chat.jid: chat}, _persist_messages=Mock(),
            _update_chat_activity=Mock(), _update_chat_summary=summary, _refresh_chat_order=Mock(),
            _datetime_timestamp=MainWindow._datetime_timestamp,
            chat_list=SimpleNamespace(IsShown=lambda: False),
            conversation=SimpleNamespace(current_chat=None),
            _persist_reaction_for_stored_message=Mock(), _select_first_chat_if_needed=Mock(),
        )
        for name in ("_handle_reaction_update", "_record_reaction_activity", "_reaction_preview",
                     "_apply_reaction_update", "_flush_pending_reaction_updates"):
            setattr(window, name, MethodType(getattr(MainWindow, name), window))
        for emoji in ("👍🏻", "❤️"):
            window._handle_reaction_update(ReactionUpdate(
                chat_jid=chat.jid, target_id="room-stanza", sender_id="actor@example.invalid",
                reactions=(emoji,), is_group=True, sent_at=datetime(2026, 1, 1),
            ))
            self.assertEqual(chat.last_message_preview, f"Ari reaccionó a un mensaje con {emoji}")
            self.assertEqual(len(window.pending_reaction_updates_by_chat[chat.jid]), 1)
        window._persist_messages.assert_not_called()
        # The target is not loaded: each update also goes to the stored copy.
        self.assertEqual(window._persist_reaction_for_stored_message.call_count, 2)
        target = Message(chat_jid=chat.jid, sender_jid="author@example.invalid",
                         message_id="bridge-id", displayed_marker_id="room-stanza",
                         body="Texto original", chat_is_group=True)
        window.messages_by_chat[chat.jid] = [target]
        window._flush_pending_reaction_updates(chat.jid)
        self.assertEqual(chat.last_message_preview, "Ari reaccionó a «Texto original» con ❤️")
        self.assertEqual(target.reactions, ("❤️",))
        self.assertEqual(target.body, "Texto original")
        self.assertNotIn(chat.jid, window.pending_reaction_updates_by_chat)
        window._persist_messages.assert_called_once_with([target])

    def test_original_message_that_looks_like_a_reaction_is_not_rewritten(self) -> None:
        body = "Ari reaccionó a «un texto» con 👍🏻"
        target = Message(chat_jid="group@example.invalid", sender_jid="author@example.invalid",
                         body=body, message_id="original")
        window = SimpleNamespace(_display_name_for_jid=lambda _: "Fixture")
        update = ReactionUpdate(chat_jid=target.chat_jid, target_id=target.message_id,
                                sender_id="actor@example.invalid", sender_name="Bea",
                                reactions=("❤️",))
        self.assertEqual(MainWindow._reaction_preview(window, update, target),
                         f"Bea reaccionó a «{body}» con ❤️")
        self.assertEqual(target.body, body)

    def test_new_state_replaces_only_the_same_sender_reactions(self) -> None:
        message = Message(
            chat_jid="ari@example.test",
            sender_jid="me",
            body="Hola",
            message_id="original-id",
            reactions=("👍", "❤️"),
            reaction_states=(
                ReactionState(sender_id="ari@example.test", reactions=("👍",)),
                ReactionState(sender_id="bea@example.test", reactions=("❤️",)),
            ),
        )
        window = SimpleNamespace(messages_by_chat={message.chat_jid: [message]})

        target = MainWindow._apply_reaction_update(
            window,
            ReactionUpdate(
                chat_jid=message.chat_jid,
                target_id="original-id",
                sender_id="ari@example.test",
                reactions=("😂",),
            ),
        )

        self.assertIs(target, message)
        self.assertEqual(message.reactions, ("❤️", "😂"))
        self.assertEqual(
            message.reaction_states,
            (
                ReactionState(sender_id="bea@example.test", reactions=("❤️",)),
                ReactionState(sender_id="ari@example.test", reactions=("😂",)),
            ),
        )

    def test_group_reaction_can_target_the_room_stanza_id(self) -> None:
        message = Message(
            chat_jid="#grupo@example.test",
            sender_jid="me",
            body="Mensaje de grupo",
            message_id="bridge-id",
            displayed_marker_id="room-stanza-id",
        )
        window = SimpleNamespace(messages_by_chat={message.chat_jid: [message]})

        target = MainWindow._apply_reaction_update(
            window,
            ReactionUpdate(
                chat_jid=message.chat_jid,
                target_id="room-stanza-id",
                sender_id="ari@example.test",
                reactions=("🔥",),
                is_group=True,
            ),
        )

        self.assertIs(target, message)
        self.assertEqual(message.reactions, ("🔥",))

    def test_chat_summary_describes_the_reaction_and_its_target(self) -> None:
        message = Message(
            chat_jid="ari@example.test",
            sender_jid="me",
            body="Nos vemos mañana",
            message_id="original-id",
        )
        window = SimpleNamespace(_display_name_for_jid=lambda _jid: "Ari")

        preview = MainWindow._reaction_preview(
            window,
            ReactionUpdate(
                chat_jid=message.chat_jid,
                target_id=message.message_id,
                sender_id="ari@example.test",
                reactions=("❤️",),
            ),
            message,
        )

        self.assertEqual(preview, "Ari reaccionó a «Nos vemos mañana» con ❤️")


class ReactionSummaryOrderTests(unittest.TestCase):
    ACCOUNT = "me@example.invalid"
    JID = "#fixture@whatsapp.example.invalid"

    def _window(self, store: MessageStore, chat: Chat) -> SimpleNamespace:
        chats = {chat.jid: chat}
        store.upsert_chat(self.ACCOUNT, chat)
        window = SimpleNamespace(
            current_jid=self.ACCOUNT, message_store=store, messages_by_chat={},
            pending_reaction_updates_by_chat={}, undated_reaction_summary_floor_by_chat={},
            searchable_chats_by_jid=chats, _visible_chat_by_jid=chats.get,
            _upsert_searchable_chat=lambda updated: chats.__setitem__(updated.jid, updated),
            chat_list=SimpleNamespace(IsShown=lambda: False, upsert_chat=Mock()),
            conversation=SimpleNamespace(current_chat=None),
            _display_name_for_jid=lambda _: "Ari", _update_chat_activity=Mock(),
            _refresh_chat_order=Mock(), _apply_synced_chat_displayed=Mock(),
            _persist_reaction_for_stored_message=Mock(), _persist_messages=Mock(),
            _select_first_chat_if_needed=Mock(),
        )
        for name in ("_handle_reaction_update", "_record_reaction_activity", "_reaction_preview",
                     "_apply_reaction_update", "_remember_undated_reaction_floor",
                     "_undated_reaction_summary_to_supersede", "_update_chat_from_message",
                     "_flush_pending_reaction_updates",
                     "_update_chat_summary", "_updated_chat_summary", "_persist_chat",
                     "_queue_storage_write"):
            setattr(window, name, MethodType(getattr(MainWindow, name), window))
        for name in ("_chat_preview_for_message", "_next_chat_preview", "_next_chat_timestamp",
                     "_summary_preview_can_update", "_datetime_timestamp", "_next_unread_count",
                     "_run_storage_write"):
            setattr(window, name, getattr(MainWindow, name))
        return window

    def _message(self, body: str, sent_at: datetime) -> Message:
        return Message(chat_jid=self.JID, sender_jid="author@example.invalid", body=body,
                       message_id=f"id-{body}", sent_at=sent_at, chat_is_group=True)

    def test_message_arriving_after_an_undated_reaction_replaces_its_summary(self) -> None:
        before = datetime.now(UTC) - timedelta(minutes=10)
        for case, message_offset, expected in (
            # WhatsApp's clock puts the next message before the reaction's arrival.
            ("arrived_later", None, "Mensaje posterior"),
            # History older than what preceded the reaction never replaces it.
            ("older_history", timedelta(minutes=-5), "Tú reaccionó a un mensaje con 🙏"),
            # Same time as the previous summary: an update of that message.
            ("previous_message_update", timedelta(0), "Tú reaccionó a un mensaje con 🙏"),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp_dir:
                store = MessageStore(Path(temp_dir) / "messages.sqlite3")
                chat = Chat(jid=self.JID, name="Fixture group", is_group=True,
                            last_message_preview="Anterior", last_message_at=before)
                window = self._window(store, chat)
                window._handle_reaction_update(ReactionUpdate(
                    chat_jid=self.JID, target_id="not-loaded", sender_id=self.ACCOUNT,
                    reactions=("🙏",), sender_is_me=True, is_group=True,
                ))
                reaction_at = window.searchable_chats_by_jid[self.JID].last_message_at
                self.assertGreater(reaction_at, before)
                sent_at = (reaction_at - timedelta(seconds=2) if message_offset is None
                           else before + message_offset)
                window._update_chat_from_message(self._message("Mensaje posterior", sent_at))

                current = window.searchable_chats_by_jid[self.JID]
                stored = store.load_chats(self.ACCOUNT)[0]
                self.assertEqual(current.last_message_preview, expected)
                self.assertEqual(stored.last_message_preview, expected)
                if message_offset is None:
                    self.assertEqual(current.last_message_at, sent_at)
                    self.assertEqual(stored.last_message_at, sent_at)
                    self.assertNotIn(self.JID, window.undated_reaction_summary_floor_by_chat)
                else:
                    self.assertEqual(stored.last_message_at, reaction_at)

    def _undated(self, target_id: str) -> ReactionUpdate:
        return ReactionUpdate(chat_jid=self.JID, target_id=target_id, sender_id=f"by-{target_id}",
                              reactions=("🙏",), sender_name="Ari", is_group=True)

    def test_unresolved_reactions_are_not_replayed_by_unrelated_messages(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MessageStore(Path(temp_dir) / "messages.sqlite3")
            window = self._window(store, Chat(jid=self.JID, name="Fixture group", is_group=True))
            window._processing_xmpp_batch = True
            for index in range(20):
                window._handle_reaction_update(self._undated(f"missing-{index}"))
            # The visible list is refreshed by the batch, never per reaction.
            window._refresh_chat_order.assert_not_called()
            window._persist_reaction_for_stored_message.reset_mock()
            summary = window.searchable_chats_by_jid[self.JID]
            window.messages_by_chat[self.JID] = [
                self._message("Otro", summary.last_message_at - timedelta(seconds=1))]
            for _ in range(5):
                window._flush_pending_reaction_updates(self.JID)
            self.assertIs(window.searchable_chats_by_jid[self.JID], summary)
            window._persist_reaction_for_stored_message.assert_not_called()
            self.assertEqual(len(window.pending_reaction_updates_by_chat[self.JID]), 20)

            # Only the reaction whose message arrived is resolved.
            target = self._message("missing", summary.last_message_at - timedelta(days=1))
            target.message_id = "missing-3"
            window.messages_by_chat[self.JID].append(target)
            window._flush_pending_reaction_updates(self.JID)
            self.assertEqual(target.reactions, ("🙏",))
            self.assertEqual(len(window.pending_reaction_updates_by_chat[self.JID]), 19)
            window._persist_messages.assert_called_once_with([target])
            # It is not the reaction shown in the summary, so that stays as is.
            self.assertIs(window.searchable_chats_by_jid[self.JID], summary)

    def test_late_target_quotes_the_undated_reaction_without_a_new_time(self) -> None:
        for superseded in (False, True):
            with self.subTest(superseded=superseded), tempfile.TemporaryDirectory() as temp_dir:
                store = MessageStore(Path(temp_dir) / "messages.sqlite3")
                window = self._window(store, Chat(
                    jid=self.JID, name="Fixture group", is_group=True,
                    last_message_preview="Anterior",
                    last_message_at=datetime.now(UTC) - timedelta(minutes=10)))
                window._handle_reaction_update(self._undated("late"))
                arrived_at = window.searchable_chats_by_jid[self.JID].last_message_at
                if superseded:
                    window._update_chat_from_message(
                        self._message("Posterior", arrived_at - timedelta(seconds=2)))
                target = self._message("Original", arrived_at - timedelta(days=1))
                target.message_id = "late"
                window.messages_by_chat[self.JID] = [target]
                window._flush_pending_reaction_updates(self.JID)
                chat = window.searchable_chats_by_jid[self.JID]
                self.assertEqual(target.reactions, ("🙏",))
                self.assertEqual(chat.last_message_preview, "Posterior" if superseded
                                 else "Ari reaccionó a «Original» con 🙏")
                self.assertEqual(chat.last_message_at, arrived_at - timedelta(seconds=2)
                                 if superseded else arrived_at)

    def test_reaction_target_lookup_uses_an_index_for_both_identifiers(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MessageStore(Path(temp_dir) / "messages.sqlite3")
            message = self._message("Hola", datetime(2026, 1, 1, tzinfo=UTC))
            message.displayed_marker_id = "room-id"
            store.upsert_messages(self.ACCOUNT, [message])
            for identifier in (message.message_id, "room-id"):
                found = store.load_message_by_id(self.ACCOUNT, self.JID, identifier)
                self.assertEqual(found.body, "Hola")
            self.assertIsNone(store.load_message_by_id(self.ACCOUNT, self.JID, "missing"))
            with store._connect() as conn:
                indexes = {row["name"] for row in conn.execute("PRAGMA index_list(messages)")}
            self.assertLessEqual(
                {"idx_messages_message_id", "idx_messages_displayed_marker_id"}, indexes)

    def test_dated_reaction_still_outranks_an_older_message(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MessageStore(Path(temp_dir) / "messages.sqlite3")
            before = datetime(2026, 1, 1, 12, tzinfo=UTC)
            window = self._window(store, Chat(jid=self.JID, name="Fixture group", is_group=True,
                                              last_message_preview="Anterior",
                                              last_message_at=before))
            window._handle_reaction_update(ReactionUpdate(
                chat_jid=self.JID, target_id="not-loaded", sender_id=self.ACCOUNT,
                reactions=("🙏",), sender_is_me=True, is_group=True,
                sent_at=before + timedelta(minutes=5),
            ))
            window._update_chat_from_message(
                self._message("Historial", before + timedelta(minutes=1))
            )
            self.assertEqual(window.searchable_chats_by_jid[self.JID].last_message_preview,
                             "Tú reaccionó a un mensaje con 🙏")
            self.assertEqual(window.undated_reaction_summary_floor_by_chat, {})

    def test_storage_supersede_never_overwrites_a_newer_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MessageStore(Path(temp_dir) / "messages.sqlite3")
            at = datetime(2026, 1, 1, 12, tzinfo=UTC)
            store.upsert_chat(self.ACCOUNT, Chat(jid=self.JID, name="Fixture group",
                                                 last_message_preview="Más nuevo",
                                                 last_message_at=at + timedelta(minutes=1)))
            self.assertFalse(store.supersede_chat_summary(
                self.ACCOUNT, self.JID, at, "Sustituto", at - timedelta(seconds=2)))
            stored = store.load_chats(self.ACCOUNT)[0]
            self.assertEqual(stored.last_message_preview, "Más nuevo")
            self.assertEqual(stored.last_message_at, at + timedelta(minutes=1))


class ReactionStorageTests(unittest.TestCase):
    def test_cached_recursive_summary_is_compacted_without_changing_real_messages(self) -> None:
        recursive = "Texto anterior"
        for _ in range(5):
            quote = recursive if len(recursive) <= 80 else recursive[:77] + "..."
            recursive = f"Ari reaccionó a «{quote}» con 👍🏻"
        ordinary = "Ari reaccionó a «Texto original» con ❤️"
        for case, body, preview, offset, expected in (
            ("legacy", "Texto original", recursive, 5, "Ari reaccionó a un mensaje con 👍🏻"),
            ("literal_message", recursive, recursive, 5, recursive),
            ("ordinary_reaction", "Texto original", ordinary, 5, ordinary),
            ("newer_message", "Mensaje nuevo", recursive, -5, "Mensaje nuevo"),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp_dir:
                store = MessageStore(Path(temp_dir) / "messages.sqlite3")
                account, jid = "me@example.invalid", "#fixture@whatsapp.example.invalid"
                sent_at = datetime(2026, 1, 1, 12, tzinfo=UTC)
                message = Message(chat_jid=jid, sender_jid="author@example.invalid", body=body,
                                  message_id="fixture-message", sent_at=sent_at, chat_is_group=True)
                store.upsert_messages(account, [message])
                chat = Chat(jid=jid, name="Fixture group", is_group=True, unread_count=3,
                            notifications_muted=True, notification_settings_known=True,
                            last_message_preview=preview,
                            last_message_at=sent_at + timedelta(minutes=offset))
                store.upsert_chat(account, chat)
                stored_preview = store.load_chats(account)[0].last_message_preview
                window = SimpleNamespace(
                    current_jid=account, message_store=store, chat_names_by_jid={},
                    _debug_perf=Mock(), _display_name_for_jid=lambda _: "Fixture group",
                    _jid_may_be_group_chat=MainWindow._jid_may_be_group_chat,
                    _is_fallback_chat_name=MainWindow._is_fallback_chat_name,
                    _summary_preview_can_update=MainWindow._summary_preview_can_update,
                    _message_body_for_display=MainWindow._message_body_for_display,
                    _message_timestamp=MainWindow._message_timestamp, _update_chat_activity=Mock(),
                )
                restored = MainWindow._load_cached_chats(window)[0]
                self.assertEqual(restored.last_message_preview, expected)
                self.assertEqual(restored.unread_count, 3)
                self.assertTrue(restored.notifications_muted)
                self.assertEqual(restored.last_message_at,
                                 sent_at if offset < 0 else chat.last_message_at)
                panel = SimpleNamespace(_format_status=lambda _: "",
                                        _format_preview=ChatListPanel._format_preview,
                                        _format_time=ChatListPanel._format_time)
                row = ChatListPanel._format_chat_row(panel, restored)
                self.assertIn(expected, row)
                # Cache recovery is in memory; no destructive database cleanup.
                self.assertEqual(store.load_chats(account)[0].last_message_preview, stored_preview)
                self.assertEqual(store.load_recent_messages(account, jid)[0].body, body)

    def test_reaction_states_survive_a_cache_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = MessageStore(Path(temp_dir) / "messages.sqlite3")
            message = Message(
                chat_jid="ari@example.test",
                sender_jid="me",
                body="Hola",
                message_id="original-id",
                reactions=("👍", "❤️"),
                reaction_states=(
                    ReactionState(sender_id="ari@example.test", reactions=("👍",)),
                    ReactionState(sender_id="bea@example.test", reactions=("❤️",)),
                ),
            )

            store.upsert_messages("me@example.test", [message])
            restored = store.load_recent_messages("me@example.test", message.chat_jid, limit=10)

        self.assertEqual(restored[0].reactions, ("👍", "❤️"))
        self.assertEqual(restored[0].reaction_states, message.reaction_states)


class ReactionPickerTests(unittest.TestCase):
    def test_more_reactions_searches_by_spanish_name_and_accepts_an_emoji(self) -> None:
        self.assertIn(("🔥", "fuego"), matching_reactions("fuego"))
        self.assertEqual(matching_reactions("🫶")[0], ("🫶", "usar este emoji"))
        self.assertTrue(is_supported_reaction("🫶"))
        self.assertFalse(is_supported_reaction("reacción"))
