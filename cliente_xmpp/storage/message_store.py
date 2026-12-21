from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from datetime import time as datetime_time
from pathlib import Path
from statistics import median

from cliente_xmpp.config.settings import APP_DIR
from cliente_xmpp.formatting import format_call_body, format_duration
from cliente_xmpp.media.links import is_link_preview, link_description
from cliente_xmpp.media.stickers import looks_like_bridge_sticker
from cliente_xmpp.models.calls import CallEvent, CallSummary, aggregate_call_events
from cliente_xmpp.models.chat import Chat, Message, Poll, PollVote
from cliente_xmpp.models.local_commands import is_local_bridge_command
from cliente_xmpp.models.mentions import GroupParticipant
from cliente_xmpp.models.message_info import (
    GroupMessageInfo,
    ParticipantReceipt,
    merge_message_info,
)
from cliente_xmpp.models.names import is_fallback_chat_name
from cliente_xmpp.models.reactions import ReactionState, flattened_reactions
from cliente_xmpp.models.sentiment import sentiment_weights
from cliente_xmpp.models.statistics import (
    CallStatistics,
    ChatMessageStatistics,
    DailyChatMessageStatistics,
    DailyMessageStatistics,
    LocalChatStatistics,
    MessageStatistics,
    ParticipantChatStatistics,
    RecurrentPhraseStatistics,
)

DATABASE_PATH = APP_DIR / "messages.sqlite3"
SCHEMA_VERSION = 21
MESSAGE_DUPLICATE_WINDOW_SECONDS = 3
OUTGOING_MESSAGE_DUPLICATE_WINDOW_SECONDS = 120
PHRASE_WORD_PATTERN = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)?", re.UNICODE)
PHRASE_STOPWORDS = {
    "a", "al", "algo", "como", "con", "de", "del", "el", "ella", "en", "es",
    "esa", "ese", "esta", "este", "la", "las", "lo", "los", "me", "mi", "no",
    "o", "para", "pero", "por", "que", "se", "si", "sin", "su", "te", "tu", "un",
    "una", "y", "ya", "yo",
}
ZAPIA_TRANSCRIPTION_MARKER = "transcrito gratis por zapia.com/app"
DEEPGRAM_TRANSCRIPTION_RE = re.compile(
    r"^\s*transcripci[oó]n\s*:.*\btranscrito\s+en\s+"
    r"\d+(?:[.,]\d+)?\s*s(?:egundos?)?\b",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True, slots=True)
class StorageChatRecord:
    account_jid: str
    chat_jid: str
    name: str
    is_group: bool
    message_count: int


@dataclass(frozen=True, slots=True)
class StorageMediaRecord:
    account_jid: str
    chat_jid: str
    local_path: str
    media_kind: str
    is_sticker: bool


@dataclass(frozen=True, slots=True)
class DatabaseAudit:
    """Read-only facts used to explain and plan local SQLite maintenance."""

    database_bytes: int
    wal_bytes: int
    shm_bytes: int
    journal_bytes: int
    page_size: int
    page_count: int
    freelist_count: int
    user_version: int
    journal_mode: str
    integrity_check: str
    quick_check: str
    table_rows: tuple[tuple[str, int], ...]
    chat_count: int
    message_count: int
    empty_chat_count: int
    empty_group_chat_count: int
    empty_contact_count: int
    participant_count: int
    participant_group_count: int
    participants_without_messages: int
    participant_groups_without_messages: int
    audio_message_count: int
    zapia_transcription_count: int
    deepgram_transcription_count: int

    @property
    def total_bytes(self) -> int:
        return self.database_bytes + self.wal_bytes + self.shm_bytes + self.journal_bytes


@dataclass(frozen=True, slots=True)
class DatabaseOptimizationResult:
    before: DatabaseAudit
    after: DatabaseAudit
    backup_path: str
    removed_participant_count: int

    @property
    def reclaimed_bytes(self) -> int:
        return max(0, self.before.total_bytes - self.after.total_bytes)


@dataclass(frozen=True, slots=True)
class DatabaseOptimizationPreview:
    audit: DatabaseAudit
    estimated_final_bytes: int
    estimated_removed_participant_count: int

    @property
    def estimated_reclaimed_bytes(self) -> int:
        return max(0, self.audit.total_bytes - self.estimated_final_bytes)


@dataclass(slots=True)
class _DailyChatStatisticsAccumulator:
    chat_jid: str
    name: str
    is_group: bool
    sent: int = 0
    received: int = 0
    stickers: int = 0
    audio_messages: int = 0
    image_messages: int = 0
    video_messages: int = 0
    file_messages: int = 0

    def add(self, *, outgoing: bool, media_kind: str, is_sticker: bool) -> None:
        if outgoing:
            self.sent += 1
        else:
            self.received += 1

        if is_sticker:
            self.stickers += 1
        elif media_kind == "audio":
            self.audio_messages += 1
        elif media_kind == "image":
            self.image_messages += 1
        elif media_kind == "video":
            self.video_messages += 1
        elif media_kind == "file":
            self.file_messages += 1

    def build(self) -> DailyChatMessageStatistics:
        return DailyChatMessageStatistics(
            chat_jid=self.chat_jid,
            name=self.name,
            is_group=self.is_group,
            sent=self.sent,
            received=self.received,
            stickers=self.stickers,
            audio_messages=self.audio_messages,
            image_messages=self.image_messages,
            video_messages=self.video_messages,
            file_messages=self.file_messages,
        )


@dataclass(slots=True)
class _ChatStatisticsAccumulator:
    chat_jid: str
    name: str
    is_group: bool
    sent: int = 0
    received: int = 0
    current_received_streak: int = 0
    maximum_received_streak: int = 0
    current_sent_streak: int = 0
    pending_incoming_at: datetime | None = None
    pending_outgoing_at: datetime | None = None
    my_response_delays: list[float] = field(default_factory=list)
    their_response_delays: list[float] = field(default_factory=list)
    active_dates: set[date] = field(default_factory=set)
    hour_counts: Counter[int] = field(default_factory=Counter)
    first_message_at: datetime | None = None
    last_message_at: datetime | None = None
    stickers: int = 0
    audio_messages: int = 0
    image_messages: int = 0
    video_messages: int = 0
    file_messages: int = 0
    positive_weight: float = 0.0
    negative_weight: float = 0.0
    sentiment_messages: int = 0

    def add(
        self,
        *,
        outgoing: bool,
        sent_at: datetime,
        local_sent_at: datetime,
        media_kind: str,
        is_sticker: bool,
        positive_weight: float,
        negative_weight: float,
        sentiment_indicators: int,
    ) -> None:
        self.active_dates.add(local_sent_at.date())
        self.hour_counts[local_sent_at.hour] += 1
        if self.first_message_at is None or sent_at < self.first_message_at:
            self.first_message_at = sent_at
        if self.last_message_at is None or sent_at > self.last_message_at:
            self.last_message_at = sent_at
        if is_sticker:
            self.stickers += 1
        elif media_kind == "audio":
            self.audio_messages += 1
        elif media_kind == "image":
            self.image_messages += 1
        elif media_kind == "video":
            self.video_messages += 1
        elif media_kind == "file":
            self.file_messages += 1
        self.positive_weight += positive_weight
        self.negative_weight += negative_weight
        if sentiment_indicators > 0:
            self.sentiment_messages += 1

        if outgoing:
            self.sent += 1
            self.current_sent_streak += 1
            self.current_received_streak = 0
            if self.pending_incoming_at is not None:
                self.my_response_delays.append(
                    max(0.0, (sent_at - self.pending_incoming_at).total_seconds())
                )
                self.pending_incoming_at = None
            self.pending_outgoing_at = sent_at
            return

        self.received += 1
        self.current_received_streak += 1
        self.current_sent_streak = 0
        self.maximum_received_streak = max(
            self.maximum_received_streak,
            self.current_received_streak,
        )
        if self.pending_outgoing_at is not None:
            self.their_response_delays.append(
                max(0.0, (sent_at - self.pending_outgoing_at).total_seconds())
            )
            self.pending_outgoing_at = None
        self.pending_incoming_at = sent_at


@dataclass(slots=True)
class _ParticipantStatisticsAccumulator:
    participant_id: str
    name: str
    sent_times: list[datetime] = field(default_factory=list)
    hour_counts: Counter[int] = field(default_factory=Counter)
    positive_weight: float = 0.0
    negative_weight: float = 0.0
    sentiment_messages: int = 0

    def add(
        self,
        *,
        sent_at: datetime,
        local_sent_at: datetime,
        positive_weight: float,
        negative_weight: float,
        sentiment_indicators: int,
    ) -> None:
        self.sent_times.append(sent_at)
        self.hour_counts[local_sent_at.hour] += 1
        self.positive_weight += positive_weight
        self.negative_weight += negative_weight
        if sentiment_indicators > 0:
            self.sentiment_messages += 1

    def build(self) -> ParticipantChatStatistics:
        intervals = [
            max(0.0, (current - previous).total_seconds())
            for previous, current in zip(self.sent_times, self.sent_times[1:], strict=False)
        ]
        return ParticipantChatStatistics(
            participant_id=self.participant_id,
            name=self.name,
            messages=len(self.sent_times),
            first_message_at=self.sent_times[0],
            last_message_at=self.sent_times[-1],
            busiest_hour=(
                max(sorted(self.hour_counts), key=lambda hour: self.hour_counts[hour])
                if self.hour_counts
                else None
            ),
            median_interval_seconds=_median_or_none(intervals),
            positive_weight=self.positive_weight,
            negative_weight=self.negative_weight,
            sentiment_messages=self.sentiment_messages,
        )


def _call_statistics_from_summaries(
    summaries: list[CallSummary] | tuple[CallSummary, ...],
) -> CallStatistics:
    durations = [
        duration
        for summary in summaries
        if summary.answered and (duration := summary.duration_seconds) is not None
    ]
    failed_reasons = {"failed", "failure", "error", "invalid", "abandoned"}
    return CallStatistics(
        total=len(summaries),
        answered=sum(summary.answered for summary in summaries),
        missed=sum(
            summary.outcome in {"missed", "silenced_by_dnd", "silenced_unknown_caller"}
            or (not summary.outcome and summary.state == "missed")
            for summary in summaries
        ),
        rejected=sum(
            summary.outcome == "rejected"
            or (not summary.outcome and summary.state == "rejected")
            for summary in summaries
        ),
        cancelled=sum(summary.outcome == "cancelled" for summary in summaries),
        unavailable=sum(summary.outcome == "unavailable" for summary in summaries),
        failed=sum(
            summary.outcome in {"invalid", "failed", "abandoned"}
            or (
                not summary.outcome
                and summary.terminal_reason.casefold() in failed_reasons
            )
            for summary in summaries
        ),
        ongoing=sum(summary.outcome in {"upcoming", "ongoing"} for summary in summaries),
        incoming=sum(summary.direction == "incoming" for summary in summaries),
        outgoing=sum(summary.direction == "outgoing" for summary in summaries),
        voice=sum(summary.kind == "voice" for summary in summaries),
        video=sum(summary.kind == "video" for summary in summaries),
        duration_total_seconds=sum(durations),
        duration_count=len(durations),
        median_duration_seconds=_median_or_none(durations),
    )


def _build_daily_chats(
    accumulators: dict[str, _DailyChatStatisticsAccumulator],
) -> tuple[DailyChatMessageStatistics, ...]:
    return tuple(
        sorted(
            (accumulator.build() for accumulator in accumulators.values()),
            key=lambda chat: (-chat.total, chat.name.casefold(), chat.chat_jid),
        )
    )


