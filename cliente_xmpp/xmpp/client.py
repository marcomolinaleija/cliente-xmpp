from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import mimetypes
import re
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

from aiohttp.client_exceptions import ClientConnectorError, ClientError
from slixmpp import ClientXMPP
from slixmpp.exceptions import IqError, IqTimeout, PresenceError
from slixmpp.plugins.xep_0363.http_upload import FileTooBig, HTTPError
from slixmpp.xmlstream.handler import Callback
from slixmpp.xmlstream.matcher import MatchXPath

from cliente_xmpp.audio.duration import media_duration_seconds
from cliente_xmpp.audio.live_call import LiveAudioError
from cliente_xmpp.audio.opus import (
    VOICE_NOTE_MIME,
    VOICE_NOTE_UPLOAD_MIME,
    convert_to_voice_note,
    delete_temporary_voice_note,
)
from cliente_xmpp.config.settings import ConnectionSettings
from cliente_xmpp.media.downloads import sanitize_upload_filename
from cliente_xmpp.media.outgoing_stickers import prepare_outgoing_sticker
from cliente_xmpp.media.sound_stickers import looks_like_sound_sticker, sound_sticker_display_text
from cliente_xmpp.media.stickers import looks_like_bridge_sticker, sticker_display_text
from cliente_xmpp.models.chat import (
    Chat,
    Message,
    Poll,
    PollUpdate,
    poll_display_text,
    poll_option_hash,
)
from cliente_xmpp.models.local_commands import is_local_bridge_command
from cliente_xmpp.models.mentions import GroupParticipant, MentionReference
from cliente_xmpp.models.names import (
    display_label_from_jid,
    normalize_chat_name,
    unescape_jid_text,
)
from cliente_xmpp.models.reactions import ReactionUpdate, normalized_reactions
from cliente_xmpp.models.transcription import (
    TRANSCRIPTION_NS,
    TranscriptionSettingsUpdate,
    build_transcription_settings_update,
    parse_transcription_settings,
    transcription_error_text,
)
from cliente_xmpp.models.voice import VoiceAudioSettings
from cliente_xmpp.xmpp.calls import call_event_from_xml, routed_chat_jid
from cliente_xmpp.xmpp.events import (
    ChatActivityLoaded,
    ChatActivityLoadFinished,
    ChatDisplayedSynced,
    ChatReadFailed,
    ChatsDiscovered,
    ChatStateUpdated,
    ContactAvatarReceived,
    ContactAvatarUnavailable,
    ContactPresenceUpdated,
    FileBatchCompleted,
    FileTransferUpdated,
    GroupMessageInfoLoaded,
    GroupParticipantsLoaded,
    GroupParticipantUpdated,
    MessageDeliveryUpdated,
    MessageHistoryLoaded,
    MessageReactionReceived,
    MessageReceived,
    RosterChanged,
    RosterLoaded,
    TranscriptionSettingsLoaded,
    VoiceActionFailed,
    VoiceChannelChanged,
    VoiceDiagnostics,
    VoiceTranscriptionFinished,
    WhatsAppBridgeStatus,
    WhatsAppLinkCancelResult,
    WhatsAppLinkSessionEnded,
    WhatsAppLinkSessionStarted,
    WhatsAppLinkState,
    WhatsAppPairingCodeReceived,
    WhatsAppPhoneResolved,
    WhatsAppQrImageDataReceived,
    WhatsAppQrImageReceived,
    WhatsAppSyncReady,
    WhatsAppUnreadSummary,
    XmppConnected,
    XmppDisconnected,
    XmppError,
    XmppEvent,
)
from cliente_xmpp.xmpp.http_upload import (
    UploadProgress,
    is_dns_resolution_error,
    upload_file_with_system_resolver,
)
from cliente_xmpp.xmpp.linking import NAMESPACE as LINKING_NS
from cliente_xmpp.xmpp.linking import LinkingProtocol
from cliente_xmpp.xmpp.message_info import MESSAGE_INFO_NS, parse_message_info
from cliente_xmpp.xmpp.voice_worker import IsolatedVoiceTransport as VoiceTransport

EventHandler = Callable[[XmppEvent], None]
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _PendingPollVote:
    chat_jid: str
    poll_id: str
    option_hashes: tuple[str, ...]
    is_group: bool


@dataclass(slots=True)
class _PendingTransientMessageRetry:
    chat_jid: str
    send: Callable[[], None]
    attempts: int = 0
    cleanup_handle: asyncio.TimerHandle | None = None


@dataclass(slots=True)
class _FileTransfer:
    transfer_id: str
    chat_jid: str
    path: str
    options: dict[str, object]
    account: tuple[str, str, int]
    state: str = "queued"
    size: int = 0
    fingerprint: tuple[int, int, int, int] | None = None
    detail: str = ""
    submitted: bool = False


INBOX_NS = "urn:xmpp:inbox:1"
MDS_DISPLAYED_NS = "urn:xmpp:mds:displayed:0"
MAM_NS = "urn:xmpp:mam:2"
FORWARD_NS = "urn:xmpp:forward:0"
CLIENT_NS = "jabber:client"
DISCO_INFO_NS = "http://jabber.org/protocol/disco#info"
CAN_AUDIO_MODE_NS = "urn:can:audio-mode:0"
MAX_AUDIO_ATTACHMENT_BYTES = 64 * 1024 * 1024
DISCO_ITEMS_NS = "http://jabber.org/protocol/disco#items"
MUC_NS = "http://jabber.org/protocol/muc"
MUC_USER_NS = "http://jabber.org/protocol/muc#user"
BOOKMARKS_NS = "urn:xmpp:bookmarks:1"
LEGACY_BOOKMARKS_NS = "storage:bookmarks"
PRIVATE_XML_NS = "jabber:iq:private"
PUBSUB_EVENT_NS = "http://jabber.org/protocol/pubsub#event"
NOTIFICATION_SETTINGS_NAMESPACES = (
    "urn:xmpp:notification-settings:1",
    "urn:xmpp:notification-settings:0",
)
DATA_FORMS_NS = "jabber:x:data"
DIRECT_INVITE_NS = "jabber:x:conference"
OOB_NS = "jabber:x:oob"
REACTIONS_NS = "urn:xmpp:reactions:0"
GATEWAY_NS = "jabber:iq:gateway"
PHONE_RESOLUTION_TIMEOUT_SECONDS = 8
TRANSCRIPTION_SETTINGS_TIMEOUT_SECONDS = 25
VOICE_TRANSCRIPTION_TIMEOUT_SECONDS = 180
REPLY_NS = "urn:xmpp:reply:0"
FALLBACK_NS = "urn:xmpp:fallback:0"
MESSAGE_RETRACT_NS = "urn:xmpp:message-retract:1"
MESSAGE_CORRECT_NS = "urn:xmpp:message-correct:0"
DELAY_NS = "urn:xmpp:delay"
CAN_HISTORY_NS = "urn:can:whatsapp:history:0"
CAN_READ_SYNC_NS = "urn:can:whatsapp:read:0"
MAX_READ_SYNC_ID_CHARS = 256
ROSTER_UPDATE_DEBOUNCE_SECONDS = 1.0
# Bridge phases with no linked WhatsApp account: the next "connected" is a new link.
WHATSAPP_UNLINKED_STATUSES = frozenset({
    "needs_pairing", "needs_qr", "needs_pair_code", "paired", "logged_out",
    "needs_relogin", "expired", "canceled",
})
FILE_METADATA_NS = "urn:xmpp:file:metadata:0"
SFS_NS = "urn:xmpp:sfs:0"
SIMS_NS = "urn:xmpp:sims:1"
REFERENCE_NS = "urn:xmpp:reference:0"
STICKER_NS = "urn:xmpp:stickers:0"
WHATSAPP_FORWARDED_NS = "urn:marco-ml:whatsapp:forwarded:0"
WHATSAPP_POLL_NS = "urn:marco-ml:whatsapp:poll:0"
XMPP_HINTS_NS = "urn:xmpp:hints"
JINGLE_FILE_TRANSFER_NS = "urn:xmpp:jingle:apps:file-transfer:5"
URL_DATA_NS = "http://jabber.org/protocol/url-data"
BOB_NS = "urn:xmpp:bob"
AVATAR_METADATA_NS = "urn:xmpp:avatar:metadata"
AVATAR_DATA_NS = "urn:xmpp:avatar:data"
SLIDGE_GROUPS_COMMAND = "https://slidge.im/command/core/groups/groups"
SLIDGE_REINVITE_GROUPS_COMMAND = "https://slidge.im/command/core/groups/re-invite"
SLIDGE_REGISTER_COMMAND = "jabber:iq:register"
SLIDGE_RELOGIN_COMMAND = "https://slidge.im/command/core/re-login"
SLIDGE_PAIR_PHONE_COMMAND = "wa_pair_phone"
WHATSAPP_DEBUG_PREFIX = "[cliente-xmpp][whatsapp]"
JID_PATTERN = re.compile(r"(?<![\w.+-])(?:xmpp:)?([^\s<>\"']+@[^\s<>\"']+)")
AUDIO_EXTENSIONS = (".aac", ".flac", ".m4a", ".mp3", ".oga", ".ogg", ".opus", ".wav", ".weba")
IMAGE_EXTENSIONS = (".avif", ".bmp", ".gif", ".heic", ".jpeg", ".jpg", ".png", ".webp")
VIDEO_EXTENSIONS = (".avi", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".webm")
CHAT_MARKERS_NS = "urn:xmpp:chat-markers:0"
STANZA_ID_NS = "urn:xmpp:sid:0"
CHATSTATES_NS = "http://jabber.org/protocol/chatstates"
RECORDING_AUDIO_NS = "urn:marco-ml:whatsapp:recording:0"
IDLE_NS = "urn:xmpp:idle:1"
GROUP_MEMBERSHIP_REFRESH_SECONDS = 10 * 60
GROUP_MEMBERSHIP_REFRESH_BATCH_DELAY_SECONDS = 0.1
GROUP_MEMBERSHIP_PING_TIMEOUT_SECONDS = 20
GROUP_MEMBERSHIP_PING_FAILURES_BEFORE_REJOIN = 2
XMPP_KEEPALIVE_INTERVAL_SECONDS = 60
XMPP_KEEPALIVE_TIMEOUT_SECONDS = 45
LEGACY_SESSION_NOT_READY_TEXT = "legacy session is not fully initialized"
LEGACY_SESSION_RETRY_DELAYS_SECONDS = (1.0, 2.0, 4.0, 8.0)
GROUP_MEMBERSHIP_ABSENT_CONDITIONS = frozenset(
    {
        "item-not-found",
        "not-acceptable",
        "recipient-unavailable",
        "registration-required",
    }
)
EXPLICIT_MIME_TYPES = {
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".oga": "audio/ogg",
    ".ogg": VOICE_NOTE_MIME,
    ".opus": "audio/ogg; codecs=opus",
    ".wav": "audio/wav",
    ".weba": "audio/webm",
}
URL_PATTERN = re.compile(r"https?://\S+")


class UnsupportedAudioModeError(ValueError):
    """Safe, actionable explanation that can be announced once for a file batch."""


def _linking_failure_text(action: str, exc: BaseException) -> str:
    if isinstance(exc, IqTimeout):
        return (f"El puente no respondió a tiempo al {action}. "
                "El intento puede seguir en curso; consulta el estado antes de reintentar.")
    if isinstance(exc, IqError):
        try:
            condition = str(exc.iq["error"]["condition"] or "")
        except Exception:
            condition = ""
        if condition == "registration-required":
            return "La cuenta todavía no está registrada en el puente de WhatsApp."
        if condition in {"forbidden", "not-allowed"}:
            return "El puente rechazó esta cuenta para la vinculación."
        return f"El puente rechazó la solicitud al {action} ({condition or 'error'})."
    return f"No se pudo completar la solicitud al {action}. Consulta el estado y reintenta."