class MessageStore:
    def __init__(self, path: Path = DATABASE_PATH) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def load_chats(self, account_jid: str) -> list[Chat]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    jid, name, custom_name, is_group, notifications_muted,
                    notification_sound_path,
                    notification_settings_known, group_member_count, is_self_group,
                    unread_count, last_message_preview, last_message_at
                FROM chats
                WHERE account_jid = ?
                ORDER BY COALESCE(last_message_at, '') DESC, name COLLATE NOCASE
                """,
                (account_jid,),
            ).fetchall()

        return [
            Chat(
                jid=str(row["jid"]),
                name=str(row["custom_name"] or row["name"] or row["jid"]),
                custom_name=str(row["custom_name"] or ""),
                is_group=bool(row["is_group"]),
                notifications_muted=bool(row["notifications_muted"]),
                notification_settings_known=bool(row["notification_settings_known"]),
                notification_sound_path=str(row["notification_sound_path"] or ""),
                group_member_count=int(row["group_member_count"] or 0),
                is_self_group=bool(row["is_self_group"]),
                unread_count=int(row["unread_count"] or 0),
                last_message_preview=str(row["last_message_preview"] or ""),
                last_message_at=_datetime_from_db(row["last_message_at"]),
            )
            for row in rows
        ]

    def load_recent_messages(
        self,
        account_jid: str,
        chat_jid: str,
        limit: int = 80,
    ) -> list[Message]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM messages
                WHERE account_jid = ? AND chat_jid = ?
                ORDER BY julianday(sent_at) DESC, rowid DESC
                LIMIT ?
                """,
                (account_jid, chat_jid, limit),
            ).fetchall()

        return [_message_from_row(row) for row in reversed(rows)]

    def load_messages_before(
        self,
        account_jid: str,
        chat_jid: str,
        before: datetime,
        limit: int = 80,
        *,
        before_message: Message | None = None,
    ) -> list[Message]:
        """Load one local history page before a timestamp or exact cached row.

        Conversations intentionally open with a bounded cache.  Keeping this
        query separate from ``load_recent_messages`` lets the UI reveal the
        rest of an already-downloaded conversation before asking MAM again.
        ``before_message`` also retains rows with the same timestamp that
        precede the boundary row in the cache's stable order.
        """
        if limit <= 0:
            return []

        before_value = _datetime_to_db(before)
        with self._connect() as conn:
            cursor_row = None
            if before_message is not None and before_message.chat_jid == chat_jid:
                cursor_row = conn.execute(
                    "SELECT rowid FROM messages "
                    "WHERE account_jid = ? AND chat_jid = ? AND message_key = ?",
                    (account_jid, chat_jid, _message_key(before_message)),
                ).fetchone()
            # A timestamp alone skips messages sharing the page boundary.
            boundary = "julianday(sent_at) < julianday(?)"
            parameters: tuple[object, ...] = (account_jid, chat_jid, before_value)
            if cursor_row is not None:
                boundary = (
                    "(julianday(sent_at) < julianday(?) OR "
                    "(julianday(sent_at) = julianday(?) AND rowid < ?))"
                )
                parameters += (before_value, cursor_row["rowid"])
            rows = conn.execute(
                f"""
                SELECT *
                FROM messages
                WHERE account_jid = ? AND chat_jid = ?
                    AND {boundary}
                ORDER BY julianday(sent_at) DESC, rowid DESC
                LIMIT ?
                """,
                (*parameters, limit),
            ).fetchall()

        return [_message_from_row(row) for row in reversed(rows)]

    def load_message_by_id(
        self,
        account_jid: str,
        chat_jid: str,
        message_id: str,
    ) -> Message | None:
        if not message_id:
            return None

        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM messages
                WHERE rowid IN (
                    SELECT rowid FROM messages
                    WHERE account_jid = ? AND chat_jid = ? AND message_id = ?
                    UNION ALL
                    SELECT rowid FROM messages
                    WHERE account_jid = ? AND chat_jid = ? AND displayed_marker_id = ?
                )
                ORDER BY rowid DESC
                LIMIT 1
                """,
                (account_jid, chat_jid, message_id) * 2,
            ).fetchone()

        return _message_from_row(row) if row is not None else None

    def load_starred_messages(self, account_jid: str, chat_jid: str) -> list[Message]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM messages
                WHERE account_jid = ? AND chat_jid = ? AND starred = 1
                ORDER BY julianday(sent_at), rowid
                """,
                (account_jid, chat_jid),
            ).fetchall()

        return [_message_from_row(row) for row in rows]

    def load_media_messages(self, account_jid: str, chat_jid: str) -> list[Message]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM messages
                WHERE account_jid = ? AND chat_jid = ?
                    AND (
                        media_url != ''
                        OR audio_url != ''
                        OR body LIKE '%http://%'
                        OR body LIKE '%https://%'
                    )
                ORDER BY julianday(sent_at), rowid
                """,
                (account_jid, chat_jid),
            ).fetchall()

        return [_message_from_row(row) for row in rows]

    def load_storage_chat_records(self) -> list[StorageChatRecord]:
        """Return lightweight chat metadata used by the storage manager."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    chats.account_jid,
                    chats.jid AS chat_jid,
                    COALESCE(NULLIF(chats.custom_name, ''), chats.name, chats.jid) AS name,
                    chats.is_group,
                    COUNT(messages.message_key) AS message_count
                FROM chats
                LEFT JOIN messages
                    ON messages.account_jid = chats.account_jid
                    AND messages.chat_jid = chats.jid
                GROUP BY chats.account_jid, chats.jid
                ORDER BY name COLLATE NOCASE, chats.jid
                """
            ).fetchall()

        return [
            StorageChatRecord(
                account_jid=str(row["account_jid"]),
                chat_jid=str(row["chat_jid"]),
                name=str(row["name"] or row["chat_jid"]),
                is_group=bool(row["is_group"]),
                message_count=int(row["message_count"] or 0),
            )
            for row in rows
        ]

    def load_storage_media_records(self) -> list[StorageMediaRecord]:
        """Return local media references without hydrating complete messages."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT account_jid, chat_jid, media_local_path, media_kind, is_sticker
                FROM messages
                WHERE media_local_path != ''
                """
            ).fetchall()

        return [
            StorageMediaRecord(
                account_jid=str(row["account_jid"]),
                chat_jid=str(row["chat_jid"]),
                local_path=str(row["media_local_path"]),
                media_kind=str(row["media_kind"] or ""),
                is_sticker=bool(row["is_sticker"]),
            )
            for row in rows
        ]

    def load_latest_messages(self, account_jid: str) -> list[Message]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM messages
                WHERE rowid IN (
                    SELECT (
                        SELECT latest.rowid
                        FROM messages AS latest
                        WHERE latest.account_jid = ?
                            AND latest.chat_jid = grouped.chat_jid
                        ORDER BY julianday(latest.sent_at) DESC, latest.rowid DESC
                        LIMIT 1
                    )
                    FROM (
                        SELECT DISTINCT chat_jid
                        FROM messages
                        WHERE account_jid = ?
                    ) AS grouped
                )
                """,
                (account_jid, account_jid),
            ).fetchall()

        return [_message_from_row(row) for row in rows]

    def search_messages(
        self,
        account_jid: str,
        query: str,
        limit: int = 500,
        *,
        chat_jid: str | None = None,
        sent_on: date | None = None,
    ) -> list[Message]:
        if limit <= 0:
            return []

        terms = _search_terms(query)
        raw_terms = _raw_search_terms(query)
        if not terms and sent_on is None:
            return []

        search_expression = " || ' ' || ".join(
            (
                "COALESCE(messages.body, '')",
                "COALESCE(messages.reply_quote, '')",
                "COALESCE(messages.media_url, '')",
                "COALESCE(messages.media_filename, '')",
                "COALESCE(messages.sender_name, '')",
                "COALESCE(messages.sender_jid, '')",
                "COALESCE(messages.chat_jid, '')",
                "COALESCE(chats.name, '')",
                "COALESCE(chats.custom_name, '')",
            )
        )
        def fetch_rows(
            conn: sqlite3.Connection,
            *,
            normalized: bool,
        ) -> list[sqlite3.Row]:
            search_terms = terms if normalized else raw_terms
            where_clauses = ["messages.account_jid = ?"]
            parameters: list[object] = [account_jid]
            if chat_jid:
                where_clauses.append("messages.chat_jid = ?")
                parameters.append(chat_jid)
            expression = (
                _sqlite_normalized_search_expression(search_expression)
                if normalized
                else f"LOWER({search_expression})"
            )
            where_clauses.extend(
                f"{expression} LIKE ? ESCAPE '\\'"
                for _term in search_terms
            )
            parameters.extend(
                f"%{_escape_search_like(term)}%"
                for term in search_terms
            )
            if sent_on is not None:
                start_local = datetime.combine(sent_on, datetime_time.min).astimezone()
                end_local = start_local + timedelta(days=1)
                where_clauses.extend(
                    (
                        "messages.sent_at >= ?",
                        "messages.sent_at < ?",
                    )
                )
                parameters.extend(
                    (
                        _datetime_to_db(start_local),
                        _datetime_to_db(end_local),
                    )
                )
            return conn.execute(
                f"""
                SELECT messages.*, chats.name AS chat_name, chats.custom_name AS chat_custom_name
                FROM messages
                LEFT JOIN chats
                    ON chats.account_jid = messages.account_jid
                    AND chats.jid = messages.chat_jid
                WHERE {' AND '.join(where_clauses)}
                ORDER BY julianday(messages.sent_at) DESC, messages.rowid DESC
                LIMIT ?
                """,
                (*parameters, limit),
            ).fetchall()

        with self._connect() as conn:
            # Keep the common path in SQLite native code. A Python callback
            # once per message holds the GIL and freezes the wx event loop.
            rows = fetch_rows(conn, normalized=False)
            # Preserve accent-insensitive matching for queries such as
            # "cafe" / "café" when the native path did not fill the window.
            if terms and len(rows) < limit:
                rows = fetch_rows(conn, normalized=True)

        matches: list[Message] = []
        for row in rows:
            message = _message_from_row(row)
            matches.append(message)

        return list(reversed(matches))

    def load_message_dates(self, account_jid: str, chat_jid: str) -> list[date]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT sent_at
                FROM messages
                WHERE account_jid = ? AND chat_jid = ?
                """,
                (account_jid, chat_jid),
            ).fetchall()

        dates = {
            sent_at.astimezone().date()
            for row in rows
            if (sent_at := _datetime_from_db(row["sent_at"])) is not None
        }
        return sorted(dates, reverse=True)

    def load_statistics(
        self,
        account_jid: str,
        period_days: int | None = 30,
        *,
        now: datetime | None = None,
        chat_jid: str | None = None,
        chat_is_group: bool | None = None,
    ) -> MessageStatistics:
        if period_days is not None and period_days < 1:
            raise ValueError("period_days must be positive or None")

        reference_now = now or datetime.now().astimezone()
        if reference_now.tzinfo is None:
            reference_now = reference_now.astimezone()
        to_date = reference_now.date()
        from_date = (
            to_date - timedelta(days=period_days - 1)
            if period_days is not None
            else None
        )
        start_local = (
            datetime.combine(from_date, datetime_time.min, tzinfo=reference_now.tzinfo)
            if from_date is not None
            else None
        )

        query = """
            SELECT
                messages.chat_jid,
                messages.sent_at,
                messages.outgoing,
                messages.body,
                messages.media_kind,
                messages.is_sticker,
                messages.call_id,
                messages.call_sequence,
                messages.call_peer_jid,
                messages.call_chat_jid,
                messages.call_group_jid,
                messages.call_direction,
                messages.call_kind,
                messages.call_state,
                messages.call_event_at,
                messages.call_answered_at,
                messages.call_ended_at,
                messages.call_duration_seconds,
                messages.call_outcome,
                messages.call_source,
                messages.call_terminal_reason,
                messages.call_contract_version,
                COALESCE(
                    NULLIF(chats.custom_name, ''),
                    NULLIF(chats.name, ''),
                    messages.chat_jid
                ) AS chat_name,
                CASE
                    WHEN COALESCE(chats.is_group, 0) = 1 OR messages.chat_is_group = 1 THEN 1
                    ELSE 0
                END AS is_group
            FROM messages
            LEFT JOIN chats
                ON chats.account_jid = messages.account_jid
                AND chats.jid = messages.chat_jid
            WHERE messages.account_jid = ?
        """
        parameters: list[object] = [account_jid]
        if chat_jid is not None:
            query += " AND messages.chat_jid = ?"
            parameters.append(chat_jid)
        if chat_is_group is not None:
            query += """
                AND CASE
                    WHEN COALESCE(chats.is_group, 0) = 1 OR messages.chat_is_group = 1 THEN 1
                    ELSE 0
                END = ?
            """
            parameters.append(int(chat_is_group))
        if start_local is not None:
            query += " AND messages.sent_at >= ?"
            parameters.append(_datetime_to_db(start_local))
        query += " ORDER BY messages.sent_at, messages.rowid"

        with self._connect() as conn:
            gateway_component_jids = self._load_gateway_component_jids(conn, account_jid)
            rows = conn.execute(query, parameters).fetchall()

        daily_counts: defaultdict[date, list[int]] = defaultdict(lambda: [0, 0])
        daily_chat_accumulators: defaultdict[
            date,
            dict[str, _DailyChatStatisticsAccumulator],
        ] = defaultdict(dict)
        hour_counts: Counter[int] = Counter()
        chat_accumulators: dict[str, _ChatStatisticsAccumulator] = {}
        total_sent = 0
        total_received = 0
        stickers = 0
        audio_messages = 0
        image_messages = 0
        video_messages = 0
        file_messages = 0
        positive_weight = 0.0
        negative_weight = 0.0
        sentiment_messages = 0
        first_message_at: datetime | None = None
        last_message_at: datetime | None = None
        call_events: list[tuple[str, CallEvent]] = []
        call_chat_metadata: dict[str, tuple[str, bool]] = {}

        for row in rows:
            sent_at = _datetime_from_db(row["sent_at"])
            if sent_at is None:
                continue
            local_sent_at = sent_at.astimezone(reference_now.tzinfo)
            if start_local is not None and local_sent_at < start_local:
                continue
            if local_sent_at > reference_now:
                continue

            call_event = _call_event_from_row(row)
            if call_event is not None:
                call_chat_jid = str(row["chat_jid"])
                if call_chat_jid in gateway_component_jids:
                    # Administrative bridge traffic is not a user conversation and
                    # must not contribute to call totals or durations.
                    continue
                call_local_at = call_event.event_timestamp.astimezone(reference_now.tzinfo)
                if (
                    (start_local is None or call_local_at >= start_local)
                    and call_local_at <= reference_now
                ):
                    call_events.append((call_chat_jid, call_event))
                    call_chat_metadata.setdefault(
                        call_chat_jid,
                        (str(row["chat_name"] or call_chat_jid), bool(row["is_group"])),
                    )
                # The fallback remains visible in conversation history but structured call
                # phases never contribute to message totals, streaks, response times or sentiment.
                continue

            body = str(row["body"] or "")
            if _is_transcription_message(body):
                continue

            outgoing = bool(row["outgoing"])
            chat_jid = str(row["chat_jid"])
            if chat_jid in gateway_component_jids:
                continue
            day_counts = daily_counts[local_sent_at.date()]
            day_counts[0 if outgoing else 1] += 1
            hour_counts[local_sent_at.hour] += 1
            if outgoing:
                total_sent += 1
            else:
                total_received += 1

            is_sticker = bool(row["is_sticker"])
            media_kind = str(row["media_kind"] or "").casefold()
            if is_sticker:
                stickers += 1
            elif media_kind == "audio":
                audio_messages += 1
            elif media_kind == "image":
                image_messages += 1
            elif media_kind == "video":
                video_messages += 1
            elif media_kind == "file":
                file_messages += 1

            message_sentiment = sentiment_weights(body)
            positive_weight += message_sentiment.positive
            negative_weight += message_sentiment.negative
            if message_sentiment.indicators > 0:
                sentiment_messages += 1

            accumulator = chat_accumulators.get(chat_jid)
            if accumulator is None:
                accumulator = _ChatStatisticsAccumulator(
                    chat_jid=chat_jid,
                    name=str(row["chat_name"] or chat_jid),
                    is_group=bool(row["is_group"]),
                )
                chat_accumulators[chat_jid] = accumulator
            accumulator.add(
                outgoing=outgoing,
                sent_at=sent_at,
                local_sent_at=local_sent_at,
                media_kind=media_kind,
                is_sticker=is_sticker,
                positive_weight=message_sentiment.positive,
                negative_weight=message_sentiment.negative,
                sentiment_indicators=message_sentiment.indicators,
            )
            day_accumulators = daily_chat_accumulators[local_sent_at.date()]
            daily_accumulator = day_accumulators.get(chat_jid)
            if daily_accumulator is None:
                daily_accumulator = _DailyChatStatisticsAccumulator(
                    chat_jid=chat_jid,
                    name=accumulator.name,
                    is_group=accumulator.is_group,
                )
                day_accumulators[chat_jid] = daily_accumulator
            daily_accumulator.add(
                outgoing=outgoing,
                media_kind=media_kind,
                is_sticker=is_sticker,
            )

            if first_message_at is None or sent_at < first_message_at:
                first_message_at = sent_at
            if last_message_at is None or sent_at > last_message_at:
                last_message_at = sent_at

        call_summaries = aggregate_call_events(event for _chat_jid, event in call_events)
        call_statistics = _call_statistics_from_summaries(call_summaries)
        calls_by_day: defaultdict[date, list[CallSummary]] = defaultdict(list)
        call_summaries_by_chat: defaultdict[str, list[CallSummary]] = defaultdict(list)
        chat_by_call: dict[str, str] = {}
        for chat_jid, event in call_events:
            if chat_jid not in gateway_component_jids:
                chat_by_call.setdefault(event.call_id, chat_jid)
        for summary in call_summaries:
            local_call_at = summary.event_timestamp.astimezone(reference_now.tzinfo)
            calls_by_day[local_call_at.date()].append(summary)
            chat_jid = chat_by_call.get(summary.call_id)
            if chat_jid:
                call_summaries_by_chat[chat_jid].append(summary)

        if from_date is not None:
            daily = tuple(
                DailyMessageStatistics(
                    day=from_date + timedelta(days=offset),
                    sent=daily_counts[from_date + timedelta(days=offset)][0],
                    received=daily_counts[from_date + timedelta(days=offset)][1],
                    chats=_build_daily_chats(
                        daily_chat_accumulators[from_date + timedelta(days=offset)]
                    ),
                    calls=_call_statistics_from_summaries(
                        calls_by_day[from_date + timedelta(days=offset)]
                    ),
                )
                for offset in range(period_days or 0)
            )
            calendar_days = period_days or 0
        else:
            active_dates = sorted(set(daily_counts) | set(calls_by_day))
            daily = tuple(
                DailyMessageStatistics(
                    day=day,
                    sent=daily_counts[day][0],
                    received=daily_counts[day][1],
                    chats=_build_daily_chats(daily_chat_accumulators[day]),
                    calls=_call_statistics_from_summaries(calls_by_day[day]),
                )
                for day in active_dates
            )
            from_date = active_dates[0] if active_dates else None
            calendar_days = (
                (to_date - from_date).days + 1
                if from_date is not None
                else 0
            )

        for chat_jid, summaries in call_summaries_by_chat.items():
            if chat_jid in chat_accumulators:
                continue
            name, is_group = call_chat_metadata.get(chat_jid, (chat_jid, False))
            call_times = [summary.event_timestamp for summary in summaries]
            chat_accumulators[chat_jid] = _ChatStatisticsAccumulator(
                chat_jid=chat_jid,
                name=name,
                is_group=is_group,
                first_message_at=min(call_times),
                last_message_at=max(call_times),
            )

        chats = tuple(
            sorted(
                (
                    ChatMessageStatistics(
                        chat_jid=accumulator.chat_jid,
                        name=accumulator.name,
                        is_group=accumulator.is_group,
                        sent=accumulator.sent,
                        received=accumulator.received,
                        current_received_streak=accumulator.current_received_streak,
                        maximum_received_streak=accumulator.maximum_received_streak,
                        current_sent_streak=accumulator.current_sent_streak,
                        median_my_response_seconds=_median_or_none(
                            accumulator.my_response_delays
                        ),
                        median_their_response_seconds=_median_or_none(
                            accumulator.their_response_delays
                        ),
                        active_days=len(accumulator.active_dates),
                        first_message_at=accumulator.first_message_at or reference_now,
                        last_message_at=accumulator.last_message_at or reference_now,
                        busiest_hour=(
                            max(
                                sorted(accumulator.hour_counts),
                                key=lambda hour: accumulator.hour_counts[hour],
                            )
                            if accumulator.hour_counts
                            else None
                        ),
                        stickers=accumulator.stickers,
                        audio_messages=accumulator.audio_messages,
                        image_messages=accumulator.image_messages,
                        video_messages=accumulator.video_messages,
                        file_messages=accumulator.file_messages,
                        positive_weight=accumulator.positive_weight,
                        negative_weight=accumulator.negative_weight,
                        sentiment_messages=accumulator.sentiment_messages,
                        calls=_call_statistics_from_summaries(
                            call_summaries_by_chat[accumulator.chat_jid]
                        ),
                    )
                    for accumulator in chat_accumulators.values()
                ),
                key=lambda chat: (-chat.total, chat.name.casefold(), chat.chat_jid),
            )
        )
        my_response_delays = [
            delay
            for accumulator in chat_accumulators.values()
            if not accumulator.is_group
            for delay in accumulator.my_response_delays
        ]
        their_response_delays = [
            delay
            for accumulator in chat_accumulators.values()
            if not accumulator.is_group
            for delay in accumulator.their_response_delays
        ]
        busiest_hour = (
            max(sorted(hour_counts), key=lambda hour: hour_counts[hour])
            if hour_counts
            else None
        )

        return MessageStatistics(
            period_days=period_days,
            from_date=from_date,
            to_date=to_date,
            first_message_at=first_message_at,
            last_message_at=last_message_at,
            total_sent=total_sent,
            total_received=total_received,
            active_days=sum(1 for counts in daily_counts.values() if sum(counts) > 0),
            calendar_days=calendar_days,
            stickers=stickers,
            audio_messages=audio_messages,
            image_messages=image_messages,
            video_messages=video_messages,
            file_messages=file_messages,
            busiest_hour=busiest_hour,
            median_my_response_seconds=_median_or_none(my_response_delays),
            median_their_response_seconds=_median_or_none(their_response_delays),
            positive_weight=positive_weight,
            negative_weight=negative_weight,
            sentiment_messages=sentiment_messages,
            daily=daily,
            chats=chats,
            calls=call_statistics,
        )

    def load_chat_statistics(
        self,
        account_jid: str,
        chat_jid: str,
        period_days: int | None = 30,
        *,
        now: datetime | None = None,
    ) -> LocalChatStatistics:
        statistics = self.load_statistics(
            account_jid,
            period_days,
            now=now,
            chat_jid=chat_jid,
        )
        overview = statistics.chats[0] if statistics.chats else None
        reference_now = now or datetime.now().astimezone()
        if reference_now.tzinfo is None:
            reference_now = reference_now.astimezone()
        start_local = (
            datetime.combine(
                statistics.from_date,
                datetime_time.min,
                tzinfo=reference_now.tzinfo,
            )
            if statistics.from_date is not None and period_days is not None
            else None
        )

        query = """
            SELECT sent_at, outgoing, sender_jid, sender_name, body, media_kind, retracted
            FROM messages
            WHERE account_jid = ? AND chat_jid = ? AND call_id = ''
        """
        parameters: list[object] = [account_jid, chat_jid]
        if start_local is not None:
            query += " AND sent_at >= ?"
            parameters.append(_datetime_to_db(start_local))
        query += " ORDER BY sent_at, rowid"
        with self._connect() as conn:
            gateway_component_jids = self._load_gateway_component_jids(conn, account_jid)
            rows = conn.execute(query, parameters).fetchall()
        if chat_jid in gateway_component_jids:
            rows = []

        participant_accumulators: dict[str, _ParticipantStatisticsAccumulator] = {}
        hourly_activity: Counter[int] = Counter()
        message_times: list[datetime] = []
        phrase_bodies: list[str] = []
        chat_name = overview.name if overview is not None else chat_jid
        is_group = bool(overview and overview.is_group)

        for row in rows:
            sent_at = _datetime_from_db(row["sent_at"])
            if sent_at is None:
                continue
            local_sent_at = sent_at.astimezone(reference_now.tzinfo)
            if start_local is not None and local_sent_at < start_local:
                continue
            if local_sent_at > reference_now:
                continue

            body = "" if bool(row["retracted"]) else str(row["body"] or "")
            if _is_transcription_message(body):
                continue

            outgoing = bool(row["outgoing"])
            sender_jid = str(row["sender_jid"] or "")
            sender_name = str(row["sender_name"] or "")
            if outgoing:
                participant_id = "__me__"
                participant_name = "Tú"
            elif is_group:
                participant_id = sender_jid or sender_name or "__unknown__"
                participant_name = sender_name or sender_jid or "Participante sin nombre"
            else:
                participant_id = chat_jid
                participant_name = chat_name

            message_sentiment = sentiment_weights(body)
            accumulator = participant_accumulators.get(participant_id)
            if accumulator is None:
                accumulator = _ParticipantStatisticsAccumulator(
                    participant_id=participant_id,
                    name=participant_name,
                )
                participant_accumulators[participant_id] = accumulator
            accumulator.add(
                sent_at=sent_at,
                local_sent_at=local_sent_at,
                positive_weight=message_sentiment.positive,
                negative_weight=message_sentiment.negative,
                sentiment_indicators=message_sentiment.indicators,
            )
            hourly_activity[local_sent_at.hour] += 1
            message_times.append(sent_at)
            if (
                body
                and not str(row["media_kind"] or "")
                and not _is_transcription_message(body)
            ):
                phrase_bodies.append(body)

        intervals = [
            max(0.0, (current - previous).total_seconds())
            for previous, current in zip(message_times, message_times[1:], strict=False)
        ]
        participants = tuple(
            sorted(
                (accumulator.build() for accumulator in participant_accumulators.values()),
                key=lambda participant: (-participant.messages, participant.name.casefold()),
            )
        )
        return LocalChatStatistics(
            period_days=period_days,
            from_date=statistics.from_date,
            to_date=statistics.to_date,
            chat_jid=chat_jid,
            name=chat_name,
            is_group=is_group,
            overview=overview,
            median_message_interval_seconds=_median_or_none(intervals),
            longest_message_interval_seconds=max(intervals) if intervals else None,
            hourly_activity=tuple(sorted(hourly_activity.items())),
            participants=participants,
            recurrent_phrases=_recurrent_phrases(phrase_bodies),
        )

    @staticmethod
    def _load_gateway_component_jids(
        conn: sqlite3.Connection,
        account_jid: str,
    ) -> set[str]:
        rows = conn.execute(
            """
            SELECT DISTINCT component.jid
            FROM chats AS component
            WHERE component.account_jid = ?
                AND instr(component.jid, '@') = 0
                AND EXISTS (
                    SELECT 1
                    FROM chats AS child
                    WHERE child.account_jid = component.account_jid
                        AND instr(child.jid, '@') > 0
                        AND substr(child.jid, instr(child.jid, '@') + 1) = component.jid
                )
            """,
            (account_jid,),
        ).fetchall()
        return {str(row["jid"]) for row in rows}

    def upsert_chat(self, account_jid: str, chat: Chat) -> None:
        with self._connect() as conn:
            self._upsert_chat(conn, account_jid, chat)

    def supersede_chat_summary(
        self,
        account_jid: str,
        chat_jid: str,
        expected_at: datetime,
        preview: str,
        last_message_at: datetime,
    ) -> bool:
        """Replace a summary even with an earlier time, only if it is still *expected_at*.

        Summaries otherwise only move forward; this compare-and-swap lets a
        message replace a reaction stamped with local arrival time without
        overwriting any newer summary written meanwhile.
        """
        expected = _datetime_to_db(expected_at)
        if not expected or not preview:
            return False
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE chats
                SET last_message_preview = ?, last_message_at = ?, updated_at = ?
                WHERE account_jid = ? AND jid = ? AND last_message_at = ?
                """,
                (
                    preview,
                    _datetime_to_db(last_message_at),
                    _datetime_to_db(datetime.now()),
                    account_jid,
                    chat_jid,
                    expected,
                ),
            )
            return cursor.rowcount > 0

    def upsert_chats(self, account_jid: str, chats: list[Chat]) -> None:
        with self._connect() as conn:
            for chat in chats:
                self._upsert_chat(conn, account_jid, chat)

    def rename_chat(self, account_jid: str, chat_jid: str, name: str) -> None:
        now = _datetime_to_db(datetime.now())
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO chats (
                    account_jid, jid, name, custom_name, unread_count,
                    last_message_preview, last_message_at, updated_at
                )
                VALUES (?, ?, ?, ?, 0, '', NULL, ?)
                ON CONFLICT(account_jid, jid) DO UPDATE SET
                    custom_name = excluded.custom_name,
                    updated_at = excluded.updated_at
                """,
                (account_jid, chat_jid, name, name, now),
            )

    def set_chat_group_flag(self, account_jid: str, chat_jid: str, is_group: bool) -> None:
        now = _datetime_to_db(datetime.now())
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE chats
                SET is_group = ?, updated_at = ?
                WHERE account_jid = ? AND jid = ?
                """,
                (int(is_group), now, account_jid, chat_jid),
            )

    def set_chat_notifications_muted(
        self,
        account_jid: str,
        chat_jid: str,
        muted: bool,
    ) -> None:
        now = _datetime_to_db(datetime.now())
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE chats
                SET notifications_muted = ?, notification_settings_known = 1, updated_at = ?
                WHERE account_jid = ? AND jid = ?
                """,
                (int(muted), now, account_jid, chat_jid),
            )

    def set_chat_notification_sound_path(
        self,
        account_jid: str,
        chat_jid: str,
        sound_path: str,
    ) -> None:
        now = _datetime_to_db(datetime.now())
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE chats
                SET notification_sound_path = ?, updated_at = ?
                WHERE account_jid = ? AND jid = ?
                """,
                (sound_path.strip(), now, account_jid, chat_jid),
            )

    def load_chat_media_paths(self, account_jid: str, chat_jid: str) -> list[str]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT media_local_path
                FROM messages
                WHERE account_jid = ? AND chat_jid = ? AND media_local_path != ''
                """,
                (account_jid, chat_jid),
            ).fetchall()
        return list(dict.fromkeys(str(row["media_local_path"]) for row in rows))

    def delete_chat(self, account_jid: str, chat_jid: str) -> None:
        now = _datetime_to_db(datetime.now())
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM group_message_info WHERE account_jid = ? AND chat_jid = ?",
                (account_jid, chat_jid),
            )
            conn.execute(
                "DELETE FROM group_participants WHERE account_jid = ? AND group_jid = ?",
                (account_jid, chat_jid),
            )
            conn.execute(
                "DELETE FROM messages WHERE account_jid = ? AND chat_jid = ?",
                (account_jid, chat_jid),
            )
            conn.execute(
                "DELETE FROM deleted_messages WHERE account_jid = ? AND chat_jid = ?",
                (account_jid, chat_jid),
            )
            conn.execute(
                """
                UPDATE chats
                SET unread_count = 0, last_message_preview = '', last_message_at = NULL,
                    updated_at = ?
                WHERE account_jid = ? AND jid = ?
                """,
                (now, account_jid, chat_jid),
            )

    def load_group_participants(self, account_jid: str, group_jid: str) -> list[GroupParticipant]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT group_jid, participant_jid, nick
                FROM group_participants
                WHERE account_jid = ? AND group_jid = ?
                ORDER BY nick COLLATE NOCASE
                """,
                (account_jid, group_jid),
            ).fetchall()

        return [
            GroupParticipant(
                group_jid=str(row["group_jid"]),
                jid=str(row["participant_jid"]),
                nick=str(row["nick"]),
            )
            for row in rows
        ]

    def upsert_group_participant(self, account_jid: str, participant: GroupParticipant) -> None:
        self.upsert_group_participants(account_jid, [participant])

    def upsert_group_participants(
        self,
        account_jid: str,
        participants: list[GroupParticipant],
    ) -> None:
        valid_participants = [
            participant
            for participant in participants
            if participant.group_jid and participant.jid and participant.nick
        ]
        if not valid_participants:
            return

        with self._connect() as conn:
            now = _datetime_to_db(datetime.now())
            conn.executemany(
                """
                INSERT INTO group_participants (
                    account_jid, group_jid, participant_jid, nick, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(account_jid, group_jid, participant_jid) DO UPDATE SET
                    nick = excluded.nick,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        account_jid,
                        participant.group_jid,
                        participant.jid,
                        participant.nick,
                        now,
                    )
                    for participant in valid_participants
                ],
            )

    def replace_group_participants(
        self,
        account_jid: str,
        group_jid: str,
        participants: list[GroupParticipant],
    ) -> None:
        """Replace one authoritative MUC roster snapshot, including departures."""
        valid_by_jid = {
            participant.jid: participant
            for participant in participants
            if participant.group_jid == group_jid and participant.jid and participant.nick
        }
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM group_participants WHERE account_jid = ? AND group_jid = ?",
                (account_jid, group_jid),
            )
            conn.executemany(
                """
                INSERT INTO group_participants (
                    account_jid, group_jid, participant_jid, nick, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                [
                    (
                        account_jid,
                        group_jid,
                        participant.jid,
                        participant.nick,
                        _datetime_to_db(datetime.now()),
                    )
                    for participant in valid_by_jid.values()
                ],
            )

    def update_message_media_local_path(
        self,
        account_jid: str,
        message: Message,
    ) -> None:
        with self._connect() as conn:
            cursor = conn.execute(
                """
                UPDATE messages
                SET body = CASE WHEN ? != '' THEN ? ELSE body END,
                    media_local_path = ?, media_size = ?,
                    media_alt_text = COALESCE(NULLIF(?, ''), media_alt_text),
                    media_duration_seconds = COALESCE(
                        NULLIF(?, 0),
                        media_duration_seconds
                    ),
                    media_mime = COALESCE(
                        NULLIF(?, ''),
                        media_mime
                    ),
                    media_filename = COALESCE(NULLIF(?, ''), media_filename),
                    is_sticker = CASE
                        WHEN ? = 1 OR is_sticker = 1 THEN 1
                        ELSE 0
                    END
                WHERE account_jid = ? AND chat_jid = ?
                    AND (
                        message_key = ?
                        OR (? != '' AND message_id = ?)
                        OR (? != '' AND media_url = ?)
                    )
                """,
                (
                    message.body,
                    message.body,
                    message.media_local_path,
                    message.media_size,
                    message.media_alt_text,
                    message.media_duration_seconds,
                    message.media_mime,
                    message.media_filename,
                    int(message.is_sticker),
                    account_jid,
                    message.chat_jid,
                    _message_key(message),
                    message.message_id,
                    message.message_id,
                    message.media_url,
                    message.media_url,
                ),
            )
            if cursor.rowcount == 0:
                self._upsert_message(conn, account_jid, message)
            self._upsert_message_chat_summary(conn, account_jid, message)

    def clear_missing_media_local_paths(self) -> int:
        """Clear database references whose local file no longer exists."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT rowid AS db_rowid, media_local_path
                FROM messages
                WHERE media_local_path != ''
                """
            ).fetchall()
            missing_rowids = [
                int(row["db_rowid"])
                for row in rows
                if not Path(str(row["media_local_path"])).is_file()
            ]
            conn.executemany(
                "UPDATE messages SET media_local_path = '' WHERE rowid = ?",
                ((rowid,) for rowid in missing_rowids),
            )
        return len(missing_rowids)

    def audit_database(self) -> DatabaseAudit:
        """Collect database facts without opening a write transaction."""
        if not self.path.is_file():
            raise FileNotFoundError(self.path)

        sizes = {
            suffix: _file_size(Path(f"{self.path}{suffix}"))
            for suffix in ("", "-wal", "-shm", "-journal")
        }
        uri = f"file:{self.path.resolve().as_posix()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 5000")

            def scalar(sql: str, parameters: tuple[object, ...] = ()) -> int:
                return int(conn.execute(sql, parameters).fetchone()[0] or 0)

            tables = tuple(
                str(row["name"])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall()
            )
            table_rows = tuple(
                (table, scalar(f'SELECT COUNT(*) FROM "{table}"')) for table in tables
            )
            empty_chat_count = scalar(
                """
                SELECT COUNT(*)
                FROM chats AS c
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM messages AS m
                    WHERE m.account_jid = c.account_jid AND m.chat_jid = c.jid
                )
                """
            )
            empty_group_chat_count = scalar(
                """
                SELECT COUNT(*)
                FROM chats AS c
                WHERE c.is_group = 1
                    AND NOT EXISTS (
                        SELECT 1
                        FROM messages AS m
                        WHERE m.account_jid = c.account_jid AND m.chat_jid = c.jid
                    )
                """
            )
            participant_groups_without_messages = scalar(
                """
                SELECT COUNT(*)
                FROM (
                    SELECT p.account_jid, p.group_jid
                    FROM group_participants AS p
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM messages AS m
                        WHERE m.account_jid = p.account_jid
                            AND m.chat_jid = p.group_jid
                    )
                    GROUP BY p.account_jid, p.group_jid
                )
                """
            )
            return DatabaseAudit(
                database_bytes=sizes[""],
                wal_bytes=sizes["-wal"],
                shm_bytes=sizes["-shm"],
                journal_bytes=sizes["-journal"],
                page_size=int(conn.execute("PRAGMA page_size").fetchone()[0]),
                page_count=int(conn.execute("PRAGMA page_count").fetchone()[0]),
                freelist_count=int(conn.execute("PRAGMA freelist_count").fetchone()[0]),
                user_version=int(conn.execute("PRAGMA user_version").fetchone()[0]),
                journal_mode=str(conn.execute("PRAGMA journal_mode").fetchone()[0] or ""),
                integrity_check=str(conn.execute("PRAGMA integrity_check").fetchone()[0]),
                quick_check=str(conn.execute("PRAGMA quick_check").fetchone()[0]),
                table_rows=table_rows,
                chat_count=scalar("SELECT COUNT(*) FROM chats"),
                message_count=scalar("SELECT COUNT(*) FROM messages"),
                empty_chat_count=empty_chat_count,
                empty_group_chat_count=empty_group_chat_count,
                empty_contact_count=empty_chat_count - empty_group_chat_count,
                participant_count=scalar("SELECT COUNT(*) FROM group_participants"),
                participant_group_count=scalar(
                    "SELECT COUNT(*) FROM "
                    "(SELECT account_jid, group_jid FROM group_participants "
                    "GROUP BY account_jid, group_jid)"
                ),
                participants_without_messages=scalar(
                    """
                    SELECT COUNT(*)
                    FROM group_participants AS p
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM messages AS m
                        WHERE m.account_jid = p.account_jid AND m.chat_jid = p.group_jid
                    )
                    """
                ),
                participant_groups_without_messages=participant_groups_without_messages,
                audio_message_count=scalar(
                    "SELECT COUNT(*) FROM messages WHERE media_kind = 'audio' OR audio_url != ''"
                ),
                zapia_transcription_count=scalar(
                    "SELECT COUNT(*) FROM messages "
                    "WHERE lower(body) LIKE '%transcrito gratis por zapia.com/app%'"
                ),
                deepgram_transcription_count=scalar(
                    "SELECT COUNT(*) FROM messages "
                    "WHERE body LIKE 'Transcripción:%' AND body LIKE '%Transcrito en %'"
                ),
            )

    def preview_database_optimization(self) -> DatabaseOptimizationPreview:
        """Estimate the conservative cleanup on a temporary SQLite copy."""
        audit = self.audit_database()
        file_descriptor, raw_path = tempfile.mkstemp(
            prefix="cliente-xmpp-db-preview-",
            suffix=".sqlite3",
        )
        os.close(file_descriptor)
        preview_path = Path(raw_path)
        try:
            source_uri = f"file:{self.path.resolve().as_posix()}?mode=ro"
            with closing(sqlite3.connect(source_uri, uri=True)) as source:
                source.execute("PRAGMA query_only = ON")
                destination = sqlite3.connect(preview_path)
                try:
                    source.backup(destination)
                    destination.execute("PRAGMA journal_mode = DELETE")
                    removed = destination.execute(
                        """
                        DELETE FROM group_participants
                        WHERE NOT EXISTS (
                            SELECT 1
                            FROM messages
                            WHERE messages.account_jid = group_participants.account_jid
                                AND messages.chat_jid = group_participants.group_jid
                        )
                        """
                    ).rowcount
                    destination.commit()
                    destination.execute("VACUUM")
                finally:
                    destination.close()
            return DatabaseOptimizationPreview(
                audit=audit,
                estimated_final_bytes=_database_family_size(preview_path),
                estimated_removed_participant_count=max(0, int(removed)),
            )
        finally:
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(f"{preview_path}{suffix}").unlink(missing_ok=True)

    def create_database_backup(self, backup_path: Path) -> Path:
        """Checkpoint and create a consistent SQLite backup before writes."""
        backup_path = Path(backup_path)
        if backup_path.resolve() == self.path.resolve():
            raise ValueError("El respaldo debe ser distinto de la base original.")
        if backup_path.exists():
            raise FileExistsError(backup_path)
        backup_path.parent.mkdir(parents=True, exist_ok=True)

        with closing(sqlite3.connect(self.path)) as source:
            source.execute("PRAGMA busy_timeout = 5000")
            checkpoint = source.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if checkpoint and int(checkpoint[0]) != 0:
                raise RuntimeError("No se pudo completar el checkpoint de WAL.")
            quick_check = str(source.execute("PRAGMA quick_check").fetchone()[0])
            if quick_check.lower() != "ok":
                raise RuntimeError(f"La comprobación de SQLite no fue correcta: {quick_check}")
            destination = sqlite3.connect(backup_path)
            try:
                source.backup(destination)
                destination.commit()
            finally:
                destination.close()
        return backup_path

    def optimize_database(self, backup_path: Path) -> DatabaseOptimizationResult:
        """Backup, remove only stale participant cache, checkpoint, and VACUUM."""
        before = self.audit_database()
        self.create_database_backup(backup_path)

        with self._connect() as conn:
            removed = conn.execute(
                """
                DELETE FROM group_participants
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM messages
                    WHERE messages.account_jid = group_participants.account_jid
                        AND messages.chat_jid = group_participants.group_jid
                )
                """
            ).rowcount

        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("PRAGMA busy_timeout = 5000")
            checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if checkpoint and int(checkpoint[0]) != 0:
                raise RuntimeError("No se pudo completar el checkpoint de WAL posterior.")
            conn.execute("VACUUM")

        after = self.audit_database()
        return DatabaseOptimizationResult(
            before=before,
            after=after,
            backup_path=str(backup_path),
            removed_participant_count=max(0, int(removed)),
        )

    def compact_database(self) -> None:
        """Reclaim unused SQLite pages without changing the schema."""
        with sqlite3.connect(self.path) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("VACUUM")

    def update_message_starred(self, account_jid: str, message: Message) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE messages
                SET starred = ?
                WHERE account_jid = ? AND chat_jid = ?
                    AND (message_key = ? OR (? != '' AND message_id = ?))
                """,
                (
                    int(message.starred),
                    account_jid,
                    message.chat_jid,
                    _message_key(message),
                    message.message_id,
                    message.message_id,
                ),
            )

    def upsert_messages(self, account_jid: str, messages: list[Message]) -> None:
        messages = [
            message
            for message in messages
            if not (message.outgoing and is_local_bridge_command(message.body))
        ]
        if not messages:
            return

        with self._connect() as conn:
            deleted_ids = {
                (str(row["chat_jid"]), str(row["message_id"]))
                for row in conn.execute(
                    """
                    SELECT chat_jid, message_id
                    FROM deleted_messages
                    WHERE account_jid = ?
                    """,
                    (account_jid,),
                ).fetchall()
            }
            for message in messages:
                if message.message_id and (message.chat_jid, message.message_id) in deleted_ids:
                    continue
                self._upsert_message(conn, account_jid, message)
                self._upsert_message_chat_summary(conn, account_jid, message)

    def upsert_poll_vote(
        self,
        account_jid: str,
        chat_jid: str,
        poll_id: str,
        voter_id: str,
        option_hashes: tuple[str, ...],
    ) -> None:
        if not all((account_jid, chat_jid, poll_id, voter_id)):
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO poll_votes (
                    account_jid, chat_jid, poll_id, voter_id, option_hashes_json
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(account_jid, chat_jid, poll_id, voter_id) DO UPDATE SET
                    option_hashes_json = excluded.option_hashes_json
                """,
                (
                    account_jid,
                    chat_jid,
                    poll_id,
                    voter_id,
                    json.dumps(list(option_hashes), separators=(",", ":")),
                ),
            )

    def load_poll_votes(
        self,
        account_jid: str,
        chat_jid: str,
    ) -> dict[tuple[str, str], tuple[str, ...]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT poll_id, voter_id, option_hashes_json
                FROM poll_votes
                WHERE account_jid = ? AND chat_jid = ?
                """,
                (account_jid, chat_jid),
            ).fetchall()
        results: dict[tuple[str, str], tuple[str, ...]] = {}
        for row in rows:
            try:
                hashes = tuple(
                    str(value).strip().lower()
                    for value in json.loads(str(row["option_hashes_json"] or "[]"))
                    if str(value).strip()
                )
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            results[(str(row["poll_id"]), str(row["voter_id"]))] = hashes
        return results

    def delete_local_message(self, account_jid: str, chat_jid: str, message_id: str) -> None:
        if not account_jid or not chat_jid or not message_id:
            return

        with self._connect() as conn:
            cursor = conn.execute(
                """
                DELETE FROM messages
                WHERE account_jid = ? AND chat_jid = ? AND message_id = ?
                  AND outgoing = 1
                  AND message_id LIKE 'cliente-xmpp-%'
                """,
                (account_jid, chat_jid, message_id),
            )
            if cursor.rowcount > 0:
                self._delete_message_info(conn, account_jid, chat_jid, message_id)
                self._rebuild_chat_summary(conn, account_jid, chat_jid)

    def delete_cached_message(self, account_jid: str, chat_jid: str, message_id: str) -> None:
        """Remove one message and remember it so a stale sync cannot restore it."""
        if not account_jid or not chat_jid or not message_id:
            return

        with self._connect() as conn:
            self._delete_message_info(conn, account_jid, chat_jid, message_id)
            conn.execute(
                """
                INSERT OR IGNORE INTO deleted_messages (
                    account_jid, chat_jid, message_id, deleted_at
                ) VALUES (?, ?, ?, ?)
                """,
                (account_jid, chat_jid, message_id, _datetime_to_db(datetime.now())),
            )
            cursor = conn.execute(
                """
                DELETE FROM messages
                WHERE account_jid = ? AND chat_jid = ? AND message_id = ?
                """,
                (account_jid, chat_jid, message_id),
            )
            if cursor.rowcount > 0:
                self._rebuild_chat_summary(conn, account_jid, chat_jid)

    def load_deleted_message_ids(self, account_jid: str, chat_jid: str) -> set[str]:
        if not account_jid or not chat_jid:
            return set()

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT message_id
                FROM deleted_messages
                WHERE account_jid = ? AND chat_jid = ?
                """,
                (account_jid, chat_jid),
            ).fetchall()
        return {str(row["message_id"]) for row in rows if str(row["message_id"])}

    def load_group_message_info(
        self, account_jid: str, chat_jid: str, message_id: str, reference_id: str = "",
    ) -> GroupMessageInfo | None:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT data FROM group_message_info "
                "WHERE account_jid=? AND chat_jid=? "
                "AND (message_id IN (?, ?) OR legacy_id IN (?, ?)) "
                "ORDER BY message_id=? DESC",
                (account_jid, chat_jid, message_id, reference_id,
                 message_id, reference_id or message_id, message_id),
            ).fetchall()
        info = None
        for row in rows:
            value = replace(self._group_message_info_from_json(row[0]), message_id=message_id)
            info = merge_message_info(info, value)
        return info

    @staticmethod
    def _delete_message_info(
        conn: sqlite3.Connection, account_jid: str, chat_jid: str, message_id: str,
    ) -> None:
        conn.execute(
            "DELETE FROM group_message_info WHERE account_jid=? AND chat_jid=? AND "
            "(message_id=? OR legacy_id=? OR legacy_id IN ("
            "SELECT legacy_id FROM group_message_info WHERE account_jid=? AND chat_jid=? "
            "AND message_id=? AND legacy_id!=''))",
            (account_jid, chat_jid, message_id, message_id, account_jid, chat_jid, message_id),
        )

    @staticmethod
    def _group_message_info_from_json(data: str) -> GroupMessageInfo:
        value = json.loads(data)
        value["participants"] = tuple(ParticipantReceipt(**row) for row in value["participants"])
        return GroupMessageInfo(**value)

    def save_group_message_info(self, account_jid: str, info: GroupMessageInfo) -> GroupMessageInfo:
        with self._connect() as conn:
            # Reserve the writer before reading so concurrent refreshes cannot lose an acuse.
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT data FROM group_message_info WHERE account_jid=? AND chat_jid=? "
                "AND (message_id=? OR (legacy_id!='' AND legacy_id=?))",
                (account_jid, info.chat_jid, info.message_id, info.legacy_id),
            ).fetchall()
            previous = None
            for record in rows:
                value = replace(
                    self._group_message_info_from_json(record[0]), message_id=info.message_id,
                )
                previous = merge_message_info(previous, value)
            merged = merge_message_info(previous, info)
            conn.execute(
                "INSERT OR REPLACE INTO group_message_info "
                "(account_jid, chat_jid, message_id, data, legacy_id) VALUES (?, ?, ?, ?, ?)",
                (account_jid, info.chat_jid, info.message_id,
                 json.dumps(asdict(merged)), merged.legacy_id),
            )
        return merged

    def _initialize(self) -> None:
        with self._connect() as conn:
            previous_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            conn.execute("""
                CREATE TABLE IF NOT EXISTS group_message_info (
                    account_jid TEXT NOT NULL, chat_jid TEXT NOT NULL,
                    message_id TEXT NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY (account_jid, chat_jid, message_id)
                )
            """)
            if "legacy_id" not in {
                str(row["name"]) for row in conn.execute("PRAGMA table_info(group_message_info)")
            }:
                conn.execute(
                    "ALTER TABLE group_message_info ADD COLUMN legacy_id TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_group_message_info_native "
                "ON group_message_info(account_jid, chat_jid, legacy_id)"
            )
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS chats (
                    account_jid TEXT NOT NULL,
                    jid TEXT NOT NULL,
                    name TEXT NOT NULL,
                    custom_name TEXT NOT NULL DEFAULT '',
                    is_group INTEGER NOT NULL DEFAULT 0,
                    notifications_muted INTEGER NOT NULL DEFAULT 0,
                    notification_settings_known INTEGER NOT NULL DEFAULT 0,
                    notification_sound_path TEXT NOT NULL DEFAULT '',
                    group_member_count INTEGER NOT NULL DEFAULT 0,
                    is_self_group INTEGER NOT NULL DEFAULT 0,
                    unread_count INTEGER NOT NULL DEFAULT 0,
                    last_message_preview TEXT NOT NULL DEFAULT '',
                    last_message_at TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (account_jid, jid)
                );

                CREATE TABLE IF NOT EXISTS messages (
                    account_jid TEXT NOT NULL,
                    chat_jid TEXT NOT NULL,
                    message_key TEXT NOT NULL,
                    message_id TEXT NOT NULL DEFAULT '',
                    displayed_marker_id TEXT NOT NULL DEFAULT '',
                    sender_jid TEXT NOT NULL,
                    sender_name TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL DEFAULT '',
                    sent_at TEXT NOT NULL,
                    outgoing INTEGER NOT NULL DEFAULT 0,
                    audio_url TEXT NOT NULL DEFAULT '',
                    media_url TEXT NOT NULL DEFAULT '',
                    media_kind TEXT NOT NULL DEFAULT '',
                    media_mime TEXT NOT NULL DEFAULT '',
                    media_filename TEXT NOT NULL DEFAULT '',
                    media_size INTEGER NOT NULL DEFAULT 0,
                    media_duration_seconds REAL NOT NULL DEFAULT 0,
                    media_local_path TEXT NOT NULL DEFAULT '',
                    media_alt_text TEXT NOT NULL DEFAULT '',
                    is_sticker INTEGER NOT NULL DEFAULT 0,
                    is_forwarded INTEGER NOT NULL DEFAULT 0,
                    poll_json TEXT NOT NULL DEFAULT '',
                    chat_is_group INTEGER NOT NULL DEFAULT 0,
                    starred INTEGER NOT NULL DEFAULT 0,
                    reactions_json TEXT NOT NULL DEFAULT '[]',
                    reaction_states_json TEXT NOT NULL DEFAULT '[]',
                    reply_quote TEXT NOT NULL DEFAULT '',
                    reply_to_jid TEXT NOT NULL DEFAULT '',
                    reply_to_id TEXT NOT NULL DEFAULT '',
                    retracted INTEGER NOT NULL DEFAULT 0,
                    edited INTEGER NOT NULL DEFAULT 0,
                    delivery_state TEXT NOT NULL DEFAULT '',
                    call_id TEXT NOT NULL DEFAULT '',
                    call_sequence INTEGER NOT NULL DEFAULT 0,
                    call_peer_jid TEXT NOT NULL DEFAULT '',
                    call_chat_jid TEXT NOT NULL DEFAULT '',
                    call_group_jid TEXT NOT NULL DEFAULT '',
                    call_direction TEXT NOT NULL DEFAULT '',
                    call_kind TEXT NOT NULL DEFAULT '',
                    call_state TEXT NOT NULL DEFAULT '',
                    call_event_at TEXT,
                    call_answered_at TEXT,
                    call_ended_at TEXT,
                    call_duration_seconds REAL,
                    call_outcome TEXT NOT NULL DEFAULT '',
                    call_source TEXT NOT NULL DEFAULT '',
                    call_terminal_reason TEXT NOT NULL DEFAULT '',
                    call_contract_version INTEGER NOT NULL DEFAULT 0,
                    received_at TEXT NOT NULL,
                    PRIMARY KEY (account_jid, chat_jid, message_key)
                );

                CREATE INDEX IF NOT EXISTS idx_messages_chat_sent
                ON messages (account_jid, chat_jid, sent_at);

                CREATE INDEX IF NOT EXISTS idx_messages_account_sent
                ON messages (account_jid, sent_at);

                CREATE TABLE IF NOT EXISTS poll_votes (
                    account_jid TEXT NOT NULL,
                    chat_jid TEXT NOT NULL,
                    poll_id TEXT NOT NULL,
                    voter_id TEXT NOT NULL,
                    option_hashes_json TEXT NOT NULL DEFAULT '[]',
                    PRIMARY KEY (account_jid, chat_jid, poll_id, voter_id)
                );

                CREATE TABLE IF NOT EXISTS group_participants (
                    account_jid TEXT NOT NULL,
                    group_jid TEXT NOT NULL,
                    participant_jid TEXT NOT NULL,
                    nick TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (account_jid, group_jid, participant_jid)
                );

                CREATE TABLE IF NOT EXISTS deleted_messages (
                    account_jid TEXT NOT NULL,
                    chat_jid TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    deleted_at TEXT NOT NULL,
                    PRIMARY KEY (account_jid, chat_jid, message_id)
                );
                """
            )
            self._ensure_message_columns(conn)
            self._ensure_chat_columns(conn)
            collapsed_call_chats = self._compact_duplicate_call_messages(conn)
            if previous_version < SCHEMA_VERSION:
                self._normalize_datetime_columns(conn)
                self._backfill_sticker_flags(conn)
                self._compact_duplicate_messages(conn)
                self._rebuild_chat_summaries(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            if previous_version >= SCHEMA_VERSION:
                self._compact_duplicate_messages(conn)
            for account_jid, chat_jid in collapsed_call_chats:
                self._rebuild_chat_summary(conn, account_jid, chat_jid)
            for account_jid, chat_jid in self._delete_failed_local_messages(conn):
                self._rebuild_chat_summary(conn, account_jid, chat_jid)
            for account_jid, chat_jid in self._delete_local_bridge_commands(conn):
                self._rebuild_chat_summary(conn, account_jid, chat_jid)

    @staticmethod
    def _delete_failed_local_messages(
        conn: sqlite3.Connection,
    ) -> list[tuple[str, str]]:
        affected_chats = [
            (str(row["account_jid"]), str(row["chat_jid"]))
            for row in conn.execute(
                """
                SELECT DISTINCT account_jid, chat_jid
                FROM messages
                WHERE outgoing = 1
                  AND delivery_state = 'failed'
                  AND message_id LIKE 'cliente-xmpp-%'
                ORDER BY account_jid, chat_jid
                """
            ).fetchall()
        ]
        if not affected_chats:
            return []

        conn.execute(
            """
            DELETE FROM messages
            WHERE outgoing = 1
              AND delivery_state = 'failed'
              AND message_id LIKE 'cliente-xmpp-%'
            """
        )
        return affected_chats

    @staticmethod
    def _delete_local_bridge_commands(
        conn: sqlite3.Connection,
    ) -> list[tuple[str, str]]:
        rows = conn.execute(
            """
            SELECT rowid, account_jid, chat_jid, body
            FROM messages
            WHERE outgoing = 1 AND LTRIM(body) LIKE '/%'
            """
        ).fetchall()
        command_rows = [row for row in rows if is_local_bridge_command(str(row["body"]))]
        if not command_rows:
            return []

        conn.executemany(
            "DELETE FROM messages WHERE rowid = ?",
            [(int(row["rowid"]),) for row in command_rows],
        )
        return sorted(
            {
                (str(row["account_jid"]), str(row["chat_jid"]))
                for row in command_rows
            }
        )

    def _normalize_datetime_columns(self, conn: sqlite3.Connection) -> None:
        for table, column in (
            ("messages", "sent_at"),
            ("messages", "received_at"),
            ("chats", "last_message_at"),
            ("chats", "updated_at"),
        ):
            rows = conn.execute(
                f"SELECT rowid, {column} FROM {table} WHERE {column} IS NOT NULL"
            ).fetchall()
            for row in rows:
                value = _datetime_from_db(row[column])
                normalized = _datetime_to_db(value)
                if normalized and normalized != row[column]:
                    conn.execute(
                        f"UPDATE {table} SET {column} = ? WHERE rowid = ?",
                        (normalized, row["rowid"]),
                    )

    def _backfill_sticker_flags(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            """
            SELECT rowid, media_url, media_kind, media_mime, media_filename
            FROM messages
            WHERE is_sticker = 0
                AND lower(media_kind) = 'image'
                AND lower(media_mime) LIKE 'image/webp%'
            """
        ).fetchall()
        sticker_rowids = [
            row["rowid"]
            for row in rows
            if looks_like_bridge_sticker(
                media_kind=str(row["media_kind"] or ""),
                media_mime=str(row["media_mime"] or ""),
                media_filename=str(row["media_filename"] or ""),
                media_url=str(row["media_url"] or ""),
            )
        ]
        conn.executemany(
            "UPDATE messages SET is_sticker = 1 WHERE rowid = ?",
            ((rowid,) for rowid in sticker_rowids),
        )

    def _rebuild_chat_summaries(self, conn: sqlite3.Connection) -> None:
        chats = conn.execute("SELECT account_jid, jid FROM chats").fetchall()
        for chat in chats:
            self._rebuild_chat_summary(
                conn,
                str(chat["account_jid"]),
                str(chat["jid"]),
            )

    @staticmethod
    def _rebuild_chat_summary(
        conn: sqlite3.Connection,
        account_jid: str,
        chat_jid: str,
    ) -> None:
        latest = conn.execute(
            """
            SELECT *
            FROM messages
            WHERE account_jid = ? AND chat_jid = ?
            ORDER BY julianday(sent_at) DESC, rowid DESC
            LIMIT 1
            """,
            (account_jid, chat_jid),
        ).fetchone()
        if latest is None:
            preview = ""
            sent_at = None
        else:
            message = _message_from_row(latest)
            preview = _message_preview(message)
            sent_at = _datetime_to_db(message.sent_at)

        conn.execute(
            """
            UPDATE chats
            SET last_message_preview = ?, last_message_at = ?, updated_at = ?
            WHERE account_jid = ? AND jid = ?
            """,
            (
                preview,
                sent_at,
                _datetime_to_db(datetime.now()),
                account_jid,
                chat_jid,
            ),
        )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _ensure_message_columns(self, conn: sqlite3.Connection) -> None:
        existing_columns = {
            str(row["name"]) for row in conn.execute("PRAGMA table_info(messages)").fetchall()
        }
        columns = {
            "displayed_marker_id": "TEXT NOT NULL DEFAULT ''",
            "media_url": "TEXT NOT NULL DEFAULT ''",
            "media_kind": "TEXT NOT NULL DEFAULT ''",
            "media_mime": "TEXT NOT NULL DEFAULT ''",
            "media_filename": "TEXT NOT NULL DEFAULT ''",
            "media_size": "INTEGER NOT NULL DEFAULT 0",
            "media_duration_seconds": "REAL NOT NULL DEFAULT 0",
            "media_local_path": "TEXT NOT NULL DEFAULT ''",
            "media_alt_text": "TEXT NOT NULL DEFAULT ''",
            "is_sticker": "INTEGER NOT NULL DEFAULT 0",
            "is_forwarded": "INTEGER NOT NULL DEFAULT 0",
            "poll_json": "TEXT NOT NULL DEFAULT ''",
            "sender_name": "TEXT NOT NULL DEFAULT ''",
            "chat_is_group": "INTEGER NOT NULL DEFAULT 0",
            "reply_quote": "TEXT NOT NULL DEFAULT ''",
            "reply_to_jid": "TEXT NOT NULL DEFAULT ''",
            "reply_to_id": "TEXT NOT NULL DEFAULT ''",
            "retracted": "INTEGER NOT NULL DEFAULT 0",
            "edited": "INTEGER NOT NULL DEFAULT 0",
            "delivery_state": "TEXT NOT NULL DEFAULT ''",
            "reaction_states_json": "TEXT NOT NULL DEFAULT '[]'",
            "call_id": "TEXT NOT NULL DEFAULT ''",
            "call_sequence": "INTEGER NOT NULL DEFAULT 0",
            "call_peer_jid": "TEXT NOT NULL DEFAULT ''",
            "call_chat_jid": "TEXT NOT NULL DEFAULT ''",
            "call_group_jid": "TEXT NOT NULL DEFAULT ''",
            "call_direction": "TEXT NOT NULL DEFAULT ''",
            "call_kind": "TEXT NOT NULL DEFAULT ''",
            "call_state": "TEXT NOT NULL DEFAULT ''",
            "call_event_at": "TEXT",
            "call_answered_at": "TEXT",
            "call_ended_at": "TEXT",
            "call_duration_seconds": "REAL",
            "call_outcome": "TEXT NOT NULL DEFAULT ''",
            "call_source": "TEXT NOT NULL DEFAULT ''",
            "call_terminal_reason": "TEXT NOT NULL DEFAULT ''",
            "call_contract_version": "INTEGER NOT NULL DEFAULT 0",
        }
        for column, definition in columns.items():
            if column not in existing_columns:
                conn.execute(f"ALTER TABLE messages ADD COLUMN {column} {definition}")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_call_identity "
            "ON messages (account_jid, call_id, call_sequence) "
            "WHERE call_id != '' AND call_sequence > 0"
        )
        # Reactions look their target up by either identifier; without these a
        # single lookup walks the whole history of the chat.
        for column in ("message_id", "displayed_marker_id"):
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_messages_{column} "
                f"ON messages (account_jid, chat_jid, {column})"
            )
        # WhatsApp app-state call logs arrive during the current connection,
        # but their envelope contains the historical event time. Older v27
        # rows persisted the arrival time, which pushed all recovered calls to
        # the end of a conversation. Keep message chronology on that event.
        repaired_call_timestamps = conn.execute(
            """
            UPDATE messages
            SET sent_at = call_event_at
            WHERE call_id != ''
              AND call_event_at IS NOT NULL
              AND call_event_at != ''
              AND sent_at != call_event_at
            """
        )
        # Keep the chat list's recency in sync with the same repaired timeline.
        chat_columns = {
            str(row["name"]) for row in conn.execute("PRAGMA table_info(chats)").fetchall()
        }
        if repaired_call_timestamps.rowcount and "last_message_at" in chat_columns:
            conn.execute(
                """
                UPDATE chats
                SET last_message_at = (
                    SELECT messages.sent_at
                    FROM messages
                    WHERE messages.account_jid = chats.account_jid
                      AND messages.chat_jid = chats.jid
                    ORDER BY julianday(messages.sent_at) DESC, messages.rowid DESC
                    LIMIT 1
                )
                WHERE EXISTS (
                    SELECT 1
                    FROM messages
                    WHERE messages.account_jid = chats.account_jid
                      AND messages.chat_jid = chats.jid
                )
                """
            )
        # v27 briefly misclassified WhatsApp's accepted_elsewhere signal as a
        # terminal event. Repair only rows carrying that structured reason; this
        # is idempotent and leaves unrelated call history untouched.
        conn.execute(
            """
            UPDATE messages
            SET call_state = 'accepted',
                call_ended_at = NULL,
                call_terminal_reason = '',
                body = CASE
                    WHEN body LIKE 'Call ended with %'
                    THEN 'Call accepted' || substr(body, 11)
                    ELSE body
                END
            WHERE call_state = 'ended'
              AND call_terminal_reason = 'accepted_elsewhere'
            """
        )

    def _ensure_chat_columns(self, conn: sqlite3.Connection) -> None:
        existing_columns = {
            str(row["name"]) for row in conn.execute("PRAGMA table_info(chats)").fetchall()
        }
        if "custom_name" not in existing_columns:
            conn.execute("ALTER TABLE chats ADD COLUMN custom_name TEXT NOT NULL DEFAULT ''")
        if "is_group" not in existing_columns:
            conn.execute("ALTER TABLE chats ADD COLUMN is_group INTEGER NOT NULL DEFAULT 0")
        if "notifications_muted" not in existing_columns:
            conn.execute(
                "ALTER TABLE chats ADD COLUMN notifications_muted INTEGER NOT NULL DEFAULT 0"
            )
        if "notification_settings_known" not in existing_columns:
            conn.execute(
                "ALTER TABLE chats ADD COLUMN notification_settings_known "
                "INTEGER NOT NULL DEFAULT 0"
            )
        if "notification_sound_path" not in existing_columns:
            conn.execute(
                "ALTER TABLE chats ADD COLUMN notification_sound_path TEXT NOT NULL DEFAULT ''"
            )
        if "group_member_count" not in existing_columns:
            conn.execute(
                "ALTER TABLE chats ADD COLUMN group_member_count INTEGER NOT NULL DEFAULT 0"
            )
        if "is_self_group" not in existing_columns:
            conn.execute("ALTER TABLE chats ADD COLUMN is_self_group INTEGER NOT NULL DEFAULT 0")

    def _compact_duplicate_messages(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            """
            SELECT rowid AS db_rowid, *
            FROM messages
            WHERE outgoing = 1 AND call_id = ''
            ORDER BY account_jid, chat_jid, sent_at, rowid
            """
        ).fetchall()
        kept_by_content: dict[tuple[object, ...], list[sqlite3.Row]] = {}
        delete_rowids: set[int] = set()

        for row in rows:
            key = _duplicate_content_key(row)
            candidates = kept_by_content.setdefault(key, [])
            duplicate_index = _matching_duplicate_row_index(row, candidates)
            if duplicate_index is None:
                candidates.append(row)
                continue

            survivor = candidates[duplicate_index]
            duplicate = row
            if _duplicate_row_prefer_current(row, survivor):
                survivor, duplicate = row, survivor
                candidates[duplicate_index] = row

            self._merge_duplicate_message_rows(conn, survivor, duplicate)
            delete_rowids.add(int(duplicate["db_rowid"]))

        for rowid in delete_rowids:
            conn.execute("DELETE FROM messages WHERE rowid = ?", (rowid,))

    @staticmethod
    def _compact_duplicate_call_messages(
        conn: sqlite3.Connection,
    ) -> set[tuple[str, str]]:
        """Collapse old per-sequence call rows into one row per call ID."""

        rows = conn.execute(
            """
            SELECT rowid AS db_rowid, *
            FROM messages
            WHERE call_id != '' AND call_sequence > 0
            ORDER BY account_jid, call_id, call_sequence DESC, rowid DESC
            """
        ).fetchall()
        survivors: dict[tuple[str, str], sqlite3.Row] = {}
        affected_chats: set[tuple[str, str]] = set()
        for row in rows:
            identity = (str(row["account_jid"]), str(row["call_id"]))
            survivor = survivors.get(identity)
            if survivor is None:
                survivors[identity] = row
                continue
            survivor_rowid = int(survivor["db_rowid"])
            duplicate_rowid = int(row["db_rowid"])
            conn.execute(
                """
                UPDATE messages
                SET message_id = COALESCE(NULLIF(message_id, ''), ?),
                    sender_name = COALESCE(NULLIF(sender_name, ''), ?),
                    call_peer_jid = COALESCE(NULLIF(call_peer_jid, ''), ?),
                    call_chat_jid = COALESCE(NULLIF(call_chat_jid, ''), ?),
                    call_group_jid = COALESCE(NULLIF(call_group_jid, ''), ?),
                    call_answered_at = COALESCE(call_answered_at, ?),
                    call_ended_at = COALESCE(call_ended_at, ?),
                    call_duration_seconds = COALESCE(call_duration_seconds, ?)
                WHERE rowid = ?
                """,
                (
                    row["message_id"],
                    row["sender_name"],
                    row["call_peer_jid"],
                    row["call_chat_jid"],
                    row["call_group_jid"],
                    row["call_answered_at"],
                    row["call_ended_at"],
                    row["call_duration_seconds"],
                    survivor_rowid,
                ),
            )
            conn.execute("DELETE FROM messages WHERE rowid = ?", (duplicate_rowid,))
            affected_chats.add((str(survivor["account_jid"]), str(survivor["chat_jid"])))
            affected_chats.add((str(row["account_jid"]), str(row["chat_jid"])))
        return affected_chats

    @staticmethod
    def _merge_duplicate_message_rows(
        conn: sqlite3.Connection,
        survivor: sqlite3.Row,
        duplicate: sqlite3.Row,
    ) -> None:
        conn.execute(
            """
            UPDATE messages
            SET
                message_id = COALESCE(NULLIF(message_id, ''), ?),
                displayed_marker_id = COALESCE(NULLIF(displayed_marker_id, ''), ?),
                audio_url = COALESCE(NULLIF(audio_url, ''), ?),
                media_url = COALESCE(NULLIF(media_url, ''), ?),
                media_kind = COALESCE(NULLIF(media_kind, ''), ?),
                media_mime = COALESCE(NULLIF(media_mime, ''), ?),
                media_filename = COALESCE(NULLIF(media_filename, ''), ?),
                media_size = COALESCE(NULLIF(media_size, 0), ?),
                media_duration_seconds = COALESCE(NULLIF(media_duration_seconds, 0), ?),
                media_local_path = COALESCE(NULLIF(media_local_path, ''), ?),
                media_alt_text = COALESCE(NULLIF(media_alt_text, ''), ?),
                is_sticker = CASE WHEN is_sticker = 1 OR ? = 1 THEN 1 ELSE 0 END,
                is_forwarded = CASE WHEN is_forwarded = 1 OR ? = 1 THEN 1 ELSE 0 END,
                reply_quote = COALESCE(NULLIF(reply_quote, ''), ?),
                reply_to_jid = COALESCE(NULLIF(reply_to_jid, ''), ?),
                reply_to_id = COALESCE(NULLIF(reply_to_id, ''), ?),
                retracted = CASE
                    WHEN retracted = 1 OR ? = 1 THEN 1
                    ELSE 0
                END
            WHERE rowid = ?
            """,
            (
                duplicate["message_id"],
                duplicate["displayed_marker_id"],
                duplicate["audio_url"],
                duplicate["media_url"],
                duplicate["media_kind"],
                duplicate["media_mime"],
                duplicate["media_filename"],
                duplicate["media_size"],
                duplicate["media_duration_seconds"],
                duplicate["media_local_path"],
                duplicate["media_alt_text"],
                duplicate["is_sticker"],
                duplicate["is_forwarded"],
                duplicate["reply_quote"],
                duplicate["reply_to_jid"],
                duplicate["reply_to_id"],
                duplicate["retracted"],
                survivor["db_rowid"],
            ),
        )

    def _upsert_chat(self, conn: sqlite3.Connection, account_jid: str, chat: Chat) -> None:
        now = _datetime_to_db(datetime.now())
        display_name = chat.custom_name or chat.name
        last_message_preview = chat.last_message_preview
        last_message_at = chat.last_message_at
        existing = conn.execute(
            """
            SELECT name, last_message_preview, last_message_at, custom_name, is_group,
                notifications_muted, notification_settings_known, notification_sound_path,
                group_member_count,
                is_self_group
            FROM chats
            WHERE account_jid = ? AND jid = ?
            """,
            (account_jid, chat.jid),
        ).fetchone()
        if existing:
            existing_name = str(existing["custom_name"] or existing["name"] or "")
            if (
                not chat.custom_name
                and is_fallback_chat_name(chat.jid, display_name)
                and not is_fallback_chat_name(chat.jid, existing_name)
            ):
                display_name = existing_name
            existing_preview = str(existing["last_message_preview"] or "")
            existing_at = _datetime_from_db(existing["last_message_at"])
            if not _should_replace_summary(last_message_at, existing_at):
                last_message_preview = existing_preview
                last_message_at = existing_at
            elif not last_message_preview:
                last_message_preview = existing_preview
            is_group = chat.is_group or bool(existing["is_group"])
            if chat.notification_settings_known:
                notifications_muted = chat.notifications_muted
                notification_settings_known = True
            else:
                notifications_muted = bool(existing["notifications_muted"])
                notification_settings_known = bool(existing["notification_settings_known"])
            notification_sound_path = (
                chat.notification_sound_path
                or str(existing["notification_sound_path"] or "")
            )
            group_member_count = chat.group_member_count or int(
                existing["group_member_count"] or 0
            )
            is_self_group = chat.is_self_group or bool(existing["is_self_group"])
        else:
            is_group = chat.is_group
            notifications_muted = chat.notifications_muted
            notification_settings_known = chat.notification_settings_known
            notification_sound_path = chat.notification_sound_path
            group_member_count = chat.group_member_count
            is_self_group = chat.is_self_group

        conn.execute(
            """
            INSERT INTO chats (
                account_jid, jid, name, custom_name, is_group, notifications_muted,
                notification_settings_known, notification_sound_path, group_member_count,
                is_self_group,
                unread_count, last_message_preview, last_message_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_jid, jid) DO UPDATE SET
                name = excluded.name,
                custom_name = COALESCE(NULLIF(excluded.custom_name, ''), chats.custom_name),
                is_group = CASE
                    WHEN excluded.is_group = 1 OR chats.is_group = 1 THEN 1
                    ELSE 0
                END,
                notifications_muted = excluded.notifications_muted,
                notification_settings_known = CASE
                    WHEN excluded.notification_settings_known = 1
                        OR chats.notification_settings_known = 1 THEN 1
                    ELSE 0
                END,
                notification_sound_path = COALESCE(
                    NULLIF(excluded.notification_sound_path, ''),
                    chats.notification_sound_path
                ),
                group_member_count = COALESCE(
                    NULLIF(excluded.group_member_count, 0),
                    chats.group_member_count
                ),
                is_self_group = CASE
                    WHEN excluded.is_self_group = 1 OR chats.is_self_group = 1 THEN 1
                    ELSE 0
                END,
                unread_count = excluded.unread_count,
                last_message_preview = COALESCE(
                    NULLIF(excluded.last_message_preview, ''),
                    chats.last_message_preview
                ),
                last_message_at = COALESCE(excluded.last_message_at, chats.last_message_at),
                updated_at = excluded.updated_at
            """,
            (
                account_jid,
                chat.jid,
                display_name,
                chat.custom_name,
                int(is_group),
                int(notifications_muted),
                int(notification_settings_known),
                notification_sound_path,
                group_member_count,
                int(is_self_group),
                chat.unread_count,
                last_message_preview,
                _datetime_to_db(last_message_at),
                now,
            ),
        )

    def _upsert_message(
        self,
        conn: sqlite3.Connection,
        account_jid: str,
        message: Message,
    ) -> None:
        if message.call is not None:
            existing_call = conn.execute(
                "SELECT chat_jid FROM messages WHERE account_jid = ? "
                "AND call_id = ? ORDER BY call_sequence DESC, rowid DESC LIMIT 1",
                (account_jid, message.call.call_id),
            ).fetchone()
            if existing_call is not None and existing_call["chat_jid"] != message.chat_jid:
                message = replace(message, chat_jid=str(existing_call["chat_jid"]))
        now = _datetime_to_db(datetime.now())
        message_key = _message_key_for_upsert(conn, account_jid, message)
        conn.execute(
            """
            INSERT INTO messages (
                account_jid, chat_jid, message_key, message_id, displayed_marker_id, sender_jid,
                sender_name, body, sent_at, outgoing, audio_url, media_url, media_kind,
                media_mime, media_filename, media_size, media_duration_seconds,
                media_local_path, media_alt_text, is_sticker, is_forwarded, poll_json,
                chat_is_group, starred,
                reactions_json, reaction_states_json, reply_quote,
                reply_to_jid, reply_to_id, retracted, edited, delivery_state,
                call_id, call_sequence, call_peer_jid, call_chat_jid, call_group_jid,
                call_direction, call_kind, call_state, call_event_at, call_answered_at,
                call_ended_at, call_duration_seconds, call_outcome, call_source,
                call_terminal_reason, call_contract_version, received_at
            )
            VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            ON CONFLICT(account_jid, chat_jid, message_key) DO UPDATE SET
                message_id = COALESCE(NULLIF(excluded.message_id, ''), messages.message_id),
                displayed_marker_id = COALESCE(
                    NULLIF(excluded.displayed_marker_id, ''),
                    messages.displayed_marker_id
                ),
                sender_jid = CASE
                    WHEN messages.outgoing = 1 AND excluded.outgoing = 0
                    THEN messages.sender_jid ELSE excluded.sender_jid END,
                sender_name = COALESCE(NULLIF(excluded.sender_name, ''), messages.sender_name),
                body = CASE
                    WHEN excluded.retracted = 1 THEN ''
                    WHEN messages.retracted = 1 THEN messages.body
                    WHEN excluded.reply_quote != '' THEN excluded.body
                    WHEN messages.reply_quote != '' THEN messages.body
                    ELSE excluded.body
                END,
                sent_at = excluded.sent_at,
                outgoing = MAX(messages.outgoing, excluded.outgoing),
                audio_url = CASE
                    WHEN excluded.retracted = 1 OR messages.retracted = 1 THEN ''
                    ELSE COALESCE(NULLIF(excluded.audio_url, ''), messages.audio_url)
                END,
                media_url = CASE
                    WHEN excluded.retracted = 1 OR messages.retracted = 1 THEN ''
                    ELSE COALESCE(NULLIF(excluded.media_url, ''), messages.media_url)
                END,
                media_kind = CASE
                    WHEN excluded.retracted = 1 OR messages.retracted = 1 THEN ''
                    ELSE COALESCE(NULLIF(excluded.media_kind, ''), messages.media_kind)
                END,
                media_mime = CASE
                    WHEN excluded.retracted = 1 OR messages.retracted = 1 THEN ''
                    ELSE COALESCE(NULLIF(excluded.media_mime, ''), messages.media_mime)
                END,
                media_filename = CASE
                    WHEN excluded.retracted = 1 OR messages.retracted = 1 THEN ''
                    ELSE COALESCE(
                        NULLIF(excluded.media_filename, ''),
                        messages.media_filename
                    )
                END,
                media_size = CASE
                    WHEN excluded.retracted = 1 OR messages.retracted = 1 THEN 0
                    ELSE COALESCE(NULLIF(excluded.media_size, 0), messages.media_size)
                END,
                media_duration_seconds = CASE
                    WHEN excluded.retracted = 1 OR messages.retracted = 1 THEN 0
                    ELSE COALESCE(
                        NULLIF(excluded.media_duration_seconds, 0),
                        messages.media_duration_seconds
                    )
                END,
                media_local_path = CASE
                    WHEN excluded.retracted = 1 OR messages.retracted = 1 THEN ''
                    ELSE COALESCE(
                        NULLIF(excluded.media_local_path, ''),
                        messages.media_local_path
                    )
                END,
                media_alt_text = CASE
                    WHEN excluded.retracted = 1 OR messages.retracted = 1 THEN ''
                    ELSE COALESCE(NULLIF(excluded.media_alt_text, ''), messages.media_alt_text)
                END,
                is_sticker = CASE
                    WHEN excluded.is_sticker = 1 OR messages.is_sticker = 1 THEN 1
                    ELSE 0
                END,
                is_forwarded = CASE
                    WHEN excluded.is_forwarded = 1 OR messages.is_forwarded = 1 THEN 1
                    ELSE 0
                END,
                poll_json = COALESCE(NULLIF(excluded.poll_json, ''), messages.poll_json),
                chat_is_group = CASE
                    WHEN excluded.chat_is_group = 1 OR messages.chat_is_group = 1 THEN 1
                    ELSE 0
                END,
                -- Los destacados son una preferencia local: MAM e inbox no la anuncian.
                -- Conservarla evita que una sincronización posterior desmarque un mensaje.
                starred = CASE
                    WHEN excluded.starred = 1 OR messages.starred = 1 THEN 1
                    ELSE 0
                END,
                -- Reactions arrive as separate stanzas: a MAM/inbox copy of the
                -- target has none and must not erase the stored ones. Explicit
                -- removals keep an empty per-sender state, so they still apply.
                reactions_json = CASE
                    WHEN excluded.reaction_states_json != '[]'
                        OR excluded.reactions_json != '[]'
                    THEN excluded.reactions_json
                    ELSE messages.reactions_json
                END,
                reaction_states_json = CASE
                    WHEN excluded.reaction_states_json != '[]'
                        OR excluded.reactions_json != '[]'
                    THEN excluded.reaction_states_json
                    ELSE messages.reaction_states_json
                END,
                reply_quote = CASE
                    WHEN excluded.retracted = 1 THEN ''
                    ELSE COALESCE(NULLIF(excluded.reply_quote, ''), messages.reply_quote)
                END,
                reply_to_jid = COALESCE(NULLIF(excluded.reply_to_jid, ''), messages.reply_to_jid),
                reply_to_id = COALESCE(NULLIF(excluded.reply_to_id, ''), messages.reply_to_id),
                retracted = CASE
                    WHEN excluded.retracted = 1 OR messages.retracted = 1 THEN 1
                    ELSE 0
                END,
                edited = CASE
                    WHEN excluded.edited = 1 OR messages.edited = 1 THEN 1
                    ELSE 0
                END,
                delivery_state = CASE
                    WHEN excluded.delivery_state = 'failed' THEN 'failed'
                    WHEN messages.delivery_state = 'failed' THEN 'failed'
                    WHEN excluded.delivery_state IN ('read', 'displayed')
                        AND messages.delivery_state NOT IN ('read', 'displayed')
                        THEN excluded.delivery_state
                    WHEN excluded.delivery_state IN ('delivered', 'received')
                        AND messages.delivery_state NOT IN (
                            'delivered', 'received', 'read', 'displayed'
                        )
                        THEN excluded.delivery_state
                    WHEN excluded.delivery_state = 'sent'
                        AND COALESCE(messages.delivery_state, '') IN ('', 'pending')
                        THEN 'sent'
                    WHEN COALESCE(messages.delivery_state, '') = ''
                        THEN excluded.delivery_state
                    ELSE messages.delivery_state
                END,
                call_id = COALESCE(NULLIF(excluded.call_id, ''), messages.call_id),
                call_sequence = CASE
                    WHEN excluded.call_sequence > 0 THEN excluded.call_sequence
                    ELSE messages.call_sequence
                END,
                call_peer_jid = COALESCE(
                    NULLIF(excluded.call_peer_jid, ''), messages.call_peer_jid
                ),
                call_chat_jid = COALESCE(
                    NULLIF(excluded.call_chat_jid, ''), messages.call_chat_jid
                ),
                call_group_jid = COALESCE(
                    NULLIF(excluded.call_group_jid, ''), messages.call_group_jid
                ),
                call_direction = CASE
                    WHEN excluded.call_direction != '' AND excluded.call_direction != 'unknown'
                        THEN excluded.call_direction ELSE messages.call_direction END,
                call_kind = CASE
                    WHEN excluded.call_kind != '' AND excluded.call_kind != 'unknown'
                        THEN excluded.call_kind ELSE messages.call_kind END,
                call_state = CASE
                    WHEN excluded.call_state != '' AND excluded.call_state != 'unknown'
                        THEN excluded.call_state ELSE messages.call_state END,
                call_event_at = COALESCE(excluded.call_event_at, messages.call_event_at),
                call_answered_at = COALESCE(excluded.call_answered_at, messages.call_answered_at),
                call_ended_at = COALESCE(excluded.call_ended_at, messages.call_ended_at),
                call_duration_seconds = CASE
                    WHEN messages.call_source = 'app_state'
                        AND excluded.call_source != 'app_state'
                        THEN messages.call_duration_seconds
                    WHEN messages.call_source = 'message'
                        AND excluded.call_source = 'history_sync'
                        THEN messages.call_duration_seconds
                    WHEN messages.call_outcome NOT IN ('', 'ongoing', 'upcoming')
                        AND excluded.call_outcome IN ('ongoing', 'upcoming')
                        THEN messages.call_duration_seconds
                    ELSE COALESCE(
                        excluded.call_duration_seconds, messages.call_duration_seconds
                    )
                END,
                call_outcome = CASE
                    WHEN messages.call_source = 'app_state'
                        AND excluded.call_source != 'app_state'
                        THEN messages.call_outcome
                    WHEN messages.call_source = 'message'
                        AND excluded.call_source = 'history_sync'
                        THEN messages.call_outcome
                    WHEN messages.call_outcome NOT IN ('', 'ongoing', 'upcoming')
                        AND excluded.call_outcome IN ('ongoing', 'upcoming')
                        THEN messages.call_outcome
                    ELSE COALESCE(NULLIF(excluded.call_outcome, ''), messages.call_outcome)
                END,
                call_source = CASE
                    WHEN messages.call_source = 'app_state'
                        AND excluded.call_source != 'app_state'
                        THEN messages.call_source
                    WHEN messages.call_source = 'message'
                        AND excluded.call_source = 'history_sync'
                        THEN messages.call_source
                    WHEN messages.call_outcome NOT IN ('', 'ongoing', 'upcoming')
                        AND excluded.call_outcome IN ('ongoing', 'upcoming')
                        THEN messages.call_source
                    ELSE COALESCE(NULLIF(excluded.call_source, ''), messages.call_source)
                END,
                call_terminal_reason = COALESCE(
                    NULLIF(excluded.call_terminal_reason, ''), messages.call_terminal_reason
                ),
                call_contract_version = MAX(
                    excluded.call_contract_version, messages.call_contract_version
                )
            """,
            (
                account_jid,
                message.chat_jid,
                message_key,
                message.message_id,
                message.displayed_marker_id,
                message.sender_jid,
                message.sender_name,
                message.body,
                _datetime_to_db(message.sent_at) or _datetime_to_db(datetime.now()),
                int(message.outgoing),
                message.audio_url,
                message.media_url,
                message.media_kind,
                message.media_mime,
                message.media_filename,
                message.media_size,
                message.media_duration_seconds,
                message.media_local_path,
                message.media_alt_text,
                int(message.is_sticker),
                int(message.is_forwarded),
                _poll_to_db(message.poll),
                int(message.chat_is_group),
                int(message.starred),
                json.dumps(list(message.reactions), ensure_ascii=False),
                _reaction_states_to_db(message.reaction_states),
                message.reply_quote,
                message.reply_to_jid,
                message.reply_to_id,
                int(message.retracted),
                int(message.edited),
                message.delivery_state,
                message.call.call_id if message.call else "",
                message.call.sequence if message.call else 0,
                message.call.peer_jid if message.call else "",
                message.call.chat_jid if message.call else "",
                message.call.group_jid if message.call else "",
                message.call.direction if message.call else "",
                message.call.kind if message.call else "",
                message.call.state if message.call else "",
                _datetime_to_db(message.call.event_timestamp) if message.call else None,
                _datetime_to_db(message.call.answered_at) if message.call else None,
                _datetime_to_db(message.call.ended_at) if message.call else None,
                message.call.duration_seconds if message.call else None,
                message.call.outcome if message.call else "",
                message.call.source if message.call else "",
                message.call.terminal_reason if message.call else "",
                message.call.contract_version if message.call else 0,
                now,
            ),
        )

    def _upsert_message_chat_summary(
        self,
        conn: sqlite3.Connection,
        account_jid: str,
        message: Message,
    ) -> None:
        existing = conn.execute(
            """
            SELECT name, unread_count, last_message_at, is_group, notifications_muted,
                notification_settings_known, group_member_count, is_self_group
            FROM chats
            WHERE account_jid = ? AND jid = ?
            """,
            (account_jid, message.chat_jid),
        ).fetchone()

        latest = conn.execute(
            """
            SELECT *
            FROM messages
            WHERE account_jid = ? AND chat_jid = ?
            ORDER BY julianday(sent_at) DESC, rowid DESC
            LIMIT 1
            """,
            (account_jid, message.chat_jid),
        ).fetchone()
        if latest is None:
            return

        latest_message = _message_from_row(latest)

        now = _datetime_to_db(datetime.now())
        name = str(existing["name"] or message.chat_jid) if existing else message.chat_jid
        unread_count = int(existing["unread_count"] or 0) if existing else 0
        is_group = bool(existing["is_group"]) if existing else message.chat_is_group
        notifications_muted = bool(existing["notifications_muted"]) if existing else False
        notification_settings_known = (
            bool(existing["notification_settings_known"]) if existing else False
        )
        group_member_count = int(existing["group_member_count"] or 0) if existing else 0
        is_self_group = bool(existing["is_self_group"]) if existing else False
        existing_last_message_at = (
            _datetime_from_db(existing["last_message_at"]) if existing else None
        )
        if (
            existing_last_message_at is not None
            and latest_message.sent_at < existing_last_message_at
        ):
            return
        conn.execute(
            """
            INSERT INTO chats (
                account_jid, jid, name, is_group, notifications_muted,
                notification_settings_known, group_member_count, is_self_group,
                unread_count, last_message_preview, last_message_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(account_jid, jid) DO UPDATE SET
                name = chats.name,
                is_group = CASE
                    WHEN excluded.is_group = 1 OR chats.is_group = 1 THEN 1
                    ELSE 0
                END,
                notifications_muted = chats.notifications_muted,
                notification_settings_known = chats.notification_settings_known,
                group_member_count = chats.group_member_count,
                is_self_group = chats.is_self_group,
                unread_count = chats.unread_count,
                last_message_preview = excluded.last_message_preview,
                last_message_at = excluded.last_message_at,
                updated_at = excluded.updated_at
            """,
            (
                account_jid,
                message.chat_jid,
                name,
                int(is_group),
                int(notifications_muted),
                int(notification_settings_known),
                group_member_count,
                int(is_self_group),
                unread_count,
                _message_preview(latest_message),
                _datetime_to_db(latest_message.sent_at),
                now,
            ),
        )


def _message_key_for_upsert(
    conn: sqlite3.Connection,
    account_jid: str,
    message: Message,
) -> str:
    if message.call is not None:
        existing = conn.execute(
            "SELECT message_key FROM messages "
            "WHERE account_jid = ? AND call_id = ? "
            "ORDER BY call_sequence DESC, rowid DESC LIMIT 1",
            (account_jid, message.call.call_id),
        ).fetchone()
        if existing is not None:
            return str(existing["message_key"])
        return f"call:{message.call.call_id}"
    if message.message_id:
        existing = conn.execute(
            """
            SELECT message_key
            FROM messages
            WHERE account_jid = ? AND chat_jid = ? AND message_id = ?
            LIMIT 1
            """,
            (account_jid, message.chat_jid, message.message_id),
        ).fetchone()
        if existing is not None:
            return str(existing["message_key"])

    duplicate = _find_duplicate_message_row(conn, account_jid, message)
    if duplicate is not None:
        return str(duplicate["message_key"])

    return _message_key(message)


def _duplicate_content_key(row: sqlite3.Row) -> tuple[object, ...]:
    outgoing = bool(row["outgoing"])
    return (
        row["account_jid"],
        row["chat_jid"],
        "outgoing" if outgoing else row["sender_jid"],
        row["body"],
        outgoing,
        row["audio_url"],
        row["media_url"],
        row["media_kind"],
        bool(row["is_sticker"]),
        bool(row["is_forwarded"]),
    )


def _matching_duplicate_row_index(
    row: sqlite3.Row,
    candidates: list[sqlite3.Row],
) -> int | None:
    row_sent_at = _datetime_from_db(row["sent_at"])
    if row_sent_at is None:
        return None
    row_timestamp = _datetime_timestamp(row_sent_at)
    if row_timestamp is None:
        return None

    for index, candidate in enumerate(candidates):
        if not row["message_id"] and not candidate["message_id"]:
            continue
        if not _duplicate_rows_have_compatible_reply_quotes(row, candidate):
            continue

        candidate_sent_at = _datetime_from_db(candidate["sent_at"])
        if candidate_sent_at is None:
            continue
        candidate_timestamp = _datetime_timestamp(candidate_sent_at)
        if candidate_timestamp is None:
            continue

        duplicate_window = _duplicate_row_window_seconds(row, candidate)
        delta = abs(row_timestamp - candidate_timestamp)
        if delta <= duplicate_window:
            return index

    return None


def _duplicate_row_prefer_current(current: sqlite3.Row, existing: sqlite3.Row) -> bool:
    if current["message_id"] and not existing["message_id"]:
        return True
    if current["reply_quote"] and not existing["reply_quote"]:
        return True
    if current["media_local_path"] and not existing["media_local_path"]:
        return True
    return False


def _duplicate_row_window_seconds(first: sqlite3.Row, second: sqlite3.Row) -> int:
    if first["message_id"] and second["message_id"]:
        return MESSAGE_DUPLICATE_WINDOW_SECONDS
    if bool(first["outgoing"]) and bool(second["outgoing"]):
        return OUTGOING_MESSAGE_DUPLICATE_WINDOW_SECONDS
    return MESSAGE_DUPLICATE_WINDOW_SECONDS


def _duplicate_rows_have_compatible_reply_quotes(
    first: sqlite3.Row,
    second: sqlite3.Row,
) -> bool:
    return (
        not first["reply_quote"]
        or not second["reply_quote"]
        or first["reply_quote"] == second["reply_quote"]
    )


def _find_duplicate_message_row(
    conn: sqlite3.Connection,
    account_jid: str,
    message: Message,
) -> sqlite3.Row | None:
    duplicate_window = (
        OUTGOING_MESSAGE_DUPLICATE_WINDOW_SECONDS
        if message.outgoing
        else MESSAGE_DUPLICATE_WINDOW_SECONDS
    )
    message_timestamp = _datetime_timestamp(message.sent_at)
    if message_timestamp is None:
        return None

    rows = conn.execute(
        """
        SELECT message_key, message_id, sent_at
        FROM messages
        WHERE account_jid = ?
            AND chat_jid = ?
            AND (? = 1 OR sender_jid = ?)
            AND body = ?
            AND outgoing = ?
            AND audio_url = ?
            AND media_url = ?
            AND media_kind = ?
            AND is_sticker = ?
            AND is_forwarded = ?
            AND (? = '' OR reply_quote = '' OR reply_quote = ?)
            AND (? != '' OR message_id != '')
        """,
        (
            account_jid,
            message.chat_jid,
            int(message.outgoing),
            message.sender_jid,
            message.body,
            int(message.outgoing),
            message.audio_url,
            message.media_url,
            message.media_kind,
            int(message.is_sticker),
            int(message.is_forwarded),
            message.reply_quote,
            message.reply_quote,
            message.message_id,
        ),
    ).fetchall()

    closest_row: sqlite3.Row | None = None
    closest_delta = duplicate_window + 1.0
    for row in rows:
        row_sent_at = _datetime_from_db(row["sent_at"])
        if row_sent_at is None:
            continue
        row_timestamp = _datetime_timestamp(row_sent_at)
        if row_timestamp is None:
            continue
        row_window = (
            MESSAGE_DUPLICATE_WINDOW_SECONDS
            if row["message_id"] and message.message_id
            else duplicate_window
        )
        delta = abs(row_timestamp - message_timestamp)
        if delta <= row_window and delta < closest_delta:
            closest_row = row
            closest_delta = delta

    return closest_row


def _message_key(message: Message) -> str:
    if message.message_id:
        return f"id:{message.message_id}"

    payload_parts = (
        message.sent_at.isoformat(),
        message.sender_jid,
        message.body,
        str(message.outgoing),
        message.audio_url,
        message.media_url,
        message.media_kind,
        message.reply_quote,
    )
    feature_parts = (
        "sticker" if message.is_sticker else "",
        "forwarded" if message.is_forwarded else "",
    )
    payload = (
        "|".join(payload_parts + feature_parts)
        if any(feature_parts)
        else "|".join(payload_parts)
    )
    return f"hash:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


def _message_preview(message: Message) -> str:
    if message.retracted:
        return "Eliminaste este mensaje" if message.outgoing else "Este mensaje fue eliminado"

    if message.is_sticker:
        preview = "Sticker"
    elif not message.media_url:
        preview = message.body
        if message.call is not None:
            preview = format_call_body(
                preview,
                call=message.call,
            )
    elif is_link_preview(message):
        preview = link_description(message)
    elif message.media_kind == "audio":
        if message.media_duration_seconds > 0:
            preview = f"voz, {format_duration(message.media_duration_seconds)}"
        else:
            preview = "voz"
    else:
        label = {
            "image": "foto",
            "video": "video",
            "file": "archivo",
        }.get(message.media_kind, "archivo")
        details = [label]
        if message.media_kind == "audio" and message.media_duration_seconds > 0:
            details.append(format_duration(message.media_duration_seconds))
        if message.media_filename:
            details.append(message.media_filename)
        if message.media_size > 0:
            details.append(_format_size(message.media_size))
        preview = ", ".join(details)

    if message.is_forwarded:
        preview = f"Reenviado. {preview}"

    if message.outgoing and message.delivery_state in {"delivered", "received"}:
        return f"{preview} | Entregado"
    if message.outgoing and message.delivery_state in {"displayed", "read"}:
        return f"{preview} | Leído"
    if message.outgoing and message.delivery_state == "pending":
        return f"{preview} | Enviando"
    if message.outgoing and message.delivery_state == "failed":
        return f"{preview} | No enviado"
    return preview


def _file_size(path: Path) -> int:
    try:
        return max(0, int(path.stat().st_size))
    except OSError:
        return 0


def _database_family_size(path: Path) -> int:
    return sum(
        _file_size(Path(f"{path}{suffix}"))
        for suffix in ("", "-wal", "-shm", "-journal")
    )


def _format_size(size: int) -> str:
    units = ("B", "KB", "MB", "GB")
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024

    return f"{size} B"


def _message_from_row(row: sqlite3.Row) -> Message:
    media_url = str(row["media_url"] or "")
    media_kind = str(row["media_kind"] or "")
    media_mime = str(row["media_mime"] or "")
    media_filename = str(row["media_filename"] or "")
    is_sticker = bool(row["is_sticker"]) or looks_like_bridge_sticker(
        media_kind=media_kind,
        media_mime=media_mime,
        media_filename=media_filename,
        media_url=media_url,
    )
    reaction_states = _reaction_states_from_db(str(row["reaction_states_json"] or ""))
    reactions = tuple(json.loads(str(row["reactions_json"] or "[]")))
    if reaction_states:
        reactions = flattened_reactions(reaction_states)
    return Message(
        chat_jid=str(row["chat_jid"]),
        sender_jid=str(row["sender_jid"]),
        body=str(row["body"] or ""),
        sender_name=str(row["sender_name"] or ""),
        sent_at=_datetime_from_db(row["sent_at"]) or datetime.now(),
        outgoing=bool(row["outgoing"]),
        audio_url=str(row["audio_url"] or ""),
        media_url=media_url,
        media_kind=media_kind,
        media_mime=media_mime,
        media_filename=media_filename,
        media_size=int(row["media_size"] or 0),
        media_duration_seconds=float(row["media_duration_seconds"] or 0),
        media_local_path=str(row["media_local_path"] or ""),
        media_alt_text=str(row["media_alt_text"] or ""),
        is_sticker=is_sticker,
        is_forwarded=bool(row["is_forwarded"]),
        poll=_poll_from_db(str(row["poll_json"] or "")),
        message_id=str(row["message_id"] or ""),
        displayed_marker_id=str(row["displayed_marker_id"] or ""),
        chat_is_group=bool(row["chat_is_group"]),
        starred=bool(row["starred"]),
        reactions=reactions,
        reaction_states=reaction_states,
        reply_quote=str(row["reply_quote"] or ""),
        reply_to_jid=str(row["reply_to_jid"] or ""),
        reply_to_id=str(row["reply_to_id"] or ""),
        retracted=bool(row["retracted"]),
        edited=bool(row["edited"]),
        delivery_state=str(row["delivery_state"] or ""),
        call=_call_event_from_row(row),
    )


def _call_event_from_row(row: sqlite3.Row) -> CallEvent | None:
    call_id = str(row["call_id"] or "")
    sequence = int(row["call_sequence"] or 0)
    if not call_id or sequence < 1:
        return None
    event_at = _datetime_from_db(row["call_event_at"])
    if event_at is None:
        return None
    try:
        return CallEvent(
            call_id=call_id,
            peer_jid=str(row["call_peer_jid"] or ""),
            chat_jid=str(row["call_chat_jid"] or ""),
            group_jid=str(row["call_group_jid"] or ""),
            direction=str(row["call_direction"] or ""),
            kind=str(row["call_kind"] or ""),
            state=str(row["call_state"] or ""),
            event_timestamp=event_at,
            answered_at=_datetime_from_db(row["call_answered_at"]),
            ended_at=_datetime_from_db(row["call_ended_at"]),
            duration_seconds=(
                float(row["call_duration_seconds"])
                if row["call_duration_seconds"] is not None
                else None
            ),
            outcome=str(row["call_outcome"] or ""),
            source=str(row["call_source"] or ""),
            terminal_reason=str(row["call_terminal_reason"] or ""),
            sequence=sequence,
            contract_version=int(row["call_contract_version"] or 0),
        )
    except ValueError:
        return None


def _reaction_states_to_db(states: tuple[ReactionState, ...]) -> str:
    return json.dumps(
        [
            {"sender": state.sender_id, "reactions": list(state.reactions)}
            for state in states
            if state.sender_id
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _reaction_states_from_db(value: str) -> tuple[ReactionState, ...]:
    try:
        raw_states = json.loads(value) if value else []
    except (TypeError, ValueError, json.JSONDecodeError):
        return ()
    if not isinstance(raw_states, list):
        return ()

    states: list[ReactionState] = []
    for raw_state in raw_states:
        if not isinstance(raw_state, dict):
            continue
        sender_id = str(raw_state.get("sender", "")).strip()
        raw_reactions = raw_state.get("reactions", [])
        if not sender_id or not isinstance(raw_reactions, list):
            continue
        reactions = tuple(
            str(reaction).strip() for reaction in raw_reactions if str(reaction).strip()
        )
        states.append(ReactionState(sender_id=sender_id, reactions=reactions))
    return tuple(states)


def _poll_to_db(poll: Poll | None) -> str:
    if poll is None:
        return ""
    return json.dumps(
        {
            "id": poll.poll_id,
            "title": poll.title,
            "options": list(poll.options),
            "creator": poll.creator_jid,
            "creator_lid": poll.creator_lid,
            "creator_is_me": poll.creator_is_me,
            "max_selections": poll.selectable_count,
            "selection_mode": "multiple" if poll.allows_multiple else "single",
            "votes": [
                {
                    "voter": vote.voter_jid,
                    "voter_lid": vote.voter_lid,
                    "voter_name": vote.voter_name,
                    "voter_is_me": vote.voter_is_me,
                    "option_hashes": list(vote.option_hashes),
                }
                for vote in poll.votes
            ],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _poll_from_db(raw: str) -> Poll | None:
    if not raw:
        return None
    try:
        value = json.loads(raw)
        poll_id = str(value["id"]).strip()
        title = str(value["title"]).strip()
        creator_jid = str(value["creator"]).strip()
        options = tuple(
            str(option).strip() for option in value["options"] if str(option).strip()
        )
        selectable_count = int(value.get("max_selections", 1))
        allows_multiple = value.get("selection_mode") == "multiple"
        votes = tuple(
            PollVote(
                voter_jid=str(vote.get("voter", "")).strip(),
                voter_lid=str(vote.get("voter_lid", "")).strip(),
                voter_name=str(vote.get("voter_name", "")).strip(),
                voter_is_me=bool(vote.get("voter_is_me", False)),
                option_hashes=tuple(
                    str(option_hash).strip().lower()
                    for option_hash in vote.get("option_hashes", [])
                    if str(option_hash).strip()
                ),
            )
            for vote in value.get("votes", [])
            if isinstance(vote, dict)
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None
    if not poll_id or not title or not creator_jid or not options:
        return None
    return Poll(
        poll_id=poll_id,
        title=title,
        options=options,
        creator_jid=creator_jid,
        creator_lid=str(value.get("creator_lid", "")).strip(),
        creator_is_me=bool(value.get("creator_is_me", False)),
        selectable_count=(
            max(1, min(selectable_count, len(options))) if allows_multiple else 1
        ),
        allows_multiple=allows_multiple,
        votes=votes,
    )


def _datetime_to_db(value: datetime | None) -> str | None:
    if value is None:
        return None

    if value.tzinfo is None:
        value = value.astimezone()

    return value.astimezone(UTC).isoformat()


def _datetime_from_db(value: object) -> datetime | None:
    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
        return parsed.astimezone(UTC)
    except ValueError:
        return None


def _search_terms(query: str) -> list[str]:
    return [
        term
        for term in _normalize_search_text(query).split()
        if term
    ]


def _raw_search_terms(query: str) -> list[str]:
    return [term for term in query.casefold().split() if term]


def _sqlite_normalized_search_expression(expression: str) -> str:
    normalized = f"LOWER({expression})"
    for source, target in SEARCH_DIACRITIC_REPLACEMENTS:
        normalized = f"REPLACE({normalized}, '{source}', '{target}')"
    return normalized


SEARCH_DIACRITIC_REPLACEMENTS = (
    ("á", "a"),
    ("é", "e"),
    ("í", "i"),
    ("ó", "o"),
    ("ú", "u"),
    ("ü", "u"),
    ("ñ", "n"),
    ("à", "a"),
    ("è", "e"),
    ("ì", "i"),
    ("ò", "o"),
    ("ù", "u"),
    ("â", "a"),
    ("ê", "e"),
    ("î", "i"),
    ("ô", "o"),
    ("û", "u"),
    ("ä", "a"),
    ("ë", "e"),
    ("ï", "i"),
    ("ö", "o"),
    ("ã", "a"),
    ("õ", "o"),
    ("ç", "c"),
)


def _normalize_search_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(character for character in decomposed if not unicodedata.combining(character))


def _escape_search_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _datetime_timestamp(value: datetime | None) -> float | None:
    if value is None:
        return None

    try:
        return value.timestamp()
    except (OSError, ValueError):
        return None


def _recurrent_phrases(
    bodies: list[str],
    *,
    limit: int = 10,
) -> tuple[RecurrentPhraseStatistics, ...]:
    counts: Counter[str] = Counter()
    for body in bodies:
        words = [match.group(0).casefold() for match in PHRASE_WORD_PATTERN.finditer(body)]
        phrases_in_message: set[str] = set()
        for size in range(2, min(5, len(words)) + 1):
            for start in range(len(words) - size + 1):
                candidate_words = words[start : start + size]
                meaningful = [
                    word
                    for word in candidate_words
                    if word not in PHRASE_STOPWORDS and len(word) > 2
                ]
                if len(meaningful) < 2:
                    continue
                candidate = " ".join(candidate_words)
                if len(candidate) >= 8:
                    phrases_in_message.add(candidate)
        counts.update(phrases_in_message)

    ranked = sorted(
        ((phrase, count) for phrase, count in counts.items() if count >= 2),
        key=lambda item: (-item[1], -len(item[0].split()), item[0]),
    )
    selected: list[RecurrentPhraseStatistics] = []
    for phrase, count in ranked:
        if any(
            existing.occurrences == count and f" {phrase} " in f" {existing.phrase} "
            for existing in selected
        ):
            continue
        selected.append(RecurrentPhraseStatistics(phrase=phrase, occurrences=count))
        if len(selected) >= limit:
            break
    return tuple(selected)


def _is_zapia_transcription(body: str) -> bool:
    return ZAPIA_TRANSCRIPTION_MARKER in body.casefold()


def _is_transcription_message(body: str) -> bool:
    normalized = body.casefold()
    return _is_zapia_transcription(normalized) or bool(DEEPGRAM_TRANSCRIPTION_RE.match(body))


def _median_or_none(values: list[float]) -> float | None:
    return float(median(values)) if values else None


def _should_replace_summary(new_at: datetime | None, current_at: datetime | None) -> bool:
    if new_at is None:
        return current_at is None

    current_timestamp = _datetime_timestamp(current_at)
    if current_timestamp is None:
        return True

    new_timestamp = _datetime_timestamp(new_at)
    if new_timestamp is None:
        return False

    return new_timestamp >= current_timestamp