class BridgeXmppClient(ClientXMPP):
    def __init__(self, settings: ConnectionSettings, password: str, emit: EventHandler) -> None:
        super().__init__(settings.jid, password)
        self.settings = settings
        self._emit = emit
        self._voice: VoiceTransport | None = None
        self._voice_request: tuple[str, object] | None = None
        self._history_preload_semaphore = asyncio.Semaphore(4)
        self._group_chat_jids: set[str] = set()
        self._joined_group_chat_jids: set[str] = set()
        self._own_group_occupants: dict[str, tuple[str, str]] = {}
        self._group_roster_requests: set[str] = set()
        self._group_participant_cache_enabled: set[str] = set()
        self._group_rejoin_scheduled: set[str] = set()
        self._group_join_retry_attempts: dict[str, int] = {}
        self._group_membership_ping_failures: dict[str, int] = {}
        self._group_membership_ping_unsupported_jids: set[str] = set()
        self._group_membership_watchdog_task: asyncio.Task[None] | None = None
        self._presence_subscription_jids: set[str] = set()
        self._session_started_at: datetime | None = None
        self._disconnect_requested = False
        self._reconnect_scheduled = False
        self._last_whatsapp_status_by_component: dict[str, str] = {}
        self._whatsapp_link_sessions: dict[str, tuple[str, str]] = {}
        self._initial_roster_chats: list[Chat] | None = None
        self._whatsapp_session_ready = False
        self._initial_remote_sync_started = False
        # Post-link sync: a link completed in this process makes older WhatsApp
        # timestamps history. Kept across XMPP reconnects, never across a new link.
        self._whatsapp_unlinked_seen = False
        self._whatsapp_link_completed_at: datetime | None = None
        self._whatsapp_sync_ready_seen = False
        self._groups_waiting_bridge_ready: set[str] = set()
        self._inbox_supported: bool | None = None
        self._session_generation = 0
        self._pending_poll_votes: dict[str, _PendingPollVote] = {}
        self._pending_read_markers: dict[str, tuple[str, float]] = {}
        self._pending_transient_message_retries: dict[
            str, _PendingTransientMessageRetry
        ] = {}
        self.force_starttls = settings.use_tls
        self.enable_starttls = settings.use_tls
        self.enable_direct_tls = False
        if settings.ca_file:
            self.ca_certs = Path(settings.ca_file)

        self.add_event_handler("session_start", self._on_session_start)
        self.add_event_handler("disconnected", self._on_disconnected)
        self.add_event_handler("failed_auth", self._on_failed_auth)
        self.add_event_handler("message", self._on_message)
        # The bridge's state hint is bodyless on purpose, and slixmpp only raises
        # the "message" event for stanzas with a body, so it needs its own matcher.
        self.register_handler(Callback(
            "CAN WhatsApp linking hint",
            MatchXPath(f"{{jabber:client}}message/{{{LINKING_NS}}}state"),
            self._on_whatsapp_linking_hint,
        ))
        # XEP-0444 reactions are bodyless, so neither "message" nor the MUC
        # "groupchat_message" event fires for them: without this matcher a live
        # reaction only appeared after a restart, through MAM, if at all.
        self.register_handler(Callback(
            "CAN bodyless reaction",
            MatchXPath(f"{{jabber:client}}message/{{{REACTIONS_NS}}}reactions"),
            self._on_bodyless_reaction,
        ))
        # The bridge adds contacts after linking: names must not wait for a reconnect.
        self.add_event_handler("roster_update", self._on_roster_update)
        self.add_event_handler("groupchat_message", self._on_groupchat_message)
        self.add_event_handler("carbon_received", self._on_carbon_received)
        self.add_event_handler("carbon_sent", self._on_carbon_sent)
        self.add_event_handler("receipt_received", self._on_receipt_received)
        self.add_event_handler("marker_received", self._on_marker_received)
        self.add_event_handler("marker_displayed", self._on_marker_displayed)
        self.add_event_handler(
            "message_displayed_synchronization_publish",
            self._on_message_displayed_synchronization,
        )
        self.add_event_handler("chatstate", self._on_chatstate)
        self.add_event_handler("presence_available", self._on_presence_debug)
        self.add_event_handler("presence_unavailable", self._on_presence_debug)
        self.add_event_handler("presence_error", self._on_presence_debug)
        self.add_event_handler("changed_status", self._on_presence_debug)
        # MUC occupants suppress generic roster presence events in slixmpp.
        self.add_event_handler("groupchat_presence", self._on_presence_debug)

    async def _on_session_start(self, _event: object) -> None:
        self._session_generation += 1
        previous_linking = getattr(self, "_linking", None)
        if previous_linking is not None:
            previous_linking.close()
        self._linking = LinkingProtocol(self)
        session_generation = self._session_generation
        self._session_started_at = datetime.now().astimezone()
        self._last_whatsapp_status_by_component.clear()
        self._initial_roster_chats = None
        self._whatsapp_session_ready = False
        self._initial_remote_sync_started = False
        self._whatsapp_sync_ready_seen = False
        self._groups_waiting_bridge_ready = set()
        self._inbox_supported = None
        self._clear_transient_message_retries()
        getattr(self, "_pending_read_markers", {}).clear()
        self._joined_group_chat_jids.clear()
        getattr(self, "_own_group_occupants", {}).clear()
        getattr(self, "_group_roster_requests", set()).clear()
        getattr(self, "_group_participant_cache_enabled", set()).clear()
        self._group_rejoin_scheduled.clear()
        getattr(self, "_group_join_retry_attempts", {}).clear()
        getattr(self, "_group_membership_ping_failures", {}).clear()
        getattr(self, "_group_membership_ping_unsupported_jids", set()).clear()
        self._presence_subscription_jids.clear()
        self.send_presence()
        self._emit(XmppConnected())
        asyncio.create_task(self._enable_carbons())
        asyncio.create_task(self._load_initial_roster(session_generation))
        local_component = self._configured_local_whatsapp_component()
        if local_component:
            asyncio.create_task(
                self._probe_local_whatsapp_state(local_component, session_generation)
            )
        else:
            remote_component = self._configured_remote_whatsapp_component()
            if remote_component:
                asyncio.create_task(
                    self._probe_remote_whatsapp_state(remote_component, session_generation)
                )
        self._start_group_membership_watchdog(session_generation)

    async def _load_initial_roster(self, session_generation: int) -> None:
        try:
            await self.get_roster()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._debug_whatsapp(f"roster load error: {_format_xmpp_error(exc)}")
            return

        if session_generation != self._session_generation:
            return

        chats = self._build_roster_chats()
        self._initial_roster_chats = chats
        self._emit(RosterLoaded(chats))
        if not self._configured_local_whatsapp_component():
            asyncio.create_task(self._debug_whatsapp_bridge_state(chats))
        self._start_initial_remote_sync_if_ready()

    def _start_initial_remote_sync_if_ready(self) -> None:
        if (
            not self._whatsapp_session_ready
            or self._initial_roster_chats is None
            or self._initial_remote_sync_started
        ):
            return

        self._initial_remote_sync_started = True
        chats = list(self._initial_roster_chats)
        asyncio.create_task(self._discover_group_chats_with_retries(chats))
        asyncio.create_task(self.load_inbox())
        asyncio.create_task(self._load_displayed_states())

    def _note_whatsapp_link_state(
        self, component_jid: str, previous: object, event: WhatsAppLinkState,
    ) -> None:
        """Track link completion and bridge sync readiness (post-link sync)."""
        if not event.authenticated:
            transient = event.status == "connecting" and event.reason == "disconnected"
            if event.status in WHATSAPP_UNLINKED_STATUSES:
                # A new link follows: it gets its own initial sync and history window.
                self._whatsapp_unlinked_seen = True
                self._initial_remote_sync_started = False
            if not transient:
                self._whatsapp_sync_ready_seen = False
            return
        if getattr(self, "_whatsapp_unlinked_seen", False):
            self._whatsapp_unlinked_seen = False
            self._whatsapp_link_completed_at = datetime.now().astimezone()
            self._whatsapp_sync_ready_seen = False
        if event.sync_phase == "ready" and not getattr(self, "_whatsapp_sync_ready_seen", False):
            self._whatsapp_sync_ready_seen = True
            self._emit(WhatsAppSyncReady(component_jid))
            asyncio.create_task(
                self._on_whatsapp_sync_ready(component_jid, self._session_generation)
            )

    def _on_roster_update(self, _iq: object) -> None:
        """Coalesce roster pushes (a link adds hundreds) into one incremental event."""
        if getattr(self, "_initial_roster_chats", None) is None:
            return  # The initial load emits the whole roster itself.
        if getattr(self, "_roster_update_scheduled", False):
            return
        self._roster_update_scheduled = True
        generation = self._session_generation

        def flush() -> None:
            self._roster_update_scheduled = False
            if generation != self._session_generation:
                return
            chats = self._build_roster_chats()
            self._initial_roster_chats = chats
            self._emit(RosterChanged(chats))

        self.loop.call_later(ROSTER_UPDATE_DEBOUNCE_SECONDS, flush)

    async def _on_whatsapp_sync_ready(self, component_jid: str, generation: int) -> None:
        """The bridge finished contacts and groups: complete what started too early."""
        if generation != self._session_generation:
            return
        try:
            await self.get_roster()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._debug_whatsapp(f"roster refresh error: {_format_xmpp_error(exc)}")
        if generation != self._session_generation:
            return
        chats = self._build_roster_chats()
        self._initial_roster_chats = chats
        self._emit(RosterChanged(chats))
        waiting = set(getattr(self, "_groups_waiting_bridge_ready", set()))
        self._groups_waiting_bridge_ready = set()
        for group_jid in sorted(waiting):
            if group_jid in self._group_chat_jids:
                self._join_group_chat(group_jid)
        await self._discover_group_chats(chats)

    def _message_is_whatsapp_history(self, xml: ET.Element, sent_at: datetime | None) -> bool:
        """History never looks new: explicit bridge marker, or older than a new link."""
        if xml is not None and xml.find(f"{{{CAN_HISTORY_NS}}}history") is not None:
            return True
        linked_at = getattr(self, "_whatsapp_link_completed_at", None)
        if linked_at is None or sent_at is None or xml is None:
            return False
        # Only delayed stanzas can be history; a live stanza is new by definition.
        if xml.find(f"{{{DELAY_NS}}}delay") is None:
            return False
        return sent_at.timestamp() < linked_at.timestamp()

    def _emit_unread_summary(self, msg: object, bare_jid: str) -> bool:
        xml = getattr(msg, "xml", None)
        node = xml.find(f"{{{CAN_HISTORY_NS}}}unread") if xml is not None else None
        if node is None:
            return False
        # Only the configured bridge, from its bare JID, is an authority here.
        component = (
            self._configured_local_whatsapp_component()
            or self._configured_remote_whatsapp_component()
        )
        if not component or bare_jid != component:
            return True
        chat_jid = node.get("chat", "").strip()
        count = node.get("count", "")
        if not chat_jid or "@" not in chat_jid or not count.isdigit():
            return True
        if chat_jid.split("@", 1)[1] != component:
            return True  # A summary never concerns a chat outside its bridge.
        self._emit(WhatsAppUnreadSummary(
            chat_jid=chat_jid, unread_count=min(int(count), 100_000),
            marked_unread=node.get("marked") == "1", is_group=node.get("group") == "1",
        ))
        return True

    def _emit_own_read_sync(self, msg: object, bare_jid: str) -> bool:
        """A 1:1 chat read on the phone, kept by the server while this client was closed."""
        xml = getattr(msg, "xml", None)
        node = xml.find(f"{{{CAN_READ_SYNC_NS}}}read") if xml is not None else None
        if node is None:
            return False
        # Only the configured bridge, from its bare JID, may move a read horizon.
        component = (
            self._configured_local_whatsapp_component()
            or self._configured_remote_whatsapp_component()
        )
        if not component or bare_jid != component:
            return True
        chat_jid = node.get("chat", "").strip()
        marker_id = node.get("id", "").strip()
        if (
            not chat_jid
            or "@" not in chat_jid
            or chat_jid.split("@", 1)[1] != component
            or chat_jid in self._group_chat_jids
            or not marker_id
            or len(marker_id) > MAX_READ_SYNC_ID_CHARS
        ):
            return True
        # Applied like a carbon displayed marker: monotonic, and only once resolvable.
        self._emit(ChatDisplayedSynced(chat_jid=chat_jid, message_id=marker_id))
        return True

    def _on_disconnected(self, _event: object) -> None:
        linking = getattr(self, "_linking", None)
        if linking is not None:
            linking.close()
        generation = linking.generation if linking is not None else 0
        self._voice_request = None
        voice = getattr(self, "_voice", None)
        if voice and voice.task:
            asyncio.create_task(voice.close())
        self._whatsapp_session_ready = False
        getattr(self, "_own_group_occupants", {}).clear()
        getattr(self, "_pending_poll_votes", {}).clear()
        self._clear_transient_message_retries()
        getattr(self, "_pending_read_markers", {}).clear()
        self._stop_group_membership_watchdog()
        getattr(self, "_group_join_retry_attempts", {}).clear()
        getattr(self, "_group_roster_requests", set()).clear()
        getattr(self, "_group_participant_cache_enabled", set()).clear()
        getattr(self, "_group_membership_ping_failures", {}).clear()
        getattr(self, "_group_membership_ping_unsupported_jids", set()).clear()
        if self._disconnect_requested:
            self._emit(XmppDisconnected(generation=generation))
            if self.loop and self.loop.is_running():
                self.loop.call_soon_threadsafe(self.loop.stop)
            return

        self._emit(XmppDisconnected("Reconectando...", generation=generation))
        self._schedule_reconnect()

    def _schedule_reconnect(self, delay: float = 3.0) -> None:
        if self._reconnect_scheduled or self._disconnect_requested:
            return

        self._reconnect_scheduled = True

        def reconnect() -> None:
            self._reconnect_scheduled = False
            if self._disconnect_requested:
                return
            # Slixmpp can retain a finished TLS Future after losing transport.
            # Only an actually pending attempt should suppress this retry.
            attempt = self._current_connection_attempt
            if self.is_connected() or (attempt is not None and not attempt.done()):
                return
            if self.settings.host:
                self.connect(self.settings.host, self.settings.port)
            else:
                self.connect()

        self.loop.call_later(delay, reconnect)

    def request_disconnect(self) -> None:
        self._voice_request = None
        voice = getattr(self, "_voice", None)
        if voice and voice.task:
            asyncio.create_task(voice.close())
        self._disconnect_requested = True
        self.disconnect()

    def _stop_after_failed_auth(self) -> None:
        self._disconnect_requested = True
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)

    def _on_failed_auth(self, _event: object) -> None:
        self._stop_after_failed_auth()
        self._emit(XmppError("No se pudo autenticar con el servidor XMPP."))

    def _on_bodyless_reaction(self, msg: object) -> None:
        xml = getattr(msg, "xml", None)
        # A reaction with a fallback body already reaches the regular handlers.
        if xml is None or xml.find("{jabber:client}body") is not None:
            return
        try:
            message_type = msg["type"]
        except Exception:
            return
        if message_type == "groupchat":
            self._on_groupchat_message(msg)
        elif message_type in ("chat", "normal"):
            self._on_message(msg)

    def _on_message(self, msg: object) -> None:
        try:
            message_type = msg["type"]
            body = str(msg["body"] or "").strip()
            bare_jid = str(msg["from"].bare)
        except Exception:
            message_type = ""
            body = ""
            bare_jid = ""

        if message_type == "error":
            self._handle_message_error(msg, bare_jid)
            return

        if self._handle_whatsapp_linking_hint(msg, bare_jid):
            return
        if self._emit_unread_summary(msg, bare_jid):
            return
        if self._emit_own_read_sync(msg, bare_jid):
            return

        self._emit_chat_state_from_message(bare_jid, message_type, msg)

        is_whatsapp_admin_message = False
        if message_type in ("chat", "normal"):
            self._debug_whatsapp_admin_message(bare_jid, body)
            is_whatsapp_admin_message = self._is_whatsapp_component_admin_message(
                bare_jid,
                body,
            )

        if not is_whatsapp_admin_message:
            self._emit_inbox_entry(msg)
        group_chats = self._group_chats_from_bookmark_event_stanza(msg)
        if group_chats:
            self._monitor_discovered_group_chats(group_chats)
            return

        group_chat = self._group_chat_from_invite_stanza(msg)
        if group_chat is not None:
            self._monitor_discovered_group_chats([group_chat])
            return

        if message_type not in ("chat", "normal"):
            return

        # A reflected own send may arrive without a carbon wrapper. Its XMPP
        # author is still authoritative; never count it as an incoming message.
        if bare_jid == str(self.boundjid.bare):
            self._emit_synced_displayed_from_outgoing_stanza(msg)
            self._emit_message_from_stanza(msg, outgoing=True)
            return

        retraction = self._message_retraction_from_stanza(msg, outgoing=False)
        if retraction is not None:
            self._emit(MessageReceived(retraction))
            return

        reaction_update = self._reaction_update_from_xml(
            chat_jid=bare_jid,
            xml=msg.xml,
            sender_id=bare_jid,
            sent_at=self._sent_at_from_stanza_delay(msg),
        )
        if reaction_update is not None:
            self._emit(MessageReactionReceived(reaction_update))
            return

        (
            media_url,
            media_kind,
            media_mime,
            media_filename,
            media_size,
            media_duration,
        ) = self._media_from_stanza(msg)
        audio_url = media_url if media_kind == "audio" else ""
        qr_image_data = self._whatsapp_qr_image_data_from_xml(bare_jid, body, msg.xml)
        if qr_image_data is not None:
            image_data, image_mime, image_filename = qr_image_data
            self._debug_whatsapp(
                "qr embedded image received "
                f"from={bare_jid} mime={image_mime or '-'} bytes={len(image_data)}"
            )
            self._emit(
                WhatsAppQrImageDataReceived(
                    component_jid=bare_jid,
                    image_data=image_data,
                    mime=image_mime,
                    filename=image_filename,
                )
            )
        elif self._is_whatsapp_qr_image(bare_jid, body, media_url, media_kind):
            self._emit(
                WhatsAppQrImageReceived(
                    component_jid=bare_jid,
                    image_url=media_url,
                    mime=media_mime,
                    filename=media_filename,
                )
            )
        elif self._is_whatsapp_qr_candidate_message(bare_jid, body, msg.xml, media_url, media_kind):
            self._debug_whatsapp_qr_candidate(bare_jid, body, msg.xml, media_url, media_kind)
        call = call_event_from_xml(msg.xml)
        message_chat_jid = routed_chat_jid(bare_jid, call)
        if is_whatsapp_admin_message and call is None:
            return
        poll = self._poll_from_xml(msg.xml)
        poll_update = self._poll_update_from_xml(msg.xml)
        if poll_update is not None:
            self._debug_whatsapp(
                "direct poll update received "
                f"poll={poll_update.poll_id} own={poll_update.voter_is_me} "
                f"from={bare_jid}"
            )
        if not body and not media_url and poll is None and poll_update is None and call is None:
            return

        if poll is not None:
            display_body, reply_quote = poll_display_text(poll), ""
        else:
            display_body, reply_quote = self._message_display_parts(
                body,
                media_url,
                media_kind,
                media_filename,
                media_size,
                msg.xml,
            )
        message = Message(
            chat_jid=message_chat_jid,
            sender_jid=bare_jid,
            body=display_body,
            # Call-log backfills are delivered now but describe a historical
            # WhatsApp event. Use the event timestamp so recovered calls sort
            # alongside the real conversation chronology.
            sent_at=(
                call.event_timestamp
                if call is not None
                else self._sent_at_from_stanza_delay(msg) or datetime.now().astimezone()
            ),
            outgoing=False,
            audio_url=audio_url,
            media_url=media_url,
            media_kind=media_kind,
            media_mime=media_mime,
            media_filename=media_filename,
            media_size=media_size,
            media_duration_seconds=media_duration,
            poll=poll,
            poll_update=poll_update,
            message_id=str(msg["id"] or ""),
            reply_quote=reply_quote,
            reply_to_jid=self._reply_to_jid_from_xml(msg.xml),
            reply_to_id=self._reply_to_id_from_xml(msg.xml),
            replaces_id=self._message_correction_id_from_xml(msg.xml),
            call=call,
        )
        # WhatsApp history delivered after a link is persisted, never announced.
        notify = not self._message_is_whatsapp_history(
            msg.xml, self._sent_at_from_stanza_delay(msg)
        )
        if call is not None:
            notify = notify and call.source != "history_sync" and not (
                self._message_predates_session(message)
            )
        self._emit(MessageReceived(message, notify=notify))

    def _on_groupchat_message(self, msg: object) -> None:
        if msg["type"] != "groupchat":
            return

        chat_jid = str(msg["from"].bare)
        sender_jid = self._sender_jid_from_stanza(msg, is_group=True)
        sender_name = self._sender_name_from_stanza(msg, is_group=True)
        outgoing = self._message_is_outgoing(msg, sender_jid, is_group=True)
        reaction_update = self._reaction_update_from_xml(
            chat_jid=chat_jid,
            xml=msg.xml,
            sender_id=str(self.boundjid.bare) if outgoing else sender_jid,
            sender_name="" if outgoing else sender_name,
            sender_is_me=outgoing,
            is_group=True,
            sent_at=self._sent_at_from_stanza_delay(msg),
        )
        if reaction_update is not None:
            self._emit(MessageReactionReceived(reaction_update))
            return

        message = self._message_from_groupchat_stanza(msg)
        if message is not None:
            if message.poll_update is not None:
                self._debug_whatsapp(
                    "group poll update received "
                    f"poll={message.poll_update.poll_id} "
                    f"own={message.poll_update.voter_is_me} "
                    f"chat={message.chat_jid}"
                )
            self._group_chat_jids.add(message.chat_jid)
            notify = not self._message_predates_session(message) and not (
                self._message_is_whatsapp_history(
                    msg.xml, self._sent_at_from_stanza_delay(msg)
                )
            )
            self._emit(MessageReceived(message, notify=notify))

    def _message_predates_session(self, message: Message) -> bool:
        if self._session_started_at is None:
            return False

        return message.sent_at.timestamp() < self._session_started_at.timestamp()

    def _on_carbon_received(self, msg: object) -> None:
        self._emit_message_from_stanza(msg["carbon_received"], outgoing=False)

    def _on_carbon_sent(self, msg: object) -> None:
        stanza = msg["carbon_sent"]
        self._emit_synced_displayed_from_outgoing_stanza(stanza)
        self._emit_message_from_stanza(stanza, outgoing=True)

    def _on_receipt_received(self, msg: object) -> None:
        message_id = self._delivery_marker_id(msg)
        self._debug_whatsapp(
            "receipt received "
            f"id={message_id or '-'} pending_poll="
            f"{message_id in self._pending_poll_votes if message_id else False}"
        )
        if self._confirm_pending_poll_vote(message_id):
            return
        self._emit_delivery_update_from_marker(msg, "delivered")

    def _confirm_pending_poll_vote(self, message_id: str) -> bool:
        pending = self._pending_poll_votes.pop(message_id, None)
        if pending is None:
            return False

        self._debug_whatsapp(
            f"confirming pending poll vote poll={pending.poll_id} chat={pending.chat_jid}"
        )

        self._emit(
            MessageReceived(
                Message(
                    chat_jid=pending.chat_jid,
                    sender_jid="me",
                    body="",
                    chat_is_group=pending.is_group,
                    poll_update=PollUpdate(
                        poll_id=pending.poll_id,
                        voter_jid="me",
                        voter_name="Tú",
                        voter_is_me=True,
                        option_hashes=pending.option_hashes,
                    ),
                ),
                notify=False,
            )
        )
        return True

    def _on_marker_received(self, msg: object) -> None:
        self._emit_delivery_update_from_marker(msg, "delivered")

    def _on_marker_displayed(self, msg: object) -> None:
        self._emit_synced_displayed_from_own_marker(msg)
        self._emit_delivery_update_from_marker(msg, "read")

    def _handle_message_error(self, msg: object, from_jid: str = "") -> None:
        # BaseXMPP registers this method directly and calls it with only the
        # stanza. Our generic message handler may also provide the bare JID.
        if not from_jid:
            try:
                stanza_from = msg["from"]
                from_jid = str(getattr(stanza_from, "bare", stanza_from) or "")
            except Exception:
                from_jid = ""
        message_id = str(msg["id"] or "")
        condition, error_text = self._message_error_parts(getattr(msg, "xml", None))
        reason = error_text or condition.replace("-", " ") or "rechazado por el servidor"
        detail = f"No se pudo enviar el mensaje: {reason}."

        unauthenticated_whatsapp_session = (
            "unauthenticated session" in error_text.casefold()
        )
        if unauthenticated_whatsapp_session:
            bare_jid = from_jid.split("/", 1)[0]
            component_jid = bare_jid.split("@", 1)[-1]
            if self._is_probable_whatsapp_bridge_jid(component_jid):
                detail = (
                    "La sesión de WhatsApp ya no está autenticada. Vuelve a vincular "
                    "WhatsApp para enviar y recibir mensajes."
                )
                self._emit_whatsapp_status(
                    component_jid,
                    "needs_relogin",
                    error_text,
                )
            else:
                unauthenticated_whatsapp_session = False

        xml = getattr(msg, "xml", None)
        BridgeXmppClient._prune_read_markers(self)
        pending_marker = getattr(self, "_pending_read_markers", {}).get(message_id)
        tracked_marker = bool(pending_marker and pending_marker[0] == from_jid.split("/", 1)[0])
        if BridgeXmppClient._is_read_marker_error(xml, tracked=tracked_marker):
            if not unauthenticated_whatsapp_session:
                self._emit(ChatReadFailed(
                    chat_jid=from_jid,
                    detail=f"No se pudo sincronizar la lectura con WhatsApp: {reason}",
                ))
            return

        if self._retry_legacy_session_message(message_id, error_text):
            return
        if LEGACY_SESSION_NOT_READY_TEXT in error_text.casefold():
            component_jid = from_jid.split("/", 1)[0].split("@", 1)[-1]
            if self._is_probable_whatsapp_bridge_jid(component_jid):
                asyncio.create_task(self._debug_whatsapp_component_commands(component_jid))

        normalized_error = error_text.casefold()
        membership_error = condition == "registration-required" or (
            condition == "not-acceptable"
            and (not normalized_error or "occupant" in normalized_error)
        )
        if membership_error and self._jid_may_be_group_chat(from_jid):
            self._joined_group_chat_jids.discard(from_jid)
            self._schedule_group_rejoin(from_jid)

        if message_id:
            getattr(self, "_pending_poll_votes", {}).pop(message_id, None)
            self._emit(
                MessageDeliveryUpdated(
                    chat_jid=from_jid,
                    message_id=message_id,
                    delivery_state="failed",
                    detail=detail,
                )
            )
        if not unauthenticated_whatsapp_session:
            self._emit(XmppError(detail))

    @staticmethod
    def _is_read_marker_error(xml: ET.Element | None, *, tracked: bool = False) -> bool:
        if xml is None or (not tracked and xml.find(f"{{{CHAT_MARKERS_NS}}}displayed") is None):
            return False
        # A marker is a <message> stanza too, but is not a user message.
        # Restrict this to standalone markers; mixed payloads keep send errors.
        allowed = {
            f"{{{CHAT_MARKERS_NS}}}displayed",
            "{urn:xmpp:hints}store", "{urn:xmpp:hints}no-store",
            f"{{{STANZA_ID_NS}}}origin-id", f"{{{STANZA_ID_NS}}}stanza-id",
            "{jabber:client}error", "{jabber:component:accept}error", "error",
        }
        return all(child.tag in allowed for child in xml)

    def _prune_read_markers(self) -> None:
        pending = getattr(self, "_pending_read_markers", {})
        now = time.monotonic()
        for marker_id, (_chat, expires) in tuple(pending.items()):
            if expires <= now:
                pending.pop(marker_id, None)
        while len(pending) > 256:
            pending.pop(next(iter(pending)))

    def track_transient_message_retry(
        self,
        chat_jid: str,
        message_id: str,
        send: Callable[[], None],
    ) -> None:
        """Remember a user message briefly in case WhatsApp is still starting."""
        if not message_id:
            return

        self._clear_transient_message_retry(message_id)
        pending = _PendingTransientMessageRetry(chat_jid=chat_jid, send=send)
        self._pending_transient_message_retries[message_id] = pending
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        pending.cleanup_handle = loop.call_later(
            sum(LEGACY_SESSION_RETRY_DELAYS_SECONDS) + 20,
            self._clear_transient_message_retry,
            message_id,
        )

    def _retry_legacy_session_message(self, message_id: str, error_text: str) -> bool:
        if (
            not message_id
            or LEGACY_SESSION_NOT_READY_TEXT not in error_text.casefold()
        ):
            return False

        pending = self._pending_transient_message_retries.get(message_id)
        if pending is None:
            return False
        if pending.attempts >= len(LEGACY_SESSION_RETRY_DELAYS_SECONDS):
            self._clear_transient_message_retry(message_id)
            return False

        delay = LEGACY_SESSION_RETRY_DELAYS_SECONDS[pending.attempts]
        pending.attempts += 1
        self._emit(
            MessageDeliveryUpdated(
                chat_jid=pending.chat_jid,
                message_id=message_id,
                delivery_state="sent",
                detail=(
                    "WhatsApp local sigue iniciando; reintentando el mensaje "
                    f"en {int(delay)} segundos ({pending.attempts}/"
                    f"{len(LEGACY_SESSION_RETRY_DELAYS_SECONDS)})."
                ),
            )
        )
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._clear_transient_message_retry(message_id)
            return False
        loop.call_later(delay, self._send_transient_message_retry, message_id, pending)
        return True

    def _send_transient_message_retry(
        self,
        message_id: str,
        pending: _PendingTransientMessageRetry,
    ) -> None:
        if self._pending_transient_message_retries.get(message_id) is not pending:
            return
        if not self.is_connected():
            self._clear_transient_message_retry(message_id)
            return
        try:
            pending.send()
        except Exception as exc:
            self._clear_transient_message_retry(message_id)
            detail = f"No se pudo reintentar el mensaje: {exc}"
            self._emit(
                MessageDeliveryUpdated(
                    chat_jid=pending.chat_jid,
                    message_id=message_id,
                    delivery_state="failed",
                    detail=detail,
                )
            )
            self._emit(XmppError(detail))

    def _clear_transient_message_retry(self, message_id: str) -> None:
        pending = self._pending_transient_message_retries.pop(message_id, None)
        if pending is not None and pending.cleanup_handle is not None:
            pending.cleanup_handle.cancel()

    def _clear_transient_message_retries(self) -> None:
        for message_id in tuple(self._pending_transient_message_retries):
            self._clear_transient_message_retry(message_id)

    @staticmethod
    def _message_error_parts(xml: ET.Element | None) -> tuple[str, str]:
        if xml is None:
            return "", ""

        error = next(
            (child for child in xml if child.tag.rsplit("}", 1)[-1] == "error"),
            None,
        )
        if error is None:
            return "", ""

        condition = ""
        error_text = ""
        for child in error:
            local_name = child.tag.rsplit("}", 1)[-1]
            if local_name == "text":
                error_text = (child.text or "").strip()
            elif not condition:
                condition = local_name
        return condition, error_text

    def _on_message_displayed_synchronization(self, msg: object) -> None:
        self._emit_displayed_states_from_xml(msg.xml)

    async def _load_displayed_states(self) -> None:
        try:
            result = await self["xep_0490"].catch_up(timeout=15)
        except Exception:
            return

        self._emit_displayed_states_from_xml(result.xml)

    def _emit_synced_displayed_from_outgoing_stanza(self, stanza: object) -> None:
        marker_id = self._displayed_marker_id(stanza)
        if not marker_id:
            return

        try:
            chat_jid = str(stanza["to"].bare)
        except Exception:
            xml = getattr(stanza, "xml", None)
            chat_jid = xml.attrib.get("to", "").split("/", 1)[0] if xml is not None else ""
        if not chat_jid or chat_jid == self.boundjid.bare:
            return

        self._emit(ChatDisplayedSynced(chat_jid=chat_jid, message_id=marker_id))

    def _emit_synced_displayed_from_own_marker(self, msg: object) -> None:
        """Handle a displayed marker delivered without an XEP-0280 wrapper."""
        marker_id = self._displayed_marker_id(msg)
        if not marker_id:
            return

        try:
            sender_jid = str(msg["from"].bare)
            chat_jid = str(msg["to"].bare)
            own_jid = self.boundjid.bare
        except Exception:
            xml = getattr(msg, "xml", None)
            if xml is None:
                return
            sender_jid = xml.attrib.get("from", "").split("/", 1)[0]
            chat_jid = xml.attrib.get("to", "").split("/", 1)[0]
            own_jid = self.boundjid.bare

        if not own_jid or sender_jid != own_jid or not chat_jid or chat_jid == own_jid:
            return

        self._emit(ChatDisplayedSynced(chat_jid=chat_jid, message_id=marker_id))

    def _emit_displayed_states_from_xml(self, xml: ET.Element) -> None:
        for chat_jid, marker_id in self._displayed_states_from_xml(xml):
            self._emit(ChatDisplayedSynced(chat_jid=chat_jid, message_id=marker_id))

    def send_displayed_marker(self, to_jid: str, message_id: str, is_group: bool = False) -> None:
        if not to_jid or not message_id:
            return

        envelope_id = "can-read-" + uuid.uuid4().hex
        pending = getattr(self, "_pending_read_markers", None)
        if pending is None:
            pending = self._pending_read_markers = {}
        BridgeXmppClient._prune_read_markers(self)
        pending[envelope_id] = (to_jid.split("/", 1)[0], time.monotonic() + 120)
        try:
            marker = self.make_message(mto=to_jid, mtype="groupchat" if is_group else "chat")
            marker["id"] = envelope_id
            marker["displayed"]["id"] = message_id
            marker.send()
        except Exception:
            pending.pop(envelope_id, None)
            raise
        BridgeXmppClient._prune_read_markers(self)

    def _emit_delivery_update_from_marker(self, msg: object, delivery_state: str) -> None:
        message_id = self._delivery_marker_id(msg)
        if not message_id:
            return

        self._emit(
            MessageDeliveryUpdated(
                chat_jid=str(msg["from"].bare),
                message_id=message_id,
                delivery_state=delivery_state,
            )
        )

    @staticmethod
    def _delivery_marker_id(msg: object) -> str:
        for plugin_name in ("receipt", "displayed", "received", "acknowledged"):
            try:
                value = msg[plugin_name]
                if isinstance(value, str) and value:
                    return value
                marker_id = str(value["id"] or "")
                if marker_id:
                    return marker_id
            except Exception:
                pass

        xml = getattr(msg, "xml", None)
        if xml is None:
            return ""

        for node in xml.iter():
            if node.tag in {
                "{urn:xmpp:receipts}received",
                f"{{{CHAT_MARKERS_NS}}}received",
                f"{{{CHAT_MARKERS_NS}}}displayed",
                f"{{{CHAT_MARKERS_NS}}}acknowledged",
            }:
                return node.attrib.get("id", "")

        return ""

    @staticmethod
    def _displayed_marker_id(msg: object) -> str:
        try:
            value = msg["displayed"]
            if isinstance(value, str) and value:
                return value
            marker_id = str(value["id"] or "")
            if marker_id:
                return marker_id
        except Exception:
            pass

        xml = getattr(msg, "xml", None)
        if xml is None:
            return ""

        displayed = xml.find(f".//{{{CHAT_MARKERS_NS}}}displayed")
        return displayed.attrib.get("id", "") if displayed is not None else ""

    @staticmethod
    def _displayed_states_from_xml(xml: ET.Element) -> list[tuple[str, str]]:
        states: list[tuple[str, str]] = []
        for items in xml.iter():
            if items.tag.rsplit("}", 1)[-1] != "items":
                continue
            if items.attrib.get("node") != MDS_DISPLAYED_NS:
                continue
            for item in items:
                if item.tag.rsplit("}", 1)[-1] != "item":
                    continue
                chat_jid = item.attrib.get("id", "").strip().split("/", 1)[0]
                displayed = item.find(f"{{{MDS_DISPLAYED_NS}}}displayed")
                stanza_id = (
                    displayed.find(f"{{{STANZA_ID_NS}}}stanza-id")
                    if displayed is not None
                    else None
                )
                marker_id = stanza_id.attrib.get("id", "").strip() if stanza_id is not None else ""
                if chat_jid and marker_id:
                    states.append((chat_jid, marker_id))
        return states

    def _on_presence_debug(self, presence: object) -> None:
        try:
            from_jid = str(presence["from"].bare)
            full_from_jid = str(presence["from"])
            presence_type = str(presence["type"] or "available")
            show = str(presence["show"] or "")
            status = str(presence["status"] or "")
        except Exception as exc:
            self._debug_whatsapp(f"presence parse error: {exc}")
            return

        if self._is_probable_whatsapp_bridge_jid(from_jid):
            self._debug_whatsapp(
                "presence "
                f"from={from_jid} type={presence_type or 'available'} "
                f"show={show or '-'} status={self._safe_debug_text(status) or '-'}"
            )
            state = self._whatsapp_state_hint(status)
            if state != "unknown":
                self._emit_whatsapp_status(from_jid, state, status)
                return

        if self._jid_may_be_group_chat(from_jid):
            self._handle_group_membership_presence(
                from_jid,
                presence_type,
                getattr(presence, "xml", None),
            )
            self._emit_group_participant_from_presence(from_jid, full_from_jid, presence)
            return

        self._emit_contact_presence(from_jid, presence_type, show, status, presence)

    def _handle_group_membership_presence(
        self,
        group_jid: str,
        presence_type: str,
        xml: ET.Element | None,
    ) -> None:
        status_codes = self._muc_status_codes(xml)
        if 110 not in status_codes:
            return

        if presence_type in {"unavailable", "error"}:
            getattr(self, "_own_group_occupants", {}).pop(group_jid, None)
            self._joined_group_chat_jids.discard(group_jid)
            self._group_rejoin_scheduled.discard(group_jid)
            if not status_codes.intersection({301, 307, 321, 322}):
                self._schedule_group_rejoin(group_jid)
            return

        # Status 110 identifies *this account's* occupant, including a nickname
        # assigned by the bridge. Display names alone are not proof of authorship.
        if xml is not None:
            full_jid = xml.attrib.get("from", "")
            if (BridgeXmppClient._bare_jid(full_jid) == group_jid
                    and BridgeXmppClient._jid_resource(full_jid)):
                occupants = getattr(self, "_own_group_occupants", None)
                if occupants is None:
                    occupants = self._own_group_occupants = {}
                occupants[group_jid] = (
                    full_jid, BridgeXmppClient._occupant_id_from_xml(xml),
                )
        self._joined_group_chat_jids.add(group_jid)
        self._group_rejoin_scheduled.discard(group_jid)

    def _start_group_membership_watchdog(self, session_generation: int) -> None:
        self._stop_group_membership_watchdog()
        self._group_membership_watchdog_task = asyncio.create_task(
            self._watch_group_memberships(session_generation)
        )

    def _stop_group_membership_watchdog(self) -> None:
        task = self._group_membership_watchdog_task
        self._group_membership_watchdog_task = None
        if task is not None:
            task.cancel()

    async def _watch_group_memberships(self, session_generation: int) -> None:
        try:
            while (
                not self._disconnect_requested
                and session_generation == self._session_generation
            ):
                await asyncio.sleep(GROUP_MEMBERSHIP_REFRESH_SECONDS)
                if (
                    self._disconnect_requested
                    or session_generation != self._session_generation
                    or not self.is_connected()
                ):
                    continue

                for group_jid in sorted(self._group_chat_jids):
                    if (
                        self._disconnect_requested
                        or session_generation != self._session_generation
                        or not self.is_connected()
                    ):
                        return
                    await self._refresh_group_membership(group_jid, session_generation)
                    await asyncio.sleep(GROUP_MEMBERSHIP_REFRESH_BATCH_DELAY_SECONDS)
        except asyncio.CancelledError:
            raise

    async def _refresh_group_membership(
        self,
        group_jid: str,
        session_generation: int,
    ) -> None:
        if (
            group_jid not in self._group_chat_jids
            or group_jid not in self._joined_group_chat_jids
            or group_jid in self._group_membership_ping_unsupported_jids
            or self._disconnect_requested
            or session_generation != self._session_generation
            or not self.is_connected()
        ):
            return

        try:
            await self["xep_0199"].ping(
                getattr(self, "_own_group_occupants", {}).get(
                    group_jid, (f"{group_jid}/{self._muc_nick()}", ""),
                )[0],
                timeout=GROUP_MEMBERSHIP_PING_TIMEOUT_SECONDS,
            )
        except IqError as exc:
            condition = str(getattr(exc, "condition", "") or "")
            if condition == "service-unavailable":
                # A MUC may not route IQs to occupants. That is not proof that
                # we left the room, so disable this optional check for that room.
                self._group_membership_ping_unsupported_jids.add(group_jid)
                self._group_membership_ping_failures.pop(group_jid, None)
                self._debug_whatsapp(
                    f"group membership ping unsupported for {group_jid}; keeping live MUC"
                )
                return
            if condition in GROUP_MEMBERSHIP_ABSENT_CONDITIONS:
                self._group_membership_ping_failures.pop(group_jid, None)
                self._joined_group_chat_jids.discard(group_jid)
                self._schedule_group_rejoin(group_jid)
                return
            self._group_membership_ping_failures.pop(group_jid, None)
            self._debug_whatsapp(
                f"group membership ping error for {group_jid}: {_format_xmpp_error(exc)}"
            )
            return
        except IqTimeout:
            failures = self._group_membership_ping_failures.get(group_jid, 0) + 1
            self._group_membership_ping_failures[group_jid] = failures
            if failures < GROUP_MEMBERSHIP_PING_FAILURES_BEFORE_REJOIN:
                self._debug_whatsapp(
                    f"group membership ping timed out for {group_jid}; retrying once before rejoin"
                )
                return
            self._group_membership_ping_failures.pop(group_jid, None)
            self._joined_group_chat_jids.discard(group_jid)
            self._schedule_group_rejoin(group_jid)
            return
        except Exception as exc:
            self._debug_whatsapp(
                f"group membership ping failed for {group_jid}: {_format_xmpp_error(exc)}"
            )
            return

        self._group_membership_ping_failures.pop(group_jid, None)

    @staticmethod
    def _muc_status_codes(xml: ET.Element | None) -> set[int]:
        if xml is None:
            return set()

        status_codes: set[int] = set()
        for status in xml.findall(f".//{{{MUC_USER_NS}}}status"):
            try:
                status_codes.add(int(status.attrib.get("code", "")))
            except ValueError:
                continue
        return status_codes

    def _schedule_group_rejoin(self, group_jid: str, delay: float = 1.0) -> None:
        if (
            group_jid not in self._group_chat_jids
            or group_jid in self._group_rejoin_scheduled
            or self._disconnect_requested
        ):
            return

        loop = getattr(self, "loop", None)
        if loop is None or not loop.is_running():
            return

        session_generation = self._session_generation
        self._group_rejoin_scheduled.add(group_jid)

        def rejoin() -> None:
            if group_jid not in self._group_rejoin_scheduled:
                return
            self._group_rejoin_scheduled.discard(group_jid)
            if (
                self._disconnect_requested
                or session_generation != self._session_generation
                or group_jid not in self._group_chat_jids
                or not self.is_connected()
            ):
                return
            self._join_group_chat(group_jid)

        loop.call_later(delay, rejoin)

    def _emit_group_participant_from_presence(
        self,
        group_jid: str,
        full_from_jid: str,
        presence: object,
    ) -> None:
        enabled_groups = getattr(self, "_group_participant_cache_enabled", None)
        if enabled_groups is not None and group_jid not in enabled_groups:
            return
        participant_jid = self._muc_user_item_jid(getattr(presence, "xml", None))
        nick = unescape_jid_text(self._jid_resource(full_from_jid)).strip()
        if not participant_jid or not nick:
            return

        self._emit(
            GroupParticipantUpdated(
                GroupParticipant(group_jid=group_jid, jid=participant_jid, nick=nick)
            )
        )

    def _emit_contact_presence(
        self,
        from_jid: str,
        presence_type: str,
        show: str,
        status: str,
        presence: object,
    ) -> None:
        if (
            not from_jid
            or from_jid == str(self.boundjid.bare)
            or self._is_probable_whatsapp_bridge_jid(from_jid)
            or self._jid_may_be_group_chat(from_jid)
        ):
            return

        availability = self._presence_availability(presence_type, show)
        if not availability:
            return

        self._emit(
            ContactPresenceUpdated(
                chat_jid=from_jid,
                availability=availability,
                status=status,
                last_seen=self._idle_datetime_from_xml(getattr(presence, "xml", None)),
            )
        )

    @staticmethod
    def _presence_availability(presence_type: str, show: str) -> str:
        if presence_type == "unavailable":
            return "offline"
        if presence_type in {"error", "subscribe", "subscribed", "unsubscribe", "unsubscribed"}:
            return ""
        if show in {"away", "xa"}:
            return "away"
        if show == "dnd":
            return "busy"
        return "online"

    @classmethod
    def _idle_datetime_from_xml(cls, xml: ET.Element | None) -> datetime | None:
        if xml is None:
            return None

        for node in xml.iter():
            if node.tag == f"{{{IDLE_NS}}}idle":
                return cls._datetime_from_xmpp_value(node.attrib.get("since", ""))

        return None

    @staticmethod
    def _datetime_from_xmpp_value(value: str) -> datetime | None:
        if not value:
            return None
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None

    def _emit_chat_state_from_message(self, from_jid: str, message_type: str, msg: object) -> None:
        if message_type not in {"chat", "normal"} or not from_jid:
            return

        state, media = self._chat_state_from_xml(getattr(msg, "xml", None))
        if not state:
            return

        self._emit_chat_state_update(from_jid, state, media)

    def _on_chatstate(self, msg: object) -> None:
        try:
            from_jid = str(msg["from"].bare)
            state = str(msg["chat_state"] or "")
            _xml_state, media = self._chat_state_from_xml(getattr(msg, "xml", None))
        except Exception as exc:
            self._debug_whatsapp(f"chatstate parse error: {exc}")
            return

        self._emit_chat_state_update(from_jid, state, media)

    def _emit_chat_state_update(self, from_jid: str, state: str, media: str = "") -> None:
        if (
            not from_jid
            or not state
            or self._is_probable_whatsapp_bridge_jid(from_jid)
            or self._jid_may_be_group_chat(from_jid)
        ):
            return

        self._debug_whatsapp(f"chatstate from={from_jid} state={state} media={media or '-'}")
        self._emit(ChatStateUpdated(chat_jid=from_jid, state=state, media=media))

    @staticmethod
    def _chat_state_from_xml(xml: ET.Element | None) -> tuple[str, str]:
        if xml is None:
            return "", ""

        for node in xml.iter():
            namespace, _, local_name = (
                node.tag[1:].partition("}") if node.tag.startswith("{") else ("", "", node.tag)
            )
            if namespace == CHATSTATES_NS and local_name in {
                "active",
                "composing",
                "paused",
                "inactive",
                "gone",
            }:
                return local_name, node.attrib.get("media", "").strip().casefold()

        return "", ""

    def _build_roster_chats(self) -> list[Chat]:
        chats: list[Chat] = []
        for jid in sorted(self.client_roster.keys()):
            item = self.client_roster[jid]
            name = normalize_chat_name(jid, self._roster_item_name(item))
            chats.append(Chat(jid=jid, name=name))
        return chats

    async def _discover_group_chats(self, roster_chats: list[Chat]) -> None:
        group_chats: dict[str, Chat] = {}

        for group_chat in await self._bookmarked_group_chats():
            group_chats[group_chat.jid] = group_chat
        for chat in roster_chats:
            if not self._jid_may_be_group_chat(chat.jid):
                continue

            group_chats[chat.jid] = Chat(
                jid=chat.jid,
                name=normalize_chat_name(chat.jid, chat.name),
                is_group=True,
                notifications_muted=chat.notifications_muted,
                notification_settings_known=chat.notification_settings_known,
                group_member_count=chat.group_member_count,
                is_self_group=chat.is_self_group,
                unread_count=chat.unread_count,
                last_message_preview=chat.last_message_preview,
                last_message_at=chat.last_message_at,
            )

        if group_chats:
            chats = sorted(group_chats.values(), key=lambda chat: chat.name.casefold())
            self._monitor_discovered_group_chats(chats)

        component_domains = await self._group_service_candidates(roster_chats)
        enriched_group_chats: dict[str, Chat] = {}
        for chat in group_chats.values():
            group_chat = await self._group_chat_from_disco(chat.jid, fallback_name=chat.name)
            if group_chat is not None:
                enriched_group_chats[group_chat.jid] = group_chat

        for domain in component_domains:
            for item_jid, item_name in await self._disco_items(domain):
                if item_jid in group_chats:
                    continue

                if self._jid_is_hash_group_chat(item_jid):
                    enriched_group_chats[item_jid] = Chat(
                        jid=item_jid,
                        name=normalize_chat_name(item_jid, item_name),
                        is_group=True,
                    )
                    continue

                group_chat = await self._group_chat_from_disco(
                    item_jid,
                    fallback_name=item_name or item_jid,
                )
                if group_chat is not None:
                    enriched_group_chats[group_chat.jid] = group_chat

        for group_chat in await self._adhoc_group_chats(component_domains):
            enriched_group_chats[group_chat.jid] = group_chat

        if not group_chats and not enriched_group_chats:
            await self._request_group_reinvite(component_domains)
            return

        chats = sorted(enriched_group_chats.values(), key=lambda chat: chat.name.casefold())
        if not chats:
            return

        self._monitor_discovered_group_chats(chats)

    async def _discover_group_chats_with_retries(
        self, roster_chats: list[Chat], generation: int | None = None,
    ) -> None:
        # Early passes cover cached groups; the bridge's "sync ready" runs the
        # authoritative pass. A replaced XMPP session stops this task.
        if generation is None:
            generation = getattr(self, "_session_generation", None)
        for delay in (0, 5, 15, 45):
            if delay:
                await asyncio.sleep(delay)
            if generation is not None and generation != self._session_generation:
                return
            if getattr(self, "_whatsapp_sync_ready_seen", False) and delay:
                return
            await self._discover_group_chats(roster_chats)

    def _monitor_discovered_group_chats(self, chats: list[Chat]) -> None:
        chats = [chat for chat in chats if self._jid_may_be_group_chat(chat.jid)]
        if not chats:
            return

        new_group_jids = {chat.jid for chat in chats} - self._group_chat_jids
        self._group_chat_jids.update(chat.jid for chat in chats)
        self._emit(ChatsDiscovered(chats))
        for chat in chats:
            if chat.auto_join:
                self._join_group_chat(chat.jid)
        if new_group_jids:
            asyncio.create_task(self.load_recent_activity(new_group_jids))

    async def _group_service_candidates(self, roster_chats: list[Chat]) -> set[str]:
        candidates = self._component_domains_from_chats(roster_chats)
        if self.boundjid.domain:
            server_domain = str(self.boundjid.domain)
            candidates.add(server_domain)
        else:
            server_domain = ""

        if server_domain:
            for jid, _name in await self._disco_items(server_domain):
                if not self._jid_is_hash_group_chat(jid):
                    candidates.add(jid)

        for jid in list(candidates):
            for child_jid, _name in await self._disco_items(jid):
                if not self._jid_is_hash_group_chat(child_jid):
                    candidates.add(child_jid)

        return candidates

    async def _debug_whatsapp_bridge_state(self, roster_chats: list[Chat]) -> None:
        try:
            candidates = await self._group_service_candidates(roster_chats)
        except Exception as exc:
            self._debug_whatsapp(f"state discovery failed: {exc}")
            return

        probable = sorted(jid for jid in candidates if self._is_probable_whatsapp_bridge_jid(jid))
        self._debug_whatsapp(
            "component candidates "
            f"probable={probable or 'none'} total={sorted(candidates) or 'none'}"
        )

        for jid in probable:
            await self._debug_whatsapp_component(jid)

    def _configured_local_whatsapp_component(self) -> str:
        host = self.settings.host.strip().casefold()
        if host not in {"127.0.0.1", "::1", "localhost"}:
            return ""
        _local_part, separator, domain = self.settings.jid.strip().casefold().partition("@")
        if not separator or domain != "xmpp.whatsappcan.local":
            return ""
        return f"whatsapp.{domain}"

    def _configured_remote_whatsapp_component(self) -> str:
        _local_part, separator, domain = self.settings.jid.strip().casefold().partition("@")
        if not separator or not domain or domain == "xmpp.whatsappcan.local":
            return ""
        return f"whatsapp.{domain}"

    async def _probe_remote_whatsapp_state(
        self,
        component_jid: str,
        session_generation: int,
    ) -> None:
        # Probe the usual gateway directly: the roster and service discovery can
        # take much longer than opening locally cached chats.
        for delay in (0, 2, 5):
            if delay:
                await asyncio.sleep(delay)
            if session_generation != self._session_generation:
                return
            state = await self._debug_whatsapp_component_commands(component_jid)
            if state != "unknown":
                return
        self._emit_whatsapp_status(
            component_jid, "connection_error",
            "El puente no confirmó el estado. Consulta la conexión antes de vincular.",
        )

    async def _probe_local_whatsapp_state(
        self,
        component_jid: str,
        session_generation: int,
    ) -> None:
        self._debug_whatsapp(f"probing configured local component {component_jid}")
        retry_delays = (0, 1, 2, 4, 8)
        for attempt, delay in enumerate(retry_delays):
            if delay:
                await asyncio.sleep(delay)
            if session_generation != self._session_generation:
                return
            state = await self._debug_whatsapp_component_commands(
                component_jid,
                defer_unlinked_state=attempt < len(retry_delays) - 1,
            )
            if state not in {"unknown", "connecting"}:
                return
        self._emit_whatsapp_status(
            component_jid, "connection_error",
            "No se pudo confirmar WhatsApp. Puedes consultar el estado o reintentar.",
        )

    async def _debug_whatsapp_component(self, jid: str) -> None:
        try:
            info = await self["xep_0030"].get_info(jid=jid, timeout=10)
        except Exception as exc:
            self._debug_whatsapp(f"component {jid} disco_info error: {_format_xmpp_error(exc)}")
        else:
            identities = [
                "category="
                f"{identity.attrib.get('category', '')},type={identity.attrib.get('type', '')},"
                f"name={self._safe_debug_text(identity.attrib.get('name', ''))}"
                for identity in info.xml.findall(f".//{{{DISCO_INFO_NS}}}identity")
            ]
            features = sorted(
                feature.attrib.get("var", "")
                for feature in info.xml.findall(f".//{{{DISCO_INFO_NS}}}feature")
                if feature.attrib.get("var", "")
            )
            self._debug_whatsapp(
                f"component {jid} identities={identities or 'none'} "
                f"features={features or 'none'}"
            )

        await self._debug_whatsapp_component_commands(jid)

    async def _debug_whatsapp_component_commands(
        self,
        jid: str,
        *,
        defer_unlinked_state: bool = False,
    ) -> str:
        linking = getattr(self, "_linking", None)
        if linking is not None:
            try:
                supported = await linking.available(jid)
            except Exception:
                return "unknown"
        else:
            supported = False
        if supported:
            try:
                return await linking.probe(jid)
            except Exception:
                self._emit_whatsapp_status(
                    jid, "connection_error", "No se pudo consultar WhatsApp."
                )
                return "connection_error"
        commands = await self._adhoc_commands(jid)
        self._debug_whatsapp_commands(jid, commands)
        state = self._whatsapp_command_state(commands)
        current_state = self._last_whatsapp_status_by_component.get(
            jid.split("/", 1)[0], ""
        ).partition("\n")[0]
        if current_state == "needs_qr" and state in {"needs_pairing", "needs_relogin"}:
            return current_state
        if current_state in {"connected", "paired"} and state == "needs_pairing":
            return current_state
        if defer_unlinked_state and state in {"needs_pairing", "needs_relogin"}:
            if current_state == "connecting":
                return current_state
            self._emit_whatsapp_status(
                jid,
                "connecting",
                "Esperando el estado real de la sesion de WhatsApp.",
            )
            return "connecting"
        if state != "unknown":
            self._emit_whatsapp_status(jid, state)
        return state

    @staticmethod
    def _component_domains_from_chats(chats: list[Chat]) -> set[str]:
        domains: set[str] = set()
        for chat in chats:
            bare_jid = chat.jid.split("/", 1)[0]
            if "@" not in bare_jid:
                if bare_jid:
                    domains.add(bare_jid)
                continue
            local_part, domain = bare_jid.split("@", 1)
            if local_part and domain:
                domains.add(domain)
        return domains

    @staticmethod
    def _jid_may_be_group_chat(jid: str) -> bool:
        bare_jid = jid.split("/", 1)[0]
        if "@" not in bare_jid:
            return False

        local_part = bare_jid.split("@", 1)[0]
        return bool(local_part and not local_part.startswith("+"))

    @staticmethod
    def _jid_is_hash_group_chat(jid: str) -> bool:
        bare_jid = jid.split("/", 1)[0]
        if "@" not in bare_jid:
            return False

        return bare_jid.split("@", 1)[0].startswith("#")

    async def _group_chat_from_disco(
        self,
        jid: str,
        fallback_name: str = "",
    ) -> Chat | None:
        try:
            info = await self["xep_0030"].get_info(jid=jid, timeout=10)
        except Exception:
            return None

        features = {
            feature.attrib.get("var", "")
            for feature in info.xml.findall(f".//{{{DISCO_INFO_NS}}}feature")
        }
        identities = info.xml.findall(f".//{{{DISCO_INFO_NS}}}identity")
        is_group = MUC_NS in features or any(
            identity.attrib.get("category") == "conference" for identity in identities
        )
        if not is_group:
            return None

        name = fallback_name or jid
        for identity in identities:
            identity_name = identity.attrib.get("name", "").strip()
            if identity_name:
                name = identity_name
                break

        room_items = await self._disco_items(jid)
        member_count = len(room_items)
        return Chat(
            jid=jid,
            name=normalize_chat_name(jid, name),
            is_group=True,
            group_member_count=member_count,
            is_self_group=member_count == 1,
        )

    async def _disco_items(self, jid: str) -> list[tuple[str, str]]:
        try:
            items = await self["xep_0030"].get_items(jid=jid, timeout=30)
        except Exception:
            return []

        discovered: list[tuple[str, str]] = []
        for item in items.xml.findall(f".//{{{DISCO_ITEMS_NS}}}item"):
            item_jid = item.attrib.get("jid", "").strip()
            if item_jid:
                discovered.append((item_jid, item.attrib.get("name", "").strip()))
        return discovered

    async def _bookmarked_group_chats(self) -> list[Chat]:
        group_chats: dict[str, Chat] = {}
        for jid in (self.boundjid.bare, None):
            try:
                items = await self["xep_0060"].get_items(
                    jid,
                    BOOKMARKS_NS,
                    timeout=10,
                )
            except Exception:
                continue

            for chat in self._group_chats_from_bookmark_xml(items.xml):
                group_chats[chat.jid] = chat

        for chat in await self._xep_0048_bookmarked_group_chats("xep_0049"):
            group_chats.setdefault(chat.jid, chat)
        for chat in await self._xep_0048_bookmarked_group_chats("xep_0223"):
            group_chats.setdefault(chat.jid, chat)
        for chat in await self._legacy_pubsub_bookmarked_group_chats():
            group_chats.setdefault(chat.jid, chat)
        for chat in await self._private_xml_bookmarked_group_chats():
            group_chats.setdefault(chat.jid, chat)

        return list(group_chats.values())

    async def _xep_0048_bookmarked_group_chats(self, method: str) -> list[Chat]:
        try:
            result = await self["xep_0048"].get_bookmarks(method=method, timeout=10)
        except Exception:
            return []

        try:
            if method == "xep_0223":
                bookmarks = result["pubsub"]["items"]["item"]["bookmarks"]
            else:
                bookmarks = result["private"]["bookmarks"]
            conferences = bookmarks["conferences"]
        except Exception:
            return self._group_chats_from_legacy_bookmark_xml(result.xml)

        chats: list[Chat] = []
        for conference in conferences:
            jid = str(conference["jid"] or "").strip()
            if not jid:
                continue

            name = str(conference["name"] or "").strip() or jid
            chats.append(
                Chat(
                    jid=jid,
                    name=normalize_chat_name(jid, name),
                    is_group=True,
                )
            )
        return chats

    async def _legacy_pubsub_bookmarked_group_chats(self) -> list[Chat]:
        for jid in (self.boundjid.bare, None):
            try:
                items = await self["xep_0060"].get_items(
                    jid,
                    LEGACY_BOOKMARKS_NS,
                    timeout=10,
                )
            except Exception:
                continue

            chats = self._group_chats_from_legacy_bookmark_xml(items.xml)
            if chats:
                return chats

        return []

    async def _private_xml_bookmarked_group_chats(self) -> list[Chat]:
        try:
            iq = self.make_iq_get()
            query = ET.SubElement(iq.xml, f"{{{PRIVATE_XML_NS}}}query")
            ET.SubElement(query, f"{{{LEGACY_BOOKMARKS_NS}}}storage")
            result = await iq.send(timeout=10)
        except Exception:
            return []

        return self._group_chats_from_legacy_bookmark_xml(result.xml)

    async def _adhoc_group_chats(self, component_domains: set[str]) -> list[Chat]:
        group_chats: dict[str, Chat] = {}
        for domain in component_domains:
            commands = await self._adhoc_commands(domain)
            group_nodes = {
                node
                for node, name in commands
                if node == SLIDGE_GROUPS_COMMAND or self._is_groups_command(node, name)
            }
            group_nodes.add(SLIDGE_GROUPS_COMMAND)
            for node in group_nodes:
                try:
                    result = await self["xep_0050"].send_command(
                        domain,
                        node,
                        timeout=15,
                    )
                except Exception:
                    continue

                for chat in self._group_chats_from_command_xml(result.xml):
                    group_chats[chat.jid] = chat
        return list(group_chats.values())

    async def _adhoc_commands(self, jid: str) -> list[tuple[str, str]]:
        try:
            commands = await self["xep_0050"].get_commands(jid, timeout=10)
        except Exception as exc:
            if self._is_probable_whatsapp_bridge_jid(jid):
                self._debug_whatsapp(
                    f"commands {jid}: unknown; query error: {_format_xmpp_error(exc)}"
                )
            return []

        discovered: list[tuple[str, str]] = []
        for item in commands.xml.findall(f".//{{{DISCO_ITEMS_NS}}}item"):
            node = item.attrib.get("node", "").strip()
            name = item.attrib.get("name", "").strip()
            if node:
                discovered.append((node, name))
        return discovered

    def _on_whatsapp_linking_hint(self, msg: object) -> None:
        try:
            if msg["type"] == "error":
                return
            bare_jid = str(msg["from"].bare)
        except Exception:
            return
        self._handle_whatsapp_linking_hint(msg, bare_jid)

    def _handle_whatsapp_linking_hint(self, msg: object, bare_jid: str) -> bool:
        xml = getattr(msg, "xml", None)
        if xml is None or xml.find(f"{{{LINKING_NS}}}state") is None:
            return False
        linking = getattr(self, "_linking", None)
        # Only a bare component JID that advertised the contract may wake polling;
        # the hint itself is never trusted as state and never reaches chats.
        if linking is not None and "@" not in bare_jid and linking.supported.get(bare_jid):
            linking.wake(bare_jid)
        return True

    async def request_whatsapp_link_status(self, component_jid: str) -> None:
        linking = getattr(self, "_linking", None)
        try:
            if linking is not None and await linking.available(component_jid):
                await linking.probe(component_jid)
                return
        except Exception as exc:
            self._emit(XmppError(_linking_failure_text("consultar el estado", exc)))
            return
        await self._debug_whatsapp_component_commands(component_jid)

    async def request_whatsapp_sync(self, component_jid: str) -> None:
        linking = getattr(self, "_linking", None)
        try:
            if linking is not None and await linking.available(component_jid):
                await linking.sync(component_jid)
                return
        except Exception as exc:
            self._emit(XmppError(_linking_failure_text("reintentar la sincronización", exc)))
            return
        self._emit(XmppError("Este puente no permite reintentar la sincronización."))

    async def request_whatsapp_relogin(
        self,
        component_jid: str,
        *,
        allow_recovery: bool = True,
        cancel_existing: bool = True,
    ) -> None:
        linking = getattr(self, "_linking", None)
        try:
            if linking is not None and await linking.available(component_jid):
                await linking.start(component_jid)
                return
        except Exception as exc:
            self._emit(XmppError(_linking_failure_text("iniciar la vinculación", exc)))
            return
        if cancel_existing:
            if component_jid in self._whatsapp_link_sessions:
                if not await self.cancel_whatsapp_linking(component_jid, silent=True):
                    self._emit(XmppError(
                    "No se confirmó la cancelación. No se inició otro intento."
                ))
                    return
        try:
            command = await self["xep_0050"].send_command(
                component_jid,
                SLIDGE_RELOGIN_COMMAND,
                timeout=15,
            )
            command_status = str(command["command"]["status"] or "")
            command_text = self._command_result_text(command.xml)
            if command_status == "executing":
                self._remember_whatsapp_link_session(
                    component_jid,
                    SLIDGE_RELOGIN_COMMAND,
                    str(command["command"]["sessionid"] or ""),
                    "qr",
                )
                self._emit_whatsapp_status(
                    component_jid,
                    "needs_qr",
                    command_text or "Se solicito un nuevo QR de vinculacion.",
                )
                return

            if self._means_already_connected(command_text):
                self._emit_whatsapp_status(component_jid, "connected", command_text)
                return
        except IqTimeout:
            self._emit_whatsapp_status(
                component_jid,
                "needs_qr",
                (
                    "El servidor todavia no confirma la solicitud. "
                    "Espera a que aparezca el QR o a que termine el tiempo disponible."
                ),
            )
            return
        except Exception as exc:
            error_text = _format_xmpp_error(exc)
            if "already logging in" in error_text.casefold():
                self._emit_whatsapp_status(
                    component_jid,
                    "needs_qr",
                    (
                        "Ya hay una vinculacion por QR en curso. "
                        "Espera a que aparezca o a que expire antes de generar otra."
                    ),
                )
                return
            if self._means_pairing_command_forbidden(error_text):
                if self._means_already_connected(error_text):
                    self._emit_whatsapp_status(component_jid, "connected", error_text)
                    return
                self._emit_whatsapp_status(
                    component_jid,
                    "needs_pairing",
                    (
                        "Slidge rechazo el comando de vinculacion aunque no hay confirmacion "
                        "de conexion. Espera a que finalice la solicitud anterior y reintenta."
                    ),
                )
                return

            self._emit(
                XmppError(f"No se pudo iniciar la revinculacion por QR: {error_text}")
            )
            return

        self._emit_whatsapp_status(
            component_jid,
            "needs_qr",
            command_text or "Se solicito un nuevo QR de vinculacion.",
        )

    async def request_whatsapp_registration(self, component_jid: str) -> None:
        session_id = ""
        try:
            command = await self["xep_0050"].send_command(
                component_jid,
                SLIDGE_REGISTER_COMMAND,
                timeout=15,
            )
            for _step in range(4):
                command_status = str(command["command"]["status"] or "")
                session_id = str(command["command"]["sessionid"] or session_id)
                form = command.xml.find(f".//{{{DATA_FORMS_NS}}}x")
                if command_status != "executing" or form is None:
                    break

                command = await self["xep_0050"].send_command(
                    component_jid,
                    SLIDGE_REGISTER_COMMAND,
                    action="next",
                    payload=self._form_reply_with_defaults(form),
                    sessionid=session_id or None,
                    timeout=15,
                )

            command_status = str(command["command"]["status"] or "")
            command_text = self._command_result_text(command.xml)
            if command_status == "canceled":
                self._emit_whatsapp_status(
                    component_jid,
                    "needs_registration",
                    command_text or "Slidge cancelo el registro de WhatsApp.",
                )
                return
            if command_status == "executing":
                raise RuntimeError(
                    "Slidge solicito datos de registro que el cliente no puede completar."
                )
        except IqTimeout:
            if await BridgeXmppClient._probe_linking_after_registration(self, component_jid):
                return
            self._emit_whatsapp_status(
                component_jid,
                "needs_qr",
                (
                    "Slidge esta terminando el registro. "
                    "Espera a que aparezca el QR o a que termine el tiempo disponible."
                ),
            )
            return
        except Exception as exc:
            error_text = _format_xmpp_error(exc)
            if self._means_already_registered(error_text):
                await self.request_whatsapp_relogin(component_jid)
                return
            self._emit(
                XmppError(f"No se pudo registrar la cuenta en WhatsApp: {error_text}")
            )
            return

        if await BridgeXmppClient._probe_linking_after_registration(self, component_jid):
            return
        self._emit_whatsapp_status(
            component_jid,
            "needs_qr",
            command_text or "Registro completado. Esperando el QR de WhatsApp.",
        )

    async def _probe_linking_after_registration(self, component_jid: str) -> bool:
        """Legacy status text is ignored on contract bridges; ask the snapshot."""
        linking = getattr(self, "_linking", None)
        if linking is None or not linking.supported.get(component_jid.split("/", 1)[0]):
            return False
        try:
            await linking.probe(component_jid)
        except Exception as exc:
            self._emit(XmppError(_linking_failure_text("consultar el registro", exc)))
        return True

    def _remember_whatsapp_link_session(
        self,
        component_jid: str,
        command_node: str,
        session_id: str,
        mode: str,
    ) -> None:
        if not session_id:
            return

        self._whatsapp_link_sessions[component_jid] = (command_node, session_id)
        self._emit(
            WhatsAppLinkSessionStarted(
                component_jid=component_jid,
                command_node=command_node,
                session_id=session_id,
                mode=mode,
            )
        )

    def _clear_whatsapp_link_session(
        self,
        component_jid: str,
        command_node: str = "",
        session_id: str = "",
        *,
        canceled: bool = False,
        detail: str = "",
    ) -> None:
        existing = self._whatsapp_link_sessions.get(component_jid)
        if existing is not None and (
            (not command_node or existing[0] == command_node)
            and (not session_id or existing[1] == session_id)
        ):
            self._whatsapp_link_sessions.pop(component_jid, None)

        self._emit(
            WhatsAppLinkSessionEnded(
                component_jid=component_jid,
                command_node=command_node,
                session_id=session_id,
                canceled=canceled,
                detail=detail,
            )
        )

    async def cancel_whatsapp_linking(self, component_jid: str, *, silent: bool = False) -> bool:
        linking = getattr(self, "_linking", None)
        try:
            if linking is not None and await linking.available(component_jid):
                bare = component_jid.split("/", 1)[0]
                current = linking.states.get(bare)
                confirmed = await linking.cancel(component_jid)
                if not silent:
                    current = linking.states.get(bare) or current
                    self._emit(WhatsAppLinkCancelResult(
                        component_jid=bare,
                        confirmed=confirmed,
                        nothing_to_cancel=not confirmed
                        and (current is None or not current.attempt),
                    ))
                return confirmed
        except Exception as exc:
            if not silent:
                self._emit(XmppError(_linking_failure_text("cancelar", exc)))
                self._emit(WhatsAppLinkCancelResult(
                    component_jid=component_jid.split("/", 1)[0], confirmed=False,
                ))
            return False
        session = self._whatsapp_link_sessions.get(component_jid)
        if session is None:
            if not silent:
                self._emit_whatsapp_status(
                    component_jid,
                    self._last_whatsapp_status_by_component.get(component_jid, "needs_pairing"),
                    "No hay una vinculacion en curso para cancelar.",
                )
            return False

        command_node, session_id = session
        try:
            await self["xep_0050"].send_command(
                component_jid,
                command_node,
                action="cancel",
                sessionid=session_id,
                timeout=10,
            )
        except Exception as exc:
            error_text = _format_xmpp_error(exc)
            self._debug_whatsapp(
                f"cancel linking failed for {component_jid}: {error_text}"
            )
            if not silent:
                self._emit(XmppError(f"No se pudo cancelar la vinculacion: {error_text}"))
            return False

        self._clear_whatsapp_link_session(
            component_jid,
            command_node,
            session_id,
            canceled=True,
            detail="Vinculacion cancelada.",
        )
        if not silent:
            self._emit_whatsapp_status(component_jid, "needs_pairing", "Vinculacion cancelada.")
        return True

    async def _request_whatsapp_logout(self, component_jid: str) -> bool:
        try:
            await self["xep_0050"].send_command(component_jid, "wa_logout", timeout=15)
        except Exception as exc:
            self._debug_whatsapp(
                f"logout recovery failed for {component_jid}: {_format_xmpp_error(exc)}"
            )
            return False

        self._emit_whatsapp_status(
            component_jid,
            "logged_out",
            "Se limpio una sesion de WhatsApp incompleta.",
        )
        return True

    async def request_whatsapp_pair_code(
        self,
        component_jid: str,
        phone: str,
        *,
        allow_recovery: bool = True,
    ) -> None:
        linking = getattr(self, "_linking", None)
        try:
            if linking is not None and await linking.available(component_jid):
                await linking.phone(component_jid, phone.strip())
                return
        except Exception as exc:
            self._emit(XmppError(
                _linking_failure_text("pedir el código de vinculación", exc)
            ))
            return
        existing_session = self._whatsapp_link_sessions.get(component_jid)
        if existing_session is not None and existing_session[0] == SLIDGE_PAIR_PHONE_COMMAND:
            await self.cancel_whatsapp_linking(component_jid, silent=True)
        phone = phone.strip()
        if not phone:
            self._emit(XmppError("Escribe el telefono de WhatsApp en formato internacional."))
            return

        try:
            command = await self["xep_0050"].send_command(
                component_jid,
                SLIDGE_PAIR_PHONE_COMMAND,
                timeout=15,
            )
            session_id = str(command["command"]["sessionid"] or "")
            self._remember_whatsapp_link_session(
                component_jid,
                SLIDGE_PAIR_PHONE_COMMAND,
                session_id,
                "code",
            )
            form = command.xml.find(f".//{{{DATA_FORMS_NS}}}x")
            if form is None:
                raise RuntimeError("El comando no devolvio formulario para telefono.")

            form_stanza = self._form_reply_with_values(form, {"phone": phone})
            result = await self["xep_0050"].send_command(
                component_jid,
                SLIDGE_PAIR_PHONE_COMMAND,
                action="complete",
                payload=form_stanza,
                sessionid=session_id or None,
                timeout=20,
            )
            self._clear_whatsapp_link_session(
                component_jid,
                SLIDGE_PAIR_PHONE_COMMAND,
                session_id,
            )
        except Exception as exc:
            error_text = _format_xmpp_error(exc)
            if allow_recovery and self._means_websocket_not_connected(error_text):
                await self.cancel_whatsapp_linking(component_jid, silent=True)
                await self.request_whatsapp_relogin(
                    component_jid,
                    allow_recovery=False,
                    cancel_existing=False,
                )
                # Do not guess native readiness with a fixed sleep. The new QR signal
                # resumes the UI-owned phone bootstrap on legacy bridges.
                self._emit(XmppError(
                    "El puente perdió la preparación del código. Espera el QR nuevo y reintenta."
                ))
                return
            if self._means_pairing_command_forbidden(error_text):
                if self._means_already_connected(error_text):
                    self._emit_whatsapp_status(component_jid, "connected", error_text)
                    return
                self._emit_whatsapp_status(
                    component_jid,
                    "needs_pairing",
                    (
                        "Slidge rechazo el comando de codigo aunque no hay confirmacion "
                        "de conexion. Espera unos segundos y reintenta."
                    ),
                )
                return

            self._emit(
                XmppError(
                    f"No se pudo obtener el codigo de vinculacion: {error_text}"
                )
            )
            return

        text = self._command_result_text(result.xml)
        code = self._pairing_code_from_text(text)
        if not code:
            self._emit(
                XmppError(
                    "Slidge respondio, pero no pude detectar el codigo de vinculacion."
                )
            )
            if text:
                self._emit_whatsapp_status(component_jid, "needs_pair_code", text)
            return

        self._emit(WhatsAppPairingCodeReceived(component_jid=component_jid, code=code))
        self._emit_whatsapp_status(component_jid, "needs_pair_code", text)

    @staticmethod
    def _form_reply_with_values(
        form_xml: ET.Element,
        values: dict[str, str | list[str]],
    ) -> object:
        from slixmpp.plugins.xep_0004.stanza import Form

        form = Form(xml=ET.fromstring(ET.tostring(form_xml, encoding="unicode")))
        form.reply()
        form["values"] = values
        return form

    @classmethod
    def _form_reply_with_defaults(cls, form_xml: ET.Element) -> object:
        values: dict[str, str | list[str]] = {}
        for field in form_xml.findall(f"{{{DATA_FORMS_NS}}}field"):
            variable = field.attrib.get("var", "").strip()
            if not variable:
                continue
            if variable == "sync_avatar":
                # CAN has no own XMPP avatar; propagating an empty one can delete
                # the WhatsApp profile picture on older bridges.
                values[variable] = "false"
                continue
            defaults = [
                value.text or ""
                for value in field.findall(f"{{{DATA_FORMS_NS}}}value")
            ]
            if field.attrib.get("type", "").endswith("-multi"):
                values[variable] = defaults
            else:
                values[variable] = defaults[0] if defaults else ""
        return cls._form_reply_with_values(form_xml, values)

    @staticmethod
    def _command_result_text(xml: ET.Element) -> str:
        texts: list[str] = []
        for element in xml.iter():
            if element.text and element.text.strip():
                texts.append(element.text.strip())
        return " ".join(texts)

    @staticmethod
    def _pairing_code_from_text(text: str) -> str:
        normalized = text.upper()
        match = re.search(
            r"\b(?:CODE|CODIGO)\b[^A-Z0-9]{0,80}([A-Z0-9]{4}[-\s]?[A-Z0-9]{4})\b",
            normalized,
        )
        if match is None:
            matches = re.findall(r"\b([A-Z0-9]{4}[-\s][A-Z0-9]{4})\b", normalized)
            match = re.match(r"(.+)", matches[-1]) if matches else None
        return match.group(1).replace(" ", "-") if match else ""

    @staticmethod
    def _means_pairing_command_forbidden(error_text: str) -> bool:
        normalized = error_text.casefold()
        return (
            "only available for users that are not logged" in normalized
            or "already logged" in normalized
            or "already connected" in normalized
            or "refusing to pair for connected session" in normalized
        )

    @staticmethod
    def _means_websocket_not_connected(error_text: str) -> bool:
        normalized = error_text.casefold()
        return (
            "websocket not connected" in normalized
            or "websocket is not connected" in normalized
        )

    @staticmethod
    def _means_already_registered(error_text: str) -> bool:
        normalized = error_text.casefold()
        return (
            "only available for non-users" in normalized
            or "already registered" in normalized
            or "unregister first" in normalized
        )

    @staticmethod
    def _means_already_connected(error_text: str) -> bool:
        normalized = error_text.casefold()
        return (
            "already logged" in normalized
            or "already connected" in normalized
            or "refusing to pair for connected session" in normalized
        )

    def _debug_whatsapp_commands(self, jid: str, commands: list[tuple[str, str]]) -> None:
        if not commands:
            self._debug_whatsapp(f"commands {jid}: none")
            return

        rendered = [
            f"{node} ({self._safe_debug_text(name) or 'no name'})" for node, name in commands
        ]
        state_hints: list[str] = []
        for node, name in commands:
            normalized = f"{node} {name}".casefold()
            if self._is_register_command(node, name):
                state_hints.append("register_available")
            if node == SLIDGE_PAIR_PHONE_COMMAND or "pair-phone" in normalized:
                state_hints.append("pair_phone_available")
            if "re-login" in normalized or "relogin" in normalized:
                state_hints.append("relogin_available")
            if "logout" in normalized:
                state_hints.append("logged_in_command_seen")

        self._debug_whatsapp(
            f"commands {jid}: {rendered}; state={self._whatsapp_command_state(commands)} "
            f"hints={sorted(set(state_hints)) or 'none'}"
        )

    def _debug_whatsapp_admin_message(self, from_jid: str, body: str) -> None:
        if not body:
            return
        if not self._is_probable_whatsapp_bridge_jid(from_jid):
            return

        self._debug_whatsapp(
            f"admin message state={self._whatsapp_state_hint(body)}"
        )
        state = self._whatsapp_state_hint(body)
        if state != "unknown":
            self._emit_whatsapp_status(from_jid, state, body)

    @classmethod
    def _is_whatsapp_component_admin_message(cls, from_jid: str, body: str) -> bool:
        bare_jid = from_jid.split("/", 1)[0]
        return cls._is_probable_whatsapp_bridge_jid(bare_jid) and cls._is_whatsapp_state_text(body)

    @staticmethod
    def _debug_whatsapp(message: str) -> None:
        LOGGER.debug("%s %s", WHATSAPP_DEBUG_PREFIX, message)

    def _emit_whatsapp_status(self, component_jid: str, status: str, detail: str = "") -> None:
        component_jid = component_jid.split("/", 1)[0]
        linking = getattr(self, "_linking", None)
        if linking is not None and linking.supported.get(component_jid):
            return  # Only the account-scoped snapshot may change authoritative state.
        key = status if status == "connecting" else f"{status}\n{detail}"
        if self._last_whatsapp_status_by_component.get(component_jid) == key:
            return

        self._last_whatsapp_status_by_component[component_jid] = key
        self._emit(
            WhatsAppBridgeStatus(
                status=status,
                component_jid=component_jid,
                detail=self._safe_debug_text(detail, limit=500),
            )
        )
        if status == "connected":
            self._whatsapp_session_ready = True
            self._start_initial_remote_sync_if_ready()
        elif status in {
            "paired",
            "connecting",
            "connection_error",
            "logged_out",
            "needs_pairing",
            "needs_pair_code",
            "needs_qr",
            "needs_registration",
            "needs_relogin",
        }:
            self._whatsapp_session_ready = False

    def _is_whatsapp_qr_image(
        self,
        from_jid: str,
        body: str,
        media_url: str,
        media_kind: str,
    ) -> bool:
        if media_kind != "image" or not media_url:
            return False
        if not self._is_probable_whatsapp_bridge_jid(from_jid):
            return False
        if "qr" in body.casefold():
            return True

        status = self._last_whatsapp_status_by_component.get(from_jid.split("/", 1)[0], "")
        if (
            BridgeXmppClient._is_slidge_attachment_image_url(media_url)
            and not status.startswith("connected")
        ):
            return True

        return any(
            status.startswith(candidate)
            for candidate in (
                "needs_qr",
                "needs_pairing",
                "needs_pair_code",
                "needs_relogin",
                "logged_out",
            )
        )

    @staticmethod
    def _is_slidge_attachment_image_url(url: str) -> bool:
        if not url:
            return False
        parsed = urlparse(url)
        path = parsed.path.casefold()
        return "/slidge-attachments/" in path and path.endswith(IMAGE_EXTENSIONS)

    @classmethod
    def _whatsapp_qr_image_data_from_xml(
        cls,
        from_jid: str,
        body: str,
        xml: ET.Element,
    ) -> tuple[bytes, str, str] | None:
        if not cls._is_probable_whatsapp_bridge_jid(from_jid):
            return None
        if not cls._message_may_carry_whatsapp_qr(body, xml):
            return None

        embedded = cls._embedded_image_data_from_xml(xml)
        if embedded is None:
            return None

        image_data, mime = embedded
        return image_data, mime, cls._qr_filename_from_mime(mime)

    @classmethod
    def _embedded_image_data_from_xml(cls, xml: ET.Element) -> tuple[bytes, str] | None:
        for node in xml.iter():
            for attribute in ("src", "uri", "url", "href"):
                value = node.attrib.get(attribute, "").strip()
                if not value.startswith("data:image/"):
                    continue
                decoded = cls._image_data_from_data_uri(value)
                if decoded is not None:
                    return decoded

            if not cls._is_bob_data_node(node):
                continue

            mime = cls._node_mime(node)
            if not cls._is_raster_image_mime(mime):
                continue

            encoded = (node.text or "").strip()
            decoded = cls._decode_base64_image(encoded)
            if decoded is not None:
                return decoded, mime

        return None

    @staticmethod
    def _is_bob_data_node(node: ET.Element) -> bool:
        namespace = ""
        if node.tag.startswith("{"):
            namespace = node.tag.split("}", 1)[0][1:]
        return namespace == BOB_NS and node.tag.rsplit("}", 1)[-1] == "data"

    @staticmethod
    def _node_mime(node: ET.Element) -> str:
        for attribute in ("type", "media-type", "mime-type", "content-type"):
            value = node.attrib.get(attribute, "").strip()
            if value:
                return value
        return ""

    @classmethod
    def _image_data_from_data_uri(cls, value: str) -> tuple[bytes, str] | None:
        header, separator, payload = value.partition(",")
        if not separator:
            return None
        mime = header.removeprefix("data:").split(";", 1)[0]
        if not cls._is_raster_image_mime(mime):
            return None
        decoded = cls._decode_base64_image(payload.strip())
        if decoded is None:
            return None
        return decoded, mime

    @staticmethod
    def _is_raster_image_mime(mime: str) -> bool:
        return mime.split(";", 1)[0].strip().casefold() in {
            "image/avif",
            "image/bmp",
            "image/gif",
            "image/heic",
            "image/jpeg",
            "image/jpg",
            "image/png",
            "image/webp",
        }

    @staticmethod
    def _decode_base64_image(value: str) -> bytes | None:
        if not value:
            return None
        try:
            return base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError):
            return None

    @staticmethod
    def _qr_filename_from_mime(mime: str) -> str:
        extension = {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/webp": ".webp",
        }.get(mime.casefold(), ".png")
        return f"qr-whatsapp{extension}"

    @classmethod
    def _message_may_carry_whatsapp_qr(cls, body: str, xml: ET.Element) -> bool:
        normalized = body.casefold()
        if "qr" in normalized or "scan" in normalized or "vincul" in normalized:
            return True
        for node in xml.iter():
            if cls._is_bob_data_node(node) and cls._is_raster_image_mime(cls._node_mime(node)):
                return True
            for attribute in ("src", "uri", "url", "href"):
                image_data = cls._image_data_from_data_uri(node.attrib.get(attribute, "").strip())
                if image_data is not None:
                    return True
        return False

    @classmethod
    def _is_whatsapp_qr_candidate_message(
        cls,
        from_jid: str,
        body: str,
        xml: ET.Element,
        media_url: str,
        media_kind: str,
    ) -> bool:
        if not cls._is_probable_whatsapp_bridge_jid(from_jid):
            return False
        if media_kind == "image" or media_url:
            return True
        return cls._message_may_carry_whatsapp_qr(body, xml)

    @classmethod
    def _debug_whatsapp_qr_candidate(
        cls,
        from_jid: str,
        body: str,
        xml: ET.Element,
        media_url: str,
        media_kind: str,
    ) -> None:
        nodes: list[str] = []
        for node in xml.iter():
            local_name = node.tag.rsplit("}", 1)[-1]
            attrs = {}
            for key, value in node.attrib.items():
                if key in {"src", "uri", "url", "href", "cid", "type", "media-type"}:
                    attrs[key] = cls._safe_debug_text(value, limit=90)
            if attrs:
                nodes.append(f"{local_name}{attrs}")
            elif local_name in {"data", "image", "thumbnail", "file", "url", "x"}:
                nodes.append(local_name)
            if len(nodes) >= 12:
                break

        cls._debug_whatsapp(
            "qr candidate not handled "
            f"from={from_jid} body={cls._safe_debug_text(body, limit=180) or '-'} "
            f"media_url={cls._safe_debug_text(media_url, limit=180) or '-'} "
            f"media_kind={media_kind or '-'} nodes={nodes or 'none'}"
        )

    @staticmethod
    def _is_probable_whatsapp_bridge_jid(jid: str) -> bool:
        bare_jid = jid.split("/", 1)[0].casefold()
        if not bare_jid:
            return False
        if "@" in bare_jid:
            return False  # A Slidge component is a domain, never a contact's JID.
        local_part = bare_jid.split("@", 1)[0]
        domain = bare_jid.split("@", 1)[-1]
        if local_part.startswith(("+", "#")):
            return False
        return "whatsapp" in bare_jid or "slidge" in bare_jid or domain.startswith("wa.")

    @classmethod
    def _is_whatsapp_state_text(cls, text: str) -> bool:
        return cls._whatsapp_state_hint(text) != "unknown"

    @staticmethod
    def _whatsapp_state_hint(text: str) -> str:
        normalized = text.casefold()
        if not normalized:
            return "unknown"
        if normalized.startswith("connected as ") or " connected as +" in normalized:
            return "connected"
        if any(
            hint in normalized
            for hint in ("logging in", "syncing contacts", "syncing groups")
        ):
            return "connecting"
        if "qr scan needed" in normalized or "scan the following qr" in normalized:
            return "needs_qr"
        if "pair-phone" in normalized or "input the following code" in normalized:
            return "needs_pair_code"
        if "pairing successful" in normalized:
            return "paired"
        if "you are not connected to this gateway" in normalized:
            return "needs_relogin"
        if "did not flash the qr code in time" in normalized:
            return "needs_relogin"
        if normalized.startswith("re-login failed:"):
            if "unauthenticated session" in normalized or "logged out" in normalized:
                return "needs_relogin"
            # A post-authentication roster/group failure does not prove unlinking.
            return "connection_error"
        if "logged out" in normalized or "re-login" in normalized or "re-scan" in normalized:
            return "logged_out"
        if "connection error" in normalized:
            return "connection_error"
        if "register" in normalized and "whatsapp" in normalized:
            return "needs_registration"
        return "unknown"

    @classmethod
    def _whatsapp_command_state(cls, commands: list[tuple[str, str]]) -> str:
        has_logout = False
        has_pair_phone = False
        has_relogin = False
        has_register = False
        for node, name in commands:
            normalized = f"{node} {name}".casefold()
            has_logout = has_logout or node == "wa_logout" or " logout" in f" {normalized}"
            has_pair_phone = (
                has_pair_phone
                or node == SLIDGE_PAIR_PHONE_COMMAND
                or "pair-phone" in normalized
            )
            has_relogin = has_relogin or "re-login" in normalized or "relogin" in normalized
            has_register = has_register or cls._is_register_command(node, name)

        if has_logout:
            return "connecting"
        if has_relogin:
            return "needs_relogin"
        if has_pair_phone:
            return "needs_pairing"
        if has_register:
            return "needs_registration"
        return "unknown"

    @staticmethod
    def _is_register_command(node: str, name: str) -> bool:
        normalized_node = node.casefold().strip()
        normalized_name = name.casefold().strip()
        if "unregister" in normalized_node or "unregister" in normalized_name:
            return False
        return (
            normalized_node.endswith("/register")
            or normalized_node.endswith(":register")
            or normalized_node == "register"
            or normalized_name == "register"
            or normalized_name.startswith("register ")
        )

    @staticmethod
    def _safe_debug_text(value: str, limit: int = 300) -> str:
        single_line = " ".join(str(value).split())
        if len(single_line) > limit:
            single_line = single_line[: limit - 3] + "..."
        return single_line.encode("ascii", errors="backslashreplace").decode("ascii")

    @staticmethod
    def _is_groups_command(node: str, name: str) -> bool:
        normalized = f"{node} {name}".casefold()
        return "groups" in normalized and "list" in normalized

    async def _request_group_reinvite(self, component_domains: set[str]) -> None:
        for domain in component_domains:
            try:
                await self["xep_0050"].send_command(
                    domain,
                    SLIDGE_REINVITE_GROUPS_COMMAND,
                    timeout=15,
                )
            except Exception:
                continue

    def _group_chat_from_invite_stanza(self, stanza: object) -> Chat | None:
        try:
            invite = stanza["groupchat_invite"]
            jid = str(invite["jid"] or "").strip()
            reason = str(invite["reason"] or "").strip()
        except Exception:
            jid = ""
            reason = ""

        if not jid:
            invite_xml = stanza.xml.find(f".//{{{DIRECT_INVITE_NS}}}x")
            if invite_xml is not None:
                jid = invite_xml.attrib.get("jid", "").strip()
                reason = invite_xml.attrib.get("reason", "").strip()

        if not jid:
            return None

        name = self._group_name_from_invite_reason(reason) or jid
        return Chat(jid=jid, name=normalize_chat_name(jid, name), is_group=True)

    @staticmethod
    def _group_name_from_invite_reason(reason: str) -> str:
        reason = " ".join(reason.split())
        if not reason or "gateway is configured" in reason:
            return ""

        return reason

    def _group_chats_from_bookmark_xml(self, xml: ET.Element) -> list[Chat]:
        chats: list[Chat] = []
        for item in xml.findall(f".//{{{BOOKMARKS_NS}}}conference/.."):
            jid = item.attrib.get("id", "").strip()
            conference = item.find(f"{{{BOOKMARKS_NS}}}conference")
            if conference is None:
                continue

            jid = jid or conference.attrib.get("jid", "").strip()
            if not jid:
                continue

            name = conference.attrib.get("name", "").strip() or jid
            notifications_muted, notification_settings_known = (
                self._bookmark_notification_settings(conference)
            )
            auto_join = self._truthy_value(conference.attrib.get("autojoin", ""))
            chats.append(
                Chat(
                    jid=jid,
                    name=normalize_chat_name(jid, name),
                    is_group=True,
                    notifications_muted=notifications_muted,
                    notification_settings_known=notification_settings_known,
                    auto_join=auto_join,
                )
            )
        return chats

    @classmethod
    def _group_chats_from_legacy_bookmark_xml(cls, xml: ET.Element) -> list[Chat]:
        chats: list[Chat] = []
        for conference in xml.findall(f".//{{{LEGACY_BOOKMARKS_NS}}}conference"):
            jid = conference.attrib.get("jid", "").strip()
            if not jid:
                continue

            notifications_muted, notification_settings_known = (
                cls._bookmark_notification_settings(conference)
            )
            auto_join = cls._truthy_value(conference.attrib.get("autojoin", ""))
            name = conference.attrib.get("name", "").strip() or jid
            chats.append(
                Chat(
                    jid=jid,
                    name=normalize_chat_name(jid, name),
                    is_group=True,
                    notifications_muted=notifications_muted,
                    notification_settings_known=notification_settings_known,
                    auto_join=auto_join,
                )
            )
        return chats

    def _group_chats_from_bookmark_event_stanza(self, stanza: object) -> list[Chat]:
        try:
            xml = stanza.xml
        except Exception:
            return []

        chats = self._group_chats_from_bookmark_xml(xml)
        chats.extend(self._group_chats_from_legacy_bookmark_xml(xml))
        return chats

    @staticmethod
    def _bookmark_notification_settings(conference: ET.Element) -> tuple[bool, bool]:
        notify = None
        for namespace in NOTIFICATION_SETTINGS_NAMESPACES:
            notify = conference.find(f".//{{{namespace}}}notify")
            if notify is not None:
                break
        if notify is None:
            return False, False

        for namespace in NOTIFICATION_SETTINGS_NAMESPACES:
            if notify.find(f"{{{namespace}}}never") is not None:
                return True, True
            if (
                notify.find(f"{{{namespace}}}always") is not None
                or notify.find(f"{{{namespace}}}on-mention") is not None
            ):
                return False, True

        for child in notify:
            local_name = child.tag.rsplit("}", 1)[-1]
            if local_name == "never":
                return True, True
            if local_name in {"always", "on-mention"}:
                return False, True

        return False, False

    def _group_chats_from_command_xml(self, xml: ET.Element) -> list[Chat]:
        group_chats: dict[str, Chat] = {}
        for item in xml.findall(f".//{{{DATA_FORMS_NS}}}item"):
            values = self._data_form_item_values(item)
            jid = values.get("jid", "").strip()
            if not jid:
                continue

            group_chats[jid] = self._group_chat_from_command_values(jid, values)

        for jid in self._jids_from_xml_text(xml):
            group_chats.setdefault(
                jid,
                Chat(jid=jid, name=normalize_chat_name(jid), is_group=True),
            )
        return list(group_chats.values())

    @classmethod
    def _group_chat_from_command_values(cls, jid: str, values: dict[str, str]) -> Chat:
        name = (
            values.get("name", "")
            or values.get("title", "")
            or values.get("display-name", "")
            or jid
        )
        member_count = cls._int_or_zero(
            values.get("participants", "")
            or values.get("participant_count", "")
            or values.get("member_count", "")
            or values.get("members", "")
        )
        muted_value = (
            values.get("muted", "")
            or values.get("notifications_muted", "")
            or values.get("notifications-muted", "")
        )
        return Chat(
            jid=jid,
            name=normalize_chat_name(jid, name),
            is_group=True,
            notifications_muted=cls._truthy_value(muted_value),
            notification_settings_known=bool(muted_value),
            group_member_count=member_count,
            is_self_group=member_count == 1,
        )

    @staticmethod
    def _truthy_value(value: str) -> bool:
        return value.strip().casefold() in {"1", "true", "yes", "si", "sí", "muted"}

    @staticmethod
    def _data_form_item_values(item: ET.Element) -> dict[str, str]:
        values: dict[str, str] = {}
        for field in item.findall(f"{{{DATA_FORMS_NS}}}field"):
            var = field.attrib.get("var", "")
            value = field.findtext(f"{{{DATA_FORMS_NS}}}value", default="") or ""
            if var:
                values[var] = value
        return values

    @staticmethod
    def _jids_from_xml_text(xml: ET.Element) -> list[str]:
        text = " ".join(part for part in xml.itertext() if part)
        return [match.group(1).rstrip(").,;]") for match in JID_PATTERN.finditer(text)]

    def _join_group_chat(self, jid: str, *, request_roster: bool = False) -> None:
        if request_roster:
            self._group_roster_requests.add(jid)
        if jid in self._joined_group_chat_jids:
            if request_roster:
                self._group_roster_requests.discard(jid)
                self._emit_group_participants_from_roster(jid)
            return

        self._joined_group_chat_jids.add(jid)
        try:
            future = self["xep_0045"].join_muc(jid, self._muc_nick(), maxhistory="0")
            generation = self._session_generation
            future.add_done_callback(
                lambda task, room_jid=jid, generation=generation:
                    self._finish_group_join(room_jid, task, generation)
            )
        except Exception:
            self._joined_group_chat_jids.discard(jid)

    def _finish_group_join(
        self, jid: str, task: asyncio.Future, generation: int | None = None,
    ) -> None:
        if generation is not None and generation != self._session_generation:
            if not task.cancelled():
                task.exception()  # Consume it, but never retire the new session's occupant.
            return
        try:
            task.result()
        except (IqError, PresenceError) as exc:
            self._joined_group_chat_jids.discard(jid)
            condition = str(exc.condition or "")
            text = str(getattr(exc, "text", "") or "").casefold()
            if condition == "recipient-unavailable" and LEGACY_SESSION_NOT_READY_TEXT in text:
                # The bridge is still syncing groups: rejoin once its sync is
                # ready, event-driven, instead of a timer or a generic retry.
                if getattr(self, "_whatsapp_sync_ready_seen", False):
                    self._schedule_group_rejoin(jid, delay=5)
                else:
                    waiting = getattr(self, "_groups_waiting_bridge_ready", None)
                    if waiting is None:
                        waiting = self._groups_waiting_bridge_ready = set()
                    waiting.add(jid)
                self._group_roster_requests.discard(jid)
                return
            delays = (2, 5, 15, 30)
            attempts = self._group_join_retry_attempts.get(jid, 0)
            if (
                condition in {
                    "service-unavailable", "remote-server-not-found", "remote-server-timeout",
                }
                and attempts < len(delays)
            ):
                self._group_join_retry_attempts[jid] = attempts + 1
                self._schedule_group_rejoin(jid, delay=delays[attempts])
                return
            self._group_roster_requests.discard(jid)
            return
        except asyncio.CancelledError:
            self._joined_group_chat_jids.discard(jid)
            self._group_roster_requests.discard(jid)
            return
        except Exception:
            self._joined_group_chat_jids.discard(jid)
            self._group_roster_requests.discard(jid)
            return

        self._group_join_retry_attempts.pop(jid, None)
        if jid in self._group_roster_requests:
            self._group_roster_requests.discard(jid)
            self._emit_group_participants_from_roster(jid)

    def _emit_group_participants_from_roster(self, group_jid: str) -> None:
        try:
            muc = self["xep_0045"]
            room = next(
                (
                    joined_room
                    for joined_room in muc.get_joined_rooms()
                    if str(joined_room) == group_jid
                ),
                group_jid,
            )
            nicks = muc.get_roster(room)
        except (KeyError, ValueError):
            return

        participants: list[GroupParticipant] = []
        for nick in nicks:
            try:
                participant_jid = str(muc.get_jid_property(room, nick, "jid") or "")
            except (KeyError, ValueError):
                continue
            if not participant_jid:
                continue
            participants.append(
                GroupParticipant(
                    group_jid=group_jid,
                    jid=participant_jid,
                    nick=unescape_jid_text(nick).strip(),
                )
            )

        self._emit(GroupParticipantsLoaded(group_jid, participants))

    def _muc_nick(self) -> str:
        return str(self.boundjid.user or self.boundjid.bare or self.settings.jid)

    def join_group_chat(self, chat_jid: str) -> None:
        if not self._jid_may_be_group_chat(chat_jid):
            return

        self._group_chat_jids.add(chat_jid)
        self._group_participant_cache_enabled.add(chat_jid)
        self._join_group_chat(chat_jid, request_roster=True)

    def request_contact_presence_subscription(self, chat_jid: str) -> None:
        bare_jid = chat_jid.split("/", 1)[0]
        if (
            not bare_jid
            or bare_jid in self._presence_subscription_jids
            or self._jid_may_be_group_chat(bare_jid)
            or self._is_probable_whatsapp_bridge_jid(bare_jid)
        ):
            return

        self._presence_subscription_jids.add(bare_jid)
        try:
            self.send_presence_subscription(pto=bare_jid, ptype="subscribe")
        except Exception:
            self._presence_subscription_jids.discard(bare_jid)

    def monitor_group_chats(self, chat_jids: Iterable[str]) -> None:
        group_jids = {chat_jid for chat_jid in chat_jids if self._jid_may_be_group_chat(chat_jid)}
        if not group_jids:
            return

        new_group_jids = group_jids - self._group_chat_jids
        self._group_chat_jids.update(group_jids)
        for group_jid in group_jids:
            self._join_group_chat(group_jid)
        if new_group_jids:
            asyncio.create_task(self._enrich_monitored_group_chats(new_group_jids))
            asyncio.create_task(self.load_recent_activity(new_group_jids))

    async def _enrich_monitored_group_chats(self, group_jids: set[str]) -> None:
        chats: list[Chat] = []
        for group_jid in group_jids:
            chat = await self._group_chat_from_disco(group_jid, fallback_name=group_jid)
            if chat is not None:
                chats.append(chat)

        if chats:
            self._emit(ChatsDiscovered(chats))

    async def start_voice(self, session_id: str = "") -> None:
        request = (session_id, object())
        self._voice_request = request
        component = (
            self._configured_local_whatsapp_component()
            or self._configured_remote_whatsapp_component()
        )
        if not component or not self._whatsapp_session_ready:
            self._emit(VoiceChannelChanged(
                str(self.boundjid.bare), component, False,
                "WhatsApp no está conectado.", session_id,
            ))
            return
        if self._voice:
            await self._voice.close()
        if self._voice_request is not request:
            return
        voice = self._voice = VoiceTransport(self, component, self._emit, session_id=session_id)
        try:
            await voice.open()
        except (ValueError, TimeoutError, IqError, IqTimeout):
            await voice.close()
            if self._voice_request is not request:
                return
            self._voice = None
            self._emit(VoiceChannelChanged(
                str(self.boundjid.bare), component, False,
                "No se pudo abrir el canal de voz seguro.",
                session_id,
            ))

    async def resolve_whatsapp_phone(
        self, component_jid: str, phone: str, request_id: str,
    ) -> None:
        """Ask the bridge which JID a phone number really uses (XEP-0100).

        WhatsApp may register a Mexican mobile as +52… or +521…, and a number may
        have no account at all; guessing the JID locally made the first send fail.
        """
        try:
            iq = self.Iq()
            iq["type"] = "set"
            iq["to"] = component_jid
            query = ET.Element(f"{{{GATEWAY_NS}}}query")
            ET.SubElement(query, f"{{{GATEWAY_NS}}}prompt").text = phone
            iq.append(query)
            result = await iq.send(timeout=PHONE_RESOLUTION_TIMEOUT_SECONDS)
            jid_node = result.xml.find(f".//{{{GATEWAY_NS}}}jid")
            jid = (jid_node.text or "").strip() if jid_node is not None else ""
            bare = jid.split("/", 1)[0]
            local, separator, domain = bare.partition("@")
            if (
                separator != "@"
                or not local.startswith("+")
                or domain.casefold() != component_jid.split("/", 1)[0].casefold()
            ):
                raise ValueError("Respuesta inesperada del puente.")
        except IqError as exc:
            condition = str(exc.iq["error"]["condition"])
            text = str(exc.iq["error"]["text"] or "")
            if condition == "item-not-found":
                self._emit(WhatsAppPhoneResolved(request_id, phone, "not_registered"))
            elif condition == "not-acceptable" and text == "own-number":
                self._emit(WhatsAppPhoneResolved(request_id, phone, "own_number"))
            else:
                self._emit(WhatsAppPhoneResolved(
                    request_id, phone, "unavailable", detail=condition,
                ))
            return
        except IqTimeout:
            self._emit(WhatsAppPhoneResolved(request_id, phone, "unavailable", detail="timeout"))
            return
        except Exception:
            self._emit(WhatsAppPhoneResolved(request_id, phone, "unavailable", detail="invalid"))
            return
        self._emit(WhatsAppPhoneResolved(request_id, phone, "found", jid=bare))

    async def transcription_settings_request(
        self,
        component_jid: str,
        request_id: str,
        update: TranscriptionSettingsUpdate | None = None,
    ) -> None:
        """Read (or write then read) the bridge transcription preferences."""
        try:
            iq = self.Iq()
            iq["to"] = component_jid
            if update is None:
                iq["type"] = "get"
                iq.append(ET.Element(f"{{{TRANSCRIPTION_NS}}}settings"))
            else:
                iq["type"] = "set"
                iq.append(build_transcription_settings_update(update))
            result = await iq.send(timeout=TRANSCRIPTION_SETTINGS_TIMEOUT_SECONDS)
            settings = parse_transcription_settings(result.xml)
        except IqError as exc:
            condition = str(exc.iq["error"]["condition"])
            unsupported = condition in {"feature-not-implemented", "service-unavailable"}
            self._emit(TranscriptionSettingsLoaded(
                request_id,
                error=(
                    "Este puente no permite configurar la transcripción desde aquí. "
                    "Usa los comandos /transcribe en un chat."
                    if unsupported and update is None
                    else transcription_error_text(condition, str(exc.iq["error"]["text"] or ""))
                ),
                unsupported=unsupported and update is None,
            ))
            return
        except IqTimeout:
            self._emit(TranscriptionSettingsLoaded(
                request_id, error="El puente no respondió a tiempo.",
            ))
            return
        except Exception:
            self._emit(TranscriptionSettingsLoaded(
                request_id, error="No se pudo leer la configuración de transcripción.",
            ))
            return
        self._emit(TranscriptionSettingsLoaded(
            request_id, settings=settings, saved=update is not None,
        ))

    async def transcribe_voice_message(
        self,
        component_jid: str,
        chat_jid: str,
        message_id: str,
        media_url: str,
        delivery: str,
        own: bool,
        request_id: str,
    ) -> None:
        try:
            iq = self.Iq()
            iq["type"] = "set"
            iq["to"] = component_jid
            iq.append(ET.Element(
                f"{{{TRANSCRIPTION_NS}}}transcribe",
                {
                    "chat": chat_jid,
                    "id": message_id,
                    "url": media_url,
                    "delivery": delivery,
                    "own": "1" if own else "0",
                },
            ))
            result = await iq.send(timeout=VOICE_TRANSCRIPTION_TIMEOUT_SECONDS)
            node = result.xml.find(f".//{{{TRANSCRIPTION_NS}}}text")
            text = (node.text or "").strip() if node is not None else ""
        except IqError as exc:
            condition = str(exc.iq["error"]["condition"])
            self._emit(VoiceTranscriptionFinished(
                request_id, chat_jid, message_id,
                error=(
                    "Este puente no permite transcribir audios bajo demanda."
                    if condition in {"feature-not-implemented", "service-unavailable"}
                    and not str(exc.iq["error"]["text"] or "")
                    else transcription_error_text(condition, str(exc.iq["error"]["text"] or ""))
                ),
            ))
            return
        except IqTimeout:
            self._emit(VoiceTranscriptionFinished(
                request_id, chat_jid, message_id, error="La transcripción tardó demasiado.",
            ))
            return
        except Exception:
            self._emit(VoiceTranscriptionFinished(
                request_id, chat_jid, message_id, error="No se pudo transcribir el audio.",
            ))
            return
        self._emit(VoiceTranscriptionFinished(request_id, chat_jid, message_id, text=text))

    async def load_group_message_info(
        self, chat_jid: str, message_id: str, request_id: str, reference_id: str = "",
    ) -> None:
        try:
            iq = self.Iq()
            iq["type"] = "get"
            iq["to"] = chat_jid
            attrs = {"id": message_id}
            if reference_id:
                attrs["reference"] = reference_id
            iq.append(ET.Element(f"{{{MESSAGE_INFO_NS}}}info", attrs))
            result = await iq.send(timeout=15)
            if str(result["from"].bare) != chat_jid:
                raise ValueError("La respuesta procede de otro chat.")
            info = parse_message_info(result.xml, chat_jid, message_id)
        except IqError as exc:
            condition = str(exc.iq["error"]["condition"])
            errors = {
                "feature-not-implemented": "Este puente no admite información de mensajes.",
                "service-unavailable": "Este puente no admite información de mensajes.",
                "item-not-found": "Todavía no hay información disponible para este mensaje.",
                "forbidden": "Sólo se puede consultar información de mensajes propios.",
            }
            self._emit(GroupMessageInfoLoaded(
                request_id, error=errors.get(condition, "No se pudo consultar al puente."),
            ))
            return
        except IqTimeout:
            self._emit(GroupMessageInfoLoaded(request_id, error="El puente no respondió a tiempo."))
            return
        except Exception:
            self._emit(GroupMessageInfoLoaded(
                request_id, error="No se pudo leer la información del mensaje.",
            ))
            return
        self._emit(GroupMessageInfoLoaded(request_id, info))

    async def load_history(
        self,
        chat_jid: str,
        limit: int | None = None,
        before: datetime | None = None,
        older: bool = False,
        allow_unfiltered_fallback: bool = True,
        background: bool = False,
    ) -> None:
        try:
            archived_messages = await self._load_history_page(
                chat_jid,
                limit=limit,
                before=before,
                with_jid_filter=True,
            )
            if (
                allow_unfiltered_fallback
                and self._history_page_needs_unfiltered_fallback(archived_messages, limit)
            ):
                unfiltered_messages = await self._load_history_page(
                    chat_jid,
                    limit=limit,
                    before=before,
                    with_jid_filter=False,
                )
                archived_messages = self._deduplicate_messages(
                    archived_messages + unfiltered_messages
                )

            archived_messages.sort(key=lambda message: message.sent_at)
            loaded_count = len(archived_messages)
            self._emit(
                MessageHistoryLoaded(
                    chat_jid=chat_jid,
                    messages=archived_messages,
                    older=older,
                    complete=limit is not None and loaded_count == 0,
                    background=background,
                )
            )
        except Exception as exc:
            self._emit(XmppError(f"No se pudo cargar el historial de {chat_jid}: {exc}"))

    async def _load_history_page(
        self,
        chat_jid: str,
        limit: int | None,
        before: datetime | None,
        with_jid_filter: bool,
    ) -> list[Message]:
        mam = self["xep_0313"]
        messages: list[Message] = []
        page_size = 100
        total = 500 if limit is None else max(limit * 10, 100)

        async for result in mam.iterate(
            jid=chat_jid if self._uses_room_archive(chat_jid) else None,
            with_jid=(
                None
                if self._uses_room_archive(chat_jid)
                else chat_jid if with_jid_filter else None
            ),
            end=before,
            reverse=True,
            rsm={"max": min(page_size, 100)},
            total=total,
        ):
            result_chat_jid = chat_jid if with_jid_filter else self._chat_jid_from_mam_result(
                result
            )
            if result_chat_jid != chat_jid:
                continue

            message = self._message_from_mam_result(result_chat_jid, result)
            if message and message.chat_jid == chat_jid:
                messages.append(message)

            if limit is not None and len(messages) >= limit:
                break

        return messages

    def _uses_room_archive(self, jid: str) -> bool:
        if jid in self._group_chat_jids:
            return True

        return BridgeXmppClient._jid_is_hash_group_chat(jid)

    @staticmethod
    def _history_page_needs_unfiltered_fallback(
        messages: list[Message],
        limit: int | None,
    ) -> bool:
        if limit is None:
            return False

        if len(messages) < limit:
            return True

        return all(message.outgoing for message in messages)

    @staticmethod
    def _deduplicate_messages(messages: list[Message]) -> list[Message]:
        seen: set[tuple[str, str, str, str, bool, str, str]] = set()
        unique_messages: list[Message] = []
        for message in messages:
            key = (
                message.message_id,
                message.sent_at.isoformat(),
                message.sender_jid,
                message.body,
                message.outgoing,
                message.audio_url,
                message.reply_quote,
            )
            if key in seen:
                continue

            seen.add(key)
            unique_messages.append(message)

        return unique_messages

    async def preload_histories(
        self,
        chat_jids: list[str],
        limit: int = 20,
        concurrency: int = 4,
    ) -> None:
        async def preload(chat_jid: str) -> None:
            async with self._history_preload_semaphore:
                await self.load_history(
                    chat_jid,
                    limit=limit,
                    allow_unfiltered_fallback=True,
                    background=True,
                )

        await asyncio.gather(*(preload(chat_jid) for chat_jid in chat_jids))

    async def load_recent_activity(self, roster_jids: set[str], limit: int = 1000) -> None:
        loaded_chat_jids: set[str] = set()
        messages_by_chat: dict[str, list[Message]] = {}
        try:
            group_jids = {jid for jid in roster_jids if self._uses_room_archive(jid)}
            for chat_jid in group_jids:
                group_messages = await self._load_history_page(
                    chat_jid,
                    limit=1,
                    before=None,
                    with_jid_filter=True,
                )
                if not group_messages:
                    continue

                message = group_messages[-1]
                messages_by_chat.setdefault(chat_jid, []).append(message)
                loaded_chat_jids.add(chat_jid)
                self._emit(
                    ChatActivityLoaded(
                        chat_jid=chat_jid,
                        sent_at=message.sent_at,
                        preview=self._message_body_for_display(
                            message.body,
                            message.media_url,
                            message.media_kind,
                            message.media_filename,
                            message.media_size,
                        ),
                        is_group=True,
                    )
                )

            mam = self["xep_0313"]
            async for result in mam.iterate(reverse=True, rsm={"max": 50}, total=limit):
                if self._mam_result_is_outgoing_local_bridge_command(result):
                    continue
                chat_jid = self._chat_jid_from_mam_result(result)
                if not chat_jid:
                    continue

                if roster_jids and chat_jid not in roster_jids:
                    continue

                message = self._message_from_mam_result(chat_jid, result)
                if message:
                    messages_by_chat.setdefault(chat_jid, []).append(message)

                if chat_jid in loaded_chat_jids:
                    continue

                preview = self._message_body_from_mam_result(result)
                media_url, media_kind, _, _, media_size, _ = self._media_from_mam_result(result)
                if not preview and not media_url:
                    continue

                sent_at = (
                    message.sent_at
                    if message is not None
                    else self._sent_at_from_mam_result(result)
                )
                if not sent_at:
                    continue

                is_group = (
                    self._mam_result_is_groupchat(result)
                    or chat_jid in self._group_chat_jids
                )
                loaded_chat_jids.add(chat_jid)
                self._emit(
                    ChatActivityLoaded(
                        chat_jid=chat_jid,
                        sent_at=sent_at,
                        preview=self._message_body_for_display(
                            preview,
                            media_url,
                            media_kind,
                            "",
                            media_size,
                        ),
                        is_group=is_group,
                    )
                )

            for chat_jid, messages in messages_by_chat.items():
                self._emit(
                    MessageHistoryLoaded(
                        chat_jid=chat_jid,
                        messages=list(reversed(messages)),
                        older=False,
                        background=True,
                    )
                )
        except Exception:
            pass
        finally:
            self._emit(ChatActivityLoadFinished(loaded_count=len(loaded_chat_jids)))

    async def _server_supports_inbox(self) -> bool:
        if getattr(self, "_inbox_supported", None) is None:
            try:
                info = await self["xep_0030"].get_info(jid=self.boundjid.bare, timeout=8)
            except Exception:
                return False  # Unknown is not "unsupported": ask again next time.
            self._inbox_supported = any(
                feature.get("var") == INBOX_NS
                for feature in info.xml.findall(f".//{{{DISCO_INFO_NS}}}feature")
            )
        return self._inbox_supported

    async def load_inbox(self) -> None:
        # An unsupported query costs a full timeout on every sync; skip it.
        if not await self._server_supports_inbox():
            return
        try:
            iq = self.make_iq_get(ito=self.boundjid.bare)
            inbox = ET.Element(f"{{{INBOX_NS}}}inbox", {"messages": "true"})
            iq.append(inbox)
            await iq.send(timeout=10)
        except Exception:
            pass

    async def _enable_carbons(self) -> None:
        try:
            await self["xep_0280"].enable()
        except Exception:
            pass

    async def fetch_contact_avatar(self, chat_jid: str) -> None:
        metadata = await self["xep_0060"].get_items(
            chat_jid,
            AVATAR_METADATA_NS,
            max_items=1,
            timeout=10,
        )
        avatar_id, mime = self._avatar_metadata_from_iq(metadata)
        if not avatar_id:
            self._emit(
                ContactAvatarUnavailable(
                    chat_jid=chat_jid,
                    detail="Este contacto no tiene foto de perfil disponible.",
                )
            )
            return

        avatar = await self["xep_0084"].retrieve_avatar(
            chat_jid,
            avatar_id,
            timeout=10,
        )
        data = self._avatar_data_from_iq(avatar)
        if not data:
            self._emit(
                ContactAvatarUnavailable(
                    chat_jid=chat_jid,
                    detail="No se pudo descargar la foto de perfil.",
                )
            )
            return

        self._emit(
            ContactAvatarReceived(
                chat_jid=chat_jid,
                data=data,
                mime=mime,
                avatar_id=avatar_id,
            )
        )

    @staticmethod
    def _avatar_metadata_from_iq(iq: object) -> tuple[str, str]:
        xml = getattr(iq, "xml", None)
        if xml is None:
            return "", ""

        info = xml.find(f".//{{{AVATAR_METADATA_NS}}}info")
        if info is None:
            return "", ""

        return info.attrib.get("id", "").strip(), info.attrib.get("type", "").strip()

    @staticmethod
    def _avatar_data_from_iq(iq: object) -> bytes:
        xml = getattr(iq, "xml", None)
        if xml is None:
            return b""

        data = xml.find(f".//{{{AVATAR_DATA_NS}}}data")
        if data is None or not data.text:
            return b""

        try:
            return base64.b64decode(data.text.strip(), validate=True)
        except (binascii.Error, ValueError):
            return b""

    def _message_from_mam_result(self, chat_jid: str, result: object) -> Message | None:
        retraction = self._message_retraction_from_mam_result(chat_jid, result)
        if retraction is not None:
            return retraction

        body = self._message_body_from_mam_result(result)
        (
            media_url,
            media_kind,
            media_mime,
            media_filename,
            media_size,
            media_duration,
        ) = self._media_from_mam_result(result)
        audio_url = media_url if media_kind == "audio" else ""
        forwarded = result["mam_result"]["forwarded"]
        stanza = forwarded["stanza"]
        is_group = self._stanza_is_groupchat(stanza)
        message_chat_jid = self._chat_jid_from_mam_result(result) if is_group else chat_jid
        sender_jid = self._sender_jid_from_stanza(stanza, is_group=is_group)
        sender_name = self._sender_name_from_stanza(stanza, is_group=is_group)
        outgoing = self._message_is_outgoing(stanza, sender_jid, is_group=is_group)
        if outgoing and is_local_bridge_command(body):
            return None
        reaction_update = self._reaction_update_from_xml(
            chat_jid=message_chat_jid,
            xml=stanza.xml,
            sender_id=str(self.boundjid.bare) if outgoing else sender_jid,
            sender_name="" if outgoing else sender_name,
            sender_is_me=outgoing,
            is_group=is_group or message_chat_jid in self._group_chat_jids,
            sent_at=(
                self._sent_at_from_mam_result(result) or self._sent_at_from_stanza_delay(stanza)
            ),
        )
        if reaction_update is not None:
            self._emit(MessageReactionReceived(reaction_update))
            return None
        call = call_event_from_xml(stanza.xml)
        message_chat_jid = routed_chat_jid(message_chat_jid, call)
        poll = self._poll_from_xml(stanza.xml)
        poll_update = self._poll_update_from_xml(stanza.xml, voter_name=sender_name)
        if not body and not media_url and poll is None and poll_update is None and call is None:
            return None
        is_sticker = self._message_is_sticker(
            stanza.xml,
            media_kind=media_kind,
            media_mime=media_mime,
            media_filename=media_filename,
            media_url=media_url,
        )
        if poll is not None:
            display_body, reply_quote = poll_display_text(poll), ""
        else:
            display_body, reply_quote = self._message_display_parts(
                body,
                media_url,
                media_kind,
                media_filename,
                media_size,
                stanza.xml,
                is_sticker=is_sticker,
            )
        sent_at = (
            call.event_timestamp
            if call is not None
            else self._sent_at_from_mam_result(result)
            or self._sent_at_from_stanza_delay(stanza)
        )
        if sent_at is None:
            return None

        return Message(
            chat_jid=message_chat_jid,
            sender_jid="Yo" if outgoing else sender_jid,
            sender_name="" if outgoing else sender_name,
            body=display_body,
            sent_at=sent_at,
            outgoing=outgoing,
            audio_url=audio_url,
            media_url=media_url,
            media_kind=media_kind,
            media_mime=media_mime,
            media_filename=media_filename,
            media_size=media_size,
            media_duration_seconds=media_duration,
            is_sticker=is_sticker,
            is_forwarded=self._message_is_forwarded(stanza.xml),
            poll=poll,
            poll_update=poll_update,
            message_id=str(stanza["id"] or result["mam_result"]["id"] or ""),
            displayed_marker_id=(
                self._room_stanza_id_from_xml(stanza.xml, message_chat_jid) if is_group else ""
            ),
            chat_is_group=is_group or message_chat_jid in self._group_chat_jids,
            reply_quote=reply_quote,
            reply_to_jid=self._reply_to_jid_from_xml(stanza.xml),
            reply_to_id=self._reply_to_id_from_xml(stanza.xml),
            replaces_id=self._message_correction_id_from_xml(stanza.xml),
            delivery_state="sent" if outgoing else "",
            call=call,
        )

    def _emit_message_from_stanza(self, stanza: object, outgoing: bool) -> None:
        if stanza["type"] not in ("chat", "normal", "groupchat"):
            return

        retraction = self._message_retraction_from_stanza(stanza, outgoing=outgoing)
        if retraction is not None:
            self._emit(MessageReceived(retraction))
            return

        is_group = self._stanza_is_groupchat(stanza)
        body = str(stanza["body"] or "").strip()
        if outgoing and is_local_bridge_command(body):
            return
        (
            media_url,
            media_kind,
            media_mime,
            media_filename,
            media_size,
            media_duration,
        ) = self._media_from_stanza(stanza)
        audio_url = media_url if media_kind == "audio" else ""
        if is_group and outgoing and str(stanza["from"].bare) == self.boundjid.bare:
            chat_jid = str(stanza["to"].bare)
        elif is_group:
            chat_jid = str(stanza["from"].bare)
        elif outgoing:
            chat_jid = str(stanza["to"].bare)
        else:
            chat_jid = str(stanza["from"].bare)
        sender_jid = "Yo" if outgoing else self._sender_jid_from_stanza(stanza, is_group=is_group)
        sender_name = "" if outgoing else self._sender_name_from_stanza(stanza, is_group=is_group)
        reaction_update = self._reaction_update_from_xml(
            chat_jid=chat_jid,
            xml=stanza.xml,
            sender_id=str(self.boundjid.bare) if outgoing else sender_jid,
            sender_name=sender_name,
            sender_is_me=outgoing,
            is_group=is_group,
            sent_at=self._sent_at_from_stanza_delay(stanza),
        )
        if reaction_update is not None:
            self._emit(MessageReactionReceived(reaction_update))
            return
        call = call_event_from_xml(stanza.xml)
        chat_jid = routed_chat_jid(chat_jid, call)
        poll = self._poll_from_xml(stanza.xml)
        poll_update = self._poll_update_from_xml(stanza.xml, voter_name=sender_name)
        if not body and not media_url and poll is None and poll_update is None and call is None:
            return
        is_sticker = self._message_is_sticker(
            stanza.xml,
            media_kind=media_kind,
            media_mime=media_mime,
            media_filename=media_filename,
            media_url=media_url,
        )
        if poll is not None:
            display_body, reply_quote = poll_display_text(poll), ""
        else:
            display_body, reply_quote = self._message_display_parts(
                body,
                media_url,
                media_kind,
                media_filename,
                media_size,
                stanza.xml,
                is_sticker=is_sticker,
            )
        delayed_at = self._sent_at_from_stanza_delay(stanza)
        # History (bridge marker, or older than a link made in this process)
        # is persisted and previewed, but never announced or counted unread.
        history = self._message_is_whatsapp_history(stanza.xml, delayed_at) or (
            call is not None and call.source == "history_sync"
        )
        self._emit(
            MessageReceived(
                Message(
                    chat_jid=chat_jid,
                    sender_jid=sender_jid,
                    sender_name=sender_name,
                    body=display_body,
                    sent_at=(
                        call.event_timestamp
                        if call is not None
                        else delayed_at
                        or datetime.now().astimezone()
                    ),
                    outgoing=outgoing,
                    audio_url=audio_url,
                    media_url=media_url,
                    media_kind=media_kind,
                    media_mime=media_mime,
                    media_filename=media_filename,
                    media_size=media_size,
                    media_duration_seconds=media_duration,
                    is_sticker=is_sticker,
                    is_forwarded=self._message_is_forwarded(stanza.xml),
                    poll=poll,
                    poll_update=poll_update,
                    message_id=str(stanza["id"] or ""),
                    displayed_marker_id=(
                        self._room_stanza_id_from_xml(stanza.xml, chat_jid) if is_group else ""
                    ),
                    chat_is_group=is_group,
                    reply_quote=reply_quote,
                    reply_to_jid=self._reply_to_jid_from_xml(stanza.xml),
                    reply_to_id=self._reply_to_id_from_xml(stanza.xml),
                    replaces_id=self._message_correction_id_from_xml(stanza.xml),
                    delivery_state="sent" if outgoing else "",
                    call=call,
                ),
                notify=not history,
            )
        )

    def _message_from_groupchat_stanza(self, stanza: object) -> Message | None:
        retraction = self._message_retraction_from_stanza(stanza, outgoing=False)
        if retraction is not None:
            return retraction

        body = str(stanza["body"] or "").strip()
        (
            media_url,
            media_kind,
            media_mime,
            media_filename,
            media_size,
            media_duration,
        ) = self._media_from_stanza(stanza)
        audio_url = media_url if media_kind == "audio" else ""
        sender_jid = self._sender_jid_from_stanza(stanza, is_group=True)
        sender_name = self._sender_name_from_stanza(stanza, is_group=True)
        outgoing = self._message_is_outgoing(stanza, sender_jid, is_group=True)
        if outgoing and is_local_bridge_command(body):
            return None
        call = call_event_from_xml(stanza.xml)
        message_chat_jid = routed_chat_jid(str(stanza["from"].bare), call)
        poll = self._poll_from_xml(stanza.xml)
        poll_update = self._poll_update_from_xml(stanza.xml, voter_name=sender_name)
        if not body and not media_url and poll is None and poll_update is None and call is None:
            return None
        is_sticker = self._message_is_sticker(
            stanza.xml,
            media_kind=media_kind,
            media_mime=media_mime,
            media_filename=media_filename,
            media_url=media_url,
        )
        if poll is not None:
            display_body, reply_quote = poll_display_text(poll), ""
        else:
            display_body, reply_quote = self._message_display_parts(
                body,
                media_url,
                media_kind,
                media_filename,
                media_size,
                stanza.xml,
                is_sticker=is_sticker,
            )
        return Message(
            chat_jid=message_chat_jid,
            sender_jid="Yo" if outgoing else sender_jid,
            sender_name="" if outgoing else sender_name,
            body=display_body,
            sent_at=(
                call.event_timestamp
                if call is not None
                else self._sent_at_from_stanza_delay(stanza) or datetime.now().astimezone()
            ),
            outgoing=outgoing,
            audio_url=audio_url,
            media_url=media_url,
            media_kind=media_kind,
            media_mime=media_mime,
            media_filename=media_filename,
            media_size=media_size,
            media_duration_seconds=media_duration,
            is_sticker=is_sticker,
            is_forwarded=self._message_is_forwarded(stanza.xml),
            poll=poll,
            poll_update=poll_update,
            message_id=str(stanza["id"] or ""),
            displayed_marker_id=self._room_stanza_id_from_xml(
                stanza.xml,
                str(stanza["from"].bare),
            ),
            chat_is_group=True,
            reply_quote=reply_quote,
            reply_to_jid=self._reply_to_jid_from_xml(stanza.xml),
            reply_to_id=self._reply_to_id_from_xml(stanza.xml),
            replaces_id=self._message_correction_id_from_xml(stanza.xml),
            delivery_state="sent" if outgoing else "",
            call=call,
        )

    def _emit_inbox_entry(self, msg: object) -> None:
        entry = self._inbox_entry_from_stanza(msg)
        if entry is None:
            return

        chat_jid, unread_count, preview, sent_at, message = entry
        if message is not None:
            self._emit(MessageReceived(message, notify=False))
        self._emit(
            ChatActivityLoaded(
                chat_jid=chat_jid,
                sent_at=sent_at,
                preview=preview,
                unread_count=unread_count,
                is_group=bool(message and message.chat_is_group)
                or chat_jid in self._group_chat_jids,
            )
        )

    def _inbox_entry_from_stanza(
        self,
        msg: object,
    ) -> tuple[str, int, str, datetime | None, Message | None] | None:
        xml = msg.xml
        entry = xml.find(f"{{{INBOX_NS}}}entry")
        if entry is None:
            return None

        chat_jid = entry.attrib.get("jid", "")
        if not chat_jid:
            return None

        unread_count = self._int_or_zero(entry.attrib.get("unread", "0"))
        result = entry.find(f"{{{MAM_NS}}}result")
        if result is None:
            result = xml.find(f"{{{MAM_NS}}}result")

        preview = ""
        sent_at = None
        message_model = None
        if result is not None:
            message = self._forwarded_message_from_xml(result)
            if message is not None:
                is_group = (
                    message.attrib.get("type", "") == "groupchat"
                    or self._xml_message_addresses_groupchat(message)
                )
                if self._message_xml_is_outgoing(
                    message,
                    is_group=is_group,
                ) and is_local_bridge_command(self._body_from_message_xml(message)):
                    return None
                body = message.find(f"{{{CLIENT_NS}}}body")
                preview = (body.text or "").strip() if body is not None else ""
                media_url, media_kind, media_mime, media_filename, media_size, _ = (
                    self._media_from_xml(message)
                )
                if media_url:
                    preview = self._message_body_for_display(
                        preview,
                        media_url,
                        media_kind,
                        "",
                        media_size,
                        is_sticker=self._message_is_sticker(
                            message,
                            media_kind=media_kind,
                            media_mime=media_mime,
                            media_filename=media_filename,
                            media_url=media_url,
                        ),
                    )
                message_model = self._message_from_forwarded_xml(chat_jid, result)
                if message.find(f".//{{{REACTIONS_NS}}}reactions") is not None:
                    preview = ""
                elif message_model is not None and message_model.retracted:
                    preview = (
                        "Eliminaste este mensaje"
                        if message_model.outgoing
                        else "Este mensaje fue eliminado"
                    )
                elif message_model is not None and not preview:
                    preview = message_model.body
            sent_at = (
                message_model.sent_at
                if message_model is not None
                else self._forwarded_delay_from_xml(result)
            )

        return chat_jid, unread_count, preview, sent_at, message_model

    def _message_from_forwarded_xml(
        self,
        chat_jid: str,
        result: ET.Element,
    ) -> Message | None:
        message = self._forwarded_message_from_xml(result)
        if message is None:
            return None

        retraction = self._message_retraction_from_xml(chat_jid, message, result)
        if retraction is not None:
            return retraction

        body_node = message.find(f"{{{CLIENT_NS}}}body")
        body = (body_node.text or "").strip() if body_node is not None else ""
        media_url, media_kind, media_mime, media_filename, media_size, media_duration = (
            self._media_from_xml(message)
        )
        audio_url = media_url if media_kind == "audio" else ""
        is_group = (
            message.attrib.get("type", "") == "groupchat"
            or self._xml_message_addresses_groupchat(message)
        )
        sender_jid = self._sender_jid_from_message_xml(message, is_group=is_group)
        sender_name = self._sender_name_from_message_xml(message, is_group=is_group)
        outgoing = self._message_xml_is_outgoing(message, is_group=is_group)
        if outgoing and is_local_bridge_command(body):
            return None
        reaction_update = self._reaction_update_from_xml(
            chat_jid=chat_jid,
            xml=message,
            sender_id=str(self.boundjid.bare) if outgoing else sender_jid,
            sender_name="" if outgoing else sender_name,
            sender_is_me=outgoing,
            is_group=is_group or chat_jid in self._group_chat_jids,
            sent_at=self._forwarded_delay_from_xml(result),
        )
        if reaction_update is not None:
            self._emit(MessageReactionReceived(reaction_update))
            return None
        call = call_event_from_xml(message)
        chat_jid = routed_chat_jid(chat_jid, call)
        poll = self._poll_from_xml(message)
        poll_update = self._poll_update_from_xml(message, voter_name=sender_name)
        if not body and not media_url and poll is None and poll_update is None and call is None:
            return None
        is_sticker = self._message_is_sticker(
            message,
            media_kind=media_kind,
            media_mime=media_mime,
            media_filename=media_filename,
            media_url=media_url,
        )
        if poll is not None:
            display_body, reply_quote = poll_display_text(poll), ""
        else:
            display_body, reply_quote = self._message_display_parts(
                body,
                media_url,
                media_kind,
                media_filename,
                media_size,
                message,
                is_sticker=is_sticker,
            )
        return Message(
            chat_jid=chat_jid,
            sender_jid="Yo" if outgoing else sender_jid,
            sender_name="" if outgoing else sender_name,
            body=display_body,
            sent_at=(
                call.event_timestamp
                if call is not None
                else self._forwarded_delay_from_xml(result) or datetime.now().astimezone()
            ),
            outgoing=outgoing,
            audio_url=audio_url,
            media_url=media_url,
            media_kind=media_kind,
            media_mime=media_mime,
            media_filename=media_filename,
            media_size=media_size,
            media_duration_seconds=media_duration,
            is_sticker=is_sticker,
            is_forwarded=self._message_is_forwarded(message),
            poll=poll,
            poll_update=poll_update,
            message_id=message.attrib.get("id", "") or result.attrib.get("id", ""),
            chat_is_group=is_group or chat_jid in self._group_chat_jids,
            reply_quote=reply_quote,
            reply_to_jid=self._reply_to_jid_from_xml(message),
            reply_to_id=self._reply_to_id_from_xml(message),
            replaces_id=self._message_correction_id_from_xml(message),
            delivery_state="sent" if outgoing else "",
            call=call,
        )

    def _message_retraction_from_mam_result(
        self,
        chat_jid: str,
        result: object,
    ) -> Message | None:
        forwarded = result["mam_result"]["forwarded"]
        stanza = forwarded["stanza"]
        target_id = self._retracted_message_id_from_xml(stanza.xml)
        if not target_id:
            return None

        is_group = self._stanza_is_groupchat(stanza)
        message_chat_jid = self._chat_jid_from_mam_result(result) if is_group else chat_jid
        sender_jid = self._sender_jid_from_stanza(stanza, is_group=is_group)
        outgoing = self._message_is_outgoing(stanza, sender_jid, is_group=is_group)
        sent_at = self._sent_at_from_mam_result(result) or self._sent_at_from_stanza_delay(stanza)
        return self._retracted_message(
            chat_jid=message_chat_jid,
            message_id=target_id,
            sent_at=sent_at or datetime.now().astimezone(),
            outgoing=outgoing,
            is_group=is_group or message_chat_jid in self._group_chat_jids,
        )

    def _message_retraction_from_stanza(self, stanza: object, outgoing: bool) -> Message | None:
        target_id = self._retracted_message_id_from_xml(stanza.xml)
        if not target_id:
            return None

        is_group = self._stanza_is_groupchat(stanza)
        if is_group and outgoing and str(stanza["from"].bare) == self.boundjid.bare:
            chat_jid = str(stanza["to"].bare)
        elif is_group:
            chat_jid = str(stanza["from"].bare)
        elif outgoing:
            chat_jid = str(stanza["to"].bare)
        else:
            chat_jid = str(stanza["from"].bare)
        if is_group:
            self._group_chat_jids.add(chat_jid)
        return self._retracted_message(
            chat_jid=chat_jid,
            message_id=target_id,
            sent_at=self._sent_at_from_stanza_delay(stanza) or datetime.now().astimezone(),
            outgoing=outgoing,
            is_group=is_group,
        )

    def _message_retraction_from_xml(
        self,
        chat_jid: str,
        message: ET.Element,
        result: ET.Element,
    ) -> Message | None:
        target_id = self._retracted_message_id_from_xml(message)
        if not target_id:
            return None

        is_group = (
            message.attrib.get("type", "") == "groupchat"
            or self._xml_message_addresses_groupchat(message)
        )
        outgoing = self._message_xml_is_outgoing(message, is_group=is_group)
        return self._retracted_message(
            chat_jid=chat_jid,
            message_id=target_id,
            sent_at=self._forwarded_delay_from_xml(result) or datetime.now().astimezone(),
            outgoing=outgoing,
            is_group=is_group or chat_jid in self._group_chat_jids,
        )

    @staticmethod
    def _retracted_message(
        chat_jid: str,
        message_id: str,
        sent_at: datetime,
        outgoing: bool,
        is_group: bool,
    ) -> Message:
        return Message(
            chat_jid=chat_jid,
            sender_jid="Yo" if outgoing else "",
            body="",
            sent_at=sent_at,
            outgoing=outgoing,
            message_id=message_id,
            chat_is_group=is_group,
            delivery_state="sent" if outgoing else "",
            retracted=True,
        )

    @staticmethod
    def _retracted_message_id_from_xml(xml: ET.Element) -> str:
        retract = xml.find(f".//{{{MESSAGE_RETRACT_NS}}}retract")
        if retract is None:
            return ""

        return retract.attrib.get("id", "").strip()

    @staticmethod
    def _message_correction_id_from_xml(xml: ET.Element) -> str:
        replace = xml.find(f".//{{{MESSAGE_CORRECT_NS}}}replace")
        if replace is None:
            return ""

        return replace.attrib.get("id", "").strip()

    @staticmethod
    def _reply_to_jid_from_xml(xml: ET.Element) -> str:
        reply = xml.find(f".//{{{REPLY_NS}}}reply")
        if reply is None:
            return ""

        return reply.attrib.get("to", "").strip()

    @staticmethod
    def _reply_to_id_from_xml(xml: ET.Element) -> str:
        reply = xml.find(f".//{{{REPLY_NS}}}reply")
        if reply is None:
            return ""

        return reply.attrib.get("id", "").strip()

    def _message_xml_is_outgoing(self, message: ET.Element, is_group: bool = False) -> bool:
        from_jid = message.attrib.get("from", "")
        if is_group:
            if self._group_sender_matches_local(
                self._muc_user_item_jid(message),
                self._jid_resource(from_jid),
                group_jid=self._bare_jid(from_jid),
                occupant_id=self._occupant_id_from_xml(message),
            ):
                return True

            return False

        return self._bare_jid(from_jid) == str(self.boundjid.bare)

    @staticmethod
    def _body_from_message_xml(message: ET.Element) -> str:
        body = message.find(f"{{{CLIENT_NS}}}body")
        return (body.text or "").strip() if body is not None else ""

    def _mam_result_is_outgoing_local_bridge_command(self, result: object) -> bool:
        forwarded = result["mam_result"]["forwarded"]
        stanza = forwarded["stanza"]
        body = str(stanza["body"] or "").strip()
        if not is_local_bridge_command(body):
            return False
        is_group = self._stanza_is_groupchat(stanza)
        sender_jid = self._sender_jid_from_stanza(stanza, is_group=is_group)
        return self._message_is_outgoing(stanza, sender_jid, is_group=is_group)

    @classmethod
    def _sender_jid_from_message_xml(cls, message: ET.Element, is_group: bool = False) -> str:
        from_jid = message.attrib.get("from", "")
        if not is_group:
            return cls._bare_jid(from_jid)

        participant_jid = cls._muc_user_item_jid(message)
        if participant_jid:
            return participant_jid

        return from_jid or cls._bare_jid(from_jid)

    @classmethod
    def _sender_name_from_message_xml(cls, message: ET.Element, is_group: bool = False) -> str:
        from_jid = message.attrib.get("from", "")
        if not is_group:
            return ""

        return display_label_from_jid(cls._jid_resource(from_jid) or from_jid)

    @staticmethod
    def _muc_user_item_jid(xml: ET.Element | None) -> str:
        if xml is None:
            return ""
        item = xml.find(f".//{{{MUC_USER_NS}}}item")
        if item is None:
            return ""

        return item.attrib.get("jid", "").strip()

    @staticmethod
    def _occupant_id_from_xml(xml: ET.Element | None) -> str:
        if xml is None:
            return ""
        occupant = xml.find("{urn:xmpp:occupant-id:0}occupant-id")
        return occupant.attrib.get("id", "").strip() if occupant is not None else ""

    @staticmethod
    def _bare_jid(jid: str) -> str:
        return jid.split("/", 1)[0]

    @classmethod
    def _room_stanza_id_from_xml(cls, xml: ET.Element | None, room_jid: str) -> str:
        if xml is None:
            return ""

        bare_room_jid = cls._bare_jid(room_jid)
        for stanza_id in xml.findall(f".//{{{STANZA_ID_NS}}}stanza-id"):
            if cls._bare_jid(stanza_id.attrib.get("by", "")) != bare_room_jid:
                continue
            return stanza_id.attrib.get("id", "").strip()

        return ""

    @staticmethod
    def _message_is_sticker(
        xml: ET.Element,
        *,
        media_kind: str = "",
        media_mime: str = "",
        media_filename: str = "",
        media_url: str = "",
    ) -> bool:
        if xml.find(f".//{{{STICKER_NS}}}sticker") is not None:
            return True

        return looks_like_bridge_sticker(
            media_kind=media_kind,
            media_mime=media_mime,
            media_filename=media_filename,
            media_url=media_url,
        )

    @staticmethod
    def _message_is_forwarded(xml: ET.Element) -> bool:
        return xml.find(f".//{{{WHATSAPP_FORWARDED_NS}}}forwarded") is not None

    @staticmethod
    def _reaction_update_from_xml(
        *,
        chat_jid: str,
        xml: ET.Element | None,
        sender_id: str,
        sender_name: str = "",
        sender_is_me: bool = False,
        is_group: bool = False,
        sent_at: datetime | None = None,
    ) -> ReactionUpdate | None:
        if xml is None or not chat_jid or not sender_id:
            return None

        reactions = xml.find(f".//{{{REACTIONS_NS}}}reactions")
        if reactions is None:
            return None
        target_id = reactions.attrib.get("id", "").strip()
        if not target_id:
            return None

        values = normalized_reactions(
            [
                reaction.text or ""
                for reaction in reactions.findall(f"{{{REACTIONS_NS}}}reaction")
            ]
        )
        return ReactionUpdate(
            chat_jid=chat_jid,
            target_id=target_id,
            sender_id=sender_id,
            reactions=values,
            sender_name=sender_name,
            sender_is_me=sender_is_me,
            is_group=is_group,
            sent_at=sent_at,
        )

    @staticmethod
    def _poll_from_xml(xml: ET.Element | None) -> Poll | None:
        if xml is None:
            return None

        poll = xml.find(f".//{{{WHATSAPP_POLL_NS}}}poll")
        if poll is None:
            return None

        poll_id = poll.attrib.get("id", "").strip()
        creator_jid = poll.attrib.get("creator", "").strip()
        title = poll.attrib.get("title", "").strip()
        options = tuple(
            option.text.strip()
            for option in poll.findall(f"{{{WHATSAPP_POLL_NS}}}option")
            if option.text and option.text.strip()
        )
        if not poll_id or not creator_jid or not title or not options:
            return None

        try:
            selectable_count = int(poll.attrib.get("max-selections", "1"))
        except ValueError:
            selectable_count = 1
        allows_multiple = poll.attrib.get("selection-mode", "single") == "multiple"
        selectable_count = (
            max(1, min(selectable_count, len(options))) if allows_multiple else 1
        )
        return Poll(
            poll_id=poll_id,
            title=title,
            options=options,
            creator_jid=creator_jid,
            creator_lid=poll.attrib.get("creator-lid", "").strip(),
            creator_is_me=poll.attrib.get("creator-is-me", "false").lower() == "true",
            selectable_count=selectable_count,
            allows_multiple=allows_multiple,
        )

    @staticmethod
    def _poll_update_from_xml(
        xml: ET.Element | None,
        *,
        voter_name: str = "",
    ) -> PollUpdate | None:
        if xml is None:
            return None

        update = xml.find(f".//{{{WHATSAPP_POLL_NS}}}poll-update")
        if update is None:
            return None

        poll_id = update.attrib.get("id", "").strip()
        voter_jid = update.attrib.get("voter", "").strip()
        voter_lid = update.attrib.get("voter-lid", "").strip()
        voter_is_me_value = update.attrib.get("voter-is-me", "false").strip().lower()
        if (
            not poll_id
            or (not voter_jid and not voter_lid)
            or voter_is_me_value not in {"true", "false"}
        ):
            return None

        option_hashes = tuple(
            option_hash
            for option in update.findall(f"{{{WHATSAPP_POLL_NS}}}option")
            if (
                option_hash := option.attrib.get("hash", "").strip().lower()
            )
            and len(option_hash) == 64
            and all(character in "0123456789abcdef" for character in option_hash)
        )
        if len(set(option_hashes)) != len(option_hashes) or len(option_hashes) > 12:
            return None

        return PollUpdate(
            poll_id=poll_id,
            voter_jid=voter_jid,
            voter_lid=voter_lid,
            voter_name=voter_name.strip(),
            voter_is_me=voter_is_me_value == "true",
            option_hashes=option_hashes,
        )

    @staticmethod
    def _jid_resource(jid: str) -> str:
        if "/" not in jid:
            return ""

        return jid.rsplit("/", 1)[-1]

    @staticmethod
    def _forwarded_message_from_xml(result: ET.Element) -> ET.Element | None:
        forwarded = result.find(f"{{{FORWARD_NS}}}forwarded")
        if forwarded is None:
            return None

        return forwarded.find(f"{{{CLIENT_NS}}}message")

    @staticmethod
    def _forwarded_delay_from_xml(result: ET.Element) -> datetime | None:
        forwarded = result.find(f"{{{FORWARD_NS}}}forwarded")
        if forwarded is None:
            return None

        for child in forwarded:
            if child.tag.endswith("}delay"):
                stamp = child.attrib.get("stamp", "")
                if not stamp:
                    return None
                try:
                    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                except ValueError:
                    return None

        return None

    def _chat_jid_from_mam_result(self, result: object) -> str:
        forwarded = result["mam_result"]["forwarded"]
        stanza = forwarded["stanza"]
        from_jid = stanza["from"]
        to_jid = stanza["to"]
        if str(from_jid.bare) == self.boundjid.bare:
            return str(to_jid.bare)

        if self._stanza_is_groupchat(stanza):
            return str(from_jid.bare)

        return str(from_jid.bare)

    @classmethod
    def _stanza_is_groupchat(cls, stanza: object) -> bool:
        try:
            if stanza["type"] == "groupchat":
                return True
        except Exception:
            pass

        try:
            return cls._jid_is_hash_group_chat(
                str(stanza["from"].bare)
            ) or cls._jid_is_hash_group_chat(
                str(stanza["to"].bare)
            )
        except Exception:
            return False

    @classmethod
    def _xml_message_addresses_groupchat(cls, message: ET.Element) -> bool:
        return cls._jid_is_hash_group_chat(
            cls._bare_jid(message.attrib.get("from", ""))
        ) or cls._jid_is_hash_group_chat(cls._bare_jid(message.attrib.get("to", "")))

    @classmethod
    def _sender_jid_from_stanza(cls, stanza: object, is_group: bool = False) -> str:
        if not is_group:
            return str(stanza["from"].bare)

        try:
            participant_jid = cls._muc_user_item_jid(stanza.xml)
        except Exception:
            participant_jid = ""
        if participant_jid:
            return participant_jid

        full_jid = str(stanza["from"] or "")
        if "/" in full_jid:
            return full_jid

        nick = cls._group_sender_nick_from_stanza(stanza)
        if nick:
            return nick

        return str(stanza["from"].bare)

    @classmethod
    def _sender_name_from_stanza(cls, stanza: object, is_group: bool = False) -> str:
        if not is_group:
            return ""

        nick = cls._group_sender_nick_from_stanza(stanza)
        if nick:
            return display_label_from_jid(nick)

        full_jid = str(stanza["from"] or "")
        return display_label_from_jid(full_jid)

    @staticmethod
    def _group_sender_nick_from_stanza(stanza: object) -> str:
        try:
            muc_nick = str(stanza["mucnick"] or "")
        except Exception:
            muc_nick = ""
        if muc_nick:
            return muc_nick

        resource = str(stanza["from"].resource or "")
        if resource:
            return resource

        return ""

    def _message_is_outgoing(
        self,
        stanza: object,
        sender_jid: str,
        is_group: bool = False,
    ) -> bool:
        if is_group:
            return self._group_sender_matches_local(
                sender_jid,
                self._group_sender_nick_from_stanza(stanza),
                group_jid=str(stanza["from"].bare),
                occupant_id=self._occupant_id_from_xml(getattr(stanza, "xml", None)),
            )

        return str(stanza["from"].bare) == self.boundjid.bare

    def _group_sender_matches_local(
        self, sender_jid: str, sender_nick: str, *, group_jid: str = "", occupant_id: str = "",
    ) -> bool:
        local_bare = str(self.boundjid.bare)
        if sender_jid and self._bare_jid(sender_jid) == local_bare:
            return True

        # A real, different JID wins over any coincidentally matching nickname.
        if sender_jid and "@" in sender_jid and self._bare_jid(sender_jid) != group_jid:
            return False
        own = getattr(self, "_own_group_occupants", {}).get(group_jid)
        if own is not None:
            full_jid, own_id = own
            if occupant_id and own_id:
                return occupant_id == own_id
            return sender_nick == self._jid_resource(full_jid)
        return BridgeXmppClient._same_display_label(sender_nick, self._muc_nick())

    @staticmethod
    def _same_display_label(first: str, second: str) -> bool:
        def normalize(value: str) -> str:
            folded = display_label_from_jid(value).casefold()
            return "".join(
                character
                for character in unicodedata.normalize("NFD", folded)
                if unicodedata.category(character) != "Mn"
            )

        return bool(normalize(first)) and normalize(first) == normalize(second)

    @staticmethod
    def _sent_at_from_mam_result(result: object) -> datetime | None:
        try:
            stamp = result["mam_result"]["forwarded"]["delay"]["stamp"]
        except Exception:
            return None

        if isinstance(stamp, datetime):
            return stamp

        if not stamp:
            return None

        try:
            return datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            return None

    @staticmethod
    def _sent_at_from_stanza_delay(stanza: object) -> datetime | None:
        for delay in stanza.xml.findall(f".//{{{DELAY_NS}}}delay"):
            stamp = delay.attrib.get("stamp", "")
            if not stamp:
                continue
            try:
                return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            except ValueError:
                continue

        return None

    @staticmethod
    def _message_body_from_mam_result(result: object) -> str:
        forwarded = result["mam_result"]["forwarded"]
        stanza = forwarded["stanza"]
        return str(stanza["body"] or "").strip()

    def _media_from_mam_result(self, result: object) -> tuple[str, str, str, str, int, float]:
        forwarded = result["mam_result"]["forwarded"]
        stanza = forwarded["stanza"]
        return self._media_from_stanza(stanza)

    def _mam_result_is_groupchat(self, result: object) -> bool:
        forwarded = result["mam_result"]["forwarded"]
        stanza = forwarded["stanza"]
        return self._stanza_is_groupchat(stanza)

    def _media_from_stanza(self, stanza: object) -> tuple[str, str, str, str, int, float]:
        body = str(stanza["body"] or "")
        media_url, media_kind, media_mime, media_filename, media_size, media_duration = (
            self._media_from_xml(stanza.xml)
        )
        if media_url:
            return media_url, media_kind, media_mime, media_filename, media_size, media_duration

        for url in self._urls_from_text(body):
            media_kind = self._media_kind_from_url(url)
            if media_kind in {"audio", "image", "video"}:
                return url, media_kind, "", self._filename_from_url(url), 0, 0.0

        return "", "", "", "", 0, 0.0

    @classmethod
    def _message_body_for_display(
        cls,
        body: str,
        media_url: str,
        media_kind: str,
        media_filename: str = "",
        media_size: int = 0,
        is_sticker: bool = False,
    ) -> str:
        body = body.strip()
        if not media_url:
            return body

        if is_sticker:
            description = "" if body == media_url else body
            if looks_like_sound_sticker(media_filename=media_filename, media_url=media_url):
                return sound_sticker_display_text(description)
            return sticker_display_text(description)

        # A message may contain prose followed by a URL. It is not an
        # attachment just because the URL has no familiar file extension.
        if body and body != media_url:
            return body

        match media_kind:
            case "audio":
                return "Mensaje de voz"
            case "image":
                label = "Foto"
            case "video":
                label = "Video"
            case _:
                label = "Archivo"

        metadata = []
        if media_filename:
            metadata.append(media_filename)
        if media_size > 0:
            metadata.append(cls._format_size(media_size))
        if metadata:
            return f"{label}: {', '.join(metadata)}"
        return label

    @classmethod
    def _message_display_parts(
        cls,
        body: str,
        media_url: str,
        media_kind: str,
        media_filename: str,
        media_size: int,
        xml: ET.Element,
        is_sticker: bool = False,
    ) -> tuple[str, str]:
        reply_quote = ""
        display_body = body
        fallback_bounds = cls._reply_fallback_bounds_from_xml(xml)
        if fallback_bounds is not None:
            start, end = fallback_bounds
            start = max(0, min(start, len(body)))
            end = max(start, min(end, len(body)))
            reply_quote = cls._reply_quote_from_fallback(body[start:end])
            display_body = f"{body[:start]}{body[end:]}".strip()
        else:
            quoted_body = cls._reply_parts_from_quoted_body(body)
            if quoted_body is not None:
                display_body, reply_quote = quoted_body

        if is_sticker and (not display_body or display_body == media_url):
            display_body = cls._file_description_from_xml(xml)

        return cls._message_body_for_display(
            display_body,
            media_url,
            media_kind,
            media_filename,
            media_size,
            is_sticker=is_sticker,
        ), reply_quote

    @staticmethod
    def _file_description_from_xml(xml: ET.Element) -> str:
        for namespace in (FILE_METADATA_NS, JINGLE_FILE_TRANSFER_NS):
            node = xml.find(f".//{{{namespace}}}desc")
            if node is not None and node.text:
                description = node.text.strip()
                if description:
                    return description[:1000]
        return ""

    @staticmethod
    def _reply_fallback_bounds_from_xml(xml: ET.Element) -> tuple[int, int] | None:
        for fallback in xml.findall(f".//{{{FALLBACK_NS}}}fallback"):
            if fallback.attrib.get("for") != REPLY_NS:
                continue

            body = fallback.find(f"{{{FALLBACK_NS}}}body")
            if body is None:
                continue

            try:
                start = int(body.attrib.get("start", "0"))
                end = int(body.attrib["end"])
            except (KeyError, ValueError):
                continue

            return start, end

        return None

    @staticmethod
    def _reply_quote_from_fallback(fallback_text: str) -> str:
        quote_lines: list[str] = []
        for line in fallback_text.splitlines():
            line = line.strip()
            if line.startswith(">"):
                line = line[1:].lstrip()
            if line:
                quote_lines.append(line)

        if len(quote_lines) > 1 and quote_lines[0].endswith(":"):
            quote_lines = quote_lines[1:]

        return " ".join(quote_lines).strip()

    @classmethod
    def _reply_parts_from_quoted_body(cls, body: str) -> tuple[str, str] | None:
        lines = body.splitlines()
        quote_lines: list[str] = []
        body_start = 0
        saw_quote = False
        for index, line in enumerate(lines):
            stripped = line.strip()
            if not stripped:
                if saw_quote:
                    body_start = index + 1
                    break
                continue
            if stripped.startswith(">"):
                saw_quote = True
                quote_lines.append(stripped[1:].lstrip())
                body_start = index + 1
                continue
            if saw_quote:
                body_start = index
            break

        quote = cls._reply_quote_from_fallback("\n".join(quote_lines))
        if not quote:
            return None

        display_body = "\n".join(lines[body_start:]).strip()
        return display_body or body, quote

    @classmethod
    def _media_from_xml(cls, xml: ET.Element) -> tuple[str, str, str, str, int, float]:
        media_mime = cls._media_mime_from_xml(xml)
        media_filename = cls._media_filename_from_xml(xml)
        media_size = cls._media_size_from_xml(xml)
        media_duration = cls._media_duration_from_xml(xml)

        for url_node in xml.findall(f".//{{{OOB_NS}}}url"):
            url = (url_node.text or "").strip()
            media_kind = cls._media_kind_from_mime_or_url(media_mime, url)
            if media_kind:
                return (
                    url,
                    media_kind,
                    media_mime,
                    media_filename or cls._filename_from_url(url),
                    media_size,
                    media_duration,
                )

        for node in xml.iter():
            for attribute in ("uri", "url", "target", "src", "href"):
                url = node.attrib.get(attribute, "").strip()
                if not url.startswith(("http://", "https://")):
                    continue

                media_kind = cls._media_kind_from_mime_or_url(media_mime, url)
                if media_kind:
                    filename = media_filename or cls._filename_from_url(url)
                    return url, media_kind, media_mime, filename, media_size, media_duration

        return "", "", media_mime, media_filename, media_size, media_duration

    @staticmethod
    def _media_mime_from_xml(xml: ET.Element) -> str:
        for node in xml.iter():
            local_name = node.tag.rsplit("}", 1)[-1]
            if local_name in {"media-type", "mime-type"} and node.text:
                return node.text.strip()
            for attribute in ("media-type", "mime-type", "content-type"):
                value = node.attrib.get(attribute, "").strip()
                if value:
                    return value

        return ""

    @staticmethod
    def _media_filename_from_xml(xml: ET.Element) -> str:
        for node in xml.iter():
            local_name = node.tag.rsplit("}", 1)[-1]
            if local_name == "name" and node.text:
                return node.text.strip()
            for attribute in ("name", "filename"):
                value = node.attrib.get(attribute, "").strip()
                if value:
                    return value

        return ""

    @classmethod
    def _media_size_from_xml(cls, xml: ET.Element) -> int:
        for node in xml.iter():
            local_name = node.tag.rsplit("}", 1)[-1]
            if local_name in {"size", "file-size", "length"} and node.text:
                size = cls._int_or_zero(node.text.strip())
                if size > 0:
                    return size
            for attribute in ("size", "file-size", "length", "content-length"):
                size = cls._int_or_zero(node.attrib.get(attribute, "").strip())
                if size > 0:
                    return size

        return 0

    @classmethod
    def _media_duration_from_xml(cls, xml: ET.Element) -> float:
        for node in xml.iter():
            local_name = node.tag.rsplit("}", 1)[-1]
            if local_name in {"duration", "playtime"} and node.text:
                duration = cls._float_or_zero(node.text.strip())
                if duration > 0:
                    return duration
            for attribute in ("duration", "playtime"):
                duration = cls._float_or_zero(node.attrib.get(attribute, "").strip())
                if duration > 0:
                    return duration

        return 0.0

    @staticmethod
    def _float_or_zero(value: str) -> float:
        try:
            return float(value)
        except ValueError:
            return 0.0

    @staticmethod
    def _urls_from_text(text: str) -> list[str]:
        return [match.group(0).rstrip(").,;]") for match in URL_PATTERN.finditer(text)]

    @classmethod
    def _media_kind_from_mime_or_url(cls, mime: str, url: str) -> str:
        normalized_mime = mime.split(";", 1)[0].strip().lower()
        if normalized_mime.startswith("audio/"):
            return "audio"
        if normalized_mime.startswith("image/"):
            return "image"
        if normalized_mime.startswith("video/"):
            return "video"

        return cls._media_kind_from_url(url)

    @staticmethod
    def _media_kind_from_url(url: str) -> str:
        path = urlparse(url).path.lower()
        if path.endswith(AUDIO_EXTENSIONS):
            return "audio"
        if path.endswith(IMAGE_EXTENSIONS):
            return "image"
        if path.endswith(VIDEO_EXTENSIONS):
            return "video"

        return "file" if path else ""

    @staticmethod
    def _filename_from_url(url: str) -> str:
        path = urlparse(url).path.rstrip("/")
        if not path:
            return ""

        return path.rsplit("/", 1)[-1]

    @staticmethod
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

    @staticmethod
    def _int_or_zero(value: str) -> int:
        try:
            return int(value)
        except ValueError:
            return 0

    @staticmethod
    def _roster_item_name(item: object) -> str:
        if isinstance(item, dict):
            return str(item.get("name") or "")

        try:
            return str(item["name"] or "")
        except (KeyError, TypeError):
            return ""

    @staticmethod
    def _mime_type_for_file(file_path: Path) -> str:
        suffix = file_path.suffix.lower()
        if suffix in EXPLICIT_MIME_TYPES:
            return EXPLICIT_MIME_TYPES[suffix]

        return mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"

    async def send_file(
        self,
        to_jid: str,
        path: str,
        is_group: bool = False,
        view_once: bool = False,
        as_sticker: bool = False,
        reply_to_jid: str = "",
        reply_to_id: str = "",
        reply_quote: str = "",
        sticker_description: str = "",
        copy_sticker: bool = False,
        as_sticker_pack: bool = False,
        as_voice_note: bool = False,
        message_id: str = "",
        upload_progress: UploadProgress | None = None,
        before_submit: Callable[[], None] | None = None,
    ) -> Message:
        file_path = Path(path)
        if not file_path.exists():
            raise FileNotFoundError(path)

        if as_sticker_pack:
            if as_sticker or view_once or file_path.suffix.lower() != ".canstickers":
                raise ValueError("El paquete nativo debe ser un archivo .canstickers.")
            # Re-query: a running client may have just upgraded its local bridge.
            component = to_jid.split("/", 1)[0].split("@")[-1]
            info = await self["xep_0030"].get_info(jid=component, cached=False, timeout=10)
            features = {node.attrib.get("var") for node in
                        info.xml.findall(f".//{{{DISCO_INFO_NS}}}feature")}
            if "urn:can:sticker-pack:0" not in features:
                raise ValueError(
                    "Este puente no permite paquetes nativos. Actualízalo a v30 o posterior; "
                    "puedes exportar el paquete desde la biblioteca mientras tanto."
                )
            if not 0 < file_path.stat().st_size <= 32 * 1024 * 1024:
                raise ValueError("El paquete nativo no puede superar 32 MiB.")

        if is_group:
            self._join_group_chat(to_jid)
        mime = self._mime_type_for_file(file_path)
        if as_sticker_pack:
            mime = "application/x-can-sticker-pack"
        media_kind = self._media_kind_from_mime_or_url(mime, file_path.name) or "file"
        if as_voice_note and (media_kind != "audio" or as_sticker or as_sticker_pack):
            raise ValueError("Las notas de voz deben ser archivos de audio.")
        if view_once and not as_voice_note:
            raise ValueError("La reproducción única sólo está disponible para notas de voz.")
        audio_mode = ""
        bridge_audio_mode = False
        if media_kind == "audio":
            audio_mode = "voice" if as_voice_note else (
                "audio" if file_path.suffix.lower() == ".mp3" else "document"
            )
            if not as_voice_note:
                if not 0 < file_path.stat().st_size <= MAX_AUDIO_ATTACHMENT_BYTES:
                    raise ValueError(
                        "El audio adjunto debe contener datos y no puede superar 64 MiB."
                    )
                # Never silently fall back to the bridge's legacy voice conversion.
                component = to_jid.split("/", 1)[0].split("@")[-1]
                bridge_audio_mode = BridgeXmppClient._is_probable_whatsapp_bridge_jid(component)
                if bridge_audio_mode:
                    info = await self["xep_0030"].get_info(jid=component, cached=False, timeout=10)
                    features = {
                        node.attrib.get("var")
                        for node in info.xml.findall(f".//{{{DISCO_INFO_NS}}}feature")
                    }
                    if CAN_AUDIO_MODE_NS not in features:
                        raise UnsupportedAudioModeError(
                            "Este puente no permite enviar audios adjuntos sin convertirlos "
                            "en notas de voz. Necesita la actualización de modos de audio v31. "
                            "El archivo no se ha enviado."
                        )
        if as_sticker and media_kind != "image":
            raise ValueError("Los stickers deben ser archivos de imagen.")
        source_path = file_path
        if as_sticker:
            file_path = await asyncio.to_thread(
                prepare_outgoing_sticker, file_path, copy_compatible=copy_sticker
            )
            mime = "image/webp"
        upload_mime = mime
        if as_voice_note:
            file_path = await asyncio.to_thread(convert_to_voice_note, file_path)
            mime = VOICE_NOTE_MIME
            upload_mime = VOICE_NOTE_UPLOAD_MIME

        size = file_path.stat().st_size
        duration = (
            await asyncio.to_thread(media_duration_seconds, file_path)
            if media_kind == "audio" else 0.0
        )
        upload_filename = sanitize_upload_filename(file_path.name)
        try:
            upload_options = {"progress": upload_progress} if upload_progress else {}
            get_url = await self._upload_file(
                file_path,
                size=size,
                content_type=upload_mime,
                timeout=60,
                filename=upload_filename,
                **upload_options,
            )
        except (Exception, asyncio.CancelledError):
            if as_voice_note:
                delete_temporary_voice_note(file_path)
            if as_sticker and file_path != source_path:
                file_path.unlink(missing_ok=True)
            raise

        message_type = "groupchat" if is_group else "chat"
        message = self.make_message(mto=to_jid, mbody=get_url, mtype=message_type)
        if message_id:
            message["id"] = message_id
        if view_once and media_kind == "audio":
            message["thread"] = "urn:marco-ml:whatsapp:view-once:0"
        elif bridge_audio_mode:
            message["thread"] = f"{CAN_AUDIO_MODE_NS}:{audio_mode}"
        if as_sticker:
            message.append(ET.Element(f"{{{STICKER_NS}}}sticker"))
        message_id = str(message["id"] or "")
        self._append_file_metadata(
            message,
            url=get_url,
            filename=upload_filename,
            size=size,
            mime=mime,
            media_kind=media_kind,
            duration=duration,
            description=sticker_description if as_sticker else "",
            audio_mode=audio_mode,
        )
        self._append_reply_metadata(
            message,
            reply_to_jid=reply_to_jid,
            reply_to_id=reply_to_id,
            reply_quote=reply_quote,
        )
        if before_submit:
            before_submit()
        message.send()
        body = self._message_body_for_display(
            "",
            get_url,
            media_kind,
            file_path.name,
            size,
            is_sticker=as_sticker,
        )
        return Message(
            chat_jid=to_jid,
            sender_jid="Yo",
            body=body,
            sent_at=datetime.now().astimezone(),
            outgoing=True,
            audio_url=get_url if media_kind == "audio" else "",
            media_url=get_url,
            media_kind=media_kind,
            media_mime=mime,
            media_filename=file_path.name,
            media_size=size,
            media_duration_seconds=duration,
            media_local_path=str(file_path),
            is_sticker=as_sticker,
            message_id=message_id,
            media_alt_text=sticker_description if as_sticker else "",
            chat_is_group=is_group,
            reply_quote=reply_quote,
            reply_to_jid=reply_to_jid,
            reply_to_id=reply_to_id,
            delivery_state="sent",
        )

    @staticmethod
    def _append_reply_metadata(
        message: object,
        *,
        reply_to_jid: str,
        reply_to_id: str,
        reply_quote: str,
    ) -> None:
        if not reply_to_id:
            return

        message.append(
            ET.Element(
                f"{{{REPLY_NS}}}reply",
                {
                    "to": reply_to_jid,
                    "id": reply_to_id,
                },
            )
        )
        if not reply_quote:
            return

        quoted = "\n".join(
            f"> {line.strip()}"
            for line in reply_quote.splitlines()
            if line.strip()
        )
        if not quoted:
            return
        quoted = f"{quoted}\n"
        message["body"] = quoted + str(message["body"] or "")
        fallback = ET.Element(
            f"{{{FALLBACK_NS}}}fallback",
            {"for": REPLY_NS},
        )
        ET.SubElement(
            fallback,
            f"{{{FALLBACK_NS}}}body",
            {"start": "0", "end": str(len(quoted))},
        )
        message.append(fallback)

    async def send_audio_file(self, to_jid: str, path: str, is_group: bool = False) -> Message:
        return await self.send_file(to_jid, path, is_group=is_group)

    async def _upload_file(
        self,
        file_path: Path,
        size: int,
        content_type: str,
        timeout: int,
        progress: UploadProgress | None = None,
        filename: str | None = None,
    ) -> str:
        upload = self["xep_0363"]
        if upload.upload_service is None:
            upload.upload_service = self._preferred_upload_service()

        try:
            return await self._upload_file_with_default_resolver(
                upload,
                file_path,
                size=size,
                content_type=content_type,
                timeout=timeout,
                progress=progress,
                filename=filename,
            )
        except ClientConnectorError as exc:
            if not is_dns_resolution_error(exc):
                raise

        await asyncio.sleep(0.5)
        for attempt in range(2):
            try:
                return await upload_file_with_system_resolver(
                    upload,
                    file_path,
                    size=size,
                    content_type=content_type,
                    timeout=timeout,
                    progress=progress,
                    filename=filename,
                )
            except (IqError, IqTimeout):
                if attempt > 0:
                    raise
            except ClientConnectorError as exc:
                if attempt > 0 or not is_dns_resolution_error(exc):
                    raise
            await asyncio.sleep(1.0)

        raise RuntimeError("No se pudo completar la subida del archivo.")

    @staticmethod
    async def _upload_file_with_default_resolver(
        upload: object,
        file_path: Path,
        *,
        size: int,
        content_type: str,
        timeout: int,
        progress: UploadProgress | None = None,
        filename: str | None = None,
    ) -> str:
        for attempt in range(2):
            try:
                return await upload_file_with_system_resolver(
                    upload,
                    file_path,
                    size=size,
                    content_type=content_type,
                    timeout=timeout,
                    progress=progress,
                    system_resolver=False,
                    filename=filename,
                )
            except (IqError, IqTimeout):
                if attempt > 0:
                    raise

        raise RuntimeError("No se pudo solicitar un espacio para subir el archivo.")

    def _preferred_upload_service(self) -> str:
        domain = str(self.boundjid.bare).split("@", 1)[-1] or self.settings.jid.split("@", 1)[-1]
        return f"upload.{domain}"

    @staticmethod
    def _append_file_metadata(
        message: object,
        url: str,
        filename: str,
        size: int,
        mime: str,
        media_kind: str,
        duration: float = 0.0,
        description: str = "",
        audio_mode: str = "",
    ) -> None:
        oob = ET.Element(f"{{{OOB_NS}}}x")
        url_node = ET.SubElement(oob, f"{{{OOB_NS}}}url")
        url_node.text = url
        message.append(oob)

        disposition = "inline" if media_kind in {"audio", "image", "video"} else "attachment"
        if audio_mode == "document":
            disposition = "attachment"
        audio_description = "Audio file" if audio_mode in {"audio", "document"} else "Voice message"
        file_sharing = ET.Element(f"{{{SFS_NS}}}file-sharing", {"disposition": disposition})
        file_node = ET.SubElement(file_sharing, f"{{{FILE_METADATA_NS}}}file")
        media_type = ET.SubElement(file_node, f"{{{FILE_METADATA_NS}}}media-type")
        media_type.text = mime
        name = ET.SubElement(file_node, f"{{{FILE_METADATA_NS}}}name")
        name.text = filename
        if description.strip() or media_kind == "audio":
            desc = ET.SubElement(file_node, f"{{{FILE_METADATA_NS}}}desc")
            desc.text = description.strip() or audio_description
            if media_kind == "audio" and duration > 0:
                duration_node = ET.SubElement(file_node, f"{{{FILE_METADATA_NS}}}duration")
                duration_node.text = str(round(duration, 3))
        size_node = ET.SubElement(file_node, f"{{{FILE_METADATA_NS}}}size")
        size_node.text = str(size)
        sources = ET.SubElement(file_sharing, f"{{{SFS_NS}}}sources")
        ET.SubElement(sources, f"{{{URL_DATA_NS}}}url-data", {"target": url})
        message.append(file_sharing)

        fallback = ET.Element(f"{{{FALLBACK_NS}}}fallback", {"for": SFS_NS})
        ET.SubElement(fallback, f"{{{FALLBACK_NS}}}body")
        message.append(fallback)

        sims_reference = ET.Element(
            f"{{{REFERENCE_NS}}}reference",
            {"type": "data", "uri": url},
        )
        media_sharing = ET.SubElement(sims_reference, f"{{{SIMS_NS}}}media-sharing")
        sims_file = ET.SubElement(media_sharing, f"{{{JINGLE_FILE_TRANSFER_NS}}}file")
        sims_media_type = ET.SubElement(sims_file, f"{{{JINGLE_FILE_TRANSFER_NS}}}media-type")
        sims_media_type.text = mime
        sims_name = ET.SubElement(sims_file, f"{{{JINGLE_FILE_TRANSFER_NS}}}name")
        sims_name.text = filename
        if description.strip() or media_kind == "audio":
            sims_desc = ET.SubElement(sims_file, f"{{{JINGLE_FILE_TRANSFER_NS}}}desc")
            sims_desc.text = description.strip() or audio_description
            if media_kind == "audio" and duration > 0:
                sims_duration = ET.SubElement(
                    sims_file,
                    f"{{{JINGLE_FILE_TRANSFER_NS}}}duration",
                )
                sims_duration.text = str(round(duration, 3))
        sims_size = ET.SubElement(sims_file, f"{{{JINGLE_FILE_TRANSFER_NS}}}size")
        sims_size.text = str(size)
        sims_sources = ET.SubElement(media_sharing, f"{{{SIMS_NS}}}sources")
        ET.SubElement(
            sims_sources,
            f"{{{REFERENCE_NS}}}reference",
            {"type": "data", "uri": url},
        )
        message.append(sims_reference)


class XmppService:
    def __init__(self, emit: EventHandler) -> None:
        self._emit = emit
        self._client: BridgeXmppClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._file_transfers: dict[str, _FileTransfer] = {}
        self._file_transfer_tasks: set[asyncio.Task] = set()
        self._file_transfer_lock: asyncio.Lock | None = None
        self._file_transfer_profile: tuple[str, str, int] | None = None

    def connect(self, settings: ConnectionSettings, password: str) -> None:
        self._file_transfer_profile = (settings.jid, settings.host, settings.port)
        if self._thread and self._thread.is_alive():
            self.disconnect()

        self._thread = threading.Thread(
            target=self._run_client,
            args=(settings, password),
            daemon=True,
        )
        self._thread.start()

    def disconnect(self) -> None:
        if self._client and self._loop:
            self._loop.call_soon_threadsafe(self._cancel_file_transfers)
            self._loop.call_soon_threadsafe(self._client.request_disconnect)

    def _cancel_file_transfers(self) -> None:
        for task in tuple(self._file_transfer_tasks):
            task.cancel()

    @staticmethod
    def _file_transfer_account(client: object) -> tuple[str, str, int]:
        settings = getattr(client, "settings", None)
        return (
            str(getattr(settings, "jid", "")),
            str(getattr(settings, "host", "")),
            int(getattr(settings, "port", 0)),
        )

    def _emit_file_transfer(self, transfer: _FileTransfer, percent: int = 0) -> None:
        filename = sanitize_upload_filename(Path(transfer.path).name)
        self._emit(FileTransferUpdated(
            chat_jid=transfer.chat_jid, transfer_id=transfer.transfer_id,
            filename=filename, state=transfer.state, percent=percent,
            size=transfer.size, detail=transfer.detail,
            is_group=bool(transfer.options.get("is_group")), account_jid=transfer.account[0],
            reply_to_jid=str(transfer.options.get("reply_to_jid", "")),
            reply_to_id=str(transfer.options.get("reply_to_id", "")),
            reply_quote=str(transfer.options.get("reply_quote", "")),
        ))

    def _new_file_transfer(
        self, chat_jid: str, path: str, options: dict[str, object],
    ) -> _FileTransfer:
        transfer = _FileTransfer(
            uuid.uuid4().hex, chat_jid, str(Path(path).absolute()), options,
            self._file_transfer_account(self._client),
        )
        self._file_transfers[transfer.transfer_id] = transfer
        self._file_transfer_profile = transfer.account
        self._emit_file_transfer(transfer)
        return transfer

    async def _send_file_transfer(self, transfer: _FileTransfer, client: object) -> bool:
        if self._file_transfer_lock is None:
            self._file_transfer_lock = asyncio.Lock()
        try:
            async with self._file_transfer_lock:
                if client is not self._client or not client:
                    raise ConnectionError("La conexión cambió antes del envío.")
                if hasattr(client, "is_connected") and not client.is_connected():
                    raise ConnectionError("No hay conexión XMPP.")
                stat = await asyncio.to_thread(Path(transfer.path).stat)
                fingerprint = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
                if transfer.fingerprint is not None and transfer.fingerprint != fingerprint:
                    raise ValueError("El archivo cambió; adjúntalo de nuevo para enviarlo.")
                transfer.fingerprint = fingerprint
                transfer.size = stat.st_size
                transfer.state, transfer.detail = "uploading", ""
                self._emit_file_transfer(transfer)

                def progress(sent: int, total: int) -> None:
                    percent = min(99, sent * 100 // max(1, total))
                    self._emit_file_transfer(transfer, percent)

                def before_submit() -> None:
                    if client is not self._client or (
                        hasattr(client, "is_connected") and not client.is_connected()
                    ):
                        raise ConnectionError("La conexión cambió antes del envío.")
                    current = Path(transfer.path).stat()
                    if (
                        current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns,
                    ) != transfer.fingerprint:
                        raise ValueError("El archivo cambió; adjúntalo de nuevo para enviarlo.")
                    transfer.submitted = True
                    transfer.state = "sending"
                    self._emit_file_transfer(transfer, 100)

                message = await client.send_file(
                    transfer.chat_jid, transfer.path, **transfer.options,
                    message_id=transfer.transfer_id, upload_progress=progress,
                    before_submit=before_submit,
                )
                transfer.state = "sent"
                self._file_transfers.pop(transfer.transfer_id, None)
                self._emit(MessageReceived(message))
                return True
        except (Exception, asyncio.CancelledError) as exc:
            transfer.state = "uncertain" if transfer.submitted else "failed"
            transfer.detail = (
                "No se pudo confirmar el envío. Comprueba WhatsApp antes de reenviar."
                if transfer.submitted else _format_file_send_error(exc)
            )
            self._emit_file_transfer(transfer)
            if isinstance(exc, asyncio.CancelledError):
                raise
            return False

    def file_transfer_is_current(self, transfer_id: str) -> bool:
        transfer = self._file_transfers.get(transfer_id)
        profile = (
            self._file_transfer_account(self._client)
            if self._client else self._file_transfer_profile
        )
        return bool(
            transfer and transfer.account == profile
        )

    def retry_file_transfer(self, transfer_id: str) -> bool:
        transfer = self._file_transfers.get(transfer_id)
        client, loop = self._client, self._loop
        if (
            not transfer or transfer.state != "failed" or not client or not loop
            or transfer.account != self._file_transfer_account(client)
            or (hasattr(client, "is_connected") and not client.is_connected())
        ):
            return False
        transfer.state, transfer.detail = "queued", ""
        self._emit_file_transfer(transfer)
        self._schedule_file_transfers([transfer], client, loop, batch=False)
        return True

    def _schedule_file_transfers(
        self, transfers: list[_FileTransfer], client: object, loop: object, *, batch: bool,
    ) -> None:
        async def send() -> None:
            succeeded = 0
            try:
                for transfer in transfers:
                    succeeded += await self._send_file_transfer(transfer, client)
            except asyncio.CancelledError:
                for transfer in transfers:
                    if transfer.state == "queued":
                        transfer.state = "failed"
                        transfer.detail = "La subida se canceló al desconectar."
                        self._emit_file_transfer(transfer)
            if batch:
                detail = next((item.detail for item in transfers if item.detail), "")
                self._emit(FileBatchCompleted(
                    transfers[0].chat_jid, len(transfers), succeeded,
                    len(transfers) - succeeded, detail,
                ))

        def schedule() -> None:
            task = loop.create_task(send())
            if task is not None:
                self._file_transfer_tasks.add(task)
                task.add_done_callback(self._file_transfer_tasks.discard)

        try:
            loop.call_soon_threadsafe(schedule)
        except RuntimeError:
            for transfer in transfers:
                transfer.state, transfer.detail = "failed", "La conexión terminó antes del envío."
                self._emit_file_transfer(transfer)

    def send_message(
        self,
        to_jid: str,
        body: str,
        is_group: bool = False,
        message_id: str = "",
        mentions: list[MentionReference] | None = None,
        ephemeral: bool = False,
        expected_account: str = "",
        on_deferred: Callable[[], None] | None = None,
        authorization: Callable[[], bool] | None = None,
        retry_with_authorization: bool = False,
    ) -> None:
        if not self._client or not self._loop:
            if expected_account and on_deferred:
                on_deferred()
                return
            if message_id:
                self._emit(
                    MessageDeliveryUpdated(
                        chat_jid=to_jid,
                        message_id=message_id,
                        delivery_state="failed",
                        detail="No hay una conexión XMPP activa.",
                    )
                )
            self._emit(XmppError("No hay una conexión XMPP activa."))
            return

        def send() -> None:
            if authorization is not None and not authorization():
                if on_deferred:
                    on_deferred()
                return
            if (
                expected_account
                and on_deferred
                and (
                    not self._client
                    or str(self._client.boundjid.bare) != expected_account
                    or not self._client.is_connected()
                )
            ):
                on_deferred()
                return
            if self._client:
                try:
                    if expected_account and str(self._client.boundjid.bare) != expected_account:
                        raise ValueError("La cuenta cambió antes del envío.")
                    if is_group:
                        self._client._join_group_chat(to_jid)
                    message_type = "groupchat" if is_group else "chat"
                    msg = self._client.make_message(mto=to_jid, mbody=body, mtype=message_type)
                    if message_id:
                        msg["id"] = message_id
                    if ephemeral:
                        msg.append(ET.Element(f"{{{XMPP_HINTS_NS}}}no-store"))
                        msg.append(ET.Element(f"{{{XMPP_HINTS_NS}}}no-copy"))
                    else:
                        self._append_mentions(msg, mentions or [])
                        self._request_delivery_updates(msg, message_type)
                        if authorization is None or retry_with_authorization:
                            tracked_client = self._client

                            def retry_send() -> None:
                                if (
                                    self._client is not tracked_client
                                    or expected_account
                                    and str(tracked_client.boundjid.bare) != expected_account
                                    or authorization is not None and not authorization()
                                ):
                                    raise ValueError(
                                        "El envío perdió su cuenta, conexión o permiso."
                                    )
                                msg.send()

                            self._client.track_transient_message_retry(
                                to_jid,
                                message_id,
                                retry_send if retry_with_authorization else msg.send,
                            )
                    if authorization is not None and not authorization():
                        if on_deferred:
                            on_deferred()
                        return
                    msg.send()
                    if message_id:
                        self._emit(
                            MessageDeliveryUpdated(
                                chat_jid=to_jid,
                                message_id=message_id,
                                delivery_state="sent",
                            )
                        )
                except Exception as exc:
                    if message_id:
                        self._emit(
                            MessageDeliveryUpdated(
                                chat_jid=to_jid,
                                message_id=message_id,
                                delivery_state="failed",
                                detail=f"No se pudo enviar el mensaje: {exc}",
                            )
                        )
                    self._emit(XmppError(f"No se pudo enviar el mensaje: {exc}"))

        self._loop.call_soon_threadsafe(send)

    def send_reply(
        self,
        to_jid: str,
        body: str,
        reply_to_jid: str,
        reply_to_id: str,
        fallback_end: int = 0,
        is_group: bool = False,
        message_id: str = "",
        mentions: list[MentionReference] | None = None,
        reply_quote: str = "",
    ) -> None:
        if not self._client or not self._loop:
            if message_id:
                self._emit(
                    MessageDeliveryUpdated(
                        chat_jid=to_jid,
                        message_id=message_id,
                        delivery_state="failed",
                        detail="No hay una conexión XMPP activa.",
                    )
                )
            self._emit(XmppError("No hay una conexión XMPP activa."))
            return

        def send() -> None:
            if not self._client:
                return

            try:
                if is_group:
                    self._client._join_group_chat(to_jid)
                message_type = "groupchat" if is_group else "chat"
                msg = self._client.make_message(mto=to_jid, mbody=body, mtype=message_type)
                if message_id:
                    msg["id"] = message_id
                self._append_mentions(msg, mentions or [])
                self._request_delivery_updates(msg, message_type)
                if reply_quote.strip():
                    # WhatsApp renders the quote from its body; without this
                    # fallback the bridge sends an empty quoted message.
                    BridgeXmppClient._append_reply_metadata(
                        msg,
                        reply_to_jid=reply_to_jid,
                        reply_to_id=reply_to_id,
                        reply_quote=reply_quote,
                    )
                elif reply_to_id:
                    msg.append(
                        ET.Element(
                            f"{{{REPLY_NS}}}reply",
                            {
                                "to": reply_to_jid,
                                "id": reply_to_id,
                            },
                        )
                    )
                if fallback_end > 0 and not reply_quote.strip():
                    fallback = ET.Element(
                        f"{{{FALLBACK_NS}}}fallback",
                        {"for": REPLY_NS},
                    )
                    ET.SubElement(
                        fallback,
                        f"{{{FALLBACK_NS}}}body",
                        {"start": "0", "end": str(fallback_end)},
                    )
                    msg.append(fallback)
                self._client.track_transient_message_retry(
                    to_jid,
                    message_id,
                    msg.send,
                )
                msg.send()
                if message_id:
                    self._emit(
                        MessageDeliveryUpdated(
                            chat_jid=to_jid,
                            message_id=message_id,
                            delivery_state="sent",
                        )
                    )
            except Exception as exc:
                if message_id:
                    self._emit(
                        MessageDeliveryUpdated(
                            chat_jid=to_jid,
                            message_id=message_id,
                            delivery_state="failed",
                            detail=f"No se pudo enviar la respuesta: {exc}",
                        )
                    )
                self._emit(XmppError(f"No se pudo enviar la respuesta: {exc}"))

        self._loop.call_soon_threadsafe(send)

    def correct_message(
        self,
        to_jid: str,
        body: str,
        original_message_id: str,
        is_group: bool = False,
        reply_to_jid: str = "",
        reply_to_id: str = "",
    ) -> None:
        if not self._client or not self._loop:
            self._emit(XmppError("No hay una conexión XMPP activa."))
            return

        if not original_message_id:
            self._emit(XmppError("No se puede editar: el mensaje no tiene ID XMPP."))
            return

        def send() -> None:
            if not self._client:
                return

            try:
                if is_group:
                    self._client._join_group_chat(to_jid)
                message_type = "groupchat" if is_group else "chat"
                msg = self._client.make_message(mto=to_jid, mbody=body, mtype=message_type)
                msg["id"] = f"cliente-xmpp-{uuid.uuid4().hex}"
                if reply_to_id:
                    msg.append(
                        ET.Element(
                            f"{{{REPLY_NS}}}reply",
                            {
                                "to": reply_to_jid,
                                "id": reply_to_id,
                            },
                        )
                    )
                msg.append(
                    ET.Element(
                        f"{{{MESSAGE_CORRECT_NS}}}replace",
                        {"id": original_message_id},
                    )
                )
                self._request_delivery_updates(msg, message_type)
                msg.send()
            except Exception as exc:
                self._emit(XmppError(f"No se pudo editar el mensaje: {exc}"))

        self._loop.call_soon_threadsafe(send)

    @staticmethod
    def _append_mentions(msg: object, mentions: list[MentionReference]) -> None:
        for mention in mentions:
            if not mention.participant_jid or mention.start < 0 or mention.end <= mention.start:
                continue
            msg.append(
                ET.Element(
                    f"{{{REFERENCE_NS}}}reference",
                    {
                        "type": "mention",
                        "uri": f"xmpp:{mention.participant_jid}",
                        "begin": str(mention.start),
                        "end": str(mention.end),
                    },
                )
            )

    @staticmethod
    def _append_message_flags(
        msg: object,
        *,
        is_sticker: bool = False,
        is_forwarded: bool = False,
    ) -> None:
        if is_sticker:
            msg.append(ET.Element(f"{{{STICKER_NS}}}sticker"))
        if is_forwarded:
            msg.append(ET.Element(f"{{{WHATSAPP_FORWARDED_NS}}}forwarded"))

    @staticmethod
    def _request_delivery_updates(msg: object, message_type: str) -> None:
        if message_type != "groupchat":
            msg["request_receipt"] = True
        try:
            msg.enable("markable")
        except Exception:
            marker = ET.Element(f"{{{CHAT_MARKERS_NS}}}markable")
            msg.append(marker)

    def send_reaction(
        self,
        to_jid: str,
        message_id: str,
        reaction: str,
        is_group: bool = False,
    ) -> None:
        if not self._client or not self._loop:
            self._emit(XmppError("No hay una conexión XMPP activa."))
            return

        if not message_id:
            self._emit(XmppError("No se puede reaccionar: el mensaje no tiene ID XMPP."))
            return

        def send() -> None:
            if not self._client:
                return

            if is_group:
                self._client._join_group_chat(to_jid)
            message_type = "groupchat" if is_group else "chat"
            msg = self._client.make_message(mto=to_jid, mtype=message_type)
            reactions = ET.Element(f"{{{REACTIONS_NS}}}reactions", {"id": message_id})
            reaction_node = ET.SubElement(reactions, f"{{{REACTIONS_NS}}}reaction")
            reaction_node.text = reaction
            msg.append(reactions)
            msg.send()

        self._loop.call_soon_threadsafe(send)

    def retract_message(
        self,
        to_jid: str,
        message_id: str,
        is_group: bool = False,
    ) -> None:
        if not self._client or not self._loop:
            self._emit(XmppError("No hay una conexión XMPP activa."))
            return

        if not message_id:
            self._emit(XmppError("No se puede eliminar: el mensaje no tiene ID XMPP."))
            return

        def send() -> None:
            if not self._client:
                return

            try:
                if is_group:
                    self._client._join_group_chat(to_jid)
                message_type = "groupchat" if is_group else "chat"
                msg = self._client.make_message(mto=to_jid, mtype=message_type)
                msg.append(ET.Element(f"{{{MESSAGE_RETRACT_NS}}}retract", {"id": message_id}))
                msg.send()
            except Exception as exc:
                self._emit(XmppError(f"No se pudo eliminar el mensaje: {exc}"))

        self._loop.call_soon_threadsafe(send)

    def send_poll_vote(
        self,
        to_jid: str,
        poll: Poll,
        options: list[str],
        is_group: bool = False,
    ) -> None:
        if not self._client or not self._loop:
            self._emit(XmppError("No hay una conexiÃ³n XMPP activa."))
            return

        selected = [option for option in options if option in poll.options]
        if not selected:
            self._emit(XmppError("Selecciona al menos una opciÃ³n de la encuesta."))
            return
        if len(selected) > poll.selectable_count:
            self._emit(
                XmppError(
                    "La encuesta permite seleccionar "
                    f"hasta {poll.selectable_count} opciones."
                )
            )
            return

        def send() -> None:
            if not self._client:
                return
            try:
                if is_group:
                    self._client._join_group_chat(to_jid)
                message_type = "groupchat" if is_group else "chat"
                msg = self._client.make_message(
                    mto=to_jid,
                    # Some XMPP routing layers discard extension-only messages.
                    # The bridge consumes <vote/> before processing this body.
                    mbody=" ",
                    mtype=message_type,
                )
                message_id = uuid.uuid4().hex
                msg["id"] = message_id
                creator = (poll.creator_jid or poll.creator_lid or "").strip()
                if not creator:
                    raise ValueError("la encuesta no contiene la identidad de su creador")
                vote = ET.Element(
                    f"{{{WHATSAPP_POLL_NS}}}vote",
                    {
                        "id": poll.poll_id,
                        "creator": creator,
                        "creator-is-me": str(poll.creator_is_me).lower(),
                    },
                )
                if poll.creator_lid:
                    vote.set("creator-lid", poll.creator_lid)
                for option in selected:
                    ET.SubElement(vote, f"{{{WHATSAPP_POLL_NS}}}option").text = option
                msg.append(vote)
                msg.append(ET.Element(f"{{{XMPP_HINTS_NS}}}store"))
                msg.append(ET.Element("{urn:xmpp:receipts}request"))
                self._client._pending_poll_votes[message_id] = _PendingPollVote(
                    chat_jid=to_jid,
                    poll_id=poll.poll_id,
                    option_hashes=tuple(poll_option_hash(option) for option in selected),
                    is_group=is_group,
                )
                # Send on the live transport so a disconnected session reports
                # an error instead of silently queuing or dropping the vote.
                try:
                    self._client.send_raw(ET.tostring(msg.xml, encoding="utf-8"))
                except Exception:
                    self._client._pending_poll_votes.pop(message_id, None)
                    raise
            except Exception as exc:
                self._emit(XmppError(f"No se pudo enviar el voto: {exc}"))

        self._loop.call_soon_threadsafe(send)

    def send_file(
        self,
        to_jid: str,
        path: str,
        is_group: bool = False,
        view_once: bool = False,
        as_sticker: bool = False,
        reply_to_jid: str = "",
        reply_to_id: str = "",
        reply_quote: str = "",
        sticker_description: str = "",
        copy_sticker: bool = False,
        as_sticker_pack: bool = False,
        as_voice_note: bool = False,
    ) -> None:
        client, loop = self._client, self._loop
        if not client or not loop:
            self._emit(XmppError("No hay una conexión XMPP activa."))
            return
        options = dict(
            is_group=is_group, view_once=view_once, as_sticker=as_sticker,
            reply_to_jid=reply_to_jid, reply_to_id=reply_to_id, reply_quote=reply_quote,
            sticker_description=sticker_description, copy_sticker=copy_sticker,
            as_sticker_pack=as_sticker_pack, as_voice_note=as_voice_note,
        )
        if as_voice_note:
            # Recordings retain their established temporary-file cleanup lifecycle.
            async def send_recording() -> None:
                try:
                    message = await client.send_file(to_jid, path, **options)
                except Exception as exc:
                    delete_temporary_voice_note(path)
                    self._emit(XmppError(
                        f"No se pudo enviar el archivo: {_format_file_send_error(exc)}"
                    ))
                    return
                self._emit(MessageReceived(message))

            loop.call_soon_threadsafe(lambda: loop.create_task(send_recording()))
            return
        transfer = self._new_file_transfer(to_jid, path, options)
        self._schedule_file_transfers([transfer], client, loop, batch=False)

    def send_files_serial(
        self,
        to_jid: str,
        paths: list[str],
        is_group: bool = False,
        reply_to_jid: str = "",
        reply_to_id: str = "",
        reply_quote: str = "",
    ) -> None:
        """Queue one transient row per file and upload a stable snapshot serially."""
        client, loop = self._client, self._loop
        snapshot = tuple(paths)
        if not snapshot:
            return
        if not client or not loop:
            self._emit(FileBatchCompleted(
                to_jid, len(snapshot), 0, len(snapshot), "No hay una conexión XMPP activa.",
            ))
            return
        options = dict(
            is_group=is_group, reply_to_jid=reply_to_jid,
            reply_to_id=reply_to_id, reply_quote=reply_quote,
        )
        transfers = [self._new_file_transfer(to_jid, path, options.copy()) for path in snapshot]
        self._schedule_file_transfers(transfers, client, loop, batch=True)

    def send_forward(
        self,
        to_jid: str,
        source: Message,
        is_group: bool = False,
        message_id: str = "",
    ) -> None:
        if not self._client or not self._loop:
            if message_id:
                self._emit(
                    MessageDeliveryUpdated(
                        chat_jid=to_jid,
                        message_id=message_id,
                        delivery_state="failed",
                        detail="No hay una conexión XMPP activa.",
                    )
                )
            self._emit(XmppError("No hay una conexión XMPP activa."))
            return

        def send() -> None:
            if not self._client:
                return

            try:
                if is_group:
                    self._client._join_group_chat(to_jid)
                message_type = "groupchat" if is_group else "chat"
                attachment_url = source.media_url or source.audio_url
                body = attachment_url or source.body
                if not body:
                    raise ValueError("El mensaje no tiene contenido reenviable.")

                msg = self._client.make_message(mto=to_jid, mbody=body, mtype=message_type)
                if message_id:
                    msg["id"] = message_id
                if attachment_url:
                    self._client._append_file_metadata(
                        msg,
                        url=attachment_url,
                        filename=(
                            source.media_filename
                            or self._client._filename_from_url(attachment_url)
                        ),
                        size=source.media_size,
                        mime=source.media_mime,
                        media_kind=source.media_kind or "file",
                        duration=source.media_duration_seconds,
                        description=(
                            source.media_alt_text or (
                                source.body[8:].strip()
                                if source.body.casefold().startswith("sticker: ") else ""
                            )
                        ) if source.is_sticker else "",
                    )
                self._append_message_flags(
                    msg,
                    is_sticker=source.is_sticker,
                    is_forwarded=not source.outgoing,
                )
                self._request_delivery_updates(msg, message_type)
                self._client.track_transient_message_retry(
                    to_jid,
                    message_id,
                    msg.send,
                )
                msg.send()
                if message_id:
                    self._emit(
                        MessageDeliveryUpdated(
                            chat_jid=to_jid,
                            message_id=message_id,
                            delivery_state="sent",
                        )
                    )
            except Exception as exc:
                if message_id:
                    self._emit(
                        MessageDeliveryUpdated(
                            chat_jid=to_jid,
                            message_id=message_id,
                            delivery_state="failed",
                            detail=f"No se pudo reenviar el mensaje: {exc}",
                        )
                    )
                self._emit(XmppError(f"No se pudo reenviar el mensaje: {exc}"))

        self._loop.call_soon_threadsafe(send)

    def send_chat_state(
        self,
        to_jid: str,
        state: str,
        is_group: bool = False,
        media: str = "",
    ) -> None:
        if not self._client or not self._loop:
            return

        def send() -> None:
            if not self._client:
                return
            message_type = "groupchat" if is_group else "chat"
            msg = self._client.make_message(mto=to_jid, mtype=message_type)
            msg.append(ET.Element(f"{{{CHATSTATES_NS}}}{state}"))
            if state == "composing" and media == "audio":
                msg.append(ET.Element(f"{{{RECORDING_AUDIO_NS}}}recording"))
            msg.send()

        self._loop.call_soon_threadsafe(send)

    def mark_chat_displayed(
        self,
        to_jid: str,
        message_id: str,
        is_group: bool = False,
    ) -> None:
        if not self._client or not self._loop or not to_jid or not message_id:
            return

        def send() -> None:
            if not self._client:
                return

            try:
                self._client.send_displayed_marker(to_jid, message_id, is_group=is_group)
            except Exception:
                return

        self._loop.call_soon_threadsafe(send)

    def send_audio_file(self, to_jid: str, path: str, is_group: bool = False) -> None:
        self.send_file(to_jid, path, is_group=is_group)

    def request_whatsapp_link_status(self, component_jid: str) -> None:
        client = self._client
        if self._loop is None or client is None:
            return
        asyncio.run_coroutine_threadsafe(
            client.request_whatsapp_link_status(component_jid), self._loop,
        )

    def request_whatsapp_relogin(self, component_jid: str) -> None:
        if not self._client or not self._loop:
            self._emit(XmppError("No hay una conexion XMPP activa."))
            return

        def request() -> None:
            if self._client:
                self._loop.create_task(self._client.request_whatsapp_relogin(component_jid))

        self._loop.call_soon_threadsafe(request)

    def request_whatsapp_registration(self, component_jid: str) -> None:
        if not self._client or not self._loop:
            self._emit(XmppError("No hay una conexion XMPP activa."))
            return

        def request() -> None:
            if self._client:
                self._loop.create_task(
                    self._client.request_whatsapp_registration(component_jid)
                )

        self._loop.call_soon_threadsafe(request)

    def request_whatsapp_pair_code(self, component_jid: str, phone: str) -> None:
        if not self._client or not self._loop:
            self._emit(XmppError("No hay una conexion XMPP activa."))
            return

        def request() -> None:
            if self._client:
                self._loop.create_task(
                    self._client.request_whatsapp_pair_code(component_jid, phone)
                )

        self._loop.call_soon_threadsafe(request)

    def request_whatsapp_sync(self, component_jid: str) -> None:
        client = self._client
        if self._loop is None or client is None:
            self._emit(XmppError("No hay una conexion XMPP activa."))
            return
        asyncio.run_coroutine_threadsafe(client.request_whatsapp_sync(component_jid), self._loop)

    def cancel_whatsapp_linking(self, component_jid: str) -> None:
        if not self._client or not self._loop:
            self._emit(XmppError("No hay una conexion XMPP activa."))
            return

        def request() -> None:
            if self._client:
                self._loop.create_task(self._client.cancel_whatsapp_linking(component_jid))

        self._loop.call_soon_threadsafe(request)

    def monitor_group_chats(
        self,
        chat_jids: Iterable[str],
        *,
        expected_account: str = "",
        authorization: Callable[[str], bool] | None = None,
    ) -> None:
        if not self._client or not self._loop:
            return

        group_jids = tuple(dict.fromkeys(chat_jid for chat_jid in chat_jids if chat_jid))
        if not group_jids:
            return

        def monitor() -> None:
            if self._client:
                if expected_account and str(self._client.boundjid.bare) != expected_account:
                    return
                allowed = [jid for jid in group_jids if authorization is None or authorization(jid)]
                self._client.monitor_group_chats(allowed)

        self._loop.call_soon_threadsafe(monitor)

    def join_group_chat(self, chat_jid: str) -> None:
        if not self._client or not self._loop or not chat_jid:
            return

        def join() -> None:
            if self._client:
                self._client.join_group_chat(chat_jid)

        self._loop.call_soon_threadsafe(join)

    def request_contact_presence_subscription(self, chat_jid: str) -> None:
        if not self._client or not self._loop or not chat_jid:
            return

        def request() -> None:
            if self._client:
                self._client.request_contact_presence_subscription(chat_jid)

        self._loop.call_soon_threadsafe(request)

    def start_voice(self, session_id: str = "") -> None:
        """Explicit experimental activation; never opens a microphone automatically."""
        if self._client and self._loop:
            client, loop = self._client, self._loop
            loop.call_soon_threadsafe(lambda: loop.create_task(client.start_voice(session_id)))

    def voice_command(
        self, action: str, *, call_id: str = "", peer: str = "", session_id: str = "",
        audio_settings: VoiceAudioSettings | None = None,
        request_id: str = "",
    ) -> None:
        if not self._client or not self._loop:
            return
        client, loop = self._client, self._loop

        async def command():
            voice = client._voice
            if not voice or (session_id and voice.session_id != session_id):
                return
            try:
                await voice.command(action, call_id=call_id, peer=peer,
                                    audio_settings=audio_settings)
            except (ValueError, TimeoutError, RuntimeError) as exc:
                self._emit(VoiceActionFailed(
                    voice.account, voice.component, voice.session_id, action, call_id,
                    str(exc) if isinstance(exc, LiveAudioError)
                    else "No se pudo completar la acción de llamada.",
                    request_id,
                ))

        loop.call_soon_threadsafe(lambda: loop.create_task(command()))

    def stop_voice(self, session_id: str = "") -> None:
        if self._client and self._loop:
            client, loop = self._client, self._loop

            async def close():
                request = getattr(client, "_voice_request", None)
                if request and (not session_id or request[0] == session_id):
                    client._voice_request = None
                if client._voice and (not session_id or client._voice.session_id == session_id):
                    await client._voice.close()

            loop.call_soon_threadsafe(lambda: loop.create_task(close()))

    def voice_audio(self, session_id: str, *, settings: VoiceAudioSettings | None = None,
                    muted: bool | None = None, load_devices: bool = False,
                    diagnostics_request: str = "") -> None:
        if not self._client or not self._loop:
            return
        client, loop = self._client, self._loop

        async def configure():
            voice = client._voice
            if not voice or voice.session_id != session_id:
                return
            try:
                if diagnostics_request:
                    self._emit(VoiceDiagnostics(
                        voice.account, voice.component, session_id, diagnostics_request,
                        await voice.diagnostics(),
                    ))
                    return
                await voice.configure_audio(settings=settings, muted=muted,
                                            load_devices=load_devices)
            except (ValueError, RuntimeError):
                self._emit(VoiceActionFailed(
                    voice.account, voice.component, session_id, "audio", voice.call_id,
                    "No se pudo configurar el dispositivo de audio.",
                ))

        loop.call_soon_threadsafe(lambda: loop.create_task(configure()))

    def request_transcription_settings(
        self,
        component_jid: str,
        request_id: str,
        update: TranscriptionSettingsUpdate | None = None,
    ) -> None:
        if not self._client or not self._loop:
            self._emit(TranscriptionSettingsLoaded(
                request_id, error="Conéctate para consultar la transcripción.",
            ))
            return

        def run() -> None:
            if self._client:
                self._loop.create_task(
                    self._client.transcription_settings_request(component_jid, request_id, update)
                )
            else:
                self._emit(TranscriptionSettingsLoaded(request_id, error="La conexión se cerró."))

        self._loop.call_soon_threadsafe(run)

    def transcribe_voice_message(
        self,
        component_jid: str,
        chat_jid: str,
        message_id: str,
        media_url: str,
        delivery: str,
        own: bool,
        request_id: str,
    ) -> None:
        if not self._client or not self._loop:
            self._emit(VoiceTranscriptionFinished(
                request_id, chat_jid, message_id, error="No hay conexión con el puente.",
            ))
            return

        def run() -> None:
            if self._client:
                self._loop.create_task(self._client.transcribe_voice_message(
                    component_jid, chat_jid, message_id, media_url, delivery, own, request_id,
                ))
            else:
                self._emit(VoiceTranscriptionFinished(
                    request_id, chat_jid, message_id, error="La conexión se cerró.",
                ))

        self._loop.call_soon_threadsafe(run)

    def resolve_whatsapp_phone(self, component_jid: str, phone: str, request_id: str) -> None:
        if not self._client or not self._loop:
            self._emit(WhatsAppPhoneResolved(request_id, phone, "unavailable", detail="offline"))
            return

        def resolve() -> None:
            if self._client:
                self._loop.create_task(
                    self._client.resolve_whatsapp_phone(component_jid, phone, request_id)
                )
            else:
                self._emit(WhatsAppPhoneResolved(request_id, phone, "unavailable"))

        self._loop.call_soon_threadsafe(resolve)

    def load_group_message_info(
        self, chat_jid: str, message_id: str, request_id: str, reference_id: str = "",
    ) -> None:
        if not self._client or not self._loop:
            self._emit(GroupMessageInfoLoaded(
                request_id, error="Sin conexión; se muestra la copia local.",
            ))
            return

        def load() -> None:
            if self._client:
                self._loop.create_task(self._client.load_group_message_info(
                    chat_jid, message_id, request_id, reference_id,
                ))
            else:
                self._emit(GroupMessageInfoLoaded(request_id, error="La conexión se cerró."))

        self._loop.call_soon_threadsafe(load)

    def load_history(
        self,
        chat_jid: str,
        limit: int | None = None,
        before: datetime | None = None,
        older: bool = False,
        allow_unfiltered_fallback: bool = True,
        background: bool = False,
    ) -> None:
        if not self._client or not self._loop:
            self._emit(XmppError("No hay una conexión XMPP activa."))
            return

        def load() -> None:
            if self._client:
                self._loop.create_task(
                    self._client.load_history(
                        chat_jid,
                        limit,
                        before,
                        older,
                        allow_unfiltered_fallback,
                        background,
                    )
                )

        self._loop.call_soon_threadsafe(load)

    def preload_histories(
        self,
        chat_jids: list[str],
        limit: int = 20,
        concurrency: int = 4,
    ) -> None:
        if not self._client or not self._loop:
            return

        def preload() -> None:
            if self._client:
                self._loop.create_task(
                    self._client.preload_histories(chat_jids, limit, concurrency)
                )

        self._loop.call_soon_threadsafe(preload)

    def load_recent_activity(self, roster_jids: set[str] | None = None, limit: int = 1000) -> None:
        if not self._client or not self._loop:
            self._emit(XmppError("No hay una conexión XMPP activa."))
            return

        def load() -> None:
            if self._client:
                self._loop.create_task(
                    self._client.load_recent_activity(roster_jids or set(), limit)
                )

        self._loop.call_soon_threadsafe(load)

    def load_inbox(self) -> None:
        if not self._client or not self._loop:
            self._emit(XmppError("No hay una conexiÃ³n XMPP activa."))
            return

        def load() -> None:
            if self._client:
                self._loop.create_task(self._client.load_inbox())

        self._loop.call_soon_threadsafe(load)

    def fetch_contact_avatar(self, chat_jid: str) -> None:
        if not self._client or not self._loop:
            self._emit(XmppError("No hay una conexión XMPP activa."))
            return

        def fetch() -> None:
            if self._client:
                self._loop.create_task(self._fetch_contact_avatar(chat_jid))

        self._loop.call_soon_threadsafe(fetch)

    async def _fetch_contact_avatar(self, chat_jid: str) -> None:
        if not self._client:
            return

        try:
            await self._client.fetch_contact_avatar(chat_jid)
        except Exception as exc:
            self._emit(
                ContactAvatarUnavailable(
                    chat_jid=chat_jid,
                    detail=f"No se pudo obtener la foto de perfil: {_format_xmpp_error(exc)}",
                )
            )

    def _run_client(self, settings: ConnectionSettings, password: str) -> None:
        self._file_transfer_lock = None
        client = None
        loop = None
        try:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)

            client = BridgeXmppClient(settings, password, self._emit)
            self._client = client
            plugins = (
                "xep_0030",
                "xep_0049",
                "xep_0050",
                "xep_0060",
                "xep_0163",
                "xep_0084",
                "xep_0085",
                "xep_0128",
                "xep_0184",
                "xep_0199",
                "xep_0223",
                "xep_0048",
                "xep_0249",
                "xep_0297",
                "xep_0280",
                "xep_0313",
                "xep_0333",
                "xep_0490",
                "xep_0363",
                "xep_0402",
                "xep_0045",
                "xep_0492",
            )
            for plugin in plugins:
                if plugin == "xep_0199":
                    client.register_plugin(
                        plugin,
                        {
                            "keepalive": True,
                            "interval": XMPP_KEEPALIVE_INTERVAL_SECONDS,
                            "timeout": XMPP_KEEPALIVE_TIMEOUT_SECONDS,
                        },
                    )
                else:
                    client.register_plugin(plugin)
            client["xep_0030"].add_feature(MESSAGE_CORRECT_NS)

            if settings.host:
                client.connect(settings.host, settings.port)
            else:
                client.connect()

            loop.run_forever()
        except Exception as exc:
            self._emit(XmppError(f"Error en la conexión XMPP: {exc}"))
        finally:
            voice = getattr(client, "_voice", None)
            if loop and voice:
                loop.run_until_complete(voice.close())
            if loop:
                tasks = tuple(task for task in self._file_transfer_tasks if task.get_loop() is loop)
                for task in tasks:
                    task.cancel()
                if tasks:
                    loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            if self._client is client:
                self._client = None
            if self._loop is loop:
                self._loop = None


def _format_file_send_error(exc: BaseException) -> str:
    """Actionable transfer errors without signed URLs, response bodies or local paths."""
    if isinstance(exc, asyncio.CancelledError):
        return "La subida se canceló al desconectar."
    if isinstance(exc, IqTimeout):
        return "El servidor no respondió a la solicitud de espacio para subir el archivo."
    if isinstance(exc, TimeoutError):
        return "Tiempo agotado: la subida dejó de avanzar o el servidor no respondió."
    if isinstance(exc, FileNotFoundError):
        return "El archivo original ya no existe; vuelve a adjuntarlo."
    if isinstance(exc, PermissionError):
        return "No hay permiso para leer el archivo original."
    if isinstance(exc, FileTooBig):
        return f"El archivo supera el límite del servidor: {exc.args[1] / 1024**2:g} MiB."
    if isinstance(exc, HTTPError):
        return f"El servidor rechazó la subida (HTTP {exc.args[0]})."
    if is_dns_resolution_error(exc):
        return "No se pudo resolver la dirección del servidor de subida."
    if isinstance(exc, (ClientConnectorError, ConnectionError)):
        return "Se perdió la conexión con el servidor de subida."
    if isinstance(exc, ClientError):
        return f"Falló la conexión HTTP de subida ({type(exc).__name__})."
    if isinstance(exc, (UnsupportedAudioModeError, ValueError)):
        return str(exc)
    if isinstance(exc, IqError):
        return f"El servidor rechazó la solicitud de subida ({exc.iq['error']['condition']})."
    if isinstance(exc, OSError):
        return "No se pudo leer o transferir el archivo."
    return f"No se pudo enviar el archivo ({type(exc).__name__})."


def _format_xmpp_error(exc: Exception) -> str:
    iq = getattr(exc, "iq", None)
    if iq is None:
        return str(exc)

    to_jid = str(iq["to"] or "")
    error = iq["error"]
    condition = str(error["condition"] or "")
    text = str(error["text"] or "")
    if isinstance(exc, IqTimeout):
        message = "tiempo de espera agotado"
    else:
        message = condition or type(exc).__name__

    details = [message]
    if to_jid:
        details.append(f"servicio: {to_jid}")
    if text:
        details.append(text)
    return "; ".join(details)
