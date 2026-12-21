from __future__ import annotations

import hashlib
import math
import os
import shutil
import threading
import time
import unicodedata
import urllib.error
import uuid
from collections import Counter, deque
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path

import wx

from cliente_xmpp.accessibility.speaker import NvdaSpeaker
from cliente_xmpp.audio.duration import media_duration_seconds
from cliente_xmpp.audio.notification import (
    NewMessageSound,
    OpenChatMessageSound,
    SentMessageSound,
    play_sound_path,
)
from cliente_xmpp.audio.recorder import AudioRecordingError, MciAudioRecorder
from cliente_xmpp.config.credentials import CredentialStore
from cliente_xmpp.config.settings import (
    APP_DIR,
    CONNECTION_MODE_LOCAL,
    CONNECTION_MODE_REMOTE,
    MAX_PINNED_CHATS,
    ConnectionSettings,
    DesktopNotificationSettings,
    SettingsStore,
    is_local_bridge_connection,
)
from cliente_xmpp.formatting import format_call_body
from cliente_xmpp.integrations import rayoai
from cliente_xmpp.local_bridge import (
    LocalBridgeConnection,
    LocalBridgeError,
    LocalBridgeService,
    LocalBridgeUpdateStatus,
)
from cliente_xmpp.media.downloads import (
    DownloadedMedia,
    album_photo_count,
    album_photo_messages,
    can_describe_with_rayoai,
    delete_local_media_file,
    download_media,
    has_media,
    humanize_reply_quote,
    local_media_path,
    media_description,
    media_display_name,
    media_size_label,
    unique_path,
)
from cliente_xmpp.media.links import (
    MessageLink,
    copyable_message_text,
    forwardable_message_text,
    is_link_preview,
    message_links,
)
from cliente_xmpp.media.sound_stickers import (
    SoundSticker,
    is_sound_sticker_message,
    sound_sticker_display_text,
    unpack_sound_sticker,
)
from cliente_xmpp.media.sticker_creation import (
    can_create_sticker,
    message_sticker_description,
    source_from_message,
)
from cliente_xmpp.media.sticker_packs import sticker_pack_from_message
from cliente_xmpp.media.stickers import (
    convert_lottie_sticker_package,
    looks_like_lottie_sticker_attachment,
    lottie_sticker_description,
    sticker_display_text,
)
from cliente_xmpp.models.assistants import (
    AssistantApproval,
    approval_command,
    is_meta_ai_assistant_jid,
)
from cliente_xmpp.models.calls import CallEvent
from cliente_xmpp.models.chat import (
    Chat,
    Message,
    PollUpdate,
    apply_poll_update,
    poll_display_text,
    poll_option_counts,
    poll_option_hash,
    poll_selected_options,
)
from cliente_xmpp.models.local_commands import is_local_bridge_command
from cliente_xmpp.models.mentions import (
    GroupParticipant,
    MentionCandidate,
    MentionReference,
    active_mention_query,
    matching_mention_candidates,
    mention_references_in_text,
    readable_mention_nick,
)
from cliente_xmpp.models.message_info import GroupMessageInfo
from cliente_xmpp.models.names import (
    display_label_from_jid,
    is_fallback_chat_name,
    normalize_chat_name,
)
from cliente_xmpp.models.phone_numbers import (
    NormalizedPhoneNumber,
    PhoneNumberError,
    normalize_phone_number,
    whatsapp_contact_jid_candidates,
)
from cliente_xmpp.models.reactions import (
    ReactionState,
    ReactionUpdate,
    flattened_reactions,
    is_supported_reaction,
)
from cliente_xmpp.models.statistics import LocalChatStatistics, MessageStatistics
from cliente_xmpp.notifications.windows import WindowsNotificationService
from cliente_xmpp.storage.manager import (
    DatabaseBackupInfo,
    DatabaseOptimizationPreview,
    DatabaseOptimizationResult,
    StorageCleanupResult,
    StorageManager,
    StorageSnapshot,
)
from cliente_xmpp.storage.message_store import MessageStore
from cliente_xmpp.storage.sticker_library import StickerLibrary
from cliente_xmpp.ui.atajos_integration import AtajosIntegrationMixin
from cliente_xmpp.ui.chat_list_panel import ChatListItem, ChatListPanel
from cliente_xmpp.ui.chat_message_dialogs import (
    ChatFilesDialog,
    ChatMessageSearchDialog,
    StarredMessagesDialog,
)
from cliente_xmpp.ui.chat_statistics_dialog import ChatStatisticsDialog
from cliente_xmpp.ui.connection_header_panel import ConnectionHeaderPanel
from cliente_xmpp.ui.conversation_panel import ConversationPanel
from cliente_xmpp.ui.emoji_picker_dialog import EmojiPickerDialog
from cliente_xmpp.ui.emoticons import convert_standalone_emoticon
from cliente_xmpp.ui.event_pump import UiEventPump
from cliente_xmpp.ui.events import EVT_XMPP_EVENT, WxXmppEvent
from cliente_xmpp.ui.login_panel import LoginData, LoginPanel
from cliente_xmpp.ui.message_info_dialog import (
    DirectMessageInfoDialog,
    InfoCallback,
    MessageInfoDialog,
)
from cliente_xmpp.ui.new_chat_dialog import NewChatDialog
from cliente_xmpp.ui.notification_sound_dialog import NotificationSoundDialog
from cliente_xmpp.ui.poll_results_dialog import PollResultsDialog
from cliente_xmpp.ui.poll_vote_dialog import PollVoteDialog
from cliente_xmpp.ui.reaction_dialog import EmojiReactionDialog
from cliente_xmpp.ui.scheduled_messages import ScheduledMessagesMixin
from cliente_xmpp.ui.settings_panel import SettingsPanel
from cliente_xmpp.ui.statistics_dialog import StatisticsDialog
from cliente_xmpp.ui.sticker_gallery_dialog import StickerGalleryDialog
from cliente_xmpp.ui.storage_manager_dialog import StorageManagerDialog
from cliente_xmpp.ui.system_tray import SystemTrayIcon
from cliente_xmpp.ui.theme import apply_theme
from cliente_xmpp.ui.voice_integration import VoiceIntegrationMixin
from cliente_xmpp.ui.whatsapp_link_panel import (
    WhatsAppLinkPanel,
    WhatsAppPairingCodeDialog,
    WhatsAppQrDialog,
)
from cliente_xmpp.updates import (
    _offer_update,
    can_check_for_updates,
    check_for_update_in_background,
)
from cliente_xmpp.xmpp.client import XmppService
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

HISTORY_PAGE_SIZE = 20
MANUAL_HISTORY_PAGE_SIZE = 100
MANUAL_HISTORY_BATCH_DELAY_MS = 100
CACHED_CONVERSATION_MESSAGE_LIMIT = 500
MARK_ALL_READ_DELAY_MS = 750
MARK_ALL_READ_HISTORY_TIMEOUT_MS = 8000
PRELOAD_CHAT_LIMIT = 10
BACKGROUND_SYNC_DELAY_MS = 1200
MESSAGE_DUPLICATE_WINDOW_SECONDS = 3
OUTGOING_MESSAGE_DUPLICATE_WINDOW_SECONDS = 120
GROUP_SELF_ECHO_WINDOW_SECONDS = 10
CLIPBOARD_ATTACHMENTS_DIR = APP_DIR / "clipboard"
CONTACT_AVATARS_DIR = APP_DIR / "avatars"
SEARCH_RESULT_LIMIT = 500
SEARCH_MEMORY_MESSAGE_LIMIT = 200
INITIAL_CHAT_LOAD_FALLBACK_MS = 8000
BATCHED_XMPP_EVENTS = (
    MessageReceived, MessageHistoryLoaded, MessageDeliveryUpdated, MessageReactionReceived,
    RosterLoaded, ChatsDiscovered, ChatActivityLoaded, ChatActivityLoadFinished,
    GroupParticipantUpdated, GroupParticipantsLoaded, ChatDisplayedSynced,
    ContactPresenceUpdated,
    # Kept in order with the history messages they summarize.
    WhatsAppUnreadSummary, RosterChanged,
)
SEARCH_DEBOUNCE_MS = 250
CHAT_LIST_REPAINT_INTERVAL_MS = 250
WHATSAPP_QR_TIMEOUT_SECONDS = 60
UPDATE_CHECK_INITIAL_DELAY_MS = 2000
MESSAGE_EDIT_WINDOW = timedelta(minutes=15)
APP_WINDOW_TITLE = "whatsapp-CAN"
USER_DOCUMENTATION_PATH = Path(__file__).resolve().parents[1] / "assets" / "GUIA_USO.html"
PERF_DEBUG_PREFIX = "[cliente-xmpp][perf]"
PERF_DEBUG_ENABLED = os.environ.get("CLIENTE_XMPP_PERF_DEBUG", "").casefold() in {
    "1",
    "true",
    "yes",
}


@dataclass(frozen=True, slots=True)
class ClipboardAttachment:
    paths: list[Path] | None = None
    source_label: str = "archivo"
    message: str = ""


@dataclass(slots=True)
class ManualHistoryLoad:
    account_jid: str
    chat_jid: str
    remaining: int | None
    loaded: int = 0
    source: str = ""
    before: datetime | None = None
    page_number: int = 0
    page_size: int = MANUAL_HISTORY_PAGE_SIZE
    bulk: bool = False

    def __post_init__(self) -> None:
        self.bulk = self.remaining is None or self.remaining >= 500


class _MergedMessages(list[Message]):
    """Canonical merge output, with conservative eligibility for live appends."""

    appendable = False


# Reasons a bridge attaches to a refused operation without changing its revision.
WHATSAPP_LINK_OPERATION_ERRORS = frozenset({
    "invalid_phone", "phone_pair_failed", "not_ready", "attempt_ended", "already_paired",
    "already_connected", "stale_attempt", "stale_request", "cancel_required",
    "invalid_request", "unsupported_operation", "not_connected", "expired",
})

def whatsapp_sync_detail(phase: str, reason: str = "", retry_in: float = 0.0) -> str:
    """Truthful post-link sync text: groups wait; individual chats already work."""
    if phase != "error":
        return ("Sincronizando contactos y grupos. Los chats individuales ya funcionan; "
                "los grupos estarán disponibles al terminar.")
    if reason == "rate_limited" and retry_in > 0:
        minutes = max(1, math.ceil(retry_in / 60))
        unit = "minuto" if minutes == 1 else "minutos"
        return (f"WhatsApp limitó temporalmente la carga de grupos. Próximo intento en "
                f"{minutes} {unit}; los chats individuales funcionan.")
    if retry_in > 0:
        return ("La carga de grupos falló y se reintentará en breve; "
                "los chats individuales funcionan.")
    return ("No se completó la carga de grupos; los chats individuales funcionan. "
            "Usa Reintentar sincronización de WhatsApp en el menú Conexión.")


WHATSAPP_LINK_REASON_MESSAGES = {
    "expired": "El QR o el código caducó. Genera uno nuevo para volver a intentarlo.",
    "device_removed": ("Este dispositivo se eliminó desde el teléfono. Tus chats locales "
                       "se conservan; vuelve a vincular para recibir mensajes nuevos."),
    "disconnected": "Se cerró la sesión de WhatsApp. Vuelve a vincular para continuar.",
    "already_connected": "WhatsApp ya está conectado; no hace falta otra vinculación.",
    "already_paired": ("El teléfono ya aceptó la vinculación. Espera a que termine de "
                       "conectar."),
    "invalid_phone": ("El número no es válido. Escríbelo en formato internacional, por "
                      "ejemplo +52 202 555 0100."),
    "phone_pair_failed": ("WhatsApp rechazó la solicitud del código. Revisa el número y "
                          "vuelve a intentarlo; el intento sigue activo."),
    "attempt_ended": "El intento anterior terminó. Vuelve a solicitar el código.",
    "pair_failed": "WhatsApp rechazó la vinculación. Vuelve a intentarlo.",
    "stale_request": "La solicitud anterior ya terminó. Vuelve a intentarlo.",
    "invalid_request": "El puente rechazó una solicitud mal formada.",
    "unsupported_operation": "El puente no admite esta acción. Actualiza el puente.",
    "not_connected": "WhatsApp no está conectado; no se puede sincronizar todavía.",
    "invalid_qr_event": "El puente recibió un QR inválido. Genera uno nuevo.",
    "paired_after_cancel": ("El teléfono terminó la vinculación justo al cancelar. Pulsa "
                            "Vincular para conectar ese dispositivo o elimínalo desde el "
                            "teléfono."),
}


class MainWindow(ScheduledMessagesMixin, AtajosIntegrationMixin, VoiceIntegrationMixin, wx.Frame):
    def __init__(self, *, development_mode: bool = False, startup_checks: bool = True) -> None:
        super().__init__(None, title=APP_WINDOW_TITLE, size=(980, 700))

        self.development_mode = development_mode
        self.settings_store = SettingsStore()
        self.credential_store = CredentialStore()
        self.local_bridge = LocalBridgeService()
        self.local_bridge_available = self.local_bridge.has_connection_contract()
        self.connection_mode = self.settings_store.load_connection_mode()
        if not self.connection_mode:
            self.connection_mode = (
                CONNECTION_MODE_LOCAL
                if self.local_bridge_available
                else CONNECTION_MODE_REMOTE
            )
            self.settings_store.save_connection_mode(self.connection_mode)
        self.preferred_connection_mode = self.connection_mode
        self.connection_settings = self._load_connection_settings_for_mode(
            self.connection_mode
        )
        self.speaker = NvdaSpeaker()
        self.new_message_sound = NewMessageSound()
        self.open_chat_message_sound = OpenChatMessageSound()
        self.sent_message_sound = SentMessageSound()
        (
            self.open_chat_message_sound_enabled,
            self.sent_message_sound_enabled,
        ) = self.settings_store.load_notification_sound_settings()
        self.incoming_notification_sound_path = (
            self.settings_store.load_incoming_notification_sound_path()
        )
        desktop_notifications = self.settings_store.load_desktop_notification_settings()
        self.windows_notifications_enabled = desktop_notifications.enabled
        self.windows_notification_previews_enabled = desktop_notifications.show_preview
        self.windows_notification_nvda_announcements_enabled = (
            desktop_notifications.announce_with_nvda
        )
        self.minimize_to_tray_on_alt_f4 = (
            self.settings_store.load_minimize_to_tray_on_alt_f4()
        )
        self.emoticon_conversion_enabled = self.settings_store.load_emoticon_conversion()
        self.update_check_interval_minutes = (
            self.settings_store.load_update_check_interval_minutes()
        )
        self.update_check_in_progress = False
        self.update_check_offered_tags: set[str] = set()
        self.update_check_timer = wx.Timer(self)
        self.message_store = MessageStore()
        self.sticker_library = StickerLibrary()
        self.storage_manager = StorageManager(self.message_store)
        self._storage_reset_in_progress = False
        self._storage_maintenance_in_progress = False
        self._storage_maintenance_resume_requested = False
        self.storage_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="cliente-xmpp-storage",
        )
        self.audio_metadata_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="cliente-xmpp-audio-metadata",
        )
        self.local_bridge_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="cliente-xmpp-local-bridge",
        )
        self.local_bridge_startup_in_progress = False
        self.bridge_update_in_progress = False
        self.bridge_update_installing = False
        self.bridge_update_status: LocalBridgeUpdateStatus | None = None
        self.bridge_update_feedback_timer: wx.CallLater | None = None
        self._closing = False
        self._processing_xmpp_batch = False
        self._chat_list_refresh_pending = False
        self._chat_list_repainted_at = float("-inf")
        self._chat_list_repaint_scheduled = False
        self._xmpp_event_pump = UiEventPump(
            self._handle_xmpp_event,
            lambda: wx.PostEvent(self, WxXmppEvent()),
            lambda: wx.CallLater(10, self._drain_xmpp_events),
        )
        self.xmpp = XmppService(self._post_xmpp_event)
        self.messages_by_chat: dict[str, list[Message]] = {}
        self.pending_reaction_updates_by_chat: dict[str, list[ReactionUpdate]] = {}
        # Chat summaries currently showing a reaction stamped with local arrival
        # time, mapped to the newest summary time known before that reaction.
        self.undated_reaction_summary_floor_by_chat: dict[str, float | None] = {}
        self.delivery_states_by_message: dict[tuple[str, str], str] = {}
        self.displayed_marker_ids_by_chat: dict[str, str] = {}
        self.synced_displayed_marker_ids_by_chat: dict[str, str] = {}
        self.mark_all_read_queue: deque[Chat] = deque()
        self.mark_all_read_waiting_chat_jid = ""
        self.latest_message_timestamps_by_chat: dict[str, float] = {}
        self.history_loaded_chats: set[str] = set()
        self.history_exhausted_chats: set[str] = set()
        self.history_loading_chats: set[str] = set()
        self.local_history_loading_chats: set[str] = set()
        self.local_history_before_by_chat: dict[str, datetime] = {}
        self.local_history_cursor_by_chat: dict[str, Message] = {}
        self.local_history_exhausted_chats: set[str] = set()
        self.manual_history_load: ManualHistoryLoad | None = None
        self.deleted_message_ids_by_chat: dict[tuple[str, str], set[str]] = {}
        self.background_history_queue: deque[str] = deque()
        self.background_history_queued_chats: set[str] = set()
        self.background_history_loading_chat = ""
        self.preloaded_history_chats: set[str] = set()
        self.cached_message_loads: set[tuple[str, str]] = set()
        self.audio_metadata_in_progress: set[str] = set()
        self.auto_downloading_media_keys: set[tuple[str, str]] = set()
        self.chat_names_by_jid: dict[str, str] = {}
        self.notification_sound_paths_by_chat: dict[str, str] = {}
        self.group_participants_by_chat: dict[str, dict[str, GroupParticipant]] = {}
        self.mention_candidates: list[MentionCandidate] = []
        self.contact_presence_by_chat: dict[str, ContactPresenceUpdated] = {}
        self.contact_avatar_paths_by_chat: dict[str, Path] = {}
        self.contact_avatar_requests_in_progress: set[str] = set()
        self.chat_state_by_chat: dict[str, str] = {}
        self.searchable_chats_by_jid: dict[str, Chat] = {}
        self.pinned_chat_jids: list[str] = []
        self.cleared_chat_cutoffs: dict[str, float] = {}
        self.roster_jids: set[str] = set()
        self.loading_initial_chat_activity = False
        self.pending_chat_activity: dict[str, ChatActivityLoaded] = {}
        self.loaded_chat_summaries = 0
        self.search_debounce_timer: wx.CallLater | None = None
        self.search_request_id = 0
        self.reply_context: Message | None = None
        self.edit_context: Message | None = None
        self.current_jid = ""
        self.whatsapp_component_jid = ""
        self.whatsapp_link_status = "unknown"
        self.whatsapp_link_detail = ""
        self.whatsapp_verified = False
        self.roster_presented = False
        # Post-link sync: last bridge sync phase (announce transitions once),
        # pending manual retry feedback, and discoveries waiting for verification.
        self.whatsapp_last_sync_phase = ""
        self.whatsapp_sync_retry_pending = False
        self.whatsapp_identity_changed = False
        self.pending_discovered_chats: dict[str, Chat] = {}
        self.whatsapp_link_protocol = False
        self.whatsapp_link_recovering = False
        self.whatsapp_recovery_roster: list[Chat] | None = None
        self.whatsapp_link_generation = 0
        self.whatsapp_link_attempt = ""
        self.whatsapp_link_revision = -1
        self.whatsapp_link_state_key = None
        self.whatsapp_link_error: tuple[str, int, str] | None = None
        self.whatsapp_pair_code: tuple[str, str] | None = None
        self.whatsapp_qr_context = None
        self.whatsapp_code_dialog = None
        self._voice_controller = None
        self._voice_dialog = None
        self.pending_roster_chats: list[Chat] | None = None
        self.whatsapp_link_session: tuple[str, str, str] | None = None
        self.whatsapp_link_mode = ""
        self.whatsapp_pair_phone_pending = ""
        self.whatsapp_pairing_bootstrap_generation = 0
        self.whatsapp_qr_dialog: WhatsAppQrDialog | None = None
        self.whatsapp_qr_path = ""
        self.whatsapp_qr_deadline = 0.0
        self.whatsapp_qr_request_in_flight = False
        self.whatsapp_qr_restart_after_cancel = False
        self.whatsapp_qr_downloads_in_progress: set[str] = set()
        self.contact_info_dialog: ContactInfoDialog | None = None
        self.audio_recorder = MciAudioRecorder()
        self.settings_return_to_conversation = False
        self._tray_hidden = False
        self.windows_notification_service = WindowsNotificationService(
            on_open_chat=self._open_chat_from_windows_notification,
            on_mark_read=self._mark_chat_read_from_windows_notification,
        )

        self.startup_panel: wx.Panel
        self.startup_message: wx.TextCtrl
        self.login_panel = LoginPanel(
            self,
            self.connection_settings,
            connection_mode=self.connection_mode,
        )
        self.workspace_panel: wx.Panel
        self.content_panel: wx.Panel
        self.content_box: wx.BoxSizer
        self.connection_header: ConnectionHeaderPanel
        self.whatsapp_link_panel: WhatsAppLinkPanel
        self.chat_list: ChatListPanel
        self.conversation: ConversationPanel
        self.settings_panel: SettingsPanel
        self.transfer_gauge: wx.Gauge
        self.status_bar = self.CreateStatusBar()

        self._layout()
        apply_theme(self)
        self._bind_events()
        self.system_tray = SystemTrayIcon(
            on_show=self._restore_from_tray,
            on_exit=self._exit_from_tray,
        )
        if not startup_checks:
            self._set_connected_ui(False)
            self.status_bar.SetStatusText("Desconectado")
            return
        self._load_saved_password()
        local_bridge_scheduled = False
        if self.development_mode:
            self._start_development_mode()
        elif self.connection_mode == CONNECTION_MODE_LOCAL:
            if self._schedule_local_bridge_startup():
                local_bridge_scheduled = True
            else:
                self._set_connected_ui(False)
                self.status_bar.SetStatusText(
                    "El puente local no está instalado. Cambia a servidor en Configuración."
                )
        elif self._can_auto_connect():
            self._set_startup_wait_ui()
            self.status_bar.SetStatusText("Conectando automáticamente...")
            wx.CallAfter(self.speaker.speak, "Bienvenido a WhatsApp CAN. Espera por favor...")
        else:
            self._set_connected_ui(False)
            self.status_bar.SetStatusText("Desconectado")
        if (
            not self.development_mode
            and self.connection_mode == CONNECTION_MODE_REMOTE
            and not local_bridge_scheduled
        ):
            self._schedule_auto_connect()
        wx.CallLater(UPDATE_CHECK_INITIAL_DELAY_MS, self._start_configured_update_checks)
        self._initialize_scheduled_messages()
        self._initialize_atajos_integration()

    def _layout(self) -> None:
        menu_bar = wx.MenuBar()
        account_menu = wx.Menu()
        connection_menu = wx.Menu()
        self.disconnect_menu_item = connection_menu.Append(
            wx.ID_ANY,
            "&Desconectar esta ventana...",
            "Cierra la conexión XMPP de esta ventana sin desvincular WhatsApp ni borrar chats",
        )
        self.whatsapp_sync_menu_item = connection_menu.Append(
            wx.ID_ANY,
            "&Reintentar sincronización de WhatsApp",
            "Vuelve a pedir contactos y grupos al puente sin desvincular ni borrar chats",
        )
        self.whatsapp_sync_menu_item.Enable(False)
        account_menu.AppendSubMenu(connection_menu, "&Conexión")
        self.preferences_menu_item = account_menu.Append(
            wx.ID_PREFERENCES,
            "&Preferencias...\tCtrl+P",
            "Abre las preferencias de WhatsApp CAN organizadas por categorías",
        )
        account_menu.AppendSeparator()
        self.exit_menu_item = account_menu.Append(
            wx.ID_EXIT,
            "&Salir",
            "Cierra WhatsApp CAN de forma segura",
        )
        menu_bar.Append(account_menu, "C&uenta")
        view_menu = wx.Menu()
        self.statistics_menu_item = view_menu.Append(
            wx.ID_ANY,
            "&Estadísticas...\tCtrl+Shift+E",
            "Muestra estadísticas calculadas con el historial local",
        )
        self.statistics_menu_item.Enable(False)
        self.storage_manager_menu_item = view_menu.Append(
            wx.ID_ANY,
            "Gestor de &almacenamiento...\tCtrl+Shift+A",
            "Muestra y permite administrar el espacio ocupado por los datos locales",
        )
        menu_bar.Append(view_menu, "&Ver")
        gallery_item = view_menu.Append(wx.ID_ANY, "Galería de &stickers...\tCtrl+Shift+S")
        self.Bind(wx.EVT_MENU, self._on_manage_stickers, gallery_item)
        messages_menu = wx.Menu()
        schedule_item = messages_menu.Append(wx.ID_ANY, "&Programar mensaje...")
        scheduled_item = messages_menu.Append(wx.ID_ANY, "Mensajes pro&gramados...")
        self.Bind(wx.EVT_MENU, self._on_schedule_message, schedule_item)
        self.Bind(wx.EVT_MENU, self._on_scheduled_messages, scheduled_item)
        menu_bar.Append(messages_menu, "M&ensajes")
        help_menu = wx.Menu()
        self.documentation_menu_item = help_menu.Append(
            wx.ID_HELP,
            "&Ver documentación\tF1",
            "Abre la guía de uso de WhatsApp CAN",
        )
        menu_bar.Append(help_menu, "A&yuda")
        self.SetMenuBar(menu_bar)

        self.startup_panel = wx.Panel(self)
        startup_box = wx.BoxSizer(wx.VERTICAL)
        self.startup_message = wx.TextCtrl(
            self.startup_panel,
            value="Bienvenido a WhatsApp CAN.\nEspera por favor...",
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.BORDER_NONE,
        )
        self.startup_message.SetToolTip("Conectando automáticamente.")
        startup_box.AddStretchSpacer(1)
        startup_box.Add(self.startup_message, 0, wx.ALL | wx.EXPAND, 32)
        startup_box.AddStretchSpacer(1)
        self.startup_panel.SetSizer(startup_box)

        self.workspace_panel = wx.Panel(self)
        workspace_box = wx.BoxSizer(wx.VERTICAL)

        self.connection_header = ConnectionHeaderPanel(self.workspace_panel)
        self.whatsapp_link_panel = WhatsAppLinkPanel(self.workspace_panel)

        self.content_panel = wx.Panel(self.workspace_panel)
        self.content_box = wx.BoxSizer(wx.VERTICAL)
        self.chat_list = ChatListPanel(self.content_panel)
        self.connection_header.follow_chat_list_visibility(self.chat_list)
        self.conversation = ConversationPanel(
            self.content_panel,
            self._display_name_for_jid,
            initial_audio_speed=self.settings_store.load_audio_speed(),
            on_audio_speed_changed=self._save_audio_speed,
            on_audio_download_requested=self._request_audio_download_for_playback,
            on_video_download_requested=self._request_video_download_for_playback,
            on_go_to_quoted_message=self._go_to_quoted_message,
            can_go_to_quoted_message=self._can_go_to_quoted_message,
            on_vote_in_poll=self._vote_in_poll,
            on_forward_selected_messages=self._forward_selected_messages,
            on_copy_selected_messages=self._copy_selected_messages,
            on_delete_selected_messages=self._delete_selected_messages,
            can_answer_voice_message=self._can_answer_voice_message,
            on_voice_message_action=self._on_voice_message_action,
            on_assistant_suggestion=self._send_assistant_suggestion,
            on_assistant_approval=self._confirm_assistant_approval,
        )
        # Preferences live in their own tabbed dialog, created once so background
        # flows (update checks, local bridge) can keep its status current.
        self.settings_panel = SettingsPanel(self)
        self.settings_panel.apply_handler = self._apply_preferences
        self.settings_panel.transcription_reload_handler = self._request_transcription_settings
        self.content_box.Add(self.chat_list, 1, wx.EXPAND)
        self.content_box.Add(self.conversation, 1, wx.EXPAND)
        self.content_panel.SetSizer(self.content_box)
        self.conversation.Hide()
        compose = getattr(self.conversation, "compose", None)
        if compose is not None:
            compose.convert_emoticons = getattr(self, "emoticon_conversion_enabled", True)

        workspace_box.Add(self.connection_header, 0, wx.EXPAND)
        workspace_box.Add(self.whatsapp_link_panel, 0, wx.EXPAND)
        workspace_box.Add(self.content_panel, 1, wx.EXPAND)
        self.workspace_panel.SetSizer(workspace_box)

        self.transfer_gauge = wx.Gauge(
            self,
            range=100,
            style=wx.GA_HORIZONTAL | wx.GA_SMOOTH,
            name="Progreso de transferencia",
        )
        self.transfer_gauge.Hide()

        box = wx.BoxSizer(wx.VERTICAL)
        box.Add(self.startup_panel, 1, wx.EXPAND)
        box.Add(self.login_panel, 0, wx.EXPAND)
        box.Add(self.workspace_panel, 1, wx.EXPAND)
        box.Add(self.transfer_gauge, 0, wx.EXPAND)
        self.SetSizer(box)

    def _bind_events(self) -> None:
        self.login_panel.connect_button.Bind(wx.EVT_BUTTON, self._on_connect)
        self.login_panel.connection_mode.Bind(
            wx.EVT_CHOICE,
            self._on_login_connection_mode_changed,
        )
        self.connection_header.mark_all_read_button.Bind(
            wx.EVT_BUTTON,
            self._on_mark_all_chats_read,
        )
        self.connection_header.settings_button.Bind(wx.EVT_BUTTON, self._on_open_settings)
        self.whatsapp_link_panel.open_button.Bind(wx.EVT_BUTTON, self._on_open_whatsapp_link)
        self.whatsapp_link_panel.cancel_button.Bind(
            wx.EVT_BUTTON,
            self._on_cancel_whatsapp_link,
        )
        self.chat_list.list_box.Bind(wx.EVT_LISTBOX, self._on_chat_selected)
        self.chat_list.list_box.Bind(wx.EVT_LISTBOX_DCLICK, self._on_open_selected_chat)
        self.chat_list.list_box.Bind(wx.EVT_KEY_DOWN, self._on_chat_list_key_down)
        self.chat_list.list_box.Bind(wx.EVT_CONTEXT_MENU, self._on_chat_list_context_menu)
        self.chat_list.search_ctrl.Bind(wx.EVT_TEXT, self._on_search_text_changed)
        self.chat_list.search_ctrl.Bind(wx.EVT_KEY_DOWN, self._on_search_key_down)
        self.chat_list.new_chat_button.Bind(wx.EVT_BUTTON, self._on_new_chat)
        self.conversation.load_older_button.Bind(wx.EVT_BUTTON, self._on_load_older_messages)
        self.conversation.back_button.Bind(wx.EVT_BUTTON, self._on_back_to_chat_list)
        self.conversation.contact_info_button.Bind(wx.EVT_BUTTON, self._on_contact_info)
        self.conversation.call_button.Bind(wx.EVT_BUTTON, self._on_call_contact)
        self.conversation.search_button.Bind(wx.EVT_BUTTON, self._on_open_chat_message_search)
        self.conversation.send_button.Bind(wx.EVT_BUTTON, self._on_primary_send_action)
        self.conversation.emoji_button.Bind(wx.EVT_BUTTON, self._on_open_emoji_picker)
        self.conversation.attach_button.Bind(wx.EVT_BUTTON, self._on_attach_file)
        self.conversation.sticker_button.Bind(wx.EVT_BUTTON, self._on_send_sticker)
        self.conversation.pause_recording_button.Bind(wx.EVT_BUTTON, self._on_pause_recording)
        self.conversation.cancel_recording_button.Bind(wx.EVT_BUTTON, self._on_cancel_recording)
        self.Bind(wx.EVT_MENU, self._on_disconnect, self.disconnect_menu_item)
        self.Bind(wx.EVT_MENU, self._on_open_settings, self.preferences_menu_item)
        self.Bind(wx.EVT_MENU, self._on_retry_whatsapp_sync, self.whatsapp_sync_menu_item)
        self.Bind(wx.EVT_MENU, self._on_exit_application, self.exit_menu_item)
        self.Bind(wx.EVT_MENU, self._on_open_statistics, self.statistics_menu_item)
        self.Bind(wx.EVT_MENU, self._on_open_storage_manager, self.storage_manager_menu_item)
        self.Bind(wx.EVT_MENU, self._on_open_user_documentation, self.documentation_menu_item)
        self.settings_panel.test_notification_button.Bind(
            wx.EVT_BUTTON,
            self._on_test_windows_notification,
        )
        self.settings_panel.choose_incoming_sound_button.Bind(
            wx.EVT_BUTTON, self._on_choose_incoming_sound
        )
        self.settings_panel.reset_incoming_sound_button.Bind(
            wx.EVT_BUTTON, self._on_reset_incoming_sound
        )
        self.settings_panel.check_updates_button.Bind(
            wx.EVT_BUTTON,
            self._on_check_updates_now,
        )
        self.settings_panel.check_bridge_updates_button.Bind(
            wx.EVT_BUTTON,
            self._on_check_bridge_updates_now,
        )
        self.settings_panel.update_bridge_button.Bind(
            wx.EVT_BUTTON,
            self._on_update_bridge_now,
        )
        self.conversation.compose.Bind(wx.EVT_TEXT, self._on_composer_text_changed)
        self.conversation.compose.Bind(wx.EVT_KEY_DOWN, self._on_composer_key_down)
        text_paste_event = getattr(wx, "EVT_TEXT_PASTE", None)
        if text_paste_event is not None:
            self.conversation.compose.Bind(text_paste_event, self._on_composer_paste)
        self.conversation.messages.Bind(wx.EVT_KEY_DOWN, self._on_messages_key_down)
        self.conversation.messages.Bind(wx.EVT_CONTEXT_MENU, self._on_message_context_menu)
        self.conversation.messages.Bind(wx.EVT_LIST_ITEM_RIGHT_CLICK, self._on_message_right_click)
        self.conversation.messages.Bind(
            wx.EVT_LIST_ITEM_ACTIVATED, self._on_file_transfer_activated,
        )
        self.Bind(wx.EVT_CHAR_HOOK, self._on_key_down)
        self.Bind(wx.EVT_TIMER, self._on_update_check_timer, self.update_check_timer)
        self.Bind(EVT_XMPP_EVENT, self._on_xmpp_event)
        self.Bind(wx.EVT_CLOSE, self._on_close)

    def _on_connect(self, _event: wx.CommandEvent) -> None:
        login = self.login_panel.get_login_data()
        if not login.settings.jid or not login.password:
            wx.MessageBox("El JID y el password son obligatorios.", "Datos incompletos")
            return

        self._close_voice()
        self.whatsapp_link_generation = time.monotonic_ns()
        self.whatsapp_link_protocol = False
        self.whatsapp_link_recovering = False
        self.whatsapp_link_attempt = ""
        self.whatsapp_link_revision = -1
        self.whatsapp_link_state_key = None
        self.whatsapp_link_error = None
        self.whatsapp_pair_code = None
        self.whatsapp_qr_context = None
        self.whatsapp_pairing_bootstrap_generation += 1
        self.whatsapp_link_session = None
        self.whatsapp_qr_request_in_flight = False
        self.whatsapp_qr_restart_after_cancel = False
        self._close_whatsapp_qr_dialog()
        self.settings_store.save_connection_profile(self.connection_mode, login.settings)
        self._save_login_password(login)
        self.current_jid = login.settings.jid
        self._load_pinned_chats()
        self._load_cleared_chat_cutoffs()
        self.whatsapp_verified = False
        self.whatsapp_link_status = "unknown"
        self.whatsapp_link_detail = ""
        self.pending_roster_chats = None
        self.roster_jids = set()
        # A new login (possibly another account) presents its chats afresh.
        self.roster_presented = False
        self.whatsapp_last_sync_phase = ""
        self.login_panel.set_connecting(True)
        self.status_bar.SetStatusText("Conectando...")
        self.xmpp.connect(login.settings, login.password)

    def _on_login_connection_mode_changed(self, _event: wx.CommandEvent) -> None:
        mode = self.login_panel.get_connection_mode()
        if mode == CONNECTION_MODE_LOCAL and not self.local_bridge_available:
            self.login_panel.set_connection_mode(CONNECTION_MODE_REMOTE)
            message = "El puente local no está instalado en este equipo."
            self.status_bar.SetStatusText(message)
            self.speaker.speak(message)
            return
        if mode == self.connection_mode:
            return

        self.connection_mode = mode
        self.preferred_connection_mode = mode
        self.settings_store.save_connection_mode(mode)
        settings = self._load_connection_settings_for_mode(mode)
        password = (
            self.credential_store.get_password(settings.jid)
            if settings.remember_password and settings.jid
            else ""
        )
        self.connection_settings = settings
        self.login_panel.set_connection(settings, password)
        if mode == CONNECTION_MODE_LOCAL:
            self._schedule_local_bridge_startup()
            return

        self.status_bar.SetStatusText("Modo servidor XMPP seleccionado")
        self.login_panel.jid.SetFocus()

    def _load_connection_settings_for_mode(self, mode: str) -> ConnectionSettings:
        settings = self.settings_store.load_connection_profile(mode)
        if settings.jid or mode != CONNECTION_MODE_REMOTE:
            return settings

        backup_path = self.local_bridge.remote_settings_backup_file
        if not backup_path.is_file():
            return settings
        backup = SettingsStore(backup_path).load_connection()
        if not backup.jid or is_local_bridge_connection(backup):
            return settings
        try:
            self.settings_store.save_connection_profile(CONNECTION_MODE_REMOTE, backup)
        except OSError:
            pass
        return backup

    def _load_saved_password(self) -> None:
        if not self.connection_settings.remember_password:
            return

        password = self.credential_store.get_password(self.connection_settings.jid)
        if password:
            self.login_panel.set_password(password)

    def _save_login_password(self, login: LoginData) -> None:
        if login.remember_password:
            self.credential_store.save_password(login.settings.jid, login.password)
            return

        self.credential_store.delete_password(login.settings.jid)

    def _save_audio_speed(self, speed: float) -> None:
        try:
            self.settings_store.save_audio_speed(speed)
        except Exception:
            return

    def _save_notification_sound_settings(self) -> None:
        try:
            self.settings_store.save_notification_sound_settings(
                open_chat_message_enabled=self.open_chat_message_sound_enabled,
                sent_message_enabled=self.sent_message_sound_enabled,
            )
        except Exception:
            return

    def _save_incoming_notification_sound_path(self) -> None:
        try:
            self.settings_store.save_incoming_notification_sound_path(
                self.incoming_notification_sound_path
            )
        except Exception:
            return

    def _save_desktop_notification_settings(self) -> None:
        settings = DesktopNotificationSettings(
            enabled=self.windows_notifications_enabled,
            show_preview=self.windows_notification_previews_enabled,
            announce_with_nvda=self.windows_notification_nvda_announcements_enabled,
        )
        try:
            self.settings_store.save_desktop_notification_settings(settings)
        except Exception:
            return

    def _save_window_settings(self) -> None:
        try:
            self.settings_store.save_minimize_to_tray_on_alt_f4(
                self.minimize_to_tray_on_alt_f4
            )
        except Exception:
            return

    def _save_update_check_settings(self) -> None:
        try:
            self.settings_store.save_update_check_interval_minutes(
                self.update_check_interval_minutes
            )
        except Exception:
            return

    def _sync_settings_panel(self) -> None:
        self.settings_panel.set_values(
            windows_notifications=self.windows_notifications_enabled,
            show_preview=self.windows_notification_previews_enabled,
            announce_with_nvda=self.windows_notification_nvda_announcements_enabled,
            open_chat_sound=self.open_chat_message_sound_enabled,
            sent_message_sound=self.sent_message_sound_enabled,
            incoming_sound_path=self.incoming_notification_sound_path,
            minimize_to_tray_on_alt_f4=self.minimize_to_tray_on_alt_f4,
            emoticon_conversion=getattr(self, "emoticon_conversion_enabled", True),
            update_check_interval_minutes=self.update_check_interval_minutes,
            connection_mode=self.preferred_connection_mode,
            local_bridge_available=self.local_bridge_available,
            local_bridge_active=(
                self.local_bridge_available
                and self.connection_mode == CONNECTION_MODE_LOCAL
            ),
        )
        if self.preferred_connection_mode != self.connection_mode:
            connection_status = "El cambio se aplicará al reiniciar WhatsApp CAN."
        else:
            connection_status = (
                "Modo activo: puente local."
                if self.connection_mode == CONNECTION_MODE_LOCAL
                else "Modo activo: servidor XMPP."
            )
        self.settings_panel.set_connection_mode_status(connection_status)
        self.settings_panel.set_update_check_runtime_available(can_check_for_updates())

    def _on_settings_connection_mode_changed(self, _event: wx.CommandEvent) -> None:
        mode = self.settings_panel.connection_mode_value()
        if mode == CONNECTION_MODE_LOCAL and not self.local_bridge_available:
            self.settings_panel.set_connection_mode(self.preferred_connection_mode)
            message = "El puente local no está instalado en este equipo."
            self.settings_panel.set_connection_mode_status(message)
            self.status_bar.SetStatusText(message)
            self.speaker.speak(message)
            return
        if mode == self.preferred_connection_mode:
            return

        self.settings_store.save_connection_mode(mode)
        self.preferred_connection_mode = mode
        message = (
            "Puente local seleccionado. Se aplicará al reiniciar WhatsApp CAN."
            if mode == CONNECTION_MODE_LOCAL
            else "Servidor XMPP seleccionado. Se aplicará al reiniciar WhatsApp CAN."
        )
        self.settings_panel.set_connection_mode_status(message)
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)

    def _start_configured_update_checks(self) -> None:
        self._restart_update_check_timer()
        if self.update_check_interval_minutes is not None:
            self._request_update_check(manual=False)

    def _restart_update_check_timer(self) -> None:
        self.update_check_timer.Stop()
        if not can_check_for_updates() or self.update_check_interval_minutes is None:
            return
        self.update_check_timer.Start(self.update_check_interval_minutes * 60_000)

    def _on_update_check_timer(self, _event: wx.TimerEvent) -> None:
        self._request_update_check(manual=False)

    def _on_update_check_interval_changed(self, _event: wx.CommandEvent) -> None:
        self.update_check_interval_minutes = (
            self.settings_panel.update_check_interval_minutes()
        )
        self._save_update_check_settings()
        self._restart_update_check_timer()
        if self.update_check_interval_minutes is None:
            announcement = "Búsqueda automática de actualizaciones desactivada"
        else:
            label = self.settings_panel.update_check_interval.GetValue()
            announcement = f"Búsqueda automática de actualizaciones: {label}"
        self.settings_panel.set_update_check_status(announcement)
        self.status_bar.SetStatusText(announcement)
        self.speaker.speak(announcement)

    def _on_check_updates_now(self, _event: wx.CommandEvent) -> None:
        self._request_update_check(manual=True)

    def _request_update_check(self, *, manual: bool) -> None:
        if getattr(self, "bridge_update_in_progress", False):
            if manual:
                message = "Espera a que termine la actualización del puente local."
                self.settings_panel.set_update_check_status(message)
                self.status_bar.SetStatusText(message)
                self.speaker.speak(message)
            return
        if not can_check_for_updates():
            if manual:
                message = "La búsqueda de actualizaciones requiere la aplicación instalada."
                self.settings_panel.set_update_check_status(message)
                self.status_bar.SetStatusText(message)
                self.speaker.speak(message)
            return
        if self.update_check_in_progress:
            if manual:
                message = "Ya se está buscando una actualización."
                self.settings_panel.set_update_check_status(message)
                self.status_bar.SetStatusText(message)
                self.speaker.speak(message)
            return

        self.update_check_in_progress = True
        self.settings_panel.set_update_check_in_progress(True)
        if manual:
            self.status_bar.SetStatusText("Buscando actualizaciones en segundo plano...")

        def on_complete(update: object, error: str) -> None:
            if self.IsBeingDeleted():
                return
            self.update_check_in_progress = False
            self.settings_panel.set_update_check_in_progress(False)
            if error:
                if manual:
                    message = f"No se pudo buscar actualizaciones: {error}"
                    self.settings_panel.set_update_check_status(message)
                    self.status_bar.SetStatusText(message)
                    self.speaker.speak(message)
                return
            if update is None:
                if manual:
                    message = "WhatsApp CAN ya está actualizado."
                    self.settings_panel.set_update_check_status(message)
                    self.status_bar.SetStatusText(message)
                    self.speaker.speak(message)
                return

            tag = getattr(update, "tag", "")
            if manual or tag not in self.update_check_offered_tags:
                if tag:
                    self.update_check_offered_tags.add(tag)
                _offer_update(self, update)

        check_for_update_in_background(on_complete)

    def _on_check_bridge_updates_now(self, _event: wx.CommandEvent) -> None:
        self._request_bridge_update_check(manual=True)

    def _request_bridge_update_check(self, *, manual: bool) -> None:
        if self.connection_mode != CONNECTION_MODE_LOCAL or not self.local_bridge_available:
            return
        if self.bridge_update_in_progress:
            if manual:
                message = "Ya hay una operación del puente local en curso."
                self.status_bar.SetStatusText(message)
                self.speaker.speak(message)
            return

        self.bridge_update_in_progress = True
        self.settings_panel.set_bridge_update_in_progress(True)
        if manual:
            self.status_bar.SetStatusText("Buscando actualización del puente local...")
        future = self.local_bridge_executor.submit(self.local_bridge.check_for_update)

        def completed() -> None:
            if self._closing:
                return
            try:
                result = future.result()
            except LocalBridgeError as exc:
                wx.CallAfter(self._finish_bridge_update_check, None, str(exc), manual)
            except Exception:
                wx.CallAfter(
                    self._finish_bridge_update_check,
                    None,
                    "No se pudo comprobar la versión del puente local.",
                    manual,
                )
            else:
                wx.CallAfter(self._finish_bridge_update_check, result, "", manual)

        future.add_done_callback(lambda _future: completed())

    def _finish_bridge_update_check(
        self,
        result: LocalBridgeUpdateStatus | None,
        error: str,
        announce: bool,
    ) -> None:
        self.bridge_update_in_progress = False
        if self.IsBeingDeleted():
            return
        self.settings_panel.set_bridge_update_in_progress(False)
        self.bridge_update_status = result
        if error:
            message = f"No se pudo comprobar el puente local: {error}"
            self.settings_panel.set_bridge_update_status(message)
        elif result is None or not result.supports_updates:
            message = (
                "Esta instalación del puente necesita migrarse antes de poder "
                "actualizarse desde la aplicación."
            )
            self.settings_panel.set_bridge_update_status(message)
        elif result.update_available:
            message = (
                f"Puente v{result.current_version} instalado; "
                f"v{result.target_version} disponible."
            )
            self.settings_panel.set_bridge_update_status(message, can_update=True)
        else:
            message = f"El puente local v{result.current_version} ya está actualizado."
            self.settings_panel.set_bridge_update_status(message)
        if announce:
            self.status_bar.SetStatusText(message)
            self.speaker.speak(message)

    def _on_update_bridge_now(self, _event: wx.CommandEvent) -> None:
        update = self.bridge_update_status
        if update is None or not update.update_available:
            self._request_bridge_update_check(manual=True)
            return
        if self.update_check_in_progress or self.bridge_update_in_progress:
            message = "Espera a que termine la operación de actualización actual."
            self.status_bar.SetStatusText(message)
            self.speaker.speak(message)
            return
        confirmation = wx.MessageBox(
            (
                f"Se actualizará el puente local de v{update.current_version} "
                f"a v{update.target_version}.\n\n"
                "La sesión de WhatsApp se conservará. El servicio puede quedar "
                "sin conexión brevemente mientras se valida la nueva versión.\n\n"
                "No cierres WhatsApp CAN ni apagues el equipo durante la actualización."
            ),
            "Actualizar puente local de WhatsApp",
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
            self,
        )
        if confirmation != wx.YES:
            return

        self.bridge_update_in_progress = True
        self.bridge_update_installing = True
        self.settings_panel.set_bridge_update_in_progress(True)
        message = (
            "Descargando y preparando la actualización del puente local. "
            "Esto puede tardar varios minutos..."
        )
        self.settings_panel.set_bridge_update_status(message)
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)
        self._schedule_bridge_update_feedback()
        self._set_whatsapp_remote_actions_enabled(False)

        def update_and_verify() -> LocalBridgeUpdateStatus:
            self.local_bridge.update_bridge()
            wx.CallAfter(
                self._announce_bridge_update_progress,
                "La imagen del puente fue aplicada. Comprobando la versión activa...",
            )
            installed = self.local_bridge.installed_update_status()
            if (
                not installed.supports_updates
                or installed.current_version != update.target_version
                or installed.current_digest != update.target_digest
            ):
                raise LocalBridgeError(
                    "La imagen activa no coincide con la actualización seleccionada."
                )
            return installed

        future = self.local_bridge_executor.submit(update_and_verify)

        def completed() -> None:
            if self._closing:
                return
            try:
                result = future.result()
            except LocalBridgeError as exc:
                wx.CallAfter(self._finish_bridge_update, None, str(exc))
            except Exception:
                wx.CallAfter(
                    self._finish_bridge_update,
                    None,
                    "La operación terminó con un error inesperado.",
                )
            else:
                wx.CallAfter(self._finish_bridge_update, result, "")

        future.add_done_callback(lambda _future: completed())

    def _finish_bridge_update(
        self,
        result: LocalBridgeUpdateStatus | None,
        error: str,
    ) -> None:
        self.bridge_update_in_progress = False
        self.bridge_update_installing = False
        self._stop_bridge_update_feedback()
        if self.IsBeingDeleted():
            return
        self.settings_panel.set_bridge_update_in_progress(False)
        self._set_whatsapp_remote_actions_enabled(self.whatsapp_verified)
        if error:
            message = f"No se pudo actualizar el puente local: {error}"
            self.bridge_update_status = None
            self.settings_panel.set_bridge_update_status(message)
            wx.MessageBox(
                message,
                "Actualización del puente local",
                wx.OK | wx.ICON_ERROR,
                self,
            )
        else:
            self.bridge_update_status = result
            version = result.current_version if result is not None else None
            message = (
                f"El puente local se actualizó correctamente a v{version}."
                if version is not None
                else "El puente local se actualizó correctamente."
            )
            self.settings_panel.set_bridge_update_status(message)
            wx.MessageBox(
                message,
                "Actualización del puente local",
                wx.OK | wx.ICON_INFORMATION,
                self,
            )
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)

        if not error and getattr(self, "local_bridge_startup_after_update", False):
            self.local_bridge_startup_after_update = False
            self._schedule_local_bridge_startup()

    def _schedule_bridge_update_feedback(self) -> None:
        self._stop_bridge_update_feedback()
        self.bridge_update_feedback_timer = wx.CallLater(
            20_000,
            self._repeat_bridge_update_feedback,
        )

    def _repeat_bridge_update_feedback(self) -> None:
        self.bridge_update_feedback_timer = None
        if not self.bridge_update_installing or self.IsBeingDeleted():
            return
        self._announce_bridge_update_progress(
            "La actualización del puente local sigue en curso. "
            "No cierres la aplicación."
        )
        self.bridge_update_feedback_timer = wx.CallLater(
            45_000,
            self._repeat_bridge_update_feedback,
        )

    def _announce_bridge_update_progress(self, message: str) -> None:
        if not self.bridge_update_installing or self.IsBeingDeleted():
            return
        self.settings_panel.set_bridge_update_status(message)
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)

    def _stop_bridge_update_feedback(self) -> None:
        timer = getattr(self, "bridge_update_feedback_timer", None)
        self.bridge_update_feedback_timer = None
        if timer is not None:
            timer.Stop()

    def _apply_checkbox_preferences(self) -> None:
        self.windows_notifications_enabled = self.settings_panel.windows_notifications.GetValue()
        self.windows_notification_previews_enabled = self.settings_panel.show_preview.GetValue()
        self.windows_notification_nvda_announcements_enabled = (
            self.settings_panel.announce_with_nvda.GetValue()
        )
        self.open_chat_message_sound_enabled = self.settings_panel.open_chat_sound.GetValue()
        self.sent_message_sound_enabled = self.settings_panel.sent_message_sound.GetValue()
        self.minimize_to_tray_on_alt_f4 = (
            self.settings_panel.minimize_to_tray_on_alt_f4.GetValue()
        )
        self.settings_panel.apply_interactive_state()
        self._save_desktop_notification_settings()
        self._save_notification_sound_settings()
        self._save_window_settings()

    def _apply_preferences(self) -> bool:
        """Apply every tab of the preferences dialog; False keeps the dialog open."""
        panel = self.settings_panel
        try:
            transcription_update = panel.transcription_update()
        except ValueError as exc:
            panel.set_transcription_status(str(exc))
            panel.focus_transcription_key()
            self._announce_status(str(exc))
            return False

        if panel.connection_mode_value() != self.preferred_connection_mode:
            self._on_settings_connection_mode_changed(None)
        if panel.update_check_interval_minutes() != self.update_check_interval_minutes:
            self._on_update_check_interval_changed(None)
        self._apply_checkbox_preferences()
        emoticons = panel.emoticon_conversion.GetValue()
        if emoticons != getattr(self, "emoticon_conversion_enabled", True):
            self.emoticon_conversion_enabled = emoticons
            self.conversation.compose.convert_emoticons = emoticons
            try:
                self.settings_store.save_emoticon_conversion(emoticons)
            except OSError:
                self._announce_status("No se pudo guardar la preferencia de emoticonos")
        apply_atajos = getattr(self, "_apply_atajos_preference", None)
        if callable(apply_atajos):
            apply_atajos()
        if transcription_update is not None:
            self._save_transcription_settings(transcription_update)
            self._announce_status(
                "Preferencias aplicadas. Guardando la transcripción en el puente..."
            )
        else:
            self._announce_status("Preferencias aplicadas")
        return True

    def _on_test_windows_notification(self, _event: wx.CommandEvent) -> None:
        shown = self.windows_notification_service.show_message(
            title="WhatsApp CAN",
            message="Las notificaciones nativas de Windows están funcionando.",
            chat_jid="",
            sound_path=self.incoming_notification_sound_path,
        )
        if shown:
            if not self.windows_notification_service.native_toasts_enabled:
                self.status_bar.SetStatusText(
                    "Notificación enviada en modo de compatibilidad de Windows"
                )
                return
            self.status_bar.SetStatusText("Notificación de prueba enviada")
            return
        self.status_bar.SetStatusText("Windows no pudo mostrar la notificación de prueba")
        self.speaker.speak("Windows no pudo mostrar la notificación de prueba")

    def _on_choose_incoming_sound(self, _event: wx.CommandEvent) -> None:
        self._choose_notification_sound_for_chat("")

    def _on_reset_incoming_sound(self, _event: wx.CommandEvent) -> None:
        self.incoming_notification_sound_path = ""
        self._save_incoming_notification_sound_path()
        # Only the sound field: unsaved changes in other tabs stay untouched.
        self.settings_panel.set_incoming_sound_path("")
        message = "Se restauró el sonido predeterminado de mensajes entrantes"
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)

    def _choose_notification_sound_for_chat(self, chat_jid: str) -> None:
        selected_path = (
            self._notification_sound_path_for_chat(chat_jid)
            if chat_jid
            else self.incoming_notification_sound_path
        )
        dialog = NotificationSoundDialog(self, selected_path=selected_path)
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return
            path = dialog.selected_path
        finally:
            dialog.Destroy()
        if chat_jid:
            self._set_chat_notification_sound_path(chat_jid, path)
            return
        self.incoming_notification_sound_path = path
        self.settings_panel.set_incoming_sound_path(path)
        self._save_incoming_notification_sound_path()
        self._sync_settings_panel()
        play_sound_path(path, "cliente_xmpp_notification_preview")
        self.status_bar.SetStatusText("Sonido de mensajes entrantes actualizado")

    def _set_chat_notification_sound_path(self, chat_jid: str, path: str) -> None:
        if not self.current_jid:
            return
        try:
            self.message_store.set_chat_notification_sound_path(self.current_jid, chat_jid, path)
        except Exception:
            self.status_bar.SetStatusText("No se pudo guardar el sonido del chat")
            return
        chat = self._chat_by_jid(chat_jid)
        if chat is not None:
            chat.notification_sound_path = path
        if path:
            self.notification_sound_paths_by_chat[chat_jid] = path
            play_sound_path(path, "cliente_xmpp_chat_notification_preview")
            self.status_bar.SetStatusText("Sonido personalizado del chat actualizado")
        else:
            self.notification_sound_paths_by_chat.pop(chat_jid, None)
            self.status_bar.SetStatusText("El chat volverá a usar el sonido general")

    def _schedule_auto_connect(self) -> None:
        if not self._auto_connect_enabled():
            return

        if not self._can_auto_connect():
            self.status_bar.SetStatusText(
                "No hay contraseña guardada para conectar automáticamente"
            )
            return

        wx.CallAfter(self._on_connect, wx.CommandEvent())

    def _schedule_local_bridge_startup(self) -> bool:
        if not self.local_bridge.has_connection_contract():
            return False

        self.local_bridge_startup_in_progress = True
        self._set_startup_wait_ui()
        self.startup_message.SetValue(
            "Preparando el puente local de WhatsApp.\nEspera por favor..."
        )
        self.status_bar.SetStatusText("Iniciando puente local de WhatsApp...")
        self.login_panel.set_connecting(True)
        future = self.local_bridge_executor.submit(self.local_bridge.prepare_for_linking)

        def completed() -> None:
            if self._closing:
                return
            try:
                result = future.result()
            except LocalBridgeError as exc:
                wx.CallAfter(self._finish_local_bridge_startup, None, str(exc))
            except Exception as exc:
                wx.CallAfter(
                    self._finish_local_bridge_startup,
                    None,
                    f"No se pudo preparar el puente local: {exc}",
                )
            else:
                wx.CallAfter(self._finish_local_bridge_startup, result, "")

        future.add_done_callback(lambda _future: completed())
        return True

    def _finish_local_bridge_startup(
        self,
        connection: LocalBridgeConnection | None,
        error: str,
    ) -> None:
        self.local_bridge_startup_in_progress = False
        if self.IsBeingDeleted():
            return
        if error:
            self._show_local_bridge_error(error)
            return
        if connection is None:
            self.login_panel.set_connecting(False)
            self._set_connected_ui(False)
            self.status_bar.SetStatusText("Desconectado")
            self._schedule_auto_connect()
            return

        if connection.update_status is not None:
            self.bridge_update_status = connection.update_status
            self.local_bridge_startup_after_update = True
            self.status_bar.SetStatusText(
                "El puente incluido necesita actualizarse antes de vincular WhatsApp."
            )
            self._on_update_bridge_now(wx.CommandEvent())
            return

        password = connection.password or self.credential_store.get_password(
            connection.settings.jid
        )
        if connection.needs_password_migration:
            if not self.credential_store.save_password(connection.settings.jid, password):
                self._show_local_bridge_error(
                    "No se pudo guardar la contraseña local en el almacén seguro de Windows."
                )
                return
            try:
                self.local_bridge.remove_plaintext_password()
            except (LocalBridgeError, OSError) as exc:
                self._show_local_bridge_error(
                    f"La contraseña quedó guardada, pero no se pudo retirarla del JSON local: {exc}"
                )
                return
        if not password:
            self._show_local_bridge_error(
                "No se encontró la contraseña del puente local en el almacén seguro."
            )
            return

        self.connection_settings = connection.settings
        try:
            self.settings_store.save_connection_profile(
                CONNECTION_MODE_LOCAL,
                connection.settings,
            )
        except OSError as exc:
            self._show_local_bridge_error(
                f"No se pudo guardar la configuración del puente local: {exc}"
            )
            return
        self.login_panel.set_connection(connection.settings, password)
        self.status_bar.SetStatusText("Puente local listo. Conectando por STARTTLS...")
        self._on_connect(wx.CommandEvent())

    def _show_local_bridge_error(self, message: str) -> None:
        self.login_panel.set_connecting(False)
        self._set_connected_ui(False)
        self.status_bar.SetStatusText(message)
        wx.MessageBox(message, "Puente local de WhatsApp", wx.OK | wx.ICON_ERROR)

    def _start_development_mode(self) -> None:
        """Show the local cache before an optional background verification."""
        self.current_jid = self.connection_settings.jid
        self._set_connected_ui(True)
        self._set_whatsapp_remote_actions_enabled(False)
        self.connection_header.set_account(self.current_jid or "sin cuenta local")
        self.connection_header.set_status("Modo de desarrollo: datos locales")

        if not self.current_jid:
            self._show_chat_placeholder("Modo de desarrollo: no hay una cuenta local guardada.")
            self.status_bar.SetStatusText("Modo de desarrollo sin cuenta local")
            return

        cached_chats = self._load_cached_chats()
        self._set_searchable_chats(cached_chats)
        visible_chats = self._chats_with_activity(cached_chats)
        self.loaded_chat_summaries = len(visible_chats)
        if visible_chats:
            self.chat_list.set_chats(self._sort_chats_by_recency(visible_chats))
            self.chat_list.select_first()
        else:
            self._show_chat_placeholder("Modo de desarrollo: no hay chats locales descargados.")

        if self._can_auto_connect():
            status = (
                "Modo de desarrollo. "
                f"{self.loaded_chat_summaries} chats locales. Verificando en segundo plano..."
            )
            wx.CallAfter(self._on_connect, wx.CommandEvent())
        else:
            status = (
                "Modo de desarrollo sin conexión. "
                f"{self.loaded_chat_summaries} chats locales disponibles."
            )
        self.status_bar.SetStatusText(status)
        wx.CallAfter(self.speaker.speak, status)

    def _auto_connect_enabled(self) -> bool:
        return (
            self.connection_settings.auto_connect
            and self.connection_settings.remember_password
        )

    def _can_auto_connect(self) -> bool:
        if not self._auto_connect_enabled():
            return False

        login = self.login_panel.get_login_data()
        return bool(login.settings.jid and login.password)

    @staticmethod
    def _debug_perf(label: str, started_at: float, **details: object) -> None:
        if not PERF_DEBUG_ENABLED:
            return

        elapsed_ms = (time.perf_counter() - started_at) * 1000
        rendered_details = " ".join(
            f"{key}={value}" for key, value in details.items() if value is not None
        )
        suffix = f" {rendered_details}" if rendered_details else ""
        print(f"{PERF_DEBUG_PREFIX} {label} {elapsed_ms:.1f}ms{suffix}", flush=True)

    def _on_disconnect(self, _event: wx.CommandEvent) -> None:
        result = wx.MessageBox(
            "Esta acción desconecta solamente esta ventana de la cuenta XMPP actual.\n\n"
            "No desvincula WhatsApp. Tampoco borra tus chats, archivos o contraseña "
            "guardada.\n\n"
            "La aplicación permanecerá abierta sin cargar chats nuevos. Para volver a "
            "conectarte, ciérrala y ábrela de nuevo, o usa la pantalla de conexión.\n\n"
            "¿Quieres desconectar esta ventana ahora?",
            "Desconectar esta ventana",
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
            self,
        )
        if result != wx.YES:
            return
        self.connection_header.set_status("Desconectando...")
        self.status_bar.SetStatusText("Desconectando...")
        self.xmpp.disconnect()

    def _handle_whatsapp_bridge_status(
        self,
        status: str,
        component_jid: str,
        detail: str,
    ) -> None:
        if component_jid:
            self.whatsapp_component_jid = component_jid
        self.whatsapp_link_status = status
        self.whatsapp_link_detail = detail
        code_dialog = getattr(self, "whatsapp_code_dialog", None)
        if status not in {"needs_pair_code", "needs_qr"} and code_dialog is not None:
            if code_dialog.IsModal():
                code_dialog.EndModal(wx.ID_OK if status == "connected" else wx.ID_CANCEL)

        if status == "connecting" and self.whatsapp_verified:
            message = "WhatsApp conectado. Sincronizando contactos y grupos..."
            self.connection_header.set_status(message)
            self.status_bar.SetStatusText(message)
            self._set_whatsapp_remote_actions_enabled(True)
            self._apply_pending_roster_if_ready()
            self.workspace_panel.Layout()
            return

        if status == "connected":
            self.whatsapp_pairing_bootstrap_generation += 1
            started_at = time.perf_counter()
            self.whatsapp_verified = True
            self.whatsapp_link_session = None
            self.whatsapp_link_mode = ""
            self.whatsapp_pair_phone_pending = ""
            self.whatsapp_qr_request_in_flight = False
            self.whatsapp_qr_restart_after_cancel = False
            self.whatsapp_qr_deadline = 0.0
            self.whatsapp_link_panel.clear()
            self._close_whatsapp_qr_dialog()
            code_dialog = getattr(self, "whatsapp_code_dialog", None)
            if code_dialog is not None and code_dialog.IsModal():
                code_dialog.EndModal(wx.ID_OK)
            if not self.workspace_panel.IsShown():
                self._set_connected_ui(True)
            message = "WhatsApp conectado"
            if detail:
                message += f". {detail}"
            self.connection_header.set_status(message)
            self.status_bar.SetStatusText(message)
            self._set_whatsapp_remote_actions_enabled(True)
            self._apply_pending_roster_if_ready()
            self.workspace_panel.Layout()
            self._debug_perf(
                "_handle_whatsapp_bridge_status.connected",
                started_at,
                status=status,
                has_pending_roster=self.pending_roster_chats is not None,
            )
            return

        if status == "paired":
            self.whatsapp_verified = False
            self.whatsapp_qr_request_in_flight = False
            self._close_whatsapp_qr_dialog()
            message = "Vinculación aceptada. Esperando la conexión autenticada de WhatsApp..."
        elif status == "connecting":
            self.whatsapp_verified = False
            message = "WhatsApp está iniciando sesión. Espera por favor."
        elif status == "needs_qr":
            self.whatsapp_verified = False
            self.whatsapp_qr_request_in_flight = True
            if (self.whatsapp_qr_deadline <= time.monotonic()
                    and not getattr(self, "whatsapp_link_protocol", False)):
                self.whatsapp_qr_deadline = (
                    time.monotonic() + WHATSAPP_QR_TIMEOUT_SECONDS
                )
            message = "WhatsApp está preparando el QR."
        elif status in {"needs_pairing", "needs_relogin", "needs_pair_code", "logged_out"}:
            self.whatsapp_verified = False
            message = "WhatsApp todavía no está vinculado."
        elif status == "needs_registration":
            self.whatsapp_verified = False
            message = "WhatsApp necesita registrarse en el bridge."
        elif status == "connection_error":
            self.whatsapp_verified = False
            message = "WhatsApp reportó un error de conexión."
        else:
            return

        self._set_whatsapp_remote_actions_enabled(False)

        if detail and status != "connecting":
            message = f"{message} {detail}"
        if status == "needs_qr" and self.whatsapp_qr_dialog is not None:
            self.whatsapp_qr_dialog.set_pending(
                self.whatsapp_qr_deadline,
                can_cancel=self._has_cancelable_whatsapp_link(component_jid),
            )
        qr_finished = status in {"needs_pairing", "needs_relogin", "logged_out"} and (
            self.whatsapp_qr_request_in_flight or self.whatsapp_qr_deadline > 0
        )
        if qr_finished:
            self._mark_whatsapp_qr_expired(message)
        if not self.workspace_panel.IsShown():
            self.login_panel.set_connecting(False)
            self.connection_header.set_account(self.current_jid)
            self._set_connected_ui(True)
        self.whatsapp_link_panel.set_status(
            message,
            action_label=(
                "Generar nuevo QR"
                if qr_finished
                else (
                    "Espera..."
                    if status == "connecting"
                    else self._whatsapp_link_action_label()
                )
            ),
            can_cancel=self._has_cancelable_whatsapp_link(component_jid),
            action_enabled=status not in {"connecting", "paired"},
        )
        if not getattr(self, "development_mode", False):
            self._show_chat_placeholder(
                "WhatsApp está iniciando sesión."
                if status == "connecting"
                else "WhatsApp requiere vinculacion."
            )
        self.connection_header.set_status(
            "WhatsApp iniciando sesión"
            if status == "connecting"
            else "WhatsApp requiere vinculacion"
        )
        self.status_bar.SetStatusText(message)
        self.workspace_panel.Layout()
        wx.CallAfter(self._focus_whatsapp_link_action)
        wx.CallAfter(self.speaker.speak, message)

    def _focus_whatsapp_link_action(self) -> None:
        if not self.whatsapp_link_panel.IsShownOnScreen():
            return
        self.Raise()
        self.whatsapp_link_panel.focus_action()

    def _handle_whatsapp_pairing_code(self, component_jid: str, code: str) -> None:
        self.whatsapp_component_jid = component_jid or self.whatsapp_component_jid
        self.status_bar.SetStatusText(f"Codigo de vinculacion: {code}")
        wx.CallAfter(self.speaker.speak, f"Codigo de vinculacion: {code}")
        dialog = WhatsAppPairingCodeDialog(self, code)
        self.whatsapp_code_dialog = dialog
        try:
            dialog.ShowModal()
        finally:
            self.whatsapp_code_dialog = None
            dialog.Destroy()

    def _handle_whatsapp_link_state(self, event: WhatsAppLinkState) -> None:
        if event.account_jid != self.current_jid.split("/", 1)[0]:
            return
        if event.generation < self.whatsapp_link_generation:
            return
        if (event.generation == self.whatsapp_link_generation
                and event.attempt == self.whatsapp_link_attempt
                and event.revision < self.whatsapp_link_revision):
            return
        if event.reason in WHATSAPP_LINK_OPERATION_ERRORS:
            # An operation error does not change the bridge revision; remember it
            # so the next identical status poll does not erase the explanation.
            self.whatsapp_link_error = (event.attempt, event.revision, event.reason)
        elif (not event.reason and not event.code and not event.image_data
                and self.whatsapp_link_error is not None
                and self.whatsapp_link_error[:2] == (event.attempt, event.revision)
                and event.generation == self.whatsapp_link_generation):
            return
        else:
            self.whatsapp_link_error = None
        self.whatsapp_link_protocol = True
        still_authenticated = self.whatsapp_verified and event.authenticated
        was_ready = self.whatsapp_verified or getattr(self, "whatsapp_link_recovering", False)
        recovering = was_ready and (
            (event.status == "connecting" and event.reason == "disconnected")
            or (event.status == "connection_error" and event.reason in {
                "status_unavailable", "connection_timeout",
            })
        )
        recovered = getattr(self, "whatsapp_link_recovering", False) and event.authenticated
        if recovering and not getattr(self, "whatsapp_link_recovering", False):
            self.whatsapp_recovery_roster = self.pending_roster_chats
        self.whatsapp_link_recovering = recovering
        # Unlike legacy "Syncing contacts" text, this is an explicit transport
        # authentication snapshot. A disconnect must revoke UI send permission.
        self.whatsapp_verified = event.authenticated
        if event.attempt != self.whatsapp_link_attempt:
            self._close_whatsapp_qr_dialog()
        if self.whatsapp_pair_code and (
                self.whatsapp_pair_code[0] != event.attempt or event.authenticated
                or event.status not in {"needs_pair_code", "connecting"}):
            self.whatsapp_pair_code = None
        # A scheduled bridge retry (rate limit) already covers a manual one.
        self.whatsapp_sync_menu_item.Enable(
            bool(event.authenticated and event.sync_phase == "error"
                 and event.sync_retry_in <= 0)
        )
        if event.authenticated and event.identity:
            MainWindow._check_whatsapp_identity(self, event.component_jid, event.identity)
        self.whatsapp_link_generation = event.generation
        self.whatsapp_link_attempt = event.attempt
        self.whatsapp_link_revision = event.revision
        context = (event.account_jid, event.generation, event.attempt, event.qr_revision)
        self.whatsapp_qr_context = context
        self.whatsapp_link_session = (
            (event.component_jid, "urn:can:whatsapp:linking:1", event.attempt)
            if event.attempt and not event.authenticated and event.status != "canceled" else None
        )
        messages = {
            **WHATSAPP_LINK_REASON_MESSAGES,
            "status_unavailable": ("No se pudo confirmar el estado del puente. "
                                   "No se inició otro intento."),
            "stale_attempt": "El intento cambió. Consulta el estado antes de reintentar.",
            "cancel_required": "Cancela el intento anterior antes de iniciar otro.",
            "cancel_failed": "No se confirmó la cancelación. El intento sigue pendiente.",
            "client_outdated": "El puente necesita actualizarse para vincular WhatsApp.",
            "stream_replaced": "Otra instancia está usando esta sesión de WhatsApp.",
            "unsupported_pairing": ("El puente no admite el método de verificación "
                                    "solicitado por WhatsApp."),
            "phone_pair_failed": ("No se pudo generar el código. "
                                  "Cancela este intento y vuelve a intentarlo."),
            "not_ready": ("WhatsApp no preparó la vinculación a tiempo. "
                          "Consulta el estado o cancela."),
            "login_failed": ("No se completó la conexión. "
                             "Puedes cancelar y reintentar sin borrar tus datos."),
            "connection_failed": "La conexión con WhatsApp falló. Tus datos se conservan.",
            "connection_timeout": ("WhatsApp no completó la conexión. "
                                   "Cancela y vuelve a intentarlo."),
            "qr_render_failed": "El puente no pudo preparar la imagen QR. Cancela y reintenta.",
        }
        status = "connected" if event.authenticated else event.status
        if status in {"expired", "canceled"}:
            status = "needs_relogin"
        elif status == "canceling":
            status = "connecting"
        # The retry wait is part of the key in whole minutes, so a manual retry or a
        # new cooldown updates the text without re-rendering every poll.
        key = (event.generation, event.attempt, status, event.reason, event.sync_phase,
               event.sync_reason, math.ceil(event.sync_retry_in / 60))
        if event.image_data:
            self.whatsapp_qr_deadline = event.qr_deadline
        if event.status == "canceled":
            self.whatsapp_pair_phone_pending = ""
            self.whatsapp_qr_context = None
            self._close_whatsapp_qr_dialog()
            if event.reason == "paired_after_cancel":
                # The phone finished linking during the cancel: never stack a new QR
                # on top of a device that now exists.
                self.whatsapp_qr_restart_after_cancel = False
            if self.whatsapp_qr_restart_after_cancel:
                self.whatsapp_qr_restart_after_cancel = False
                self.whatsapp_qr_request_in_flight = False
                wx.CallAfter(self._begin_whatsapp_qr_request)
                return
        if event.reason in {"cancel_failed", "stale_attempt", "status_unavailable",
                            "already_connected", "paired_after_cancel"}:
            self.whatsapp_qr_restart_after_cancel = False
        if self.whatsapp_link_state_key != key:
            self.whatsapp_link_state_key = key
            detail = messages.get(event.reason, "")
            if event.reason == "disconnected" and event.status == "connecting":
                detail = ""  # A transient transport drop is reconnection, not logout.
            if event.authenticated and event.sync_phase != "ready":
                detail = whatsapp_sync_detail(event.sync_phase, event.sync_reason,
                                              event.sync_retry_in)
            if event.authenticated:
                MainWindow._announce_whatsapp_sync_transition(self, event.sync_phase, detail)
            if recovering or recovered or still_authenticated:
                # Revoke send permission without replacing the conversation or
                # stealing focus. A temporary transport outage is not unlinking.
                self.whatsapp_link_status = status
                self.whatsapp_link_detail = detail
                message = ("WhatsApp conectado" if event.authenticated
                           else "Reconectando con WhatsApp...")
                if detail:
                    message = f"{message}. {detail}"
                self.connection_header.set_status(message)
                self.status_bar.SetStatusText(message)
                self._set_whatsapp_remote_actions_enabled(event.authenticated)
                if (recovered and self.pending_roster_chats is not self.whatsapp_recovery_roster):
                    self._apply_pending_roster_if_ready()
            else:
                self._handle_whatsapp_bridge_status(status, event.component_jid, detail)
        if (event.image_data and event.qr_deadline > time.monotonic()
                and status == "needs_qr" and not self.whatsapp_pair_phone_pending):
            self.whatsapp_qr_deadline = event.qr_deadline
            self._handle_whatsapp_qr_image_data(event.component_jid, event.image_data,
                                              "image/png", "", context=context)
        if event.code:
            self.whatsapp_pair_phone_pending = ""
            self.whatsapp_pairing_bootstrap_generation += 1
            self.whatsapp_pair_code = (event.attempt, event.code)
            if self.whatsapp_code_dialog is None:
                self._handle_whatsapp_pairing_code(event.component_jid, event.code)
        elif (self.whatsapp_pair_phone_pending
                and event.reason in WHATSAPP_LINK_OPERATION_ERRORS):
            # A refused phone request must not keep suppressing later QR images.
            self.whatsapp_pair_phone_pending = ""

    def _handle_whatsapp_link_cancel_result(
        self, component_jid: str, confirmed: bool, nothing_to_cancel: bool,
    ) -> None:
        if not self.whatsapp_qr_restart_after_cancel:
            return
        if confirmed:
            return  # The canceled snapshot itself resumes the pending restart.
        self.whatsapp_qr_restart_after_cancel = False
        self.whatsapp_qr_request_in_flight = False
        if nothing_to_cancel:
            # No attempt existed: there is nothing to stack on, so start directly.
            self.whatsapp_link_session = None
            wx.CallAfter(self._begin_whatsapp_qr_request)
            return
        message = "No se confirmó la cancelación. No se inició otro intento."
        if self.whatsapp_qr_dialog is not None:
            self.whatsapp_qr_dialog.set_error(
                message, can_cancel=self._has_cancelable_whatsapp_link(component_jid),
            )
        self.whatsapp_link_panel.set_status(
            message, action_label="Consultar estado",
            can_cancel=self._has_cancelable_whatsapp_link(component_jid),
        )
        self.workspace_panel.Layout()
        self.status_bar.SetStatusText(message)
        wx.CallAfter(self.speaker.speak, message)

    def _on_retry_whatsapp_sync(self, _event: wx.CommandEvent) -> None:
        if not self.whatsapp_component_jid:
            return
        self.whatsapp_sync_menu_item.Enable(False)
        message = "Reintentando la sincronización de WhatsApp..."
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)
        # The bridge's next state answers the request; it is announced once.
        self.whatsapp_sync_retry_pending = True
        self.xmpp.request_whatsapp_sync(self.whatsapp_component_jid)

    def _announce_whatsapp_sync_transition(self, phase: str, detail: str) -> None:
        """One NVDA announcement per sync transition, never one per message."""
        previous = getattr(self, "whatsapp_last_sync_phase", "")
        self.whatsapp_last_sync_phase = phase
        retry_pending = getattr(self, "whatsapp_sync_retry_pending", False)
        self.whatsapp_sync_retry_pending = False
        message = ""
        if phase == "ready" and previous in {"syncing", "error"}:
            message = "WhatsApp: contactos y grupos sincronizados."
        elif phase == "error" and (previous != "error" or retry_pending):
            message = f"WhatsApp: {detail}"
        speaker = getattr(self, "speaker", None)
        if message and speaker is not None:
            wx.CallAfter(speaker.speak, message)

    def _check_whatsapp_identity(self, component_jid: str, identity: str) -> None:
        """Warn once when another WhatsApp number is linked; never delete data."""
        account = self.current_jid
        # Link states repeat on every poll: check each identity once per process,
        # without reading settings.json again.
        checked = (account, component_jid, identity)
        if getattr(self, "_whatsapp_identity_checked", None) == checked:
            return
        self._whatsapp_identity_checked = checked
        store = self.settings_store
        previous = store.load_whatsapp_identity(account, component_jid)
        if previous == identity:
            return
        try:
            store.save_whatsapp_identity(account, component_jid, identity)
        except OSError:
            # A locked settings file must not interrupt the link-state handling;
            # the warning below still applies and the next session saves it.
            pass
        if not previous:
            return
        self.whatsapp_identity_changed = True
        message = ("Se vinculó un número de WhatsApp distinto al anterior. Los chats del "
                   "número anterior se conservan en este equipo, pero sus grupos no se "
                   "abrirán automáticamente.")
        self.status_bar.SetStatusText(message)
        wx.CallAfter(self.speaker.speak, message)

    def _handle_whatsapp_link_session_started(
        self,
        component_jid: str,
        command_node: str,
        session_id: str,
        mode: str,
    ) -> None:
        self.whatsapp_component_jid = component_jid or self.whatsapp_component_jid
        self.whatsapp_link_session = (component_jid, command_node, session_id)
        self.whatsapp_link_mode = mode
        if mode == "qr" and self.whatsapp_pair_phone_pending:
            self.whatsapp_qr_request_in_flight = True
            self.whatsapp_link_panel.set_status(
                "Preparando la sesión de WhatsApp para generar el código.",
                action_label="Espera...",
                can_cancel=True,
                action_enabled=False,
            )
            self.workspace_panel.Layout()
            return
        if mode == "code":
            self.whatsapp_link_panel.set_status(
                "Solicitando el codigo de vinculacion de WhatsApp.",
                action_label="Espera...",
                can_cancel=True,
                action_enabled=False,
            )
            self.workspace_panel.Layout()
            return
        self.whatsapp_qr_request_in_flight = True
        self.whatsapp_link_panel.set_status(
            "Generando el QR de vinculacion de WhatsApp.",
            action_label="Ver estado",
            can_cancel=True,
        )
        if self.whatsapp_qr_dialog is not None:
            if self.whatsapp_qr_deadline <= time.monotonic():
                self.whatsapp_qr_deadline = (
                    time.monotonic() + WHATSAPP_QR_TIMEOUT_SECONDS
                )
            self.whatsapp_qr_dialog.set_pending(
                self.whatsapp_qr_deadline,
                can_cancel=True,
            )
        self.workspace_panel.Layout()

    def _handle_whatsapp_link_session_ended(
        self,
        component_jid: str,
        command_node: str,
        session_id: str,
        canceled: bool,
        detail: str,
    ) -> None:
        if self.whatsapp_link_session != (component_jid, command_node, session_id):
            return
        was_phone_pairing_bootstrap = (
            self.whatsapp_link_mode == "qr" and bool(self.whatsapp_pair_phone_pending)
        )
        self.whatsapp_link_session = None
        self.whatsapp_link_mode = ""
        if was_phone_pairing_bootstrap:
            self.whatsapp_pair_phone_pending = ""
            self.whatsapp_pairing_bootstrap_generation += 1
        if self.whatsapp_qr_restart_after_cancel:
            if not canceled:
                self.whatsapp_qr_restart_after_cancel = False
                self.status_bar.SetStatusText(
                    "No se confirmó la cancelación. No se inició otro intento."
                )
                return
            self.whatsapp_qr_restart_after_cancel = False
            self.whatsapp_qr_request_in_flight = False
            self.whatsapp_qr_path = ""
            self.whatsapp_qr_deadline = 0.0
            wx.CallAfter(self._begin_whatsapp_qr_request)
            return

        self.whatsapp_qr_request_in_flight = False
        if canceled:
            self._close_whatsapp_qr_dialog()
            self.status_bar.SetStatusText(detail or "Vinculacion cancelada")
            wx.CallAfter(self.speaker.speak, "Vinculacion cancelada")
        elif detail and self.whatsapp_qr_dialog is not None:
            self.whatsapp_qr_dialog.set_error(
                f"La vinculacion no pudo continuar: {detail}",
                can_cancel=False,
            )
        if self.whatsapp_link_panel.IsShown():
            self.whatsapp_link_panel.set_status(
                detail or "WhatsApp todavía no está vinculado.",
                action_label="Generar nuevo QR" if not canceled else "Generar QR",
                can_cancel=False,
            )
            self.workspace_panel.Layout()
            wx.CallAfter(self._focus_whatsapp_link_action)

    def _whatsapp_link_action_label(self) -> str:
        if self.whatsapp_qr_path:
            return (
                "Mostrar QR"
                if self.whatsapp_qr_deadline > time.monotonic()
                else "Generar nuevo QR"
            )
        if self.whatsapp_qr_request_in_flight or self.whatsapp_link_session is not None:
            return (
                "Ver estado"
                if self.whatsapp_qr_deadline > time.monotonic()
                else "Generar nuevo QR"
            )
        if self.whatsapp_qr_dialog is not None:
            return "Ver estado"
        if self.whatsapp_link_status == "needs_registration":
            return "Registrar y generar QR"
        return "Generar QR"

    def _refresh_whatsapp_link_panel_actions(self) -> None:
        if not self.whatsapp_link_panel.IsShown():
            return

        self.whatsapp_link_panel.set_status(
            self.whatsapp_link_panel.message.GetLabel(),
            action_label=self._whatsapp_link_action_label(),
            can_cancel=self._has_cancelable_whatsapp_link(self.whatsapp_component_jid),
        )
        if self.whatsapp_qr_dialog is not None:
            self.whatsapp_qr_dialog.set_can_cancel(
                self._has_cancelable_whatsapp_link(self.whatsapp_component_jid)
            )
        self.workspace_panel.Layout()

    def _has_cancelable_whatsapp_link(self, component_jid: str = "") -> bool:
        if self.whatsapp_link_session is None:
            return False
        if not component_jid:
            return True
        return self.whatsapp_link_session[0] == component_jid

    def _on_cancel_whatsapp_link(self, _event: wx.CommandEvent) -> None:
        self.whatsapp_qr_restart_after_cancel = False
        component_jid = (
            self.whatsapp_link_session[0]
            if self.whatsapp_link_session is not None
            else self.whatsapp_component_jid
        )
        if not component_jid:
            self.status_bar.SetStatusText("No hay vinculacion en curso para cancelar")
            return

        self.status_bar.SetStatusText("Cancelando vinculacion...")
        self.xmpp.cancel_whatsapp_linking(component_jid)

    def _show_whatsapp_qr_status(self) -> None:
        if self.whatsapp_qr_dialog is not None:
            self._focus_whatsapp_qr_dialog()
            return

        dialog = self._create_whatsapp_qr_dialog()
        can_cancel = self._has_cancelable_whatsapp_link(self.whatsapp_component_jid)
        if self.whatsapp_qr_path:
            if self.whatsapp_qr_deadline > time.monotonic():
                dialog.set_image(
                    self.whatsapp_qr_path,
                    self.whatsapp_qr_deadline,
                    can_cancel=can_cancel,
                )
            else:
                dialog.set_expired(
                    "El QR expiro. Genera uno nuevo para volver a intentarlo.",
                    can_cancel=can_cancel,
                )
        elif self.whatsapp_qr_request_in_flight:
            if self.whatsapp_qr_deadline > time.monotonic():
                dialog.set_pending(self.whatsapp_qr_deadline, can_cancel=can_cancel)
            else:
                self.whatsapp_qr_request_in_flight = False
                dialog.set_expired(
                    "La solicitud de QR expiro. Genera una nueva para continuar.",
                    can_cancel=can_cancel,
                )
        else:
            dialog.set_expired(
                "No hay un QR vigente. Genera uno nuevo para continuar.",
                can_cancel=can_cancel,
            )
        dialog.Show()
        self._focus_whatsapp_qr_dialog()

    def _handle_whatsapp_qr_image(
        self,
        component_jid: str,
        image_url: str,
        mime: str,
        filename: str,
    ) -> None:
        if getattr(self, "whatsapp_link_protocol", False):
            return
        if self.whatsapp_verified:
            return
        if (not getattr(self, "whatsapp_link_protocol", False)
                and self._request_pending_whatsapp_pair_code(component_jid)):
            return
        if image_url in self.whatsapp_qr_downloads_in_progress:
            self._focus_whatsapp_qr_dialog()
            return

        self.whatsapp_component_jid = component_jid or self.whatsapp_component_jid
        self.whatsapp_qr_downloads_in_progress.add(image_url)
        qr_context = (self.current_jid, self.whatsapp_pairing_bootstrap_generation,
                      self.whatsapp_qr_deadline)
        self.status_bar.SetStatusText("Descargando QR de vinculacion...")
        message = Message(
            chat_jid=component_jid,
            sender_jid=component_jid,
            body="QR de vinculacion",
            media_url=image_url,
            media_kind="image",
            media_mime=mime,
            media_filename=filename or "qr-whatsapp.png",
        )

        def worker() -> None:
            try:
                downloaded = download_media(message, self.current_jid or "cuenta")
            except Exception as exc:
                wx.CallAfter(
                    self.status_bar.SetStatusText,
                    f"No se pudo descargar el QR: {exc}",
                )
                return
            finally:
                wx.CallAfter(self.whatsapp_qr_downloads_in_progress.discard, image_url)

            wx.CallAfter(self._show_downloaded_whatsapp_qr, downloaded.path, qr_context)

        threading.Thread(target=worker, daemon=True).start()

    def _show_downloaded_whatsapp_qr(self, path: Path, context: tuple) -> None:
        current = (self.current_jid, self.whatsapp_pairing_bootstrap_generation,
                   self.whatsapp_qr_deadline)
        if context != current or not self.whatsapp_qr_request_in_flight:
            return
        self._show_whatsapp_qr(path)

    def _handle_whatsapp_qr_image_data(
        self,
        component_jid: str,
        image_data: bytes,
        mime: str,
        filename: str,
        *,
        context: tuple | None = None,
    ) -> None:
        if getattr(self, "whatsapp_link_protocol", False):
            if context is None or context != self.whatsapp_qr_context:
                return
        if self.whatsapp_verified:
            return
        if (not getattr(self, "whatsapp_link_protocol", False)
                and self._request_pending_whatsapp_pair_code(component_jid)):
            return

        self.whatsapp_component_jid = component_jid or self.whatsapp_component_jid
        digest = hashlib.sha256(image_data).hexdigest()[:16]
        extension = self._image_extension_from_mime(mime)
        filename = Path(filename).name if filename else ""
        safe_filename = (
            filename if filename.endswith(extension) else f"qr-whatsapp-{digest}{extension}"
        )
        qr_dir = APP_DIR / "whatsapp-linking"
        qr_dir.mkdir(parents=True, exist_ok=True)
        path = qr_dir / safe_filename
        try:
            path.write_bytes(image_data)
        except OSError as exc:
            self.status_bar.SetStatusText(f"No se pudo guardar el QR: {exc}")
            return

        self._show_whatsapp_qr(path)

    @staticmethod
    def _image_extension_from_mime(mime: str) -> str:
        return {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/webp": ".webp",
        }.get(mime.casefold(), ".png")

    def _show_whatsapp_qr(self, path: Path) -> None:
        if self.whatsapp_verified:
            return

        path_text = str(path)
        if not wx.Image.CanRead(path_text):
            self.status_bar.SetStatusText("El QR recibido no es una imagen válida")
            return

        if self.whatsapp_qr_deadline <= 0 and not getattr(self, "whatsapp_link_protocol", False):
            self.whatsapp_qr_deadline = time.monotonic() + WHATSAPP_QR_TIMEOUT_SECONDS
        if self.whatsapp_qr_deadline <= time.monotonic():
            self._mark_whatsapp_qr_expired(
                "El QR llego despues de expirar. Genera uno nuevo para continuar."
            )
            return

        self.status_bar.SetStatusText("QR de vinculacion listo")
        wx.CallAfter(self.speaker.speak, "QR de vinculacion listo")
        self.whatsapp_qr_path = path_text
        dialog = self.whatsapp_qr_dialog or self._create_whatsapp_qr_dialog()
        was_shown = dialog.IsShown()
        if not dialog.set_image(
            path_text,
            self.whatsapp_qr_deadline,
            can_cancel=self._has_cancelable_whatsapp_link(self.whatsapp_component_jid),
        ):
            self.status_bar.SetStatusText("El QR recibido no es una imagen valida")
            return
        if not dialog.IsShown():
            dialog.Show()
        self._refresh_whatsapp_link_panel_actions()
        if not was_shown:
            self._focus_whatsapp_qr_dialog()

    def _create_whatsapp_qr_dialog(self) -> WhatsAppQrDialog:
        dialog = WhatsAppQrDialog(self, on_expired=self._on_whatsapp_qr_expired)
        self.whatsapp_qr_dialog = dialog
        dialog.Bind(wx.EVT_CLOSE, self._on_whatsapp_qr_dialog_close)
        dialog.retry_button.Bind(wx.EVT_BUTTON, self._on_retry_whatsapp_qr)
        dialog.cancel_link_button.Bind(wx.EVT_BUTTON, self._on_cancel_whatsapp_link)
        return dialog

    def _focus_whatsapp_qr_dialog(self) -> None:
        dialog = self.whatsapp_qr_dialog
        if dialog is None:
            return

        if dialog.IsIconized():
            dialog.Iconize(False)
        if not dialog.IsMaximized():
            dialog.Maximize(True)
        dialog.Raise()
        dialog.RequestUserAttention()
        dialog.close_button.SetFocus()

    def _close_whatsapp_qr_dialog(self) -> None:
        dialog = self.whatsapp_qr_dialog
        self.whatsapp_qr_dialog = None
        self.whatsapp_qr_path = ""
        self.whatsapp_qr_deadline = 0.0
        self.whatsapp_qr_downloads_in_progress.clear()
        if dialog is not None:
            dialog.Destroy()
        self._refresh_whatsapp_link_panel_actions()

    def _on_whatsapp_qr_dialog_close(self, event: wx.CloseEvent) -> None:
        dialog = self.whatsapp_qr_dialog
        self.whatsapp_qr_dialog = None
        if dialog is not None:
            dialog.Destroy()
        self._refresh_whatsapp_link_panel_actions()
        event.Skip(False)

    def _on_open_whatsapp_link(self, _event: wx.CommandEvent) -> None:
        if not self.whatsapp_component_jid:
            wx.MessageBox(
                "Todavia no detecte el componente de WhatsApp.",
                "Vincular WhatsApp",
            )
            return

        if (getattr(self, "whatsapp_link_protocol", False) and self.whatsapp_pair_code
                and self.whatsapp_pair_code[0] == self.whatsapp_link_attempt
                and self.whatsapp_link_status == "needs_pair_code"):
            self._handle_whatsapp_pairing_code(
                self.whatsapp_component_jid, self.whatsapp_pair_code[1],
            )
            return
        method = self._choose_whatsapp_link_method()
        if getattr(self, "whatsapp_link_protocol", False):
            if method == "phone":
                self._begin_whatsapp_phone_pairing()
            elif method == "qr":
                if self.whatsapp_qr_path and self.whatsapp_qr_deadline > time.monotonic():
                    self._show_whatsapp_qr_status()
                elif self.whatsapp_link_status in {"connecting", "paired"}:
                    self.xmpp.request_whatsapp_link_status(self.whatsapp_component_jid)
                else:
                    self._begin_whatsapp_qr_request()
            return
        if method == "phone":
            self._begin_whatsapp_phone_pairing()
        elif (
            self.whatsapp_qr_dialog is not None
            or self.whatsapp_qr_path
            or self.whatsapp_qr_request_in_flight
        ):
            self._show_whatsapp_qr_status()
        elif method == "qr":
            self._begin_whatsapp_qr_request()

    def _choose_whatsapp_link_method(self) -> str:
        if self.whatsapp_link_status == "needs_registration":
            wx.MessageBox(
                "Primero prepara la cuenta en el bridge. Cuando WhatsApp quede listo "
                "para vincularse, podrás elegir QR o código por número.",
                "Vincular WhatsApp",
                wx.OK | wx.ICON_INFORMATION,
                self,
            )
            return "qr"

        dialog = wx.SingleChoiceDialog(
            self,
            "Elige cómo quieres vincular este cliente en WhatsApp.",
            "Vincular WhatsApp",
            [
                "Escanear un código QR",
                "Usar un código con mi número de teléfono",
            ],
        )
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return ""
            return "qr" if dialog.GetSelection() == 0 else "phone"
        finally:
            dialog.Destroy()

    def _begin_whatsapp_phone_pairing(self) -> None:
        phone = self._prompt_whatsapp_pair_phone()
        if phone is None:
            return

        self.whatsapp_pair_phone_pending = phone
        if getattr(self, "whatsapp_link_protocol", False):
            self._close_whatsapp_qr_dialog()
            self.whatsapp_link_panel.set_status(
                "Preparando el código en el puente. No es un SMS; aparecerá en esta computadora.",
                action_label="Consultar estado", can_cancel=bool(self.whatsapp_link_attempt),
            )
            self.xmpp.request_whatsapp_pair_code(self.whatsapp_component_jid, phone)
            return
        self.whatsapp_pairing_bootstrap_generation += 1
        bootstrap_generation = self.whatsapp_pairing_bootstrap_generation
        wx.CallLater(
            WHATSAPP_QR_TIMEOUT_SECONDS * 1000,
            self._on_whatsapp_phone_pairing_bootstrap_timeout,
            bootstrap_generation,
        )
        self.whatsapp_link_panel.set_status(
            "Preparando la sesión para solicitar el código de vinculacion de WhatsApp.",
            action_label="Espera...",
            action_enabled=False,
        )
        self.workspace_panel.Layout()
        self.status_bar.SetStatusText("Preparando código de vinculacion...")
        wx.CallAfter(self.speaker.speak, "Preparando código de vinculacion")
        if self.whatsapp_qr_path:
            self._request_pending_whatsapp_pair_code(self.whatsapp_component_jid)
            return
        self._request_whatsapp_link_command()

    def _on_whatsapp_phone_pairing_bootstrap_timeout(self, generation: int) -> None:
        if (
            generation != self.whatsapp_pairing_bootstrap_generation
            or not self.whatsapp_pair_phone_pending
        ):
            return

        self.whatsapp_pair_phone_pending = ""
        self.whatsapp_pairing_bootstrap_generation += 1
        self.whatsapp_qr_request_in_flight = False
        self.whatsapp_qr_deadline = 0.0
        can_cancel = self._has_cancelable_whatsapp_link(self.whatsapp_component_jid)
        message = (
            "El puente no confirmó la sesión de WhatsApp a tiempo. No llegó la señal "
            "necesaria para pedir el código. "
        )
        if can_cancel:
            message += "Cancela el intento pendiente antes de volver a intentar la vinculación."
        else:
            message += "Vuelve a intentar la vinculación."
        self.whatsapp_link_panel.set_status(
            message,
            action_label="Reintentar vinculación",
            can_cancel=can_cancel,
            action_enabled=not can_cancel,
        )
        self.workspace_panel.Layout()
        self.status_bar.SetStatusText(message)
        wx.CallAfter(self.speaker.speak, message)
        wx.CallAfter(self._focus_whatsapp_link_action)

    def _mark_whatsapp_phone_pairing_error(self) -> None:
        self.whatsapp_pair_phone_pending = ""
        self.whatsapp_pairing_bootstrap_generation += 1
        self.whatsapp_qr_request_in_flight = False
        self.whatsapp_qr_deadline = 0.0
        can_cancel = self._has_cancelable_whatsapp_link(self.whatsapp_component_jid)
        visible_message = (
            "El puente rechazó la solicitud para preparar la vinculación por teléfono. "
        )
        if can_cancel:
            visible_message += "Cancela el intento pendiente antes de volver a intentarlo."
        else:
            visible_message += "Vuelve a intentarlo."
        self.whatsapp_link_panel.set_status(
            visible_message,
            action_label="Reintentar vinculación",
            can_cancel=can_cancel,
            action_enabled=not can_cancel,
        )
        self.workspace_panel.Layout()
        self.status_bar.SetStatusText(visible_message)
        wx.CallAfter(self.speaker.speak, visible_message)
        wx.CallAfter(self._focus_whatsapp_link_action)

    def _request_pending_whatsapp_pair_code(self, component_jid: str) -> bool:
        phone = self.whatsapp_pair_phone_pending
        if not phone:
            return False
        expected_component = self.whatsapp_component_jid.split("/", 1)[0]
        received_component = component_jid.split("/", 1)[0]
        if expected_component and received_component != expected_component:
            return False

        self.whatsapp_pair_phone_pending = ""
        self.whatsapp_pairing_bootstrap_generation += 1
        self.whatsapp_qr_request_in_flight = False
        self.whatsapp_qr_path = ""
        self.whatsapp_qr_deadline = 0.0
        self.status_bar.SetStatusText("Solicitando código de vinculacion...")
        self.whatsapp_link_panel.set_status(
            "Solicitando el código de vinculacion de WhatsApp.",
            action_label="Espera...",
            action_enabled=False,
        )
        self.workspace_panel.Layout()
        self.xmpp.request_whatsapp_pair_code(received_component, phone)
        return True

    def _prompt_whatsapp_pair_phone(self) -> str | None:
        while True:
            dialog = wx.TextEntryDialog(
                self,
                "Escribe el número de tu WhatsApp en formato internacional, por ejemplo "
                "+52 202 555 0100. El código aparecerá aquí; no se envía por SMS. "
                "En tu teléfono abre Dispositivos vinculados > Vincular un dispositivo > "
                "Vincular con número de teléfono e introduce ese código.",
                "Vincular con número de teléfono",
            )
            try:
                if dialog.ShowModal() != wx.ID_OK:
                    return None
                value = dialog.GetValue()
            finally:
                dialog.Destroy()

            try:
                return normalize_phone_number(value).e164
            except PhoneNumberError as exc:
                wx.MessageBox(str(exc), "Número de teléfono", wx.OK | wx.ICON_WARNING, self)

    def _begin_whatsapp_qr_request(self) -> None:
        if not self.whatsapp_component_jid:
            return

        self.whatsapp_pair_phone_pending = ""

        if self.whatsapp_link_session is not None:
            self.whatsapp_qr_restart_after_cancel = True
            self.status_bar.SetStatusText("Preparando una nueva vinculacion...")
            if self.whatsapp_qr_dialog is not None:
                self.whatsapp_qr_dialog.set_pending(
                    time.monotonic() + WHATSAPP_QR_TIMEOUT_SECONDS,
                    can_cancel=True,
                )
            self.xmpp.cancel_whatsapp_linking(self.whatsapp_link_session[0])
            return

        self.whatsapp_qr_path = ""
        self.whatsapp_qr_deadline = time.monotonic() + WHATSAPP_QR_TIMEOUT_SECONDS
        self.whatsapp_qr_request_in_flight = True
        dialog = self.whatsapp_qr_dialog or self._create_whatsapp_qr_dialog()
        dialog.set_pending(self.whatsapp_qr_deadline, can_cancel=False)
        if not dialog.IsShown():
            dialog.Show()
        self.whatsapp_link_panel.set_status(
            "Solicitando un QR a WhatsApp.",
            action_label="Ver estado",
            can_cancel=False,
        )
        self.workspace_panel.Layout()
        self.status_bar.SetStatusText("Solicitando QR de vinculacion...")
        wx.CallAfter(self.speaker.speak, "Solicitando QR de vinculacion")
        self._request_whatsapp_link_command()
        self._focus_whatsapp_qr_dialog()

    def _request_whatsapp_link_command(self) -> None:
        if self.whatsapp_link_status == "needs_registration":
            self.xmpp.request_whatsapp_registration(self.whatsapp_component_jid)
            return
        self.xmpp.request_whatsapp_relogin(self.whatsapp_component_jid)

    def _on_retry_whatsapp_qr(self, _event: wx.CommandEvent) -> None:
        self._begin_whatsapp_qr_request()

    def _on_whatsapp_qr_expired(self) -> None:
        message = "El QR expiro. Genera uno nuevo para volver a intentarlo."
        self._mark_whatsapp_qr_expired(message)
        wx.CallAfter(self.speaker.speak, message)

    def _mark_whatsapp_qr_expired(self, message: str) -> None:
        self.whatsapp_pairing_bootstrap_generation += 1
        self.whatsapp_qr_request_in_flight = False
        self.whatsapp_qr_path = ""
        self.whatsapp_qr_deadline = 0.0
        can_cancel = self._has_cancelable_whatsapp_link(self.whatsapp_component_jid)
        if self.whatsapp_qr_dialog is not None:
            self.whatsapp_qr_dialog.set_expired(message, can_cancel=can_cancel)
        if self.whatsapp_link_panel.IsShown():
            self.whatsapp_link_panel.set_status(
                message,
                action_label="Generar nuevo QR",
                can_cancel=can_cancel,
            )
            self.workspace_panel.Layout()
        self.status_bar.SetStatusText(message)

    def _mark_whatsapp_qr_error(self, message: str) -> None:
        self.whatsapp_pairing_bootstrap_generation += 1
        self.whatsapp_qr_request_in_flight = False
        self.whatsapp_qr_path = ""
        self.whatsapp_qr_deadline = 0.0
        can_cancel = self._has_cancelable_whatsapp_link(self.whatsapp_component_jid)
        if self.whatsapp_qr_dialog is not None:
            self.whatsapp_qr_dialog.set_error(message, can_cancel=can_cancel)
        if self.whatsapp_link_panel.IsShown():
            self.whatsapp_link_panel.set_status(
                message,
                action_label="Generar nuevo QR",
                can_cancel=can_cancel,
            )
            self.workspace_panel.Layout()

    def _apply_pending_roster_if_ready(self) -> None:
        started_at = time.perf_counter()
        if not self.whatsapp_verified:
            return
        if self.pending_roster_chats is None:
            self._apply_cached_chats_after_whatsapp_verified()
            self._debug_perf("_apply_pending_roster_if_ready.waiting", started_at)
            return

        self._apply_roster_chats(self.pending_roster_chats)
        self._apply_pending_discovered_chats()
        self._debug_perf(
            "_apply_pending_roster_if_ready.applied",
            started_at,
            chats=len(self.pending_roster_chats),
        )

    def _apply_pending_discovered_chats(self) -> None:
        pending = getattr(self, "pending_discovered_chats", None)
        if not pending or not self.whatsapp_verified:
            return
        self.pending_discovered_chats = {}
        self._upsert_discovered_chats(list(pending.values()))

    def _handle_roster_changed(self, chats: list[Chat]) -> None:
        """Incremental roster: names and searchable chats, never focus or order."""
        self.pending_roster_chats = chats
        self.roster_jids = {chat.jid for chat in chats}
        self._update_chat_names(chats)
        if not self.whatsapp_verified or not getattr(self, "roster_presented", False):
            return  # The first presentation applies this roster itself.
        self._upsert_discovered_chats(chats, update_status=False)

    def _handle_whatsapp_unread_summary(self, event: WhatsAppUnreadSummary) -> None:
        """The phone's unread state from the history sync is authoritative."""
        unread = max(event.unread_count, 1 if event.marked_unread else 0)
        current = self.conversation.current_chat
        if (current is not None and current.jid == event.chat_jid
                and self.conversation.IsShown() and self.IsActive()):
            return  # The user is reading this chat right now.
        if self.loading_initial_chat_activity:
            pending = self.pending_chat_activity.get(event.chat_jid)
            self.pending_chat_activity[event.chat_jid] = (
                replace(pending, unread_count=unread) if pending is not None
                else ChatActivityLoaded(chat_jid=event.chat_jid, sent_at=None,
                                        unread_count=unread, is_group=event.is_group)
            )
        self._update_chat_summary(event.chat_jid, unread_count=unread, is_group=event.is_group)
        MainWindow._request_chat_list_refresh(self)

    def _apply_cached_chats_after_whatsapp_verified(self) -> None:
        cached_chats = self._load_cached_chats()
        self._set_searchable_chats(cached_chats)
        visible_chats = self._chats_with_activity(cached_chats)
        self.loaded_chat_summaries = len(visible_chats)
        if not visible_chats:
            self._show_chat_placeholder("WhatsApp conectado. Cargando chats...")
            self.status_bar.SetStatusText("WhatsApp conectado. Cargando chats...")
            return

        self.chat_list.set_chats(self._sort_chats_by_recency(visible_chats))
        if self.chat_list.IsShown():
            if not self.chat_list.selected_chat():
                self.chat_list.select_first()
            self.chat_list.focus()
        self.status_bar.SetStatusText(
            f"WhatsApp conectado. {self.loaded_chat_summaries} chats locales disponibles."
        )

    def _set_whatsapp_remote_actions_enabled(self, enabled: bool) -> None:
        if not enabled and self.audio_recorder.is_recording:
            self.audio_recorder.cancel()
            self.conversation.set_recording_state(False)
        self.conversation.set_remote_actions_enabled(enabled)
        VoiceIntegrationMixin._sync_voice_connection(self, enabled)
        self.chat_list.set_new_chat_enabled(enabled)
        self.connection_header.mark_all_read_button.Enable(enabled)
        current_chat = self.conversation.current_chat
        if enabled and current_chat is not None:
            self._refresh_load_older_button(current_chat.jid)

    def _require_whatsapp_connection(self) -> bool:
        if self.whatsapp_verified:
            return True

        message = "WhatsApp todavía está sincronizando. Espera la confirmación de conexión."
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)
        return False

    def _apply_roster_chats(self, chats: list[Chat]) -> None:
        if not self.whatsapp_verified:
            return

        started_at = time.perf_counter()
        load_started_at = time.perf_counter()
        cached_chats = self._load_cached_chats()
        self._debug_perf(
            "_apply_roster_chats.load_cached_chats",
            load_started_at,
            cached=len(cached_chats),
            roster=len(chats),
        )
        merge_started_at = time.perf_counter()
        self._set_searchable_chats(self._merge_chat_lists(chats, cached_chats))
        self._debug_perf(
            "_apply_roster_chats.merge_searchable",
            merge_started_at,
            searchable=len(self.searchable_chats_by_jid),
        )
        visible_cached_chats = self._chats_with_activity(cached_chats)
        visible_cached_jids = {chat.jid for chat in visible_cached_chats}
        # Assistants only known from the roster have no cached row yet.
        for chat in chats:
            if chat.jid not in visible_cached_jids and is_meta_ai_assistant_jid(chat.jid):
                visible_cached_chats.append(chat)
                visible_cached_jids.add(chat.jid)
        self.loaded_chat_summaries = len(visible_cached_chats)
        self.loading_initial_chat_activity = True
        self.pending_chat_activity = {}
        active_group_jids = [
            chat.jid
            for chat in cached_chats
            if chat.is_group and (chat.auto_join or chat.jid in visible_cached_jids)
        ]
        # Cached groups may belong to a previously linked number: do not join them
        # automatically (the bridge would reject them). Opening one still joins it.
        if not getattr(self, "whatsapp_identity_changed", False):
            self.xmpp.monitor_group_chats(active_group_jids)
        render_started_at = time.perf_counter()
        self.chat_list.set_chats(self._sort_chats_by_recency(visible_cached_chats))
        self._debug_perf(
            "_apply_roster_chats.render_local_list",
            render_started_at,
            cached=len(cached_chats),
            visible=len(visible_cached_chats),
        )
        if not self.chat_list.selected_chat():
            self.chat_list.select_first()
        # Only the first presentation moves focus. A reconnect or relink keeps
        # the user's focus, open conversation and reading position.
        if not getattr(self, "roster_presented", False):
            self.chat_list.focus()
        self.roster_presented = True
        self.status_bar.SetStatusText(
            f"{self.loaded_chat_summaries} chats locales. Cargando actualizaciones..."
        )
        self.xmpp.load_recent_activity(self.roster_jids)
        wx.CallLater(
            INITIAL_CHAT_LOAD_FALLBACK_MS,
            self._finish_initial_chat_loading_if_needed,
        )
        self._debug_perf(
            "_apply_roster_chats.total",
            started_at,
            cached=len(cached_chats),
            roster=len(chats),
        )

    def _show_chat_placeholder(self, text: str) -> None:
        self.chat_list.set_placeholder(text)
        if self.conversation.IsShown():
            self._show_chat_list()

    def _on_chat_selected(self, _event: wx.CommandEvent) -> None:
        if not self.chat_list.IsShown():
            return

        if self.chat_list.is_updating:
            return

        if self.chat_list.is_searching:
            return

        self.chat_list.selected_chat()

    def _on_open_selected_chat(self, _event: wx.Event) -> None:
        self._show_selected_chat()

    def _on_chat_list_key_down(self, event: wx.KeyEvent) -> None:
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self._clear_chat_search(focus_list=True)
            return

        if event.GetKeyCode() == wx.WXK_F2:
            self._rename_selected_chat()
            return

        if event.ControlDown() and event.GetKeyCode() == ord("M"):
            self._toggle_selected_chat_mute()
            return

        event.Skip()

    def _on_chat_list_context_menu(self, event: wx.ContextMenuEvent) -> None:
        position = event.GetPosition()
        if position != wx.DefaultPosition:
            hit = self.chat_list.list_box.HitTest(
                self.chat_list.list_box.ScreenToClient(position)
            )
            index = hit[0] if isinstance(hit, tuple) else hit
            if index != wx.NOT_FOUND:
                self.chat_list.list_box.SetSelection(index)
                self.chat_list.selected_chat()
        self._show_chat_context_menu()

    def _show_chat_context_menu(self) -> None:
        chat = self.chat_list.selected_chat()
        if chat is None:
            return

        menu = wx.Menu()
        if VoiceIntegrationMixin._voice_chat_supported(self, chat):
            call_item = menu.Append(wx.ID_ANY, "Llamar…")
            call_item.Enable(self.whatsapp_verified)
            self.Bind(wx.EVT_MENU, lambda _event, target=chat: self._call_voice_contact(target),
                      call_item)
            menu.AppendSeparator()
        rename_item = menu.Append(wx.ID_ANY, "Cambiar nombre\tF2")
        mute_item = menu.Append(
            wx.ID_ANY,
            "Desilenciar chat" if chat.notifications_muted else "Silenciar chat",
        )
        sound_item = menu.Append(wx.ID_ANY, "Elegir sonido de notificación...")
        default_sound_item = menu.Append(wx.ID_ANY, "Usar sonido general")
        default_sound_item.Enable(bool(chat.notification_sound_path))
        pin_label = "Desfijar chat" if self._is_chat_pinned(chat.jid) else "Fijar chat"
        pin_item = menu.Append(wx.ID_ANY, pin_label)
        if not self._is_chat_pinned(chat.jid) and len(self.pinned_chat_jids) >= MAX_PINNED_CHATS:
            pin_item.Enable(False)
        menu.AppendSeparator()
        delete_item = menu.Append(wx.ID_ANY, "Eliminar chat...")

        self.Bind(wx.EVT_MENU, lambda _event: self._rename_selected_chat(), rename_item)
        self.Bind(wx.EVT_MENU, lambda _event: self._toggle_selected_chat_mute(), mute_item)
        self.Bind(
            wx.EVT_MENU,
            lambda _event, jid=chat.jid: self._choose_notification_sound_for_chat(jid),
            sound_item,
        )
        self.Bind(
            wx.EVT_MENU,
            lambda _event, jid=chat.jid: self._set_chat_notification_sound_path(jid, ""),
            default_sound_item,
        )
        self.Bind(wx.EVT_MENU, lambda _event: self._toggle_selected_chat_pin(), pin_item)
        self.Bind(wx.EVT_MENU, lambda _event: self._delete_selected_chat(), delete_item)
        self.PopupMenu(menu)
        menu.Destroy()

    def _load_pinned_chats(self) -> None:
        self.pinned_chat_jids = self.settings_store.load_pinned_chats(self.current_jid)
        self.chat_list.set_pinned_chat_jids(self.pinned_chat_jids)

    def _is_chat_pinned(self, chat_jid: str) -> bool:
        return chat_jid in getattr(self, "pinned_chat_jids", [])

    def _save_pinned_chats(self) -> bool:
        if not self.current_jid:
            return False
        try:
            self.settings_store.save_pinned_chats(self.current_jid, self.pinned_chat_jids)
        except Exception:
            self.status_bar.SetStatusText("No se pudo guardar los chats fijados")
            return False
        return True

    def _load_cleared_chat_cutoffs(self) -> None:
        self.cleared_chat_cutoffs = self.settings_store.load_cleared_chat_cutoffs(
            self.current_jid
        )

    def _save_cleared_chat_cutoffs(self) -> bool:
        if not self.current_jid:
            return False
        try:
            self.settings_store.save_cleared_chat_cutoffs(
                self.current_jid,
                self.cleared_chat_cutoffs,
            )
        except Exception:
            self.status_bar.SetStatusText("No se pudo guardar el borrado local del chat")
            return False
        return True

    def _mark_chat_content_cleared(self, chat_jid: str) -> None:
        if not hasattr(self, "cleared_chat_cutoffs"):
            self.cleared_chat_cutoffs = {}
        self.cleared_chat_cutoffs[chat_jid] = time.time()
        self._save_cleared_chat_cutoffs()

    def _forget_cleared_chat_content(self, chat_jid: str) -> None:
        cutoffs = getattr(self, "cleared_chat_cutoffs", {})
        if chat_jid not in cutoffs:
            return
        cutoffs.pop(chat_jid, None)
        self._save_cleared_chat_cutoffs()

    def _cleared_chat_blocks_timestamp(
        self,
        chat_jid: str,
        timestamp: float | None,
    ) -> bool:
        cutoff = getattr(self, "cleared_chat_cutoffs", {}).get(chat_jid)
        if cutoff is None:
            return False
        return timestamp is None or timestamp <= cutoff

    def _messages_after_chat_clear(
        self,
        chat_jid: str,
        messages: list[Message],
    ) -> list[Message]:
        cutoff = getattr(self, "cleared_chat_cutoffs", {}).get(chat_jid)
        if cutoff is None:
            return messages
        return [
            message
            for message in messages
            if self._message_timestamp(message) > cutoff
        ]

    def _chat_is_cleared_without_new_activity(self, chat: Chat) -> bool:
        return self._cleared_chat_blocks_timestamp(
            chat.jid,
            self._datetime_timestamp(chat.last_message_at),
        )

    def _toggle_selected_chat_pin(self) -> None:
        chat = self.chat_list.selected_chat()
        if chat is None:
            self.status_bar.SetStatusText("Selecciona un chat para fijarlo")
            return

        pinned = list(getattr(self, "pinned_chat_jids", []))
        if chat.jid in pinned:
            pinned.remove(chat.jid)
            self.pinned_chat_jids = pinned
            if not self._save_pinned_chats():
                self.pinned_chat_jids.append(chat.jid)
                return
            self.chat_list.set_pinned_chat_jids(self.pinned_chat_jids)
            self._refresh_chat_order(selected_jid=chat.jid, preserve_focused_order=False)
            self.chat_list.force_refresh_visible(selected_jid=chat.jid)
            self.status_bar.SetStatusText(f"Chat desfijado: {chat.name}")
            return

        if len(pinned) >= MAX_PINNED_CHATS:
            self.status_bar.SetStatusText("Solo se pueden fijar hasta 4 chats")
            return

        pinned.append(chat.jid)
        self.pinned_chat_jids = pinned
        if not self._save_pinned_chats():
            self.pinned_chat_jids.pop()
            return
        self.chat_list.set_pinned_chat_jids(self.pinned_chat_jids)
        self._refresh_chat_order(selected_jid=chat.jid, preserve_focused_order=False)
        self.chat_list.force_refresh_visible(selected_jid=chat.jid)
        self.status_bar.SetStatusText(f"Chat fijado: {chat.name}")

    def _delete_selected_chat(self) -> None:
        chat = self.chat_list.selected_chat()
        if chat is None:
            self.status_bar.SetStatusText("Selecciona un chat para eliminarlo")
            return
        if not self.current_jid:
            self.status_bar.SetStatusText("No hay una cuenta activa para eliminar el chat")
            return

        result = wx.MessageBox(
            (
                f"¿Eliminar el contenido local de {chat.name}?\n\n"
                "Se borrarán los mensajes guardados, los participantes y los archivos "
                "descargados administrados por la aplicación. No se borrará el historial "
                "remoto de WhatsApp."
            ),
            "Eliminar chat",
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
            self,
        )
        if result != wx.YES:
            return

        account_jid = self.current_jid
        self._mark_chat_content_cleared(chat.jid)
        api = getattr(self, "_atajos_api", None)
        if api is not None:
            api.observe_message(account_jid.split("/", 1)[0], Message(
                chat_jid=chat.jid, sender_jid="me", body="", message_id=str(uuid.uuid4()),
                chat_is_group=chat.is_group,
            ), "cleared")
        self.conversation.close_audio()
        self.status_bar.SetStatusText(f"Eliminando el contenido local de {chat.name}...")

        def worker() -> None:
            try:
                cleanup = self.storage_manager.delete_chat(account_jid, chat.jid)
            except Exception:
                wx.CallAfter(
                    self._finish_local_chat_deletion,
                    chat,
                    None,
                    "No se pudo eliminar el chat local.",
                )
                return
            wx.CallAfter(self._finish_local_chat_deletion, chat, cleanup, "")

        self._submit_storage_manager_worker(
            worker,
            lambda _result, error: self._finish_local_chat_deletion(chat, None, error),
        )

    def _finish_local_chat_deletion(
        self,
        chat: Chat,
        cleanup: StorageCleanupResult | None,
        error: str,
    ) -> None:
        if error or cleanup is None:
            self._forget_cleared_chat_content(chat.jid)
            self.status_bar.SetStatusText(error or "No se pudo eliminar el chat local")
            return

        chat_jid = chat.jid
        self.messages_by_chat.pop(chat_jid, None)
        self.latest_message_timestamps_by_chat.pop(chat_jid, None)
        self.displayed_marker_ids_by_chat.pop(chat_jid, None)
        self.synced_displayed_marker_ids_by_chat.pop(chat_jid, None)
        self.group_participants_by_chat.pop(chat_jid, None)
        self.contact_presence_by_chat.pop(chat_jid, None)
        self.contact_avatar_paths_by_chat.pop(chat_jid, None)
        self.contact_avatar_requests_in_progress.discard(chat_jid)
        self.chat_state_by_chat.pop(chat_jid, None)
        self.searchable_chats_by_jid.pop(chat_jid, None)
        for chat_set in (
            self.history_loaded_chats,
            self.history_exhausted_chats,
            self.history_loading_chats,
            self.local_history_loading_chats,
            self.local_history_exhausted_chats,
            self.preloaded_history_chats,
            self.background_history_queued_chats,
        ):
            chat_set.discard(chat_jid)
        self.local_history_before_by_chat.pop(chat_jid, None)
        getattr(self, "local_history_cursor_by_chat", {}).pop(chat_jid, None)
        load = getattr(self, "manual_history_load", None)
        if load is not None and load.chat_jid == chat_jid:
            self._stop_manual_history_load(load, "Carga detenida")
        self.cached_message_loads = {
            entry for entry in self.cached_message_loads if entry[1] != chat_jid
        }
        self.delivery_states_by_message = {
            key: state
            for key, state in self.delivery_states_by_message.items()
            if key[0] != chat_jid
        }
        self.auto_downloading_media_keys = {
            key for key in self.auto_downloading_media_keys if key[0] != chat_jid
        }
        self.background_history_queue = deque(
            queued_jid
            for queued_jid in self.background_history_queue
            if queued_jid != chat_jid
        )
        if self.background_history_loading_chat == chat_jid:
            self.background_history_loading_chat = ""
        self.pinned_chat_jids = [jid for jid in self.pinned_chat_jids if jid != chat_jid]
        self._save_pinned_chats()
        self.chat_list.set_pinned_chat_jids(self.pinned_chat_jids)

        remaining_chats = [
            visible_chat
            for visible_chat in self.chat_list.chats()
            if visible_chat.jid != chat_jid
        ]
        self.chat_list.set_chats(
            self._sort_chats_by_recency(remaining_chats),
            preserve_focused_order=False,
        )
        self.chat_list.force_refresh_visible()
        if self._search_is_active():
            self._apply_chat_search()

        message = f"Chat eliminado localmente: {chat.name}"
        if cleanup.failures:
            message += "; algunos archivos no se pudieron borrar"
        self.status_bar.SetStatusText(message)

    def _on_search_text_changed(self, event: wx.CommandEvent) -> None:
        self._schedule_chat_search()
        event.Skip()

    def _on_search_key_down(self, event: wx.KeyEvent) -> None:
        if event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self._cancel_scheduled_chat_search()
            self._apply_chat_search()
            if self.chat_list.is_searching and self.chat_list.selected_item() is None:
                if self.chat_list.select_first() is None:
                    self.status_bar.SetStatusText("Esperando resultados de búsqueda...")
                    return
            self._show_selected_chat()
            return

        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self._cancel_scheduled_chat_search()
            self._clear_chat_search(focus_list=True)
            return

        event.Skip()

    def _on_new_chat(self, _event: wx.CommandEvent) -> None:
        if not self._require_whatsapp_connection():
            return
        if not self.whatsapp_component_jid:
            message = "Todavía no se conoce el componente de WhatsApp. Espera la sincronización."
            self.status_bar.SetStatusText(message)
            self.speaker.speak(message)
            return

        dialog = NewChatDialog(
            self,
            default_region=self.settings_store.load_new_chat_country(),
        )
        try:
            if dialog.ShowModal() != wx.ID_OK or dialog.normalized_phone is None:
                return
            normalized_phone = dialog.normalized_phone
            selected_region = dialog.selected_region
        finally:
            dialog.Destroy()

        self.settings_store.save_new_chat_country(selected_region)
        self._start_new_chat_for_phone(normalized_phone)

    # -- transcripción (estado propiedad del puente) -------------------------
    def _request_transcription_settings(self) -> None:
        panel = self.settings_panel
        if not getattr(self, "whatsapp_component_jid", "") or not self.current_jid:
            panel.set_transcription_unavailable(
                "Conéctate a WhatsApp para configurar la transcripción."
            )
            return
        request_id = uuid.uuid4().hex
        self._transcription_request_id = request_id
        panel.set_transcription_loading()
        self.xmpp.request_transcription_settings(self.whatsapp_component_jid, request_id)

    def _save_transcription_settings(self, update) -> None:
        request_id = uuid.uuid4().hex
        self._transcription_request_id = request_id
        self.settings_panel.set_transcription_status("Guardando en el puente...")
        self.xmpp.request_transcription_settings(
            self.whatsapp_component_jid, request_id, update,
        )

    def _transcription_chat_choices(self) -> list[tuple[str, str]]:
        chats = self._sort_chats_by_recency(list(self.searchable_chats_by_jid.values()))
        choices: list[tuple[str, str]] = []
        for chat in chats:
            name = chat.custom_name or self.chat_names_by_jid.get(chat.jid) or chat.name
            kind = "grupo" if chat.is_group else "chat"
            choices.append((chat.jid, f"{name or chat.jid} ({kind})"))
        return choices

    def _handle_transcription_settings_loaded(self, event: TranscriptionSettingsLoaded) -> None:
        if event.request_id != getattr(self, "_transcription_request_id", None):
            return
        panel = self.settings_panel
        if event.settings is None:
            if event.unsupported:
                panel.set_transcription_unavailable(event.error)
            else:
                # A failed save keeps the user's edits so they can retry.
                panel.set_transcription_status(event.error)
            if event.error:
                self._announce_status(event.error)
            return
        panel.set_transcription_settings(event.settings, self._transcription_chat_choices())
        if event.saved:
            self._announce_status("Configuración de transcripción guardada en el puente")

    def _transcribe_voice_message(self, message: Message, delivery: str) -> None:
        chat = self._chat_by_jid(message.chat_jid) or self.conversation.current_chat
        if chat is None or not self._require_whatsapp_connection():
            return
        url = message.audio_url or message.media_url
        reply_to_jid = self._reply_target_jid(chat, message, self.current_jid)
        message_id = self._reply_target_id(chat, message, reply_to_jid)
        if not url or not message_id:
            self._announce_status("Esta nota de voz no se puede transcribir")
            return
        request_id = uuid.uuid4().hex
        pending = getattr(self, "_pending_voice_transcriptions", None)
        if pending is None:
            pending = self._pending_voice_transcriptions = {}
        pending[request_id] = delivery
        self._announce_status("Transcribiendo la nota de voz...")
        self.xmpp.transcribe_voice_message(
            self.whatsapp_component_jid,
            chat.jid,
            message_id,
            url,
            delivery,
            message.outgoing,
            request_id,
        )

    def _handle_voice_transcription_finished(self, event: VoiceTranscriptionFinished) -> None:
        pending = getattr(self, "_pending_voice_transcriptions", {})
        delivery = pending.pop(event.request_id, None)
        if delivery is None:
            return
        if event.error:
            self.status_bar.SetStatusText(event.error)
            wx.MessageBox(event.error, "Transcripción", wx.OK | wx.ICON_WARNING, self)
            return
        if not event.text:
            self._announce_status("Deepgram no reconoció voz en este audio")
            return
        if delivery == "reply":
            self._announce_status("Transcripción enviada al chat como respuesta")
        else:
            # The private copy also arrives in the chat; read it out right away.
            self._announce_status(f"Transcripción: {event.text}")

    def _start_new_chat_for_phone(self, normalized_phone: NormalizedPhoneNumber) -> None:
        """Open a known chat at once; otherwise ask the bridge for the real JID."""
        component_jid = self.whatsapp_component_jid
        try:
            candidates = whatsapp_contact_jid_candidates(normalized_phone.e164, component_jid)
        except ValueError as exc:
            self._announce_status(str(exc))
            return
        if any(self._chat_by_jid(jid) is not None for jid in candidates):
            self._open_chat_for_phone(normalized_phone)
            return

        request_id = uuid.uuid4().hex
        self._pending_phone_resolution = (request_id, normalized_phone, component_jid)
        self._announce_status(
            f"Comprobando {normalized_phone.international} en WhatsApp..."
        )
        self.xmpp.resolve_whatsapp_phone(component_jid, normalized_phone.e164, request_id)

    def _handle_whatsapp_phone_resolved(self, event: WhatsAppPhoneResolved) -> None:
        pending = getattr(self, "_pending_phone_resolution", None)
        if pending is None or pending[0] != event.request_id:
            return
        self._pending_phone_resolution = None
        _request_id, normalized_phone, component_jid = pending
        if component_jid != self.whatsapp_component_jid:
            return

        number = normalized_phone.international
        problems = {
            "not_registered": (
                f"El número {number} no tiene una cuenta de WhatsApp. "
                "Revisa el país y el número."
            ),
            "own_number": (
                f"El número {number} es el de tu propia cuenta de WhatsApp. "
                "Escribe el número de otra persona."
            ),
        }
        if event.status in problems:
            message = problems[event.status]
            self.status_bar.SetStatusText(message)
            wx.MessageBox(message, "Nuevo chat", wx.OK | wx.ICON_INFORMATION, self)
            return

        if event.status == "found" and event.jid:
            existing_chat = self._chat_by_jid(event.jid)
            if existing_chat is not None:
                self._open_chat(existing_chat)
                return
            # The bridge returns the JID WhatsApp really uses (e.g. +521… in Mexico).
            self._open_chat(
                Chat(jid=event.jid, name=normalized_phone.international),
                request_remote_context=False,
            )
            return

        # Unconfirmed numbers are never opened: a guessed JID only fails later.
        reason = (
            "WhatsApp no respondió a tiempo"
            if event.detail == "timeout"
            else "no hay conexión con el puente"
            if event.detail == "offline"
            else "el puente no pudo consultarlo"
        )
        message = (
            f"No se pudo confirmar el número {number} con WhatsApp: {reason}. "
            "Inténtalo de nuevo en unos segundos."
        )
        self.status_bar.SetStatusText(message)
        wx.MessageBox(message, "Nuevo chat", wx.OK | wx.ICON_WARNING, self)

    def _open_chat_for_phone(
        self,
        normalized_phone: NormalizedPhoneNumber,
        component_jid: str = "",
    ) -> Chat | None:
        try:
            chat_jid_candidates = whatsapp_contact_jid_candidates(
                normalized_phone.e164,
                component_jid or self.whatsapp_component_jid,
            )
        except ValueError as exc:
            message = str(exc)
            self.status_bar.SetStatusText(message)
            self.speaker.speak(message)
            return None

        for chat_jid in chat_jid_candidates:
            existing_chat = self._chat_by_jid(chat_jid)
            if existing_chat is not None:
                self._open_chat(existing_chat)
                return existing_chat

        chat = Chat(
            jid=chat_jid_candidates[0],
            name=normalized_phone.international,
        )
        self._open_chat(
            chat,
            request_remote_context=False,
        )
        return chat

    def _private_message_recipient(
        self,
        message: Message,
    ) -> tuple[NormalizedPhoneNumber, str] | None:
        if not message.chat_is_group or message.outgoing:
            return None

        component_jid = self._group_component_jid(message.chat_jid)
        if not component_jid:
            return None

        normalized_phone = self._phone_from_private_jid(message.sender_jid, component_jid)
        if normalized_phone is None:
            return None
        return normalized_phone, component_jid

    def _group_component_jid(self, group_jid: str) -> str:
        group_bare_jid = group_jid.strip().split("/", 1)[0]
        group_local, separator, group_domain = group_bare_jid.partition("@")
        if separator != "@" or not group_local.startswith("#") or not group_domain:
            return ""

        configured_component = self.whatsapp_component_jid.strip().split("/", 1)[0]
        if configured_component.casefold() == group_domain.casefold():
            return configured_component
        return group_domain

    @staticmethod
    def _phone_from_private_jid(
        participant_jid: str,
        component_jid: str,
    ) -> NormalizedPhoneNumber | None:
        participant_bare_jid = participant_jid.strip().split("/", 1)[0]
        sender_local, separator, sender_domain = participant_bare_jid.partition("@")
        if (
            separator != "@"
            or not sender_local
            or not sender_domain
            or sender_domain.casefold() != component_jid.casefold()
        ):
            return None

        try:
            return normalize_phone_number(sender_local)
        except ValueError:
            return None

    def _send_private_message_to_group_sender(
        self,
        normalized_phone: NormalizedPhoneNumber,
        component_jid: str,
    ) -> None:
        if not self._require_whatsapp_connection():
            return
        self._open_chat_for_phone(normalized_phone, component_jid)

    def _reply_privately_to_group_message(
        self,
        message: Message,
        normalized_phone: NormalizedPhoneNumber,
        component_jid: str,
    ) -> None:
        if not self._require_whatsapp_connection():
            return

        source_chat = self.conversation.current_chat
        reply_error = self._reply_target_error(message, source_chat)
        if reply_error:
            self.status_bar.SetStatusText(reply_error)
            return
        if source_chat is None or not source_chat.is_group:
            self.status_bar.SetStatusText("El mensaje ya no pertenece al grupo abierto")
            return

        reply_to_jid = self._reply_target_jid(source_chat, message, self.current_jid)
        if not reply_to_jid:
            self.status_bar.SetStatusText(
                "No se pudo identificar al participante del grupo para responder en privado"
            )
            return

        private_chat = self._open_chat_for_phone(normalized_phone, component_jid)
        if private_chat is None:
            return

        if self.edit_context is not None:
            self.edit_context = None
            self.conversation.clear_editing()
        self.reply_context = replace(
            message,
            chat_jid=private_chat.jid,
            sender_jid=reply_to_jid,
            chat_is_group=False,
        )
        self.conversation.insert_reply_quote(message)
        self.status_bar.SetStatusText("Respuesta privada preparada")

    def _rename_selected_chat(self) -> None:
        chat = self.chat_list.selected_chat()
        if not chat:
            self.status_bar.SetStatusText("Selecciona un chat para renombrarlo")
            return

        dialog = wx.TextEntryDialog(
            self,
            "Nuevo nombre para este contacto:",
            "Renombrar contacto",
            chat.name,
        )
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return
            name = dialog.GetValue().strip()
        finally:
            dialog.Destroy()

        if not name:
            self.status_bar.SetStatusText("El nombre no puede quedar vacío")
            return

        renamed_chat = Chat(
            jid=chat.jid,
            name=name,
            custom_name=name,
            is_group=chat.is_group,
            notifications_muted=chat.notifications_muted,
            notification_settings_known=chat.notification_settings_known,
            group_member_count=chat.group_member_count,
            is_self_group=chat.is_self_group,
            unread_count=chat.unread_count,
            last_message_preview=chat.last_message_preview,
            last_message_at=chat.last_message_at,
        )
        self.chat_names_by_jid[chat.jid] = name
        self._upsert_searchable_chat(renamed_chat)
        self.chat_list.upsert_chat(renamed_chat)
        self._refresh_chat_order(selected_jid=chat.jid)
        if self.conversation.current_chat and self.conversation.current_chat.jid == chat.jid:
            self.conversation.set_chat(renamed_chat)
            self.conversation.set_messages(self.messages_by_chat.get(chat.jid, []))
            self._refresh_conversation_avatar(renamed_chat)
            self._sync_recording_ui()
        if self.current_jid:
            try:
                self.message_store.rename_chat(self.current_jid, chat.jid, name)
            except Exception:
                self.status_bar.SetStatusText("No se pudo guardar el nombre del contacto")
                return

        self.status_bar.SetStatusText(f"Contacto renombrado: {name}")
        self._apply_chat_search()

    def _toggle_selected_chat_mute(self) -> None:
        chat = self.chat_list.selected_chat()
        if not chat:
            self.status_bar.SetStatusText("Selecciona un chat para silenciarlo")
            return

        updated_chat = Chat(
            jid=chat.jid,
            name=chat.name,
            custom_name=chat.custom_name,
            is_group=chat.is_group,
            notifications_muted=not chat.notifications_muted,
            notification_settings_known=True,
            group_member_count=chat.group_member_count,
            is_self_group=chat.is_self_group,
            unread_count=chat.unread_count,
            last_message_preview=chat.last_message_preview,
            last_message_at=chat.last_message_at,
        )
        self._upsert_searchable_chat(updated_chat)
        self.chat_list.upsert_chat(updated_chat)
        self._refresh_chat_order(selected_jid=chat.jid)
        if self.current_jid:
            try:
                self.message_store.set_chat_notifications_muted(
                    self.current_jid,
                    chat.jid,
                    updated_chat.notifications_muted,
                )
            except Exception:
                self.status_bar.SetStatusText("No se pudo guardar el silencio del chat")
                return

        state = "silenciado" if updated_chat.notifications_muted else "con sonido"
        self.status_bar.SetStatusText(f"{updated_chat.name}: {state}")
        self._apply_chat_search()

    def _focus_chat_search(self) -> None:
        if self.conversation.IsShown():
            self._show_chat_list()
        self.chat_list.focus_search()
        self.status_bar.SetStatusText("Buscar chats y mensajes")

    def _clear_chat_search(self, focus_list: bool = False, selected_jid: str = "") -> None:
        self.search_request_id += 1
        self._cancel_scheduled_chat_search()
        if self.chat_list.search_ctrl.GetValue():
            self.chat_list.search_ctrl.ChangeValue("")
        self.chat_list.clear_search_results(selected_jid=selected_jid)
        if focus_list:
            self.chat_list.focus()
        self.status_bar.SetStatusText("Lista de chats")

    def _schedule_chat_search(self) -> None:
        if self.search_debounce_timer is not None and self.search_debounce_timer.IsRunning():
            self.search_debounce_timer.Stop()

        self.search_debounce_timer = wx.CallLater(SEARCH_DEBOUNCE_MS, self._apply_chat_search)

    def _cancel_scheduled_chat_search(self) -> None:
        if self.search_debounce_timer is None:
            return

        if self.search_debounce_timer.IsRunning():
            self.search_debounce_timer.Stop()

    def _apply_chat_search(self) -> None:
        self.search_request_id += 1
        request_id = self.search_request_id
        query = self.chat_list.search_ctrl.GetValue().strip()
        if not query:
            selected_chat = self.chat_list.selected_chat()
            self.chat_list.clear_search_results(
                selected_jid=selected_chat.jid if selected_chat else ""
            )
            return

        terms = self._search_terms(query)
        if not terms:
            self.chat_list.clear_search_results()
            return

        chats_by_jid = self._searchable_chats_by_jid()
        contact_results = [
            ChatListItem(chat=chat)
            for chat in self._sort_chats_for_search(chats_by_jid.values(), terms)
        ][:SEARCH_RESULT_LIMIT]
        self.chat_list.set_search_results(contact_results)
        if contact_results and self.chat_list.list_box.GetSelection() == wx.NOT_FOUND:
            self.chat_list.select_first()

        remaining_message_results = max(0, SEARCH_RESULT_LIMIT - len(contact_results))
        if not remaining_message_results:
            self.status_bar.SetStatusText(f"{len(contact_results)} resultados")
            return

        self.status_bar.SetStatusText(
            f"{len(contact_results)} chats; buscando mensajes..."
        )
        threading.Thread(
            target=self._run_message_search,
            args=(
                request_id,
                query,
                terms,
                chats_by_jid,
                {},
                self.current_jid,
                remaining_message_results,
                contact_results,
            ),
            daemon=True,
        ).start()

    def _run_message_search(
        self,
        request_id: int,
        query: str,
        terms: list[str],
        chats_by_jid: dict[str, Chat],
        messages_by_chat: dict[str, Iterable[Message]],
        account_jid: str,
        limit: int,
        contact_results: list[ChatListItem],
    ) -> None:
        if request_id != self.search_request_id:
            return
        message_results = self._message_search_results(
            terms,
            chats_by_jid,
            limit=limit,
            messages_by_chat=messages_by_chat,
            account_jid=account_jid,
            request_id=request_id,
        )
        if request_id != self.search_request_id:
            return
        wx.CallAfter(
            self._finish_message_search,
            request_id,
            query,
            contact_results,
            message_results,
        )

    def _finish_message_search(
        self,
        request_id: int,
        query: str,
        contact_results: list[ChatListItem],
        message_results: list[ChatListItem],
    ) -> None:
        if request_id != self.search_request_id:
            return
        if (
            not self._search_is_active()
            or self.chat_list.search_ctrl.GetValue().strip() != query
        ):
            return

        results = contact_results + message_results
        self.chat_list.set_search_results(results)
        if results and self.chat_list.list_box.GetSelection() == wx.NOT_FOUND:
            self.chat_list.select_first()
        self.status_bar.SetStatusText(f"{len(results)} resultados")

    def _message_search_results(
        self,
        terms: list[str],
        chats_by_jid: dict[str, Chat],
        limit: int = SEARCH_RESULT_LIMIT,
        messages_by_chat: dict[str, Iterable[Message]] | None = None,
        account_jid: str = "",
        request_id: int | None = None,
    ) -> list[ChatListItem]:
        started_at = time.perf_counter()
        if limit <= 0:
            return []

        memory_started_at = time.perf_counter()
        messages_by_key: dict[tuple[object, ...], Message] = {}
        message_sources = messages_by_chat or {}
        for messages in message_sources.values():
            if request_id is not None and request_id != self.search_request_id:
                return []
            for message in messages:
                chat = chats_by_jid.get(message.chat_jid)
                if self._message_matches_search(message, terms, chat):
                    messages_by_key[self._message_search_key(message)] = message
        self._debug_perf(
            "_message_search_results.memory",
            memory_started_at,
            matches=len(messages_by_key),
        )

        account_jid = account_jid or self.current_jid
        if account_jid:
            try:
                sqlite_started_at = time.perf_counter()
                cached_messages = self.message_store.search_messages(
                    account_jid,
                    " ".join(terms),
                    limit=limit,
                )
                self._debug_perf(
                    "_message_search_results.sqlite",
                    sqlite_started_at,
                    cached=len(cached_messages),
                    limit=limit,
                )
            except Exception:
                cached_messages = []
            for message in cached_messages:
                chat = chats_by_jid.get(message.chat_jid)
                if self._message_matches_search(message, terms, chat):
                    messages_by_key.setdefault(self._message_search_key(message), message)

        messages = sorted(
            messages_by_key.values(),
            key=self._message_timestamp,
            reverse=True,
        )[:limit]
        results: list[ChatListItem] = []
        for message in messages:
            chat = chats_by_jid.get(message.chat_jid) or Chat(
                jid=message.chat_jid,
                name=self._fallback_display_name_for_jid(message.chat_jid),
                is_group=message.chat_is_group
                or MainWindow._jid_may_be_group_chat(message.chat_jid),
                last_message_preview=(
                    MainWindow._message_body_for_display(message)
                ),
                last_message_at=message.sent_at,
            )
            results.append(ChatListItem(chat=chat, message=message))
        self._debug_perf(
            "_message_search_results.total",
            started_at,
            results=len(results),
            terms=len(terms),
        )
        return results

    def _chat_message_search_results(
        self,
        chat_jid: str,
        terms: list[str],
        sent_on: date | None,
        messages_snapshot: Iterable[Message],
        account_jid: str,
        chat: Chat | None,
    ) -> list[Message]:
        messages_by_key: dict[tuple[object, ...], Message] = {}
        for message in messages_snapshot:
            if self._message_matches_chat_search(message, terms, sent_on, chat):
                messages_by_key[self._message_search_key(message)] = message

        try:
            cached_messages = self.message_store.search_messages(
                account_jid,
                " ".join(terms),
                limit=SEARCH_RESULT_LIMIT,
                chat_jid=chat_jid,
                sent_on=sent_on,
            )
        except Exception:
            cached_messages = []
        for message in cached_messages:
            if self._message_matches_chat_search(message, terms, sent_on, chat):
                messages_by_key.setdefault(self._message_search_key(message), message)

        return sorted(
            messages_by_key.values(),
            key=self._message_timestamp,
            reverse=True,
        )[:SEARCH_RESULT_LIMIT]

    def _message_matches_chat_search(
        self,
        message: Message,
        terms: list[str],
        sent_on: date | None,
        chat: Chat | None,
    ) -> bool:
        if sent_on is not None:
            try:
                if message.sent_at.astimezone().date() != sent_on:
                    return False
            except (AttributeError, OSError, ValueError):
                return False
        return not terms or self._message_matches_search(message, terms, chat)

    def _message_search_key(self, message: Message) -> tuple[object, ...]:
        return message.chat_jid, *self._message_merge_key(message)

    def _chat_for_message(self, message: Message) -> Chat:
        name = self._display_name_for_jid(message.chat_jid)
        return Chat(
            jid=message.chat_jid,
            name=name,
            is_group=message.chat_is_group or self._message_jid_may_be_group_chat(message.chat_jid),
            notifications_muted=self._chat_notifications_muted(message.chat_jid),
            notification_settings_known=self._chat_notification_settings_known(message.chat_jid),
            last_message_preview=self._message_body_for_display(message),
            last_message_at=message.sent_at,
        )

    def _set_searchable_chats(self, chats: list[Chat]) -> None:
        self.searchable_chats_by_jid = {
            chat.jid: chat
            for chat in chats
            if not self._chat_is_cleared_without_new_activity(chat)
        }

    def _searchable_chats_by_jid(self) -> dict[str, Chat]:
        chats = dict(self.searchable_chats_by_jid)
        for visible_chat in self.chat_list.chats():
            known_chat = chats.get(visible_chat.jid)
            if known_chat is None:
                chats[visible_chat.jid] = self._chat_with_search_name(visible_chat)
                continue

            chats[visible_chat.jid] = self._chat_with_search_name(
                known_chat,
                visible_chat=visible_chat,
            )
        return chats

    def _chat_with_search_name(
        self,
        chat: Chat,
        visible_chat: Chat | None = None,
    ) -> Chat:
        visible_chat = visible_chat or chat
        custom_name = visible_chat.custom_name or chat.custom_name
        known_name = self.chat_names_by_jid.get(chat.jid, "").strip()
        if custom_name:
            name = custom_name
        elif known_name and known_name != chat.jid:
            name = known_name
        elif not self._is_fallback_chat_name(chat.name, chat.jid):
            name = chat.name
        else:
            name = visible_chat.name or chat.name

        return replace(
            chat,
            name=name,
            custom_name=custom_name,
            last_message_preview=(
                visible_chat.last_message_preview or chat.last_message_preview
            ),
            last_message_at=visible_chat.last_message_at or chat.last_message_at,
        )

    def _upsert_searchable_chat(self, chat: Chat) -> None:
        self.searchable_chats_by_jid[chat.jid] = chat

    def _chat_matches_search(self, chat: Chat, terms: list[str]) -> bool:
        return self._chat_search_rank(chat, terms) is not None

    def _sort_chats_for_search(
        self,
        chats: Iterable[Chat],
        terms: list[str],
    ) -> list[Chat]:
        matching_chats = [
            chat for chat in chats if self._chat_search_rank(chat, terms) is not None
        ]
        return sorted(
            matching_chats,
            key=lambda chat: (
                self._chat_search_rank(chat, terms),
                *self._chat_recency_key(chat),
            ),
        )

    @staticmethod
    def _chat_search_rank(chat: Chat, terms: list[str]) -> int | None:
        """Rank a chat name ahead of identifiers and latest-message previews."""
        query = " ".join(terms)
        name_fields = [
            MainWindow._normalize_search_text(chat.name),
            MainWindow._normalize_search_text(chat.custom_name),
            MainWindow._normalize_search_text(
                MainWindow._fallback_display_name_for_jid(chat.jid)
            ),
        ]
        name_fields = [field for field in name_fields if field]

        if any(field == query for field in name_fields):
            return 0
        if any(field.startswith(query) for field in name_fields):
            return 1
        if any(
            query in field or all(term in field for term in terms)
            for field in name_fields
        ):
            return 2

        auxiliary_text = MainWindow._normalize_search_text(
            " ".join((chat.jid, chat.last_message_preview))
        )
        digits = MainWindow._digits_only(chat.jid)
        if all(term in auxiliary_text or term in digits for term in terms):
            return 3
        return None

    def _message_matches_search(
        self,
        message: Message,
        terms: list[str],
        chat: Chat | None = None,
    ) -> bool:
        haystack = self._normalize_search_text(
            " ".join(
                (
                    chat.name if chat else "",
                    chat.custom_name if chat else "",
                    message.body,
                    message.reply_quote,
                    message.media_filename,
                    message.sender_name,
                    message.sender_jid,
                    message.chat_jid,
                )
            )
        )
        digits = self._digits_only(f"{message.sender_jid} {message.chat_jid}")
        return all(term in haystack or term in digits for term in terms)

    @classmethod
    def _search_terms(cls, query: str) -> list[str]:
        return [
            term
            for term in cls._normalize_search_text(query).split()
            if term
        ]

    @staticmethod
    def _normalize_search_text(text: str) -> str:
        decomposed = unicodedata.normalize("NFKD", text.casefold())
        return "".join(
            character for character in decomposed if not unicodedata.combining(character)
        )

    @staticmethod
    def _digits_only(text: str) -> str:
        return "".join(character for character in text if character.isdigit())

    def _search_is_active(self) -> bool:
        return bool(self.chat_list.search_ctrl.GetValue().strip())

    def _on_key_down(self, event: wx.KeyEvent) -> None:
        key_code = event.GetKeyCode()
        if (
            MainWindow._is_space_key(event)
            and self.conversation.IsShown()
            and self.conversation.messages.HasFocus()
            and not event.AltDown()
            and not event.ShiftDown()
            and (
                event.ControlDown()
                or getattr(self.conversation, "message_selection_mode", False)
            )
        ):
            if getattr(self.conversation, "message_selection_mode", False):
                self.conversation.toggle_focused_message_selection()
            else:
                self.conversation.begin_message_selection()
            return

        if self._is_documentation_shortcut(event):
            self._open_user_documentation()
            return

        if (
            event.ControlDown() and event.ShiftDown() and not event.AltDown()
            and key_code == ord("E") and self.conversation.IsShown()
        ):
            self._on_open_emoji_picker(wx.CommandEvent())
            return

        if self._is_alt_f4_shortcut(event) and self.minimize_to_tray_on_alt_f4:
            self._minimize_to_tray()
            return

        sound_shortcut = self._notification_sound_shortcut(event)
        if sound_shortcut == "open_chat_message":
            self._toggle_open_chat_message_sound()
            return
        if sound_shortcut == "sent_message":
            self._toggle_sent_message_sound()
            return

        if self._is_chat_find_shortcut(event) and self.conversation.IsShown():
            self._open_chat_message_search()
            return

        if self._is_find_shortcut(event):
            self._focus_chat_search()
            return

        if self._is_new_chat_shortcut(event):
            self._on_new_chat(wx.CommandEvent())
            return

        if self._is_mark_all_chats_read_shortcut(event):
            if self.chat_list.IsShown():
                self._mark_all_chats_read()
            else:
                event.Skip()
            return

        if key_code == wx.WXK_F5:
            self._refresh_current_view()
            return

        if (
            self.conversation.messages.HasFocus()
            and self._is_open_link_shortcut(event)
            and self._open_selected_message_link()
        ):
            return

        if (
            key_code == wx.WXK_ESCAPE
            and self.conversation.IsShown()
            and getattr(self.conversation, "message_selection_mode", False)
        ):
            self.conversation.cancel_message_selection()
            self.status_bar.SetStatusText("Selección cancelada")
            return

        if key_code == wx.WXK_RETURN and self.chat_list.IsShown():
            self._show_selected_chat()
            return

        if key_code == wx.WXK_ESCAPE and self.conversation.IsShown():
            if self.audio_recorder.is_recording:
                self.audio_recorder.cancel()
                self.conversation.set_recording_state(False)
                self.status_bar.SetStatusText("Grabación cancelada")
                return
            if self.reply_context:
                self._cancel_reply()
                return
            if self.edit_context:
                self._cancel_editing()
                return
            selected_jid = self._show_chat_list()
            self._clear_chat_search(focus_list=True, selected_jid=selected_jid)
            return

        if key_code == wx.WXK_ESCAPE and self.chat_list.IsShown():
            self._clear_chat_search(focus_list=True)
            return

        event.Skip()

    @staticmethod
    def _is_documentation_shortcut(event: wx.KeyEvent) -> bool:
        return (
            event.GetKeyCode() == wx.WXK_F1
            and not event.ControlDown()
            and not event.AltDown()
            and not event.ShiftDown()
        )

    def _on_open_user_documentation(self, _event: wx.CommandEvent) -> None:
        self._open_user_documentation()

    def _open_user_documentation(self) -> None:
        if not USER_DOCUMENTATION_PATH.is_file():
            self.status_bar.SetStatusText("No se encontró la documentación de uso.")
            return

        if wx.LaunchDefaultBrowser(USER_DOCUMENTATION_PATH.as_uri()):
            self.status_bar.SetStatusText("Abriendo documentación de uso...")
        else:
            self.status_bar.SetStatusText("No se pudo abrir la documentación de uso.")

    @staticmethod
    def _is_alt_f4_shortcut(event: wx.KeyEvent) -> bool:
        return (
            event.GetKeyCode() == wx.WXK_F4
            and event.AltDown()
            and not event.ControlDown()
            and not event.ShiftDown()
        )

    def _minimize_to_tray(self) -> None:
        if self._tray_hidden:
            return

        self._tray_hidden = True
        self.Hide()
        message = "WhatsApp CAN minimizado en la bandeja del sistema"
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)

    def _restore_from_tray(self) -> None:
        if self._tray_hidden:
            self._tray_hidden = False
        if self.IsIconized():
            self.Iconize(False)
        self.Show(True)
        self.Raise()
        self.status_bar.SetStatusText("WhatsApp CAN restaurado desde la bandeja del sistema")

    def show_from_second_instance(self) -> None:
        """Restore this window when the user launches WhatsApp CAN again."""
        if self._tray_hidden:
            self._tray_hidden = False
        if self.IsIconized():
            self.Iconize(False)
        if not self.IsShown():
            self.Show(True)
        self.Raise()
        self.RequestUserAttention()
        self.SetFocus()

    def _exit_from_tray(self) -> None:
        self._on_exit_application(wx.CommandEvent())

    def _on_exit_application(self, _event: wx.CommandEvent) -> None:
        """Close through wx so XMPP, audio, and executors are released cleanly."""
        self.Close()

    def _on_back_to_chat_list(self, _event: wx.CommandEvent) -> None:
        self._show_chat_list()

    def _on_open_settings(self, _event: wx.CommandEvent) -> None:
        self._show_settings()

    def _on_close_settings(self, _event: wx.CommandEvent) -> None:
        self._close_settings()

    def _on_open_statistics(self, _event: wx.CommandEvent) -> None:
        if not self.current_jid:
            self.status_bar.SetStatusText("Conecta una cuenta para consultar sus estadísticas")
            return

        dialog = StatisticsDialog(self, self._load_statistics_async)
        try:
            dialog.ShowModal()
        finally:
            dialog.deactivate()
            dialog.Destroy()

    def _on_open_storage_manager(self, _event: wx.CommandEvent) -> None:
        dialog = StorageManagerDialog(
            self,
            self._load_storage_snapshot_async,
            self._load_database_optimization_preview_async,
            self._load_database_backups_async,
            self._delete_storage_files_async,
            self._optimize_storage_database_async,
            self._delete_database_backups_async,
            self._delete_all_storage_async,
        )
        result = wx.ID_CANCEL
        try:
            result = dialog.ShowModal()
        finally:
            dialog.deactivate()
            dialog.Destroy()
        if result == wx.ID_DELETE:
            self.status_bar.SetStatusText("Datos locales eliminados. Cerrando la aplicación...")
            wx.CallAfter(self.Close)

    def _load_storage_snapshot_async(
        self,
        callback: Callable[[StorageSnapshot | None, str], None],
    ) -> None:
        def worker() -> None:
            try:
                snapshot = self.storage_manager.build_snapshot()
            except Exception:
                wx.CallAfter(callback, None, "No se pudo calcular el almacenamiento local.")
                return
            wx.CallAfter(callback, snapshot, "")

        self._submit_storage_manager_worker(worker, callback)

    def _load_database_optimization_preview_async(
        self,
        callback: Callable[[DatabaseOptimizationPreview | None, str], None],
    ) -> None:
        def worker() -> None:
            try:
                preview = self.storage_manager.preview_database_optimization()
            except Exception:
                wx.CallAfter(
                    callback,
                    None,
                    "No se pudo calcular una estimación segura de la optimización.",
                )
                return
            wx.CallAfter(callback, preview, "")

        self._submit_storage_manager_worker(worker, callback)

    def _load_database_backups_async(
        self,
        callback: Callable[[tuple[DatabaseBackupInfo, ...] | None, str], None],
    ) -> None:
        def worker() -> None:
            try:
                backups = self.storage_manager.list_database_backups()
            except Exception:
                wx.CallAfter(callback, (), "No se pudieron comprobar los respaldos.")
                return
            wx.CallAfter(callback, backups, "")

        self._submit_storage_manager_worker(worker, callback)

    def _delete_storage_files_async(
        self,
        paths: tuple[str, ...],
        callback: Callable[[StorageCleanupResult | None, str], None],
    ) -> None:
        self.conversation.close_audio()

        def worker() -> None:
            try:
                result = self.storage_manager.delete_files(paths)
            except Exception:
                wx.CallAfter(callback, None, "No se pudo completar la limpieza local.")
                return
            wx.CallAfter(self._finish_storage_cleanup, result, callback)

        self._submit_storage_manager_worker(worker, callback)

    def _delete_database_backups_async(
        self,
        callback: Callable[[StorageCleanupResult | None, str], None],
    ) -> None:
        def worker() -> None:
            try:
                result = self.storage_manager.delete_database_backups()
            except Exception:
                wx.CallAfter(callback, None, "No se pudieron eliminar los respaldos.")
                return
            wx.CallAfter(callback, result, "")

        self._submit_storage_manager_worker(worker, callback)

    def _finish_storage_cleanup(
        self,
        result: StorageCleanupResult,
        callback: Callable[[StorageCleanupResult | None, str], None],
    ) -> None:
        deleted_paths = set(result.deleted_paths)
        if not deleted_paths:
            callback(result, "")
            return

        changed_current_chat = False
        current_chat = self.conversation.current_chat
        for chat_jid, messages in self.messages_by_chat.items():
            for message in messages:
                old_path = message.media_local_path
                if not old_path or old_path not in deleted_paths:
                    continue
                self.conversation.discard_message_media(message, old_path)
                message.media_local_path = ""
                if current_chat is not None and current_chat.jid == chat_jid:
                    changed_current_chat = True
        if changed_current_chat and current_chat is not None:
            self.conversation.set_messages(self.messages_by_chat.get(current_chat.jid, []))

        previous_avatars = {
            chat_jid: path
            for chat_jid, path in self.contact_avatar_paths_by_chat.items()
            if str(path) in deleted_paths
        }
        if not previous_avatars:
            callback(result, "")
            return
        self.contact_avatar_paths_by_chat = {
            chat_jid: path
            for chat_jid, path in self.contact_avatar_paths_by_chat.items()
            if chat_jid not in previous_avatars
        }
        if (
            current_chat is not None
            and current_chat.jid in previous_avatars
            and current_chat.jid not in self.contact_avatar_paths_by_chat
        ):
            self.conversation.set_contact_avatar(None)
        callback(result, "")

    def _optimize_storage_database_async(
        self,
        callback: Callable[[DatabaseOptimizationResult | None, str], None],
    ) -> None:
        self._storage_maintenance_in_progress = True
        self._storage_maintenance_resume_requested = bool(
            getattr(self, "current_jid", "") and getattr(self, "whatsapp_verified", False)
        )
        self.conversation.close_audio()
        self.audio_recorder.cancel()
        self.xmpp.disconnect()

        def worker() -> None:
            try:
                result = self.storage_manager.optimize_database()
            except Exception:
                wx.CallAfter(
                    self._finish_database_optimization,
                    None,
                    "No se pudo optimizar la base de datos local.",
                    callback,
                )
                return
            wx.CallAfter(self._finish_database_optimization, result, "", callback)

        self._submit_storage_manager_worker(worker, callback)

    def _finish_database_optimization(
        self,
        result: DatabaseOptimizationResult | None,
        error: str,
        callback: Callable[[DatabaseOptimizationResult | None, str], None],
    ) -> None:
        self._storage_maintenance_in_progress = False
        resume_requested = self._storage_maintenance_resume_requested
        self._storage_maintenance_resume_requested = False
        callback(result, error)
        if result is not None and not error and resume_requested:
            wx.CallAfter(self._resume_after_storage_optimization)

    def _resume_after_storage_optimization(self) -> None:
        login = self.login_panel.get_login_data()
        if not login.settings.jid or not login.password:
            self.status_bar.SetStatusText(
                "Optimización terminada; conecta manualmente para reanudar la sincronización."
            )
            return
        self.status_bar.SetStatusText("Optimización terminada; reanudando la sincronización...")
        self._on_connect(wx.CommandEvent())

    def _delete_all_storage_async(
        self,
        callback: Callable[[StorageCleanupResult | None, str], None],
    ) -> None:
        self._storage_reset_in_progress = True
        # Stop outbox readers/writers before destructive cleanup. Waiting belongs
        # to the cleanup worker, not wx. Do not recreate a queue during deletion.
        assistant_api = getattr(self, "_atajos_api", None)
        self._close_atajos_api()
        self._close_scheduled_messages()
        scheduled_service = getattr(self, "_scheduled_service", None)
        self.windows_notification_service.close_all()
        self.conversation.close_audio()
        self.audio_recorder.cancel()
        self.xmpp.disconnect()
        credential_jids = {
            jid for jid in (self.current_jid, self.connection_settings.jid) if jid
        }

        def worker() -> None:
            try:
                if scheduled_service is not None and not scheduled_service.wait_closed():
                    raise RuntimeError("La cola todavía está cerrándose; no se borraron datos.")
                if assistant_api is not None and assistant_api._thread is not None:
                    assistant_api._thread.join(10)
                    if assistant_api._thread.is_alive():
                        raise RuntimeError("La API todavía está cerrándose; no se borraron datos.")
                result = self.storage_manager.delete_all_data()
                if not result.failures:
                    for jid in credential_jids:
                        self.credential_store.delete_password(jid)
            except Exception:
                wx.CallAfter(
                    self._finish_total_storage_deletion,
                    None,
                    "No se pudieron borrar todos los datos locales.",
                    callback,
                )
                return
            wx.CallAfter(self._finish_total_storage_deletion, result, "", callback)

        self._submit_storage_manager_worker(worker, callback)

    def _finish_total_storage_deletion(
        self,
        result: StorageCleanupResult | None,
        error: str,
        callback: Callable[[StorageCleanupResult | None, str], None],
    ) -> None:
        if error or result is None or result.failures:
            self._storage_reset_in_progress = False
        callback(result, error)

    def _submit_storage_manager_worker(
        self,
        worker: Callable[[], None],
        callback: Callable[..., None],
    ) -> None:
        executor = getattr(self, "storage_executor", None)
        if executor is None:
            threading.Thread(target=worker, daemon=True).start()
            return
        try:
            executor.submit(worker)
        except RuntimeError:
            self._storage_reset_in_progress = False
            self._storage_maintenance_in_progress = False
            self._storage_maintenance_resume_requested = False
            wx.CallAfter(callback, None, "La aplicación se está cerrando.")

    def _load_statistics_async(
        self,
        period_days: int | None,
        chat_is_group: bool | None,
        callback: Callable[[MessageStatistics | None, str], None],
    ) -> None:
        account_jid = self.current_jid
        if not account_jid:
            wx.CallAfter(callback, None, "No hay una cuenta activa.")
            return

        def worker() -> None:
            try:
                statistics = self.message_store.load_statistics(
                    account_jid,
                    period_days,
                    chat_is_group=chat_is_group,
                )
            except Exception:
                wx.CallAfter(
                    callback,
                    None,
                    "No se pudieron calcular las estadísticas del historial local.",
                )
                return
            wx.CallAfter(callback, statistics, "")

        executor = getattr(self, "storage_executor", None)
        if executor is None:
            threading.Thread(target=worker, daemon=True).start()
            return
        try:
            executor.submit(worker)
        except RuntimeError:
            wx.CallAfter(callback, None, "La aplicación se está cerrando.")

    def _open_message_info(self, message: Message, parent: wx.Window | None = None) -> None:
        account = self.current_jid
        if message.chat_is_group:
            dialog = MessageInfoDialog(
                parent or self,
                lambda callback: self._load_message_info_async(account, message, callback),
            )
        else:
            dialog = DirectMessageInfoDialog(
                parent or self, lambda: self._local_direct_message_info(account, message),
                self._display_name_for_jid(message.chat_jid),
                lambda current, callback: self._load_message_info_async(
                    account, current, callback,
                ),
            )
        try:
            dialog.ShowModal()
        finally:
            dialog.deactivate()
            dialog.Destroy()

    def _local_direct_message_info(
        self, account: str, message: Message,
    ) -> tuple[Message | None, str]:
        if not account or account != self.current_jid:
            return None, "La cuenta activa cambió."
        current = self._message_by_id(message.chat_jid, message.message_id) or message
        return current, ""

    def _load_message_info_async(
        self, account: str, message: Message, callback: InfoCallback,
    ) -> None:
        if not account or account != self.current_jid:
            callback(None, "La cuenta activa cambió.", True)
            return
        requests = getattr(self, "_message_info_requests", None)
        if requests is None:
            requests = self._message_info_requests = {}
        request_id = uuid.uuid4().hex
        requests[request_id] = (account, message.chat_jid, message.message_id, callback)
        # Network work must not wait behind history writes in the storage queue.
        self.xmpp.load_group_message_info(
            message.chat_jid, message.message_id, request_id, message.displayed_marker_id,
        )

        def worker() -> None:
            try:
                cached = self.message_store.load_group_message_info(
                    account, message.chat_jid, message.message_id, message.displayed_marker_id,
                )
            except Exception:
                cached = None
            wx.CallAfter(self._show_cached_message_info, request_id, cached)

        executor = getattr(self, "storage_executor", None)
        if executor is None:
            threading.Thread(target=worker, daemon=True).start()
        else:
            try:
                executor.submit(worker)
            except RuntimeError:
                pass  # The network result can still be displayed without a local cache.

    def _show_cached_message_info(
        self, request_id: str, cached: GroupMessageInfo | None,
    ) -> None:
        request = getattr(self, "_message_info_requests", {}).get(request_id)
        if request is None:
            return
        account, _chat, _message, callback = request
        if self.current_jid != account:
            self._message_info_requests.pop(request_id, None)
            callback(None, "La cuenta activa cambió.", True)
            return
        callback(cached, "", False)

    def _handle_group_message_info_loaded(self, event: GroupMessageInfoLoaded) -> None:
        request = getattr(self, "_message_info_requests", {}).pop(event.request_id, None)
        if request is None:
            return
        account, chat_jid, message_id, callback = request
        if account != self.current_jid:
            callback(None, "La cuenta activa cambió.", True)
            return
        if event.info is not None and (
            event.info.chat_jid, event.info.message_id
        ) != (chat_jid, message_id):
            callback(None, "El puente devolvió información de otro mensaje.", True)
            return
        # Show the live response now; persist and enrich it off the wx thread.
        callback(event.info, event.error, True)

        def worker() -> None:
            try:
                info = event.info
                if info is not None:
                    if (info.chat_jid, info.message_id) != (chat_jid, message_id):
                        raise ValueError("Unrelated info response")
                    info = self.message_store.save_group_message_info(account, info)
                else:
                    info = self.message_store.load_group_message_info(account, chat_jid, message_id)
                error = event.error
            except Exception:
                info = event.info
                error = "No se pudo guardar la información local."
            wx.CallAfter(self._finish_message_info, account, callback, info, error)

        executor = getattr(self, "storage_executor", None)
        if executor is None:
            threading.Thread(target=worker, daemon=True).start()
        else:
            try:
                executor.submit(worker)
            except RuntimeError:
                callback(None, "La aplicación se está cerrando.", True)

    def _finish_message_info(
        self, account: str, callback: InfoCallback, info: GroupMessageInfo | None, error: str,
    ) -> None:
        if account != self.current_jid:
            callback(None, "La cuenta activa cambió.", True)
        else:
            callback(info, error, True)

    def _open_chat_statistics(self, chat: Chat) -> None:
        parent = self.contact_info_dialog or self
        dialog = ChatStatisticsDialog(
            parent,
            chat.name,
            lambda period_days, callback: self._load_chat_statistics_async(
                chat.jid,
                period_days,
                callback,
            ),
        )
        try:
            dialog.ShowModal()
        finally:
            dialog.deactivate()
            dialog.Destroy()

    def _load_starred_messages_async(
        self,
        chat_jid: str,
        callback: Callable[[list[Message], str], None],
    ) -> None:
        self._load_chat_message_collection_async(
            chat_jid,
            self.message_store.load_starred_messages,
            callback,
            "No se pudieron cargar los mensajes destacados locales.",
        )

    def _load_chat_message_dates_async(
        self,
        chat_jid: str,
        callback: Callable[[list[date], str], None],
    ) -> None:
        account_jid = self.current_jid
        if not account_jid:
            wx.CallAfter(callback, [], "No hay una cuenta activa.")
            return

        def worker() -> None:
            try:
                dates = self.message_store.load_message_dates(account_jid, chat_jid)
            except Exception:
                wx.CallAfter(callback, [], "No se pudieron cargar las fechas locales.")
                return
            wx.CallAfter(callback, dates, "")

        executor = getattr(self, "storage_executor", None)
        if executor is None:
            threading.Thread(target=worker, daemon=True).start()
            return
        try:
            executor.submit(worker)
        except RuntimeError:
            wx.CallAfter(callback, [], "La aplicación se está cerrando.")

    def _search_chat_messages_async(
        self,
        chat_jid: str,
        query: str,
        sent_on: date | None,
        callback: Callable[[list[Message], str], None],
    ) -> None:
        account_jid = self.current_jid
        if not account_jid:
            wx.CallAfter(callback, [], "No hay una cuenta activa.")
            return

        terms = self._search_terms(query)
        messages_snapshot = tuple(
            self.messages_by_chat.get(chat_jid, [])[-SEARCH_MEMORY_MESSAGE_LIMIT:]
        )
        chat = self._chat_by_jid(chat_jid)

        def worker() -> None:
            try:
                messages = self._chat_message_search_results(
                    chat_jid,
                    terms,
                    sent_on,
                    messages_snapshot,
                    account_jid,
                    chat,
                )
            except Exception:
                wx.CallAfter(callback, [], "No se pudieron buscar los mensajes locales.")
                return
            wx.CallAfter(callback, messages, "")

        executor = getattr(self, "storage_executor", None)
        if executor is None:
            threading.Thread(target=worker, daemon=True).start()
            return
        try:
            executor.submit(worker)
        except RuntimeError:
            wx.CallAfter(callback, [], "La aplicación se está cerrando.")

    def _load_media_messages_async(
        self,
        chat_jid: str,
        callback: Callable[[list[Message], str], None],
    ) -> None:
        self._load_chat_message_collection_async(
            chat_jid,
            self.message_store.load_media_messages,
            callback,
            "No se pudieron cargar los archivos y enlaces locales.",
        )

    def _load_chat_message_collection_async(
        self,
        chat_jid: str,
        loader: Callable[[str, str], list[Message]],
        callback: Callable[[list[Message], str], None],
        error_message: str,
    ) -> None:
        account_jid = self.current_jid
        if not account_jid:
            wx.CallAfter(callback, [], "No hay una cuenta activa.")
            return

        def worker() -> None:
            try:
                messages = loader(account_jid, chat_jid)
            except Exception:
                wx.CallAfter(callback, [], error_message)
                return
            wx.CallAfter(callback, messages, "")

        executor = getattr(self, "storage_executor", None)
        if executor is None:
            threading.Thread(target=worker, daemon=True).start()
            return
        try:
            executor.submit(worker)
        except RuntimeError:
            wx.CallAfter(callback, [], "La aplicación se está cerrando.")

    def _load_chat_statistics_async(
        self,
        chat_jid: str,
        period_days: int | None,
        callback: Callable[[LocalChatStatistics | None, str], None],
    ) -> None:
        account_jid = self.current_jid
        if not account_jid:
            wx.CallAfter(callback, None, "No hay una cuenta activa.")
            return

        def worker() -> None:
            try:
                statistics = self.message_store.load_chat_statistics(
                    account_jid,
                    chat_jid,
                    period_days,
                )
            except Exception:
                wx.CallAfter(
                    callback,
                    None,
                    "No se pudieron calcular las estadísticas locales del chat.",
                )
                return
            wx.CallAfter(callback, statistics, "")

        executor = getattr(self, "storage_executor", None)
        if executor is None:
            threading.Thread(target=worker, daemon=True).start()
            return
        try:
            executor.submit(worker)
        except RuntimeError:
            wx.CallAfter(callback, None, "La aplicación se está cerrando.")

    def _show_settings(self) -> None:
        panel = self.settings_panel
        if panel.IsShown():
            panel.Raise()
            return
        focused = wx.Window.FindFocus()
        self._sync_settings_panel()
        apply_atajos_value = getattr(self, "_sync_atajos_preference_control", None)
        if callable(apply_atajos_value):
            apply_atajos_value()
        self._request_transcription_settings()
        if self.connection_mode == CONNECTION_MODE_LOCAL and self.local_bridge_available:
            self._request_bridge_update_check(manual=False)
        self.status_bar.SetStatusText("Preferencias")
        panel.CentreOnParent()
        panel.focus()
        panel.ShowModal()
        if focused and not focused.IsBeingDeleted() and focused.IsShownOnScreen():
            focused.SetFocus()
        elif self.conversation.IsShown():
            self.conversation.focus_composer()
        else:
            self.chat_list.focus()

    def _close_settings(self) -> None:
        if self.settings_panel.IsShown() and self.settings_panel.IsModal():
            self.settings_panel.EndModal(wx.ID_CANCEL)

    def _on_mark_all_chats_read(self, _event: wx.CommandEvent) -> None:
        if self.chat_list.IsShown():
            self._mark_all_chats_read()

    def _mark_all_chats_read(self) -> None:
        if not self._require_whatsapp_connection():
            return

        chats_by_jid = self._searchable_chats_by_jid()
        unread_chats = [chat for chat in chats_by_jid.values() if chat.unread_count > 0]
        if not unread_chats:
            self.status_bar.SetStatusText("No hay chats no leídos")
            return

        updated_by_jid = {
            chat_jid: replace(chat, unread_count=0)
            for chat_jid, chat in chats_by_jid.items()
        }
        visible_chats = [
            updated_by_jid.get(chat.jid, chat)
            for chat in self.chat_list.chats()
        ]
        selected_chat = self.chat_list.selected_chat()
        selected_jid = selected_chat.jid if selected_chat else ""

        self._set_searchable_chats(list(updated_by_jid.values()))
        self._persist_chats(list(updated_by_jid.values()))
        self.chat_list.set_chats(visible_chats, selected_jid=selected_jid)
        if self.chat_list.is_searching:
            self._apply_chat_search()
        else:
            self.chat_list.force_refresh_visible(selected_jid)

        self.mark_all_read_queue = deque(unread_chats)
        self.mark_all_read_waiting_chat_jid = ""
        self._process_next_mark_all_read_chat()
        count = len(unread_chats)
        message = f"Marcando {count} chats como leídos en segundo plano"
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)

    def _process_next_mark_all_read_chat(self) -> None:
        if self.mark_all_read_waiting_chat_jid:
            return
        if not self.mark_all_read_queue:
            self.status_bar.SetStatusText("Todos los chats fueron marcados como leídos")
            return

        chat = self.mark_all_read_queue.popleft()
        self.mark_all_read_waiting_chat_jid = chat.jid
        self.xmpp.load_history(chat.jid, limit=1, background=True)
        wx.CallLater(
            MARK_ALL_READ_HISTORY_TIMEOUT_MS,
            self._finish_mark_all_read_chat,
            chat.jid,
        )

    def _finish_mark_all_read_chat(self, chat_jid: str) -> None:
        if self.mark_all_read_waiting_chat_jid != chat_jid:
            return

        self.mark_all_read_waiting_chat_jid = ""
        chat = self._chat_by_jid(chat_jid)
        if chat is not None:
            self._mark_chat_displayed(chat)
        wx.CallLater(MARK_ALL_READ_DELAY_MS, self._process_next_mark_all_read_chat)

    def _refresh_current_view(self) -> None:
        if self.conversation.IsShown() and self.conversation.current_chat:
            self._refresh_current_chat()
            return

        if self.chat_list.IsShown():
            self._refresh_chat_list_messages()

    def _refresh_current_chat(self) -> None:
        if not self._require_whatsapp_connection():
            return

        chat = self.conversation.current_chat
        if chat is None:
            return

        self.status_bar.SetStatusText(f"Actualizando {chat.name}...")
        self._request_history_page(chat.jid)

    def _refresh_chat_list_messages(self) -> None:
        if not self._require_whatsapp_connection():
            return

        self.status_bar.SetStatusText("Actualizando chats...")
        self.xmpp.load_inbox()
        self.xmpp.load_recent_activity(self.roster_jids)
        chat_jids = [
            chat.jid
            for chat in self._sort_chats_by_recency(self.chat_list.chats())[:PRELOAD_CHAT_LIMIT]
        ]
        if chat_jids:
            self.xmpp.preload_histories(chat_jids, limit=HISTORY_PAGE_SIZE)

    def _on_open_emoji_picker(self, _event: wx.CommandEvent) -> None:
        compose = self.conversation.compose
        chat = self.conversation.current_chat
        if chat is None or not compose.IsEnabled() or not compose.IsEditable():
            return
        selection = compose.GetSelection()
        original = compose.GetValue()
        try:
            dialog = EmojiPickerDialog(self, self.settings_store)
        except (OSError, ValueError):
            self.status_bar.SetStatusText("No se pudo cargar el catálogo de emojis")
            compose.SetFocus()
            return
        try:
            if dialog.ShowModal() != wx.ID_OK:
                if self.conversation.current_chat is chat and compose.GetValue() == original:
                    compose.SetSelection(*selection)
                return
            if (
                self.conversation.current_chat is not chat or not compose.IsEnabled()
                or compose.GetValue() != original
            ):
                self.status_bar.SetStatusText(
                    "El borrador cambió; vuelve a abrir el selector de emojis"
                )
                return
            value = dialog.selected_emoji()
            if not value:
                return
            compose.replace_text_range(*selection, value)
            try:
                dialog.remember_selection(value)
            except OSError:
                self.status_bar.SetStatusText(
                    "Emoji insertado; no se pudieron guardar los recientes"
                )
        finally:
            dialog.Destroy()
            compose.SetFocus()

    def _on_primary_send_action(self, _event: wx.CommandEvent) -> None:
        if not self._require_whatsapp_connection():
            return

        if self.audio_recorder.is_recording:
            self._stop_recording_and_send()
            return

        if self.conversation.has_composed_text():
            self._on_send_message(wx.CommandEvent())
            return

        self._start_recording()

    def _on_send_message(self, _event: wx.CommandEvent) -> None:
        if not self._require_whatsapp_connection():
            return

        chat = self.conversation.current_chat
        reply_context = self.reply_context
        if self.conversation.has_reply_context() and reply_context is None:
            self.status_bar.SetStatusText(
                "No se pudo conservar el mensaje que ibas a responder; vuelve a seleccionarlo"
            )
            self.conversation.clear_reply_quote()
            self.conversation.focus_composer()
            return
        if reply_context is not None:
            reply_error = self._reply_target_error(reply_context, chat)
            if reply_error:
                self.status_bar.SetStatusText(reply_error)
                self.conversation.focus_composer()
                return

        reply_to_jid = (
            self._reply_target_jid(chat, reply_context, self.current_jid)
            if chat and reply_context
            else ""
        )
        reply_to_id = (
            self._reply_target_id(chat, reply_context, reply_to_jid)
            if chat and reply_context
            else ""
        )
        reply_quote = self._message_body_for_display(reply_context) if reply_context else ""
        body = self.conversation.consume_composed_message()
        if not chat or not body:
            return

        if getattr(self, "emoticon_conversion_enabled", True):
            body = convert_standalone_emoticon(body)
        if self.edit_context is not None:
            self._send_message_correction(self.edit_context, body)
            return

        if is_local_bridge_command(body):
            if reply_context:
                self._cancel_reply()
            self.status_bar.SetStatusText("Ejecutando comando local...")
            self.xmpp.send_message(
                chat.jid,
                body,
                is_group=chat.is_group,
                ephemeral=True,
            )
            return

        message_id = f"cliente-xmpp-{uuid.uuid4().hex}"
        mentions = self._mention_references_for_message(chat, body)
        message = Message(
            chat_jid=chat.jid,
            sender_jid="me",
            sender_name="Tú",
            body=body,
            sent_at=datetime.now().astimezone(),
            outgoing=True,
            chat_is_group=chat.is_group,
            message_id=message_id,
            reply_quote=reply_quote,
            reply_to_jid=reply_to_jid,
            reply_to_id=reply_to_id,
            delivery_state="pending",
        )
        self._add_pending_outgoing_message(message)
        self._mark_current_chat_displayed(chat.jid)
        self.status_bar.SetStatusText("Enviando mensaje...")
        if reply_context:
            self.xmpp.send_reply(
                chat.jid,
                body,
                reply_to_jid,
                reply_to_id,
                fallback_end=0,
                is_group=chat.is_group,
                message_id=message_id,
                mentions=mentions,
                reply_quote=reply_quote,
            )
            self._cancel_reply()
        else:
            self.xmpp.send_message(
                chat.jid,
                body,
                is_group=chat.is_group,
                message_id=message_id,
                mentions=mentions,
            )

    def _ask_assistant_approval(self, text: str) -> bool:
        """Ask before answering a Muse approval; Cancel is the default button."""
        dialog = wx.MessageDialog(
            self,
            text,
            "Confirmar decisión para Muse",
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
        )
        dialog.SetYesNoLabels("&Enviar decisión", "&Cancelar")
        try:
            return dialog.ShowModal() == wx.ID_YES
        finally:
            dialog.Destroy()

    def _confirm_assistant_approval(
        self, source: Message, approval: AssistantApproval, option_index: int
    ) -> None:
        """Send a confirmed decision for a pending Muse approval through the bridge."""
        chat = self.conversation.current_chat
        if (
            chat is None
            or source.chat_jid != chat.jid
            or not is_meta_ai_assistant_jid(chat.jid)
            or not 0 <= option_index < len(approval.options)
        ):
            return
        option = approval.options[option_index]
        text = (
            f"{approval.title}\n\n"
            f"Vas a responder: «{option}».\n\n"
            "La decisión se envía a Muse en tu nombre, igual que desde el teléfono. "
            "¿Quieres enviarla?"
        )
        if not self._ask_assistant_approval(text):
            self.status_bar.SetStatusText("Decisión cancelada; no se envió nada")
            return
        if not self._require_whatsapp_connection():
            return
        self.status_bar.SetStatusText("Enviando decisión a Muse...")
        self.xmpp.send_message(
            chat.jid,
            approval_command(approval, option_index),
            is_group=False,
            ephemeral=True,
        )

    def _send_assistant_suggestion(self, source: Message, prompt: str) -> None:
        """Send an assistant's suggested follow-up as a plain message.

        The composer draft, reply and edit contexts are left untouched.
        """
        chat = self.conversation.current_chat
        prompt = prompt.strip()
        if (
            chat is None
            or not prompt
            or source.chat_jid != chat.jid
            or not is_meta_ai_assistant_jid(chat.jid)
        ):
            return
        if not self._require_whatsapp_connection():
            return
        message_id = f"cliente-xmpp-{uuid.uuid4().hex}"
        message = Message(
            chat_jid=chat.jid,
            sender_jid="me",
            sender_name="Tú",
            body=prompt,
            sent_at=datetime.now().astimezone(),
            outgoing=True,
            chat_is_group=False,
            message_id=message_id,
            delivery_state="pending",
        )
        self._add_pending_outgoing_message(message)
        self._mark_current_chat_displayed(chat.jid)
        self.status_bar.SetStatusText("Enviando sugerencia...")
        self.xmpp.send_message(chat.jid, prompt, is_group=False, message_id=message_id)

    @staticmethod
    def _reply_target_id(chat: Chat, message: Message, reply_to_jid: str) -> str:
        """Return the id the bridge maps to the quoted WhatsApp message.

        Group messages are addressed by the room's stanza-id (XEP-0461): an own
        group message keeps its local origin id, which the bridge cannot resolve.
        """
        target_bare = reply_to_jid.split("/", 1)[0].casefold()
        private_group_reply = (
            not chat.is_group
            and "/" in reply_to_jid
            and target_bare != chat.jid.split("/", 1)[0].casefold()
        )
        if (chat.is_group or private_group_reply) and message.displayed_marker_id:
            return message.displayed_marker_id
        return message.message_id

    @staticmethod
    def _reply_target_jid(chat: Chat, message: Message, current_jid: str) -> str:
        if not chat.is_group:
            return current_jid if message.outgoing else message.sender_jid

        room_jid = chat.jid.split("/", 1)[0]
        sender_jid = message.sender_jid.strip()
        if sender_jid.split("/", 1)[0].casefold() == room_jid.casefold() and "/" in sender_jid:
            return sender_jid

        nick = (
            current_jid.split("@", 1)[0].strip()
            if message.outgoing
            else message.sender_name.strip()
        )
        return f"{room_jid}/{nick}" if nick else ""

    def _on_composer_text_changed(self, event: wx.CommandEvent) -> None:
        self.conversation.update_send_button_state(
            self.audio_recorder.is_recording,
            self.audio_recorder.is_paused,
        )
        self._refresh_mention_suggestions()
        event.Skip()

    def _on_load_older_messages(self, _event: wx.CommandEvent) -> None:
        chat = self.conversation.current_chat
        if not chat:
            return

        load = getattr(self, "manual_history_load", None)
        if load is not None:
            self._stop_manual_history_load(load, "Carga detenida")
            return
        if (
            chat.jid in self.history_loading_chats
            or chat.jid in self.local_history_loading_chats
        ):
            return

        has_local = bool(
            self.local_history_before_by_chat.get(chat.jid)
            and chat.jid not in self.local_history_exhausted_chats
        )
        if not has_local and not self._require_whatsapp_connection():
            return

        dialog = wx.TextEntryDialog(
            self,
            "¿Cuántos mensajes anteriores quieres cargar?\n"
            "Escribe un número mayor que cero o «todos» para cargar todo lo restante.\n"
            "La carga se hace por lotes y puedes detenerla con el mismo botón.",
            "Cargar mensajes anteriores",
            str(MANUAL_HISTORY_PAGE_SIZE),
        )
        try:
            while dialog.ShowModal() == wx.ID_OK:
                try:
                    amount = self._parse_history_amount(dialog.GetValue())
                except ValueError:
                    wx.MessageBox(
                        "Escribe un número entero mayor que cero o «todos».",
                        "Cantidad no válida",
                        wx.OK | wx.ICON_WARNING,
                        self,
                    )
                    continue
                load = ManualHistoryLoad(self.current_jid, chat.jid, amount)
                self.manual_history_load = load
                self._continue_manual_history_load(load)
                break
        finally:
            dialog.Destroy()

    @staticmethod
    def _parse_history_amount(value: str) -> int | None:
        value = value.strip().casefold()
        if value in {"todos", "todo"}:
            return None
        if not value.isascii() or not value.isdecimal():
            raise ValueError("Invalid history amount")
        amount = int(value)
        if amount <= 0:
            raise ValueError("Invalid history amount")
        return amount

    def _stop_manual_history_load(self, load: ManualHistoryLoad, reason: str) -> None:
        if getattr(self, "manual_history_load", None) is not load:
            return
        self.manual_history_load = None
        self._refresh_load_older_button(load.chat_jid)
        if not getattr(self, "_closing", False):
            message = f"{reason}: {load.loaded} mensajes anteriores cargados"
            self.status_bar.SetStatusText(message)
            self.speaker.speak(message)

    def _continue_manual_history_load(self, load: ManualHistoryLoad) -> None:
        if getattr(self, "manual_history_load", None) is not load:
            return
        chat = self.conversation.current_chat
        if (
            getattr(self, "_closing", False)
            or getattr(self, "_storage_reset_in_progress", False)
            or getattr(self, "_storage_maintenance_in_progress", False)
            or self.current_jid != load.account_jid
            or not self.conversation.IsShown()
            or chat is None
            or chat.jid != load.chat_jid
        ):
            self._stop_manual_history_load(load, "Carga detenida")
            return
        if load.remaining == 0:
            self._stop_manual_history_load(load, "Carga terminada")
            return
        if (
            load.chat_jid in self.history_loading_chats
            or load.chat_jid in self.local_history_loading_chats
        ):
            self._stop_manual_history_load(load, "Ya hay una petición de historial en curso")
            return
        has_local = bool(
            self.local_history_before_by_chat.get(load.chat_jid)
            and load.chat_jid not in self.local_history_exhausted_chats
        )
        if not has_local and (
            load.chat_jid in self.history_exhausted_chats or not self.whatsapp_verified
        ):
            self._stop_manual_history_load(load, "No hay más historial disponible")
            return
        load.before = self._oldest_message_time(load.chat_jid)
        load.source = "local" if has_local else "remote"
        load.page_number += 1
        page_size = min(MANUAL_HISTORY_PAGE_SIZE, load.remaining or MANUAL_HISTORY_PAGE_SIZE)
        load.page_size = page_size
        self._request_older_history_page(load.chat_jid, page_size=page_size, manual_load=load)
        wx.CallLater(60000, self._manual_history_timeout, load, load.page_number)

    def _manual_history_timeout(self, load: ManualHistoryLoad, page_number: int) -> None:
        if load.source and load.page_number == page_number:
            self._stop_manual_history_load(load, "La carga tardó demasiado; se detuvo")

    def _advance_manual_history_load(
        self, load: ManualHistoryLoad, *, loaded: int = 0,
        complete: bool = False, error: str = ""
    ) -> None:
        if getattr(self, "manual_history_load", None) is not load:
            return
        load.loaded += loaded
        if load.remaining is not None:
            load.remaining = max(0, load.remaining - loaded)
        oldest = self._oldest_message_time(load.chat_jid)
        no_remote_progress = load.source == "remote" and (
            oldest is None or (load.before is not None and oldest >= load.before)
        )
        load.source = ""
        if error or complete or no_remote_progress or load.remaining == 0:
            reason = error or (
                "Carga terminada" if load.remaining == 0 else "No hay más mensajes anteriores"
            )
            if no_remote_progress and not complete and not error:
                reason = "El servidor no devolvió mensajes más antiguos; carga detenida"
            self._stop_manual_history_load(load, reason)
            return
        self.status_bar.SetStatusText(
            f"Cargando mensajes anteriores: {load.loaded} cargados. Puedes detener la carga."
        )
        self._refresh_load_older_button(load.chat_jid)
        wx.CallLater(MANUAL_HISTORY_BATCH_DELAY_MS, self._continue_manual_history_load, load)

    def _on_attach_file(self, _event: wx.CommandEvent) -> None:
        if not self._require_whatsapp_connection():
            return

        chat = self.conversation.current_chat
        if not chat:
            return

        dialog = wx.FileDialog(
            self,
            "Selecciona un archivo para adjuntar",
            wildcard="Todos los archivos (*.*)|*.*",
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
        )
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return
            path = dialog.GetPath()
        finally:
            dialog.Destroy()

        self._send_files_to_chat(chat, [Path(path)])

    def _on_send_sticker(self, _event: wx.CommandEvent) -> None:
        if not self._require_whatsapp_connection():
            return

        chat = self.conversation.current_chat
        if not chat:
            return
        reply_data = self._reply_metadata_for_attachment(chat)
        if reply_data is None:
            return
        reply_context, reply_to_jid, reply_to_id, reply_quote = reply_data

        account = self.current_jid

        def share(path: Path) -> None:
            if self.current_jid == account and self._require_whatsapp_connection():
                self.xmpp.send_file(chat.jid, str(path), is_group=chat.is_group,
                                    as_sticker_pack=True)

        dialog = StickerGalleryDialog(
            self, self.sticker_library, self.settings_store, can_send=True, on_share=share,
        )
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return
            sticker = dialog.selected_sticker
        finally:
            dialog.Destroy()
        if (sticker is None or self.current_jid != account
                or not self._require_whatsapp_connection()):
            return
        self.status_bar.SetStatusText(f"Subiendo sticker: {sticker.name}")
        self.xmpp.send_file(
            chat.jid,
            sticker.path,
            is_group=chat.is_group,
            as_sticker=True,
            copy_sticker=True,
            sticker_description=sticker.description,
            reply_to_jid=reply_to_jid,
            reply_to_id=reply_to_id,
            reply_quote=reply_quote,
        )
        if reply_context is not None:
            self._cancel_reply()
        self._mark_current_chat_displayed(chat.jid)
        self.conversation.messages.SetFocus()

    def _on_manage_stickers(self, _event=None) -> None:
        dialog = StickerGalleryDialog(self, self.sticker_library, self.settings_store)
        try:
            dialog.ShowModal()
        finally:
            dialog.Destroy()

    def _create_sticker_from_message(self, message: Message) -> None:
        if not can_create_sticker(message):
            return
        if (message.is_sticker and (message.media_filename.lower().endswith(".bin")
                                   or message.media_mime == "application/was")):
            if wx.MessageBox(
                "Este sticker Lottie se guardará como una imagen fija representativa.\n"
                "El original animado se conserva. ¿Quieres continuar?",
                "Crear sticker desde Lottie", wx.YES_NO | wx.NO_DEFAULT, self,
            ) != wx.YES:
                return
        account = self.current_jid
        # Keep the original model so withdrawal during download can cancel creation.
        dialog = StickerGalleryDialog(
            self, self.sticker_library, self.settings_store,
            initial_source=lambda: source_from_message(message, account),
            initial_description=message_sticker_description(message),
        )
        try:
            dialog.ShowModal()
        finally:
            dialog.Destroy()

    def _import_sticker_pack_from_message(self, message: Message) -> None:
        account = self.current_jid

        def source() -> Path:
            if message.retracted:
                raise ValueError("El mensaje fue retirado.")
            path = local_media_path(message)
            if path is None:
                if not account:
                    raise ValueError("Conecta la cuenta para descargar el paquete.")
                path = download_media(message, account).path
            if message.retracted:
                raise ValueError("El mensaje fue retirado durante la descarga.")
            return path

        dialog = StickerGalleryDialog(
            self, self.sticker_library, self.settings_store, initial_pack=source,
        )
        try:
            dialog.ShowModal()
        finally:
            dialog.Destroy()

    def _attach_clipboard_files(self) -> bool:
        result = self._clipboard_attachment_paths()
        if not result.paths:
            if result.message:
                self._set_clipboard_status(
                    result.message,
                )
            return False

        chat = self.conversation.current_chat
        if not chat:
            self._set_clipboard_status("Selecciona un chat para adjuntar archivos")
            return True

        self._send_files_to_chat(chat, result.paths, source_label=result.source_label)
        return True

    def _send_files_to_chat(
        self,
        chat: Chat,
        paths: list[Path],
        source_label: str = "archivo",
    ) -> None:
        if not self._require_whatsapp_connection():
            return

        files = tuple(path for path in tuple(paths) if path.is_file())
        if not files:
            self._set_clipboard_status("No se pudo adjuntar: no hay archivos válidos")
            return
        reply_data = self._reply_metadata_for_attachment(chat)
        if reply_data is None:
            return
        reply_context, reply_to_jid, reply_to_id, reply_quote = reply_data

        if len(files) == 1:
            self._set_clipboard_status(f"Enviando {source_label}: {files[0].name}")
        else:
            self._set_clipboard_status(f"Enviando {len(files)} archivos...")

        send_files_serial = getattr(self.xmpp, "send_files_serial", None)
        if send_files_serial is not None:
            send_files_serial(
                chat.jid,
                [str(path) for path in files],
                is_group=chat.is_group,
                reply_to_jid=reply_to_jid,
                reply_to_id=reply_to_id,
                reply_quote=reply_quote,
            )
        else:
            for path in files:
                self.xmpp.send_file(
                    chat.jid,
                    str(path),
                    is_group=chat.is_group,
                    reply_to_jid=reply_to_jid,
                    reply_to_id=reply_to_id,
                    reply_quote=reply_quote,
                )
        if reply_context is not None:
            self._cancel_reply()
        self._mark_current_chat_displayed(chat.jid)

    def _reply_metadata_for_attachment(
        self,
        chat: Chat,
    ) -> tuple[Message | None, str, str, str] | None:
        reply_context = self.reply_context
        if self.conversation.has_reply_context() and reply_context is None:
            self.status_bar.SetStatusText(
                "No se pudo conservar el mensaje que ibas a responder; vuelve a seleccionarlo"
            )
            self.conversation.clear_reply_quote()
            self.conversation.focus_composer()
            return None
        if reply_context is not None:
            reply_error = self._reply_target_error(reply_context, chat)
            if reply_error:
                self.status_bar.SetStatusText(reply_error)
                self.conversation.focus_composer()
                return None

        if reply_context is None:
            return None, "", "", ""
        reply_to_jid = self._reply_target_jid(chat, reply_context, self.current_jid)
        return (
            reply_context,
            reply_to_jid,
            self._reply_target_id(chat, reply_context, reply_to_jid),
            self._message_body_for_display(reply_context),
        )

    def _set_clipboard_status(self, message: str) -> None:
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)

    def _update_transfer_gauge(self, percent: int, visible: bool) -> None:
        gauge = getattr(self, "transfer_gauge", None)
        if gauge is None or not hasattr(gauge, "SetValue"):
            return
        if visible:
            gauge.SetValue(max(0, min(100, int(percent))))
            if hasattr(gauge, "IsShown") and not gauge.IsShown():
                gauge.Show()
                self._safe_layout()
        else:
            if hasattr(gauge, "IsShown") and gauge.IsShown():
                gauge.SetValue(0)
                gauge.Hide()
                self._safe_layout()

    def _safe_layout(self) -> None:
        try:
            if hasattr(self, "Layout"):
                self.Layout()
        except RuntimeError:
            pass

    def _handle_file_batch_completed(
        self,
        chat_jid: str,
        total: int,
        succeeded: int,
        failed: int,
        detail: str = "",
    ) -> None:
        if failed:
            message = f"Archivos enviados: {succeeded} de {total}; fallos: {failed}"
        else:
            message = f"Archivos enviados: {succeeded} de {total}; sin fallos"
        if detail:
            message += f". {detail}"
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)

    def _handle_file_transfer_updated(self, event: FileTransferUpdated) -> None:
        if event.account_jid and event.account_jid != self.current_jid:
            return
        if not self.xmpp.file_transfer_is_current(event.transfer_id):
            return
        messages = self.messages_by_chat.setdefault(event.chat_jid, [])
        message = next((item for item in messages if item.message_id == event.transfer_id), None)
        added = message is None
        if added:
            if event.state != "queued":
                return
            message = Message(
                chat_jid=event.chat_jid, sender_jid="Yo", outgoing=True,
                body=f"Archivo: {event.filename}", message_id=event.transfer_id,
                media_filename=event.filename, delivery_state="pending",
                upload_id=event.transfer_id, chat_is_group=event.is_group,
                reply_to_jid=event.reply_to_jid, reply_to_id=event.reply_to_id,
                reply_quote=event.reply_quote,
            )
            messages.append(message)
        if not message.upload_id:
            return  # A real echo/receipt already promoted this row.
        previous_state = message.upload_state
        message.upload_state = event.state
        message.upload_percent = event.percent
        message.upload_detail = event.detail
        message.media_size = event.size
        self._refresh_file_transfer_preview(event.chat_jid)
        chat = self.conversation.current_chat
        if chat is not None and chat.jid == event.chat_jid:
            if added:
                self.conversation.insert_message_sorted(message)
            else:
                self.conversation.refresh_message(message)
        if event.state in {"failed", "uncertain"} and event.state != previous_state:
            detail = f"{event.filename}: {event.detail}"
            self.status_bar.SetStatusText(detail)
            self.speaker.speak(detail)
        if event.state == "uploading":
            self._update_transfer_gauge(event.percent, visible=True)
        elif event.state in {"failed", "uncertain", "sent"}:
            self._update_transfer_gauge(0, visible=False)

    def _is_latest_chat_message(self, chat_jid: str, message: Message) -> bool:
        messages = getattr(self, "messages_by_chat", {}).get(chat_jid, [])
        message_ts = self._message_timestamp(message)
        if messages:
            found = False
            for item in messages:
                if item is message:
                    found = True
                    continue
                if found or self._message_timestamp(item) > message_ts:
                    return False

        latest_checker = getattr(self, "_latest_message_timestamp", None)
        if callable(latest_checker):
            latest_ts = latest_checker(chat_jid)
            if latest_ts is not None and latest_ts > message_ts:
                return False

        chat_getter = getattr(self, "_chat_by_jid", None)
        chat = chat_getter(chat_jid) if callable(chat_getter) else None
        if chat and chat.last_message_at:
            try:
                if chat.last_message_at.timestamp() > message_ts:
                    return False
            except (OSError, ValueError):
                pass
        return True

    def _refresh_file_transfer_preview(self, chat_jid: str) -> None:
        setter = getattr(getattr(self, "chat_list", None), "set_file_transfer_preview", None)
        if not callable(setter):
            return
        pending = [item for item in self.messages_by_chat.get(chat_jid, []) if item.upload_id]
        active = next((item for item in pending if item.upload_state == "uploading"), None)
        message = active or (pending[-1] if pending else None)
        if message and not active and not self._is_latest_chat_message(chat_jid, message):
            message = None
        preview = ""
        if message:
            state = {
                "queued": "En cola, 0 %", "uploading": f"Subiendo {message.upload_percent} %",
                "sending": "Subido, 100 %. Enviando", "failed": "Archivo no enviado",
                "uncertain": "Envío sin confirmar",
            }.get(message.upload_state, "Subiendo")
            preview = f"{state}: {message.media_filename}"
        else:
            downloading = [
                item for item in self.messages_by_chat.get(chat_jid, [])
                if getattr(item, "download_state", "") == "downloading"
            ]
            if downloading:
                active_dl = downloading[-1]
                name = media_display_name(active_dl)
                preview = f"Descargando {active_dl.download_percent} %: {name}"
        setter(chat_jid, preview)

    def _retry_file_transfer(self, message: Message) -> bool:
        if not message.upload_id or message.upload_state != "failed":
            return False
        if not self._require_whatsapp_connection():
            return True
        if self.xmpp.retry_file_transfer(message.upload_id):
            # Gate a second activation before the queued event reaches wx.
            message.upload_state, message.upload_percent = "queued", 0
            message.upload_detail = ""
            self.conversation.refresh_message(message)
            self.status_bar.SetStatusText(f"Reintentando {message.media_filename}...")
        else:
            self.status_bar.SetStatusText(
                "No se puede reintentar en esta conexión; vuelve a adjuntar el archivo."
            )
        return True

    def _on_file_transfer_activated(self, event: wx.ListEvent) -> None:
        message = self.conversation.selected_message()
        if message and message.upload_id:
            self._retry_file_transfer(message)
            return
        event.Skip()

    @classmethod
    def _clipboard_attachment_paths(cls) -> ClipboardAttachment:
        if not wx.TheClipboard.Open():
            return ClipboardAttachment(message="No se pudo abrir el portapapeles")

        try:
            paths = cls._clipboard_file_paths()
            if paths:
                return ClipboardAttachment(paths=paths, source_label="archivo")

            image_path, message = cls._clipboard_bitmap_path()
            if image_path is not None:
                return ClipboardAttachment(paths=[image_path], source_label="imagen")
            if message:
                return ClipboardAttachment(message=message)
        finally:
            wx.TheClipboard.Close()

        return ClipboardAttachment()

    @staticmethod
    def _clipboard_file_paths() -> list[Path]:
        if not wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_FILENAME)):
            return []

        data = wx.FileDataObject()
        if not wx.TheClipboard.GetData(data):
            return []

        return [Path(filename) for filename in data.GetFilenames()]

    @classmethod
    def _clipboard_bitmap_path(cls) -> tuple[Path | None, str]:
        if not wx.TheClipboard.IsSupported(wx.DataFormat(wx.DF_BITMAP)):
            return None, ""

        data = wx.BitmapDataObject()
        if not wx.TheClipboard.GetData(data):
            return None, "No se pudo leer la imagen copiada"

        bitmap = data.GetBitmap()
        if not bitmap.IsOk():
            return None, "La imagen copiada no es válida"

        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        path = CLIPBOARD_ATTACHMENTS_DIR / f"imagen-portapapeles-{timestamp}.png"
        try:
            CLIPBOARD_ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
            image = bitmap.ConvertToImage()
            if not image.IsOk() or not image.SaveFile(str(path), wx.BITMAP_TYPE_PNG):
                return None, "No se pudo preparar la imagen copiada"
        except OSError as exc:
            return None, f"No se pudo guardar la imagen copiada: {exc}"

        return path, ""

    def _start_recording(self) -> None:
        voice = getattr(self, "_voice_controller", None)
        if voice is not None and voice.busy:
            message = "Termina la llamada antes de grabar una nota de voz."
            self.status_bar.SetStatusText(message)
            self.speaker.speak(message)
            return
        if not self._require_whatsapp_connection():
            return

        chat = self.conversation.current_chat
        if not chat:
            return

        try:
            self.audio_recorder.start()
        except AudioRecordingError as exc:
            wx.MessageBox(str(exc), "Grabación")
            return

        self.xmpp.send_chat_state(chat.jid, "composing", is_group=chat.is_group, media="audio")
        self.conversation.set_recording_state(True)
        self.status_bar.SetStatusText("Grabando audio...")
        self.speaker.speak("Grabando audio")

    def _on_pause_recording(self, _event: wx.CommandEvent) -> None:
        chat = self.conversation.current_chat
        if not self.audio_recorder.is_recording or not chat:
            return

        try:
            if self.audio_recorder.is_paused:
                self.audio_recorder.resume()
                self.xmpp.send_chat_state(
                    chat.jid,
                    "composing",
                    is_group=chat.is_group,
                    media="audio",
                )
                self.status_bar.SetStatusText("Grabando audio...")
                self.speaker.speak("Grabando")
            else:
                self.audio_recorder.pause()
                self.xmpp.send_chat_state(chat.jid, "paused", is_group=chat.is_group)
                self.status_bar.SetStatusText("Grabación pausada")
                self.speaker.speak("Pausado")
        except AudioRecordingError as exc:
            wx.MessageBox(str(exc), "Grabación")
            return

        self.conversation.set_recording_state(True, self.audio_recorder.is_paused)

    def _on_cancel_recording(self, _event: wx.CommandEvent) -> None:
        chat = self.conversation.current_chat
        self.audio_recorder.cancel()
        if chat:
            self.xmpp.send_chat_state(chat.jid, "paused", is_group=chat.is_group)
        self.conversation.set_recording_state(False)
        self.status_bar.SetStatusText("Grabación cancelada")
        self.speaker.speak("Cancelado")

    def _stop_recording_and_send(self) -> None:
        chat = self.conversation.current_chat
        if not chat:
            return

        reply_data = self._reply_metadata_for_attachment(chat)
        if reply_data is None:
            return
        reply_context, reply_to_jid, reply_to_id, reply_quote = reply_data

        try:
            path = self.audio_recorder.stop_and_save()
        except AudioRecordingError as exc:
            wx.MessageBox(str(exc), "Grabación")
            self.conversation.set_recording_state(False)
            return

        view_once = self.conversation.view_once_audio.GetValue()
        self.conversation.set_recording_state(False)
        self.xmpp.send_chat_state(chat.jid, "paused", is_group=chat.is_group)
        self.status_bar.SetStatusText("Subiendo audio...")
        self.xmpp.send_file(
            chat.jid,
            str(path),
            is_group=chat.is_group,
            view_once=view_once,
            as_voice_note=True,
            reply_to_jid=reply_to_jid,
            reply_to_id=reply_to_id,
            reply_quote=reply_quote,
        )
        if reply_context is not None:
            self._cancel_reply()
        self._mark_current_chat_displayed(chat.jid)

    def _on_composer_paste(self, event: wx.CommandEvent) -> None:
        if self._attach_clipboard_files():
            return

        event.Skip()

    def _on_composer_key_down(self, event: wx.KeyEvent) -> None:
        if self._is_paste_shortcut(event):
            if self._attach_clipboard_files():
                return
            event.Skip()
            return

        if self._is_edit_last_message_shortcut(event) and self._edit_last_message():
            return

        if self._handle_mention_suggestion_key(event):
            return

        if self._is_enter_without_shift(event):
            if self.audio_recorder.is_recording or self.conversation.has_composed_text():
                self._on_primary_send_action(wx.CommandEvent())
            else:
                self.status_bar.SetStatusText("Escribe un mensaje o usa el boton Grabar audio")
            return

        event.Skip()

    def _handle_mention_suggestion_key(self, event: wx.KeyEvent) -> bool:
        if not self.conversation.has_mention_suggestions():
            return False

        key_code = event.GetKeyCode()
        if key_code == wx.WXK_ESCAPE:
            self.conversation.hide_mention_suggestions()
            self.mention_candidates = []
            return True
        if key_code in (wx.WXK_UP, wx.WXK_DOWN):
            offset = -1 if key_code == wx.WXK_UP else 1
            index = self.conversation.move_mention_suggestion(offset)
            if 0 <= index < len(self.mention_candidates):
                self.speaker.speak(self.mention_candidates[index].label)
            return True
        if key_code == wx.WXK_TAB or self._is_enter_without_shift(event):
            return self._accept_selected_mention()
        return False

    def _accept_selected_mention(self) -> bool:
        index = self.conversation.selected_mention_suggestion_index()
        if index < 0 or index >= len(self.mention_candidates):
            return False

        mention_query = active_mention_query(
            self.conversation.compose.GetValue(),
            self.conversation.mention_insertion_point(),
        )
        if mention_query is None:
            self.conversation.hide_mention_suggestions()
            return False

        start, end, _query = mention_query
        candidate = self.mention_candidates[index]
        text = self.conversation.compose.GetValue()
        suffix = "" if end < len(text) and text[end].isspace() else " "
        self.conversation.replace_mention_query(start, end, candidate.mention_text + suffix)
        self.status_bar.SetStatusText(f"Mención seleccionada: {candidate.display_name}")
        self.speaker.speak(f"Mención: {candidate.display_name}")
        self.mention_candidates = []
        return True

    def _refresh_mention_suggestions(self) -> None:
        chat = self.conversation.current_chat
        if chat is None or not chat.is_group or self.audio_recorder.is_recording:
            self.conversation.hide_mention_suggestions()
            self.mention_candidates = []
            return

        mention_query = active_mention_query(
            self.conversation.compose.GetValue(),
            self.conversation.mention_insertion_point(),
        )
        if mention_query is None:
            self.conversation.hide_mention_suggestions()
            self.mention_candidates = []
            return

        _start, _end, query = mention_query
        self.mention_candidates = matching_mention_candidates(
            self._mention_candidates_for_chat(chat.jid),
            query,
        )
        self.conversation.show_mention_suggestions(
            [candidate.label for candidate in self.mention_candidates]
        )

    def _mention_candidates_for_chat(self, group_jid: str) -> list[MentionCandidate]:
        participants = self.group_participants_by_chat.get(group_jid, {})
        candidates: list[MentionCandidate] = []
        for participant in participants.values():
            if participant.jid.split("/", 1)[0] == self.current_jid.split("/", 1)[0]:
                continue
            display_name = self._display_name_for_jid(participant.jid)
            mention_text = readable_mention_nick(participant.nick, display_name)
            if display_name == self._fallback_display_name_for_jid(participant.jid):
                display_name = mention_text
            candidates.append(
                MentionCandidate(
                    participant_jid=participant.jid,
                    display_name=display_name,
                    mention_text=mention_text,
                    raw_mention_text=participant.nick,
                )
            )
        return candidates

    def _mention_references_for_message(self, chat: Chat, body: str) -> list[MentionReference]:
        if not chat.is_group:
            return []
        return mention_references_in_text(body, self._mention_candidates_for_chat(chat.jid))

    @staticmethod
    def _is_paste_shortcut(event: wx.KeyEvent) -> bool:
        if not event.ControlDown() or event.AltDown():
            return False

        key_code = event.GetKeyCode()
        unicode_key = event.GetUnicodeKey()
        return key_code in (ord("V"), ord("v")) or unicode_key in (ord("V"), ord("v"))

    @staticmethod
    def _is_find_shortcut(event: wx.KeyEvent) -> bool:
        if not event.ControlDown() or event.AltDown() or event.ShiftDown():
            return False

        key_code = event.GetKeyCode()
        unicode_key = event.GetUnicodeKey()
        return key_code in (ord("F"), ord("f")) or unicode_key in (ord("F"), ord("f"))

    @staticmethod
    def _is_chat_find_shortcut(event: wx.KeyEvent) -> bool:
        if not event.ControlDown() or not event.ShiftDown() or event.AltDown():
            return False

        key_code = event.GetKeyCode()
        unicode_key = event.GetUnicodeKey()
        return key_code in (ord("F"), ord("f")) or unicode_key in (ord("F"), ord("f"))

    @staticmethod
    def _is_new_chat_shortcut(event: wx.KeyEvent) -> bool:
        if not event.ControlDown() or event.AltDown() or event.ShiftDown():
            return False

        key_code = event.GetKeyCode()
        unicode_key = event.GetUnicodeKey()
        return key_code in (ord("N"), ord("n")) or unicode_key in (ord("N"), ord("n"))

    @staticmethod
    def _is_mark_all_chats_read_shortcut(event: wx.KeyEvent) -> bool:
        if not event.AltDown() or event.ControlDown() or event.ShiftDown():
            return False

        return event.GetKeyCode() in (ord("M"), ord("m"))

    @staticmethod
    def _notification_sound_shortcut(event: wx.KeyEvent) -> str | None:
        if event.GetKeyCode() != wx.WXK_F8 or event.ControlDown() or event.AltDown():
            return None

        return "sent_message" if event.ShiftDown() else "open_chat_message"

    def _toggle_open_chat_message_sound(self) -> None:
        self.open_chat_message_sound_enabled = not self.open_chat_message_sound_enabled
        self._save_notification_sound_settings()
        state = "activado" if self.open_chat_message_sound_enabled else "desactivado"
        message = f"Sonido de mensajes en el chat abierto {state}"
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)

    def _toggle_sent_message_sound(self) -> None:
        self.sent_message_sound_enabled = not self.sent_message_sound_enabled
        self._save_notification_sound_settings()
        state = "activado" if self.sent_message_sound_enabled else "desactivado"
        message = f"Sonido al enviar mensajes {state}"
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)

    @staticmethod
    def _is_enter_without_shift(event: wx.KeyEvent) -> bool:
        return (
            event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER)
            and not event.ShiftDown()
        )

    @staticmethod
    def _is_edit_last_message_shortcut(event: wx.KeyEvent) -> bool:
        return (
            event.ControlDown()
            and not event.AltDown()
            and event.GetKeyCode() == wx.WXK_UP
        )

    @staticmethod
    def _is_open_link_shortcut(event: wx.KeyEvent) -> bool:
        if event.ControlDown() or event.AltDown() or event.ShiftDown():
            return False

        key_code = event.GetKeyCode()
        unicode_key = event.GetUnicodeKey()
        return key_code in (ord("L"), ord("l")) or unicode_key in (ord("L"), ord("l"))

    @staticmethod
    def _message_list_shortcut(event: wx.KeyEvent) -> str | None:
        """Ctrl+C copies and Ctrl+D downloads/describes the focused message.

        Only the message list routes here, so edit fields keep native copy.
        """
        if not event.ControlDown() or event.AltDown() or event.ShiftDown():
            return None
        key_code = event.GetKeyCode()
        if key_code in (ord("C"), ord("c")):
            return "copy"
        if key_code in (ord("D"), ord("d")):
            return "download"
        return None

    def _run_message_list_shortcut(self, shortcut: str) -> None:
        if shortcut == "copy" and len(self._selected_messages_in_order()) > 1:
            self._copy_selected_messages()
            return
        message = self.conversation.selected_message()
        if message is None:
            self.status_bar.SetStatusText("No hay un mensaje seleccionado")
            return
        if message.upload_id:
            self._announce_status("Este archivo todavía no se ha enviado")
            return
        attachment = has_media(message) and not is_link_preview(message) and not message.retracted
        if shortcut == "copy":
            if not attachment:
                if self._copy_message_text(message):
                    self.speaker.speak(
                        "Enlace copiado" if is_link_preview(message) else "Texto copiado"
                    )
            elif local_media_path(message) is not None:
                self._copy_media_file(message)
            elif message.download_state == "downloading":
                self._announce_status("El archivo se está descargando")
            else:
                # Habitual download flow (progress, .part, persistence), then copy.
                self._download_media(message, copy_after_download=True)
            return

        if not attachment:
            self._announce_status("Este mensaje no tiene un archivo para descargar")
            return
        if message.download_state == "downloading":
            self._announce_status("El archivo se está descargando")
            return
        if message.media_kind == "image" and can_describe_with_rayoai(message):
            self._describe_media_with_rayoai(message)
            return
        path = local_media_path(message)
        if path is not None:
            self._announce_status(f"El archivo ya está descargado: {path.name}")
            return
        self._download_media(message)

    def _announce_status(self, message: str) -> None:
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)

    @staticmethod
    def _is_space_key(event: wx.KeyEvent) -> bool:
        unicode_key = getattr(event, "GetUnicodeKey", lambda: 0)()
        return event.GetKeyCode() == wx.WXK_SPACE or unicode_key == ord(" ")

    def _on_messages_key_down(self, event: wx.KeyEvent) -> None:
        key_code = event.GetKeyCode()
        selected_message = getattr(self.conversation, "selected_message", None)
        message = selected_message() if callable(selected_message) else None
        if (
            message and message.upload_id
            and key_code in (wx.WXK_SPACE, wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER)
            and not event.AltDown() and not event.ControlDown() and not event.ShiftDown()
            and not getattr(self.conversation, "message_selection_mode", False)
        ):
            self._retry_file_transfer(message)
            return
        if key_code == wx.WXK_ESCAPE and getattr(
            self.conversation,
            "message_selection_mode",
            False,
        ):
            self.conversation.cancel_message_selection()
            self.status_bar.SetStatusText("Selección cancelada")
            return

        if (
            MainWindow._is_space_key(event)
            and not event.AltDown()
            and event.ControlDown()
            and not event.ShiftDown()
        ):
            if getattr(self.conversation, "message_selection_mode", False):
                self.conversation.toggle_focused_message_selection()
            else:
                self.conversation.begin_message_selection()
            return

        if (
            MainWindow._is_space_key(event)
            and getattr(self.conversation, "message_selection_mode", False)
            and not event.AltDown()
            and not event.ControlDown()
            and not event.ShiftDown()
        ):
            self.conversation.toggle_focused_message_selection()
            return

        home_keys = (wx.WXK_HOME, getattr(wx, "WXK_NUMPAD_HOME", wx.WXK_HOME))
        if (
            event.GetKeyCode() in home_keys
            and not event.AltDown()
            and not event.ControlDown()
            and not event.ShiftDown()
        ):
            chat = self.conversation.current_chat
            if chat is not None:
                self._request_older_history_page(chat.jid)
            # Preserve the native ListCtrl navigation to the first row.
            event.Skip()
            return

        if (
            event.GetKeyCode() == wx.WXK_RIGHT
            and not event.AltDown()
            and not event.ControlDown()
            and not event.ShiftDown()
            and self.conversation.focus_quoted_message_button()
        ):
            return

        if (
            event.AltDown()
            and not event.ControlDown()
            and not event.ShiftDown()
            and event.GetKeyCode() in (wx.WXK_LEFT, wx.WXK_RIGHT)
        ):
            delta = -5 if event.GetKeyCode() == wx.WXK_LEFT else 5
            percent = self.conversation.seek_selected_audio_percent(delta)
            if percent is not None:
                self.status_bar.SetStatusText(f"Posición del audio: {percent} %")
                return

        if (
            event.AltDown()
            and not event.ControlDown()
            and not event.ShiftDown()
            and event.GetKeyCode() in (wx.WXK_UP, wx.WXK_DOWN)
        ):
            delta = 5 if event.GetKeyCode() == wx.WXK_UP else -5
            volume = self.conversation.adjust_selected_media_volume(delta)
            if volume is not None:
                self.status_bar.SetStatusText(f"Volumen: {volume} %")
                return

        if (
            event.GetKeyCode() == wx.WXK_LEFT
            and not event.AltDown()
            and self.conversation.speak_selected_text_message()
        ):
            return

        if event.GetKeyCode() == ord("S"):
            speed = self.conversation.cycle_selected_audio_speed()
            if speed is not None:
                self.status_bar.SetStatusText(f"Velocidad de audio: {speed:g}x")
                return

        if key_code == wx.WXK_DELETE and self._delete_selected_message():
            return

        message_shortcut = MainWindow._message_list_shortcut(event)
        if message_shortcut is not None:
            self._run_message_list_shortcut(message_shortcut)
            return

        if (
            (
                MainWindow._is_space_key(event)
                or key_code in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER)
            )
            and self.conversation.play_selected_video()
        ):
            return

        if self._is_open_link_shortcut(event) and self._open_selected_message_link():
            return

        if MainWindow._is_space_key(event) or event.GetKeyCode() in (
            wx.WXK_RETURN,
            wx.WXK_NUMPAD_ENTER,
        ):
            if getattr(self.conversation, "message_selection_mode", False):
                return
            if (
                not event.AltDown()
                and not event.ControlDown()
                and not event.ShiftDown()
                and self.conversation.play_selected_sound_sticker()
            ):
                return
            message = self.conversation.selected_message()
            if (
                message
                and has_media(message)
                and not is_link_preview(message)
                and message.media_kind not in {"audio", "video"}
            ):
                self._open_or_download_media(message)
                return

        if event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            # A voice note has no text worth reading: Enter plays or pauses it,
            # like Space, instead of opening the read-only message reader.
            if (
                not event.AltDown()
                and not event.ControlDown()
                and not event.ShiftDown()
                and self.conversation.play_selected_audio()
            ):
                return
            if self.conversation.open_selected_message_reader():
                return

        if MainWindow._is_space_key(event) and self.conversation.play_selected_audio():
            return

        event.Skip()

    def _on_message_context_menu(self, event: wx.ContextMenuEvent) -> None:
        self._show_message_context_menu()

    def _on_message_right_click(self, event: wx.ListEvent) -> None:
        if getattr(self.conversation, "message_selection_mode", False):
            self.conversation.messages.SetItemState(
                event.GetIndex(),
                wx.LIST_STATE_FOCUSED,
                wx.LIST_STATE_FOCUSED,
            )
        else:
            self.conversation.messages.Select(event.GetIndex())
        self._show_message_context_menu()

    def _show_message_context_menu(
        self,
        message: Message | None = None,
        *,
        popup_parent: wx.Window | None = None,
        copy_text_path: bool = False,
    ) -> None:
        selected_messages = getattr(self.conversation, "selected_messages", lambda: [])()
        if message is None and len(selected_messages) > 1:
            menu_owner = popup_parent or self
            menu = wx.Menu()
            forward_item = menu.Append(wx.ID_ANY, f"Reenviar {len(selected_messages)} mensajes...")
            copy_item = menu.Append(wx.ID_ANY, f"Copiar {len(selected_messages)} mensajes")
            delete_item = menu.Append(wx.ID_ANY, f"Eliminar {len(selected_messages)} mensajes")
            menu_owner.Bind(
                wx.EVT_MENU,
                lambda _event: self._forward_messages(selected_messages),
                forward_item,
            )
            menu_owner.Bind(
                wx.EVT_MENU,
                lambda _event: self._copy_selected_messages(),
                copy_item,
            )
            menu_owner.Bind(
                wx.EVT_MENU,
                lambda _event: self._delete_selected_messages(),
                delete_item,
            )
            menu_owner.PopupMenu(menu)
            menu.Destroy()
            return

        message = message or self.conversation.selected_message()
        if not message:
            return

        menu_owner = popup_parent or self
        menu = wx.Menu()
        if message.upload_id:
            retry_item = menu.Append(wx.ID_ANY, "Reintentar envío")
            retry_item.Enable(message.upload_state == "failed")
            menu_owner.Bind(wx.EVT_MENU, lambda _event: self._retry_file_transfer(message),
                            retry_item)
            menu_owner.PopupMenu(menu)
            menu.Destroy()
            return
        reply_item = menu.Append(wx.ID_ANY, "Responder")
        copy_item = menu.Append(
            wx.ID_ANY,
            "Copiar enlace" if is_link_preview(message) else "Copiar texto",
        )
        forward_item = menu.Append(wx.ID_ANY, "Reenviar...")
        select_item = menu.Append(wx.ID_ANY, "Iniciar selección de mensajes...")
        if message.outgoing:
            info_item = menu.Append(wx.ID_ANY, "Info...")
            info_item.Enable(
                not message.chat_is_group or (
                    bool(message.message_id) and message.delivery_state not in {"pending", "failed"}
                )
            )
            menu_owner.Bind(
                wx.EVT_MENU, lambda _event: self._open_message_info(message, menu_owner), info_item,
            )
        select_item.Enable(
            not getattr(self.conversation, "message_selection_mode", False)
        )
        forward_item.Enable(
            not message.retracted and bool(message.body or message.media_url or message.audio_url)
        )
        private_recipient = self._private_message_recipient(message)
        private_message_item: wx.MenuItem | None = None
        private_reply_item: wx.MenuItem | None = None
        if private_recipient is not None:
            private_message_item = menu.Append(wx.ID_ANY, "Enviar mensaje privado")
            private_reply_item = menu.Append(wx.ID_ANY, "Responder en privado")
        media_item: wx.MenuItem | None = None
        link_item: wx.MenuItem | None = None
        copy_file_item: wx.MenuItem | None = None
        describe_item: wx.MenuItem | None = None
        transcribe_private_item: wx.MenuItem | None = None
        transcribe_reply_item: wx.MenuItem | None = None
        save_album_item: wx.MenuItem | None = None
        create_sticker_item = (
            menu.Append(
                wx.ID_ANY, "Guardar sticker..." if message.is_sticker else "Crear sticker..."
            )
            if can_create_sticker(message) else None
        )
        import_sticker_pack_item = None
        pack_message = sticker_pack_from_message(
            getattr(self, "messages_by_chat", {}).get(message.chat_jid, []), message
        )
        if pack_message is not None:
            import_sticker_pack_item = menu.Append(wx.ID_ANY, "Importar paquete de stickers...")
        album_count = album_photo_count(message)
        album_photos: list[Message] = []
        if album_count:
            album_photos = album_photo_messages(
                self.messages_by_chat.get(message.chat_jid, []),
                message,
            )
            save_album_item = menu.Append(
                wx.ID_ANY,
                f"Guardar álbum ({album_count} fotos)...",
            )
            save_album_item.Enable(len(album_photos) == album_count)
        links = message_links(message)
        if links:
            link_item = menu.Append(wx.ID_ANY, "Abrir enlace")
        if has_media(message):
            media_label = "Abrir archivo" if local_media_path(message) else "Descargar archivo"
            if message.media_kind == "image":
                media_label = "Abrir foto" if local_media_path(message) else "Descargar foto"
            elif message.media_kind == "video":
                media_label = "Abrir video" if local_media_path(message) else "Descargar video"
            if message.is_sticker:
                media_label = "Abrir sticker" if local_media_path(message) else "Descargar sticker"
            if not is_link_preview(message):
                if message.media_kind == "audio":
                    media_item = menu.Append(wx.ID_ANY, "Reproducir audio")
                else:
                    media_item = menu.Append(wx.ID_ANY, media_label)
                copy_file_item = menu.Append(wx.ID_ANY, "Copiar archivo")
                copy_file_item.Enable(local_media_path(message) is not None)
                if can_describe_with_rayoai(message):
                    describe_item = menu.Append(wx.ID_ANY, "Describir con RayoAI")
                if message.media_kind == "audio" or message.audio_url:
                    transcribe_private_item = menu.Append(
                        wx.ID_ANY, "Transcribir (sólo para mí)"
                    )
                    transcribe_reply_item = menu.Append(
                        wx.ID_ANY, "Transcribir y responder en el chat"
                    )

        reaction_menu = wx.Menu()
        reaction_items: list[tuple[wx.MenuItem, str]] = []
        for reaction in ("👍", "❤️", "😂", "😮", "😢", "🙏"):
            reaction_items.append((reaction_menu.Append(wx.ID_ANY, reaction), reaction))
        more_reactions_item = reaction_menu.Append(wx.ID_ANY, "Más reacciones...")
        menu.AppendSubMenu(reaction_menu, "Reaccionar")

        vote_item: wx.MenuItem | None = None
        poll_results_item: wx.MenuItem | None = None
        if message.poll is not None and not message.retracted:
            vote_item = menu.Append(wx.ID_ANY, "Votar en encuesta...")
            poll_results_item = menu.Append(wx.ID_ANY, "Ver resultados de encuesta...")

        star_label = "No destacar" if message.starred else "Destacar"
        star_item = menu.Append(wx.ID_ANY, star_label)
        delete_item: wx.MenuItem | None = None
        edit_item: wx.MenuItem | None = None
        if self._message_can_be_edited(message):
            edit_item = menu.Append(wx.ID_ANY, "Editar mensaje")
        if message.outgoing:
            delete_item = menu.Append(wx.ID_ANY, "Eliminar mensaje")
            delete_item.Enable(self._message_can_be_deleted(message))

        menu_owner.Bind(wx.EVT_MENU, lambda _event: self._reply_to_message(message), reply_item)
        menu_owner.Bind(
            wx.EVT_MENU,
            lambda _event: self._copy_message_text(message, copy_local_path=copy_text_path),
            copy_item,
        )
        menu_owner.Bind(wx.EVT_MENU, lambda _event: self._forward_message(message), forward_item)
        menu_owner.Bind(
            wx.EVT_MENU,
            lambda _event: self._begin_message_selection_from_context(message),
            select_item,
        )
        if private_message_item is not None and private_recipient is not None:
            private_recipient_phone, private_component_jid = private_recipient
            menu_owner.Bind(
                wx.EVT_MENU,
                lambda _event: self._send_private_message_to_group_sender(
                    private_recipient_phone,
                    private_component_jid,
                ),
                private_message_item,
            )
            if private_reply_item is not None:
                menu_owner.Bind(
                    wx.EVT_MENU,
                    lambda _event: self._reply_privately_to_group_message(
                        message,
                        private_recipient_phone,
                        private_component_jid,
                    ),
                    private_reply_item,
                )
        if edit_item:
            menu_owner.Bind(wx.EVT_MENU, lambda _event: self._begin_editing(message), edit_item)
        if link_item:
            menu_owner.Bind(wx.EVT_MENU, lambda _event: self._open_message_link(message), link_item)
        if media_item:
            if message.media_kind == "audio":
                menu_owner.Bind(
                    wx.EVT_MENU,
                    lambda _event: self.conversation.play_audio_message(message),
                    media_item,
                )
            elif message.media_kind == "video":
                menu_owner.Bind(
                    wx.EVT_MENU,
                    lambda _event: self.conversation.play_video_message(message),
                    media_item,
                )
            else:
                menu_owner.Bind(
                    wx.EVT_MENU,
                    lambda _event: self._open_or_download_media(message),
                    media_item,
                )
        if copy_file_item:
            menu_owner.Bind(
                wx.EVT_MENU,
                lambda _event: self._copy_media_file(message),
                copy_file_item,
            )
        if describe_item:
            menu_owner.Bind(
                wx.EVT_MENU,
                lambda _event: self._describe_media_with_rayoai(message),
                describe_item,
            )
        if transcribe_private_item:
            menu_owner.Bind(
                wx.EVT_MENU,
                lambda _event: self._transcribe_voice_message(message, "private"),
                transcribe_private_item,
            )
        if transcribe_reply_item:
            menu_owner.Bind(
                wx.EVT_MENU,
                lambda _event: self._transcribe_voice_message(message, "reply"),
                transcribe_reply_item,
            )
        if save_album_item:
            menu_owner.Bind(
                wx.EVT_MENU,
                lambda _event: self._save_photo_album(message),
                save_album_item,
            )
        if create_sticker_item:
            menu_owner.Bind(wx.EVT_MENU, lambda _event: self._create_sticker_from_message(message),
                            create_sticker_item)
        if import_sticker_pack_item:
            menu_owner.Bind(wx.EVT_MENU,
                            lambda _event: self._import_sticker_pack_from_message(pack_message),
                            import_sticker_pack_item)
        menu_owner.Bind(
            wx.EVT_MENU,
            lambda _event: self._toggle_starred_message(message),
            star_item,
        )
        for item, reaction in reaction_items:
            menu_owner.Bind(
                wx.EVT_MENU,
                lambda _event, selected_reaction=reaction: self._react_to_message(
                    message,
                    selected_reaction,
                ),
                item,
            )
        menu_owner.Bind(
            wx.EVT_MENU,
            lambda _event: self._choose_more_reaction(message),
            more_reactions_item,
        )
        if vote_item is not None:
            menu_owner.Bind(wx.EVT_MENU, lambda _event: self._vote_in_poll(message), vote_item)
        if poll_results_item is not None:
            menu_owner.Bind(
                wx.EVT_MENU,
                lambda _event: self._show_poll_results(message),
                poll_results_item,
            )
        if delete_item:
            menu_owner.Bind(wx.EVT_MENU, lambda _event: self._delete_message(message), delete_item)

        menu_owner.PopupMenu(menu)
        menu.Destroy()

    def _show_browser_message_context_menu(
        self,
        message: Message,
        popup_parent: wx.Window,
    ) -> None:
        message = self._browser_message_in_memory(message)
        self._show_message_context_menu(
            message,
            popup_parent=popup_parent,
            copy_text_path=local_media_path(message) is not None,
        )

    def _vote_in_poll(self, message: Message) -> None:
        if not self._require_whatsapp_connection():
            return
        chat = self.conversation.current_chat
        poll = message.poll
        if chat is None or poll is None:
            return

        selected_before = poll_selected_options(poll, voter_is_me=True)
        dialog = PollVoteDialog(
            self,
            poll.title,
            poll.options,
            poll.selectable_count,
            selected_before,
        )
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return
            selected = dialog.get_selected_options()
        finally:
            dialog.Destroy()

        self.xmpp.send_poll_vote(chat.jid, poll, selected, is_group=chat.is_group)
        self.status_bar.SetStatusText(
            "Voto enviado; esperando confirmación de WhatsApp"
        )

    def _show_poll_results(self, message: Message) -> None:
        poll = message.poll
        if poll is None:
            return

        counts = poll_option_counts(poll)
        lines = [poll.title, ""]
        for option, count in zip(poll.options, counts, strict=True):
            option_hash = poll_option_hash(option)
            voters = []
            for vote in poll.votes:
                if option_hash not in vote.option_hashes:
                    continue
                if vote.voter_is_me:
                    voters.append("Tú")
                else:
                    voters.append(
                        vote.voter_name
                        or display_label_from_jid(vote.voter_jid or vote.voter_lid)
                        or "Participante desconocido"
                    )
            vote_label = "1 voto" if count == 1 else f"{count} votos"
            lines.append(f"{option}: {vote_label}")
            if voters:
                lines.append("  " + ", ".join(voters))

        total = len(poll.votes)
        lines.extend(
            (
                "",
                "1 persona votó" if total == 1 else f"{total} personas votaron",
            )
        )
        dialog = PollResultsDialog(self, poll.title, "\n".join(lines[2:]))
        try:
            dialog.ShowModal()
        finally:
            dialog.Destroy()

    def _save_photo_album(self, album: Message) -> None:
        expected_count = album_photo_count(album)
        photos = album_photo_messages(
            self.messages_by_chat.get(album.chat_jid, []),
            album,
        )
        if not expected_count or len(photos) != expected_count:
            self.status_bar.SetStatusText(
                "No están cargadas todas las fotos de este álbum"
            )
            return
        if getattr(self, "_storage_reset_in_progress", False) or getattr(
            self,
            "_storage_maintenance_in_progress",
            False,
        ):
            return
        if not self.current_jid:
            self.status_bar.SetStatusText("No hay una cuenta conectada para guardar el álbum")
            return

        dialog = wx.DirDialog(
            self,
            "Elige la carpeta donde guardar las fotos del álbum",
            style=wx.DD_DEFAULT_STYLE | wx.DD_DIR_MUST_EXIST | wx.DD_NEW_DIR_BUTTON,
        )
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return
            destination = Path(dialog.GetPath())
        finally:
            dialog.Destroy()

        account_jid = self.current_jid
        self.status_bar.SetStatusText(f"Guardando álbum de {expected_count} fotos...")

        def worker() -> None:
            downloaded_photos: list[tuple[Message, DownloadedMedia]] = []
            saved_paths: list[Path] = []
            failed_count = 0
            for index, photo in enumerate(photos, start=1):
                try:
                    source = local_media_path(photo)
                    if source is None:
                        downloaded = download_media(photo, account_jid)
                        source = downloaded.path
                        downloaded_photos.append((photo, downloaded))

                    suffix = source.suffix or Path(photo.media_filename).suffix or ".jpg"
                    target = unique_path(destination / f"Foto {index:02d}{suffix.lower()}")
                    shutil.copy2(source, target)
                    saved_paths.append(target)
                except Exception:
                    failed_count += 1

            wx.CallAfter(
                self._finish_photo_album_save,
                downloaded_photos,
                saved_paths,
                expected_count,
                failed_count,
                destination,
            )

        threading.Thread(target=worker, daemon=True).start()

    def _finish_photo_album_save(
        self,
        downloaded_photos: list[tuple[Message, DownloadedMedia]],
        saved_paths: list[Path],
        expected_count: int,
        failed_count: int,
        destination: Path,
    ) -> None:
        for message, downloaded in downloaded_photos:
            message.media_local_path = str(downloaded.path)
            message.media_size = downloaded.size
            message.media_mime = downloaded.mime or message.media_mime
            message.media_filename = downloaded.filename or message.media_filename
            self._persist_message_media_path(message)
            self.conversation.refresh_message(message)

        if failed_count:
            self.status_bar.SetStatusText(
                f"Se guardaron {len(saved_paths)} de {expected_count} fotos en {destination}"
            )
            return
        self.status_bar.SetStatusText(
            f"Álbum guardado: {expected_count} fotos en {destination}"
        )

    def _reply_to_message(self, message: Message) -> None:
        if not self._require_whatsapp_connection():
            return

        reply_error = self._reply_target_error(message, self.conversation.current_chat)
        if reply_error:
            self.status_bar.SetStatusText(reply_error)
            return

        if self.edit_context is not None:
            self.edit_context = None
            self.conversation.clear_editing()
        self.reply_context = message
        self.conversation.insert_reply_quote(message)
        self.status_bar.SetStatusText("Respuesta preparada")

    @staticmethod
    def _reply_target_error(message: Message, chat: Chat | None) -> str:
        if message.upload_id:
            return "Ese archivo todavía no se ha enviado; espera a que se confirme para responder"
        if chat is None or message.chat_jid != chat.jid:
            return "El mensaje que intentas responder ya no pertenece al chat abierto"
        if message.retracted:
            return "No se puede responder a un mensaje eliminado"
        if not message.message_id:
            return "No se puede responder porque el mensaje no tiene un identificador remoto"
        if message.delivery_state == "pending" and MainWindow._message_has_local_pending_id(
            message
        ):
            return "Ese mensaje todavía se está enviando; espera a que se confirme para responder"
        if chat.is_group and not message.outgoing:
            room_jid = chat.jid.split("/", 1)[0]
            sender_jid = message.sender_jid.strip()
            sender_is_occupant = (
                "/" in sender_jid
                and sender_jid.split("/", 1)[0].casefold() == room_jid.casefold()
            )
            if not sender_is_occupant and not message.sender_name.strip():
                return (
                    "No se puede responder porque no se pudo identificar al participante "
                    "del grupo"
                )
        return ""

    def _cancel_reply(self) -> None:
        self.reply_context = None
        self.conversation.clear_reply_quote()

    def _message_can_be_edited(self, message: Message) -> bool:
        age = datetime.now(message.sent_at.tzinfo) - message.sent_at
        return bool(
            message.outgoing
            and message.message_id
            and message.body
            and not message.media_url
            and not message.audio_url
            and not message.retracted
            and message.delivery_state not in {"pending", "failed"}
            and timedelta() <= age <= MESSAGE_EDIT_WINDOW
        )

    def _edit_last_message(self) -> bool:
        if not self.whatsapp_verified:
            return False

        chat = self.conversation.current_chat
        if chat is None or self.conversation.has_composed_text():
            return False

        messages = self.messages_by_chat.get(chat.jid, [])
        if not messages or not self._message_can_be_edited(messages[-1]):
            return False

        self._begin_editing(messages[-1])
        return True

    def _begin_editing(self, message: Message) -> None:
        if not self._require_whatsapp_connection():
            return

        if not self._message_can_be_edited(message):
            self.status_bar.SetStatusText("Ese mensaje ya no se puede editar")
            return

        if self.reply_context:
            self._cancel_reply()
        self.edit_context = message
        self.conversation.begin_editing(message)
        self.status_bar.SetStatusText("Editando mensaje")

    def _cancel_editing(self) -> None:
        self.edit_context = None
        self.conversation.clear_editing()
        self.conversation.compose.Clear()
        self.status_bar.SetStatusText("Edición cancelada")

    def _send_message_correction(self, message: Message, body: str) -> None:
        if not self._require_whatsapp_connection():
            return

        if not self._message_can_be_edited(message):
            self._cancel_editing()
            self.status_bar.SetStatusText("Ese mensaje ya no se puede editar")
            return

        message.body = body
        message.edited = True
        api = getattr(self, "_atajos_api", None)
        if api is not None:
            api.observe_message(self.current_jid.split("/", 1)[0], message, "changed")
        self._persist_messages([message])
        self.conversation.refresh_message(message)
        self._update_chat_from_message(message)
        self._refresh_chat_order(message.chat_jid)
        self.xmpp.correct_message(
            message.chat_jid,
            body,
            message.message_id,
            is_group=message.chat_is_group,
            reply_to_jid=message.reply_to_jid,
            reply_to_id=message.reply_to_id,
        )
        self.edit_context = None
        self.conversation.clear_editing()
        self.status_bar.SetStatusText("Mensaje editado")

    def _delete_selected_message(self) -> bool:
        if getattr(self.conversation, "message_selection_mode", False):
            self._delete_selected_messages()
            return True
        message = self.conversation.selected_message()
        if message is None:
            return False

        return self._delete_message(message)

    def _selected_messages_in_order(self) -> list[Message]:
        selected = self.conversation.selected_messages()
        return sorted(selected, key=self._message_timestamp)

    def _copy_selected_messages(self) -> None:
        messages = self._selected_messages_in_order()
        if not messages:
            return
        if not wx.TheClipboard.Open():
            return
        try:
            text = "\n\n".join(copyable_message_text(message) for message in messages)
            wx.TheClipboard.SetData(wx.TextDataObject(text))
        finally:
            wx.TheClipboard.Close()
        status = f"{len(messages)} mensajes copiados"
        self.status_bar.SetStatusText(status)
        self.speaker.speak(status)
        if getattr(self.conversation, "message_selection_mode", False):
            self.conversation.cancel_message_selection()

    def _delete_selected_messages(self) -> None:
        messages = self._selected_messages_in_order()
        if not messages:
            return
        connected = bool(getattr(self, "whatsapp_verified", False))
        remote_messages = [
            message
            for message in messages
            if connected and self._message_can_be_deleted(message)
        ]
        local_only = [message for message in messages if message not in remote_messages]
        result = wx.MessageBox(
            f"¿Eliminar {len(messages)} mensajes de este dispositivo?",
            "Eliminar mensajes",
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
            self,
        )
        if result != wx.YES:
            return

        for message in remote_messages:
            self.xmpp.retract_message(
                message.chat_jid,
                message.message_id,
                is_group=message.chat_is_group,
            )

        chat_jid = messages[0].chat_jid
        current = self.messages_by_chat.get(chat_jid, [])
        removed_ids = {id(message) for message in messages}
        self.messages_by_chat[chat_jid] = [
            message for message in current if id(message) not in removed_ids
        ]
        self._remember_locally_deleted_messages(messages)
        api = getattr(self, "_atajos_api", None)
        if api is not None:
            for message in messages:
                api.observe_message(self.current_jid.split("/", 1)[0], message, "changed")
        for message in messages:
            local_path = message.media_local_path
            if self.conversation.current_chat and self.conversation.current_chat.jid == chat_jid:
                self.conversation.discard_message_media(message, local_path)
            delete_local_media_file(message, managed_only=True)
            if self.current_jid and message.message_id:
                self._queue_storage_write(
                    self.message_store.delete_cached_message,
                    self.current_jid,
                    chat_jid,
                    message.message_id,
                )

        self._recompute_chat_summary_from_messages(chat_jid)
        if getattr(self.conversation, "message_selection_mode", False):
            self.conversation.cancel_message_selection()
        if self.conversation.current_chat and self.conversation.current_chat.jid == chat_jid:
            self.conversation.set_messages(
                self.messages_by_chat[chat_jid],
                unread_count=self.conversation.unread_marker_count(),
            )
        self._refresh_chat_order(chat_jid)
        if local_only:
            status = (
                f"{len(messages)} mensajes quitados localmente; "
                f"{len(local_only)} no se pueden retirar del servidor"
            )
        else:
            status = f"{len(messages)} mensajes eliminados"
        self.status_bar.SetStatusText(status)
        self.speaker.speak(status)

    def _message_can_be_deleted(self, message: Message) -> bool:
        return bool(
            message.outgoing
            and not message.upload_id
            and message.message_id
            and message.delivery_state not in {"pending", "failed"}
            and not message.retracted
        )

    def _delete_message(self, message: Message) -> bool:
        if not self._require_whatsapp_connection():
            return False

        if not self._message_can_be_deleted(message):
            self.status_bar.SetStatusText("Solo se pueden eliminar mensajes propios ya enviados")
            return False

        if message.chat_jid not in self.messages_by_chat:
            return False

        result = wx.MessageBox(
            "¿Eliminar este mensaje para todos?",
            "Eliminar mensaje",
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
            self,
        )
        if result != wx.YES:
            return True

        self.xmpp.retract_message(
            message.chat_jid,
            message.message_id,
            is_group=message.chat_is_group,
        )
        deleted_path, deletion_error = self._discard_retracted_message_media(message)
        api = getattr(self, "_atajos_api", None)
        if api is not None:
            api.observe_message(self.current_jid.split("/", 1)[0], message, "changed")
        self._persist_messages([message])
        self.conversation.refresh_message(message)
        self._update_chat_from_message(message)
        self._refresh_chat_order(message.chat_jid)
        if deletion_error:
            self.status_bar.SetStatusText(
                "Mensaje eliminado; Windows no permitió borrar su archivo local"
            )
        elif deleted_path is not None:
            self.status_bar.SetStatusText("Mensaje y archivo local eliminados")
        else:
            self.status_bar.SetStatusText("Mensaje eliminado")
        return True

    def _discard_retracted_message_media(
        self,
        message: Message,
    ) -> tuple[Path | None, OSError | None]:
        local_path = message.media_local_path
        conversation = getattr(self, "conversation", None)
        if conversation is not None:
            conversation.discard_message_media(message, local_path)

        deleted_path, deletion_error = delete_local_media_file(message, managed_only=True)
        message.retracted = True
        message.body = ""
        message.audio_url = ""
        message.media_url = ""
        message.media_kind = ""
        message.media_mime = ""
        message.media_filename = ""
        message.media_size = 0
        message.media_duration_seconds = 0
        message.reply_quote = ""
        return deleted_path, deletion_error

    def _copy_message_text(self, message: Message, *, copy_local_path: bool = False) -> bool:
        if not wx.TheClipboard.Open():
            self.status_bar.SetStatusText("No se pudo abrir el portapapeles")
            return False

        local_path = local_media_path(message) if copy_local_path else None
        copied_text = str(local_path) if local_path is not None else copyable_message_text(message)
        try:
            wx.TheClipboard.SetData(wx.TextDataObject(copied_text))
        finally:
            wx.TheClipboard.Close()

        self.status_bar.SetStatusText(
            "Ruta copiada"
            if local_path is not None
            else "Enlace copiado"
            if is_link_preview(message)
            else "Texto copiado"
        )
        return True

    def _forward_message(self, source: Message) -> None:
        self._forward_messages([source])

    def _forward_selected_messages(self) -> None:
        self._forward_messages(self._selected_messages_in_order())

    def _forward_messages(self, sources: list[Message]) -> None:
        if not self._require_whatsapp_connection():
            return

        sources = sorted(
            [
            source
            for source in sources
            if not source.retracted and (source.body or source.media_url or source.audio_url)
            and not source.upload_id
            ],
            key=self._message_timestamp,
        )
        if not sources:
            self.status_bar.SetStatusText("Esos mensajes no se pueden reenviar")
            return

        chats = self._sort_chats_by_recency(list(self.searchable_chats_by_jid.values()))
        if not chats:
            self.status_bar.SetStatusText("No hay chats disponibles para reenviar")
            return

        base_choices = [
            f"{chat.name or chat.jid}{' (grupo)' if chat.is_group else ''}" for chat in chats
        ]
        choice_counts = Counter(base_choices)
        choices = [
            f"{label} — {chat.jid}" if choice_counts[label] > 1 else label
            for chat, label in zip(chats, base_choices, strict=True)
        ]
        dialog = wx.SingleChoiceDialog(
            self,
            "Elige el chat de destino:",
            "Reenviar mensajes",
            choices,
        )
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return
            selection = dialog.GetSelection()
        finally:
            dialog.Destroy()
            wx.CallAfter(self.conversation.messages.SetFocus)

        if selection == wx.NOT_FOUND:
            return
        target = chats[selection]
        for source in sources:
            forward_source = source
            if is_link_preview(source):
                forward_source = replace(
                    source,
                    body=forwardable_message_text(source),
                    audio_url="",
                    media_url="",
                    media_kind="",
                    media_mime="",
                    media_filename="",
                    media_size=0,
                    media_duration_seconds=0,
                    media_local_path="",
                    is_sticker=False,
                )
            message_id = f"cliente-xmpp-{uuid.uuid4().hex}"
            forwarded = Message(
                chat_jid=target.jid,
                sender_jid="me",
                sender_name="Tú",
                body=(
                    sticker_display_text(forward_source.media_alt_text or forward_source.body)
                    if forward_source.is_sticker else forward_source.body
                ),
                sent_at=datetime.now().astimezone(),
                outgoing=True,
                audio_url=forward_source.audio_url,
                media_url=forward_source.media_url,
                media_kind=forward_source.media_kind,
                media_mime=forward_source.media_mime,
                media_filename=forward_source.media_filename,
                media_size=forward_source.media_size,
                media_duration_seconds=forward_source.media_duration_seconds,
                media_local_path="",
                is_sticker=forward_source.is_sticker,
                media_alt_text=forward_source.media_alt_text,
                is_forwarded=not forward_source.outgoing,
                message_id=message_id,
                chat_is_group=target.is_group,
                delivery_state="pending",
            )
            self._add_pending_outgoing_message(forwarded)
            self.xmpp.send_forward(
                target.jid,
                forward_source,
                is_group=target.is_group,
                message_id=message_id,
            )
        status = f"Reenviando {len(sources)} mensajes a {target.name or target.jid}"
        self.status_bar.SetStatusText(status)
        self.speaker.speak(status)
        if getattr(self.conversation, "message_selection_mode", False):
            self.conversation.cancel_message_selection()

    def _begin_message_selection_from_context(self, message: Message) -> None:
        self.conversation.focus_message(message)
        self.conversation.begin_message_selection()

    def _open_selected_message_link(self) -> bool:
        message = self.conversation.selected_message()
        if message is None:
            return False

        return self._open_message_link(message)

    def _open_message_link(self, message: Message) -> bool:
        links = message_links(message)
        if not links:
            self.status_bar.SetStatusText("El mensaje no contiene enlaces")
            return False

        link = links[0] if len(links) == 1 else self._choose_message_link(links)
        if link is None:
            return True

        if wx.LaunchDefaultBrowser(link.url):
            self.status_bar.SetStatusText(f"Abriendo enlace: {link.url}")
        else:
            self.status_bar.SetStatusText("No se pudo abrir el enlace")
        return True

    def _choose_message_link(self, links: list[MessageLink]) -> MessageLink | None:
        choices = [
            f"{link.title} | {link.url}" if link.title else link.url
            for link in links
        ]
        dialog = wx.SingleChoiceDialog(
            self,
            "Elige el enlace que quieres abrir:",
            "Abrir enlace",
            choices,
        )
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return None
            selection = dialog.GetSelection()
        finally:
            dialog.Destroy()

        if selection == wx.NOT_FOUND:
            return None
        return links[selection]

    def _open_or_download_media(self, message: Message) -> None:
        if getattr(self.conversation, "message_selection_mode", False):
            return
        path = local_media_path(message)
        if path:
            self._open_media_path(path)
            return

        self._download_media(message, open_after_download=True)

    def _download_media(
        self,
        message: Message,
        send_to_rayoai: bool = False,
        silent: bool = False,
        open_after_download: bool = False,
        copy_after_download: bool = False,
    ) -> None:
        if getattr(self, "_storage_reset_in_progress", False):
            return
        if not self.current_jid:
            if not silent:
                msg = "No hay cuenta conectada para guardar la descarga"
                self.status_bar.SetStatusText(msg)
                self.speaker.speak(msg)
            return

        if not silent:
            message.download_state = "downloading"
            message.download_percent = 0
            desc = media_description(message)
            self.status_bar.SetStatusText(f"Descargando {desc}...")
            self.speaker.speak(f"Descargando {desc}")
            self._update_transfer_gauge(0, visible=True)
            chat = self.conversation.current_chat
            if chat is not None and chat.jid == message.chat_jid:
                self.conversation.refresh_message(message)
            self._refresh_file_transfer_preview(message.chat_jid)

        def worker() -> None:
            last_reported_percent = -1
            last_reported_time = 0.0

            def on_progress(downloaded_bytes: int, total_bytes: int) -> None:
                if silent:
                    return
                nonlocal last_reported_percent, last_reported_time
                percent = (
                    min(99, downloaded_bytes * 100 // total_bytes)
                    if total_bytes > 0
                    else 0
                )
                now = time.monotonic()
                if percent != last_reported_percent or (now - last_reported_time) >= 0.15:
                    last_reported_percent = percent
                    last_reported_time = now
                    wx.CallAfter(
                        self._handle_media_download_progress,
                        message,
                        percent,
                        downloaded_bytes,
                        total_bytes,
                        silent,
                    )

            try:
                downloaded = download_media(message, self.current_jid, progress=on_progress)
                lottie_sticker_path = None
                lottie_description = ""
                if self._message_may_be_lottie_sticker(message):
                    lottie_description = lottie_sticker_description(downloaded.path)
                    lottie_sticker_path = convert_lottie_sticker_package(downloaded.path)
                    if lottie_sticker_path is not None:
                        downloaded = DownloadedMedia(
                            path=lottie_sticker_path,
                            size=lottie_sticker_path.stat().st_size,
                            mime="image/webp",
                            filename=lottie_sticker_path.name,
                        )
                elif is_sound_sticker_message(message):
                    sound = unpack_sound_sticker(downloaded.path)
                    if sound is not None:
                        lottie_sticker_path = sound.image
                        lottie_description = sound.description
                        downloaded = DownloadedMedia(
                            path=sound.image,
                            size=sound.image.stat().st_size,
                            mime=message.media_mime,
                            filename=sound.image.name,
                        )
                duration = (
                    media_duration_seconds(downloaded.path)
                    if message.media_kind == "audio"
                    else 0.0
                )
            except Exception as exc:
                wx.CallAfter(self._handle_media_download_failed, message, exc, silent)
                return

            wx.CallAfter(
                self._finish_media_download,
                message,
                downloaded,
                send_to_rayoai,
                silent,
                duration,
                lottie_sticker_path is not None,
                lottie_description,
                open_after_download,
                copy_after_download,
            )

        threading.Thread(target=worker, daemon=True).start()

    def _handle_media_download_progress(
        self,
        message: Message,
        percent: int,
        downloaded_bytes: int,
        total_bytes: int,
        silent: bool,
    ) -> None:
        if silent:
            return
        message.download_state = "downloading"
        message.download_percent = percent
        chat = self.conversation.current_chat
        if chat is not None and chat.jid == message.chat_jid:
            self.conversation.refresh_message(message)
        if not silent:
            filename = media_display_name(message)
            status_text = (
                f"Descargando {filename}: {percent} %"
                if total_bytes > 0
                else f"Descargando {filename}: {media_size_label(downloaded_bytes)}"
            )
            self.status_bar.SetStatusText(status_text)
            self._update_transfer_gauge(percent, visible=True)
        self._refresh_file_transfer_preview(message.chat_jid)

    def _handle_media_download_failed(
        self,
        message: Message,
        exc: Exception,
        silent: bool,
    ) -> None:
        if not silent:
            message.download_state = ""
            message.download_percent = 0
            chat = self.conversation.current_chat
            if chat is not None and chat.jid == message.chat_jid:
                self.conversation.refresh_message(message)
            self._refresh_file_transfer_preview(message.chat_jid)
            self._update_transfer_gauge(0, visible=False)
            error_msg = self._friendly_download_error_message(exc)
            self._report_download_error(error_msg)
        else:
            self._discard_auto_media_download(message)

    @staticmethod
    def _friendly_download_error_message(exc: Exception) -> str:
        if isinstance(exc, urllib.error.HTTPError):
            if exc.code == 404:
                return (
                    "No se pudo descargar el archivo: "
                    "no se encuentra en el servidor o el enlace ha expirado."
                )
            return f"No se pudo descargar el archivo: error del servidor ({exc.code} {exc.reason})."
        if isinstance(exc, urllib.error.URLError):
            return f"No se pudo descargar el archivo: error de conexión ({exc.reason})."
        return f"No se pudo descargar el archivo: {exc}"

    def _report_download_error(self, message: str) -> None:
        self.status_bar.SetStatusText(message)
        self.speaker.speak(message)

    def _finish_media_download(
        self,
        message: Message,
        downloaded: DownloadedMedia,
        send_to_rayoai: bool,
        silent: bool = False,
        duration_seconds: float = 0.0,
        normalized_lottie_sticker: bool = False,
        lottie_description: str = "",
        open_after_download: bool = False,
        copy_after_download: bool = False,
    ) -> None:
        message.download_state = ""
        message.download_percent = 0
        self._update_transfer_gauge(100, visible=False)
        message.media_local_path = str(downloaded.path)
        if normalized_lottie_sticker:
            message.is_sticker = True
            if is_sound_sticker_message(message):
                message.body = self._sound_sticker_text(message, lottie_description)
            else:
                message.body = self._lottie_sticker_display_text(message, lottie_description)
        else:
            message.media_size = downloaded.size
            message.media_mime = downloaded.mime or message.media_mime
            message.media_filename = downloaded.filename or message.media_filename
        if message.media_kind == "audio" and duration_seconds > 0:
            message.media_duration_seconds = duration_seconds
        self._persist_message_media_path(message)
        self.conversation.refresh_message(message)
        if message.media_kind == "audio":
            self.conversation.audio_download_completed(message)
        elif message.media_kind == "video":
            self.conversation.video_download_completed(message)
        self._update_chat_from_message(message)
        self._refresh_chat_order(message.chat_jid)
        self._refresh_file_transfer_preview(message.chat_jid)
        if silent:
            self._discard_auto_media_download(message)
        else:
            self.status_bar.SetStatusText(f"Archivo descargado: {downloaded.path}")
            self.speaker.speak(f"Archivo descargado: {downloaded.filename or downloaded.path.name}")
        if open_after_download:
            self._open_media_path(downloaded.path)
        if copy_after_download:
            self._copy_media_file(message)
        if send_to_rayoai:
            self._send_media_to_rayoai(message)

    def _discard_auto_media_download(self, message: Message) -> None:
        self.auto_downloading_media_keys.discard(self._auto_media_download_key(message))

    def _persist_message_media_path(
        self,
        message: Message,
        *,
        account_jid: str | None = None,
    ) -> None:
        account_jid = account_jid or self.current_jid
        if not account_jid:
            return

        self._queue_storage_write(
            self.message_store.update_message_media_local_path,
            account_jid,
            replace(message),
        )

    def _auto_download_media_messages(self, messages: list[Message]) -> None:
        for message in messages:
            self._auto_download_media_message(message)

    def _auto_download_media_message(self, message: Message) -> None:
        if getattr(self, "_storage_reset_in_progress", False):
            return
        may_be_lottie_sticker = self._message_may_be_lottie_sticker(message)
        sound_sticker = is_sound_sticker_message(message)
        if not (
            message.media_kind == "audio"
            or message.is_sticker
            or may_be_lottie_sticker
            or sound_sticker
        ):
            return
        if not (message.audio_url or message.media_url):
            return

        path = local_media_path(message)
        if path is not None:
            if sound_sticker and path.suffix.casefold() == ".cansoundsticker":
                self._normalize_cached_sound_sticker(message, path)
            elif may_be_lottie_sticker and not message.is_sticker:
                self._normalize_cached_lottie_sticker(message, path)
            return

        # Sound stickers sent from the phone also need their package unpacked to be playable.
        if message.outgoing and not (may_be_lottie_sticker or sound_sticker):
            return

        key = self._auto_media_download_key(message)
        if key in self.auto_downloading_media_keys:
            return

        self.auto_downloading_media_keys.add(key)
        self._download_media(message, silent=True)

    @staticmethod
    def _message_may_be_lottie_sticker(message: Message) -> bool:
        return looks_like_lottie_sticker_attachment(
            media_kind=message.media_kind,
            media_mime=message.media_mime,
            media_filename=message.media_filename,
            media_url=message.media_url,
            media_size=message.media_size,
        )

    def _normalize_cached_lottie_sticker(self, message: Message, source: Path) -> None:
        key = self._auto_media_download_key(message)
        if key in self.auto_downloading_media_keys:
            return
        self.auto_downloading_media_keys.add(key)

        def worker() -> None:
            description = lottie_sticker_description(source)
            destination = convert_lottie_sticker_package(source)
            wx.CallAfter(
                self._finish_cached_lottie_sticker_normalization,
                message,
                destination,
                description,
            )

        threading.Thread(target=worker, daemon=True).start()

    def _normalize_cached_sound_sticker(self, message: Message, source: Path) -> None:
        key = self._auto_media_download_key(message)
        if key in self.auto_downloading_media_keys:
            return
        self.auto_downloading_media_keys.add(key)

        def worker() -> None:
            sound = unpack_sound_sticker(source)
            wx.CallAfter(self._finish_cached_sound_sticker_normalization, message, sound)

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _sound_sticker_text(message: Message, description: str) -> str:
        if not description.strip() and message.body != message.media_url:
            description = message.body
        return sound_sticker_display_text(description)

    def _finish_cached_sound_sticker_normalization(
        self,
        message: Message,
        sound: SoundSticker | None,
    ) -> None:
        self._discard_auto_media_download(message)
        if sound is None or message.retracted:
            return
        message.media_local_path = str(sound.image)
        message.is_sticker = True
        message.body = self._sound_sticker_text(message, sound.description)
        self._persist_message_media_path(message)
        self.conversation.refresh_message(message)
        self._update_chat_from_message(message)

    def _finish_cached_lottie_sticker_normalization(
        self,
        message: Message,
        destination: Path | None,
        description: str = "",
    ) -> None:
        self._discard_auto_media_download(message)
        if destination is None:
            return

        message.media_local_path = str(destination)
        message.is_sticker = True
        message.body = self._lottie_sticker_display_text(message, description)
        self._persist_message_media_path(message)
        self.conversation.refresh_message(message)
        self._update_chat_from_message(message)
        self._refresh_chat_order(message.chat_jid)

    @staticmethod
    def _lottie_sticker_display_text(message: Message, description: str) -> str:
        description = description.strip()
        if not description:
            current = message.body.strip()
            if (
                current
                and current != message.media_url
                and not current.casefold().startswith("archivo")
            ):
                description = current
        return sticker_display_text(description)

    def _request_audio_download_for_playback(self, message: Message) -> None:
        if local_media_path(message) is not None:
            self.conversation.audio_download_completed(message)
            return

        key = self._auto_media_download_key(message)
        if key not in self.auto_downloading_media_keys:
            self.auto_downloading_media_keys.add(key)
            self._download_media(message, silent=True)
        self.status_bar.SetStatusText("Descargando audio para reproducir...")

    def _request_video_download_for_playback(self, message: Message) -> None:
        if local_media_path(message) is not None:
            return

        key = self._auto_media_download_key(message)
        if key not in self.auto_downloading_media_keys:
            self.auto_downloading_media_keys.add(key)
            self._download_media(message, silent=True)
        self.status_bar.SetStatusText("Descargando video para reproducir...")

    @staticmethod
    def _auto_media_download_key(message: Message) -> tuple[str, str]:
        stable_id = message.message_id or message.audio_url or message.media_url
        return message.chat_jid, stable_id

    def _copy_media_file(self, message: Message) -> bool:
        path = local_media_path(message)
        if path is None:
            self.status_bar.SetStatusText("Descarga el archivo antes de copiarlo")
            return False

        if not wx.TheClipboard.Open():
            self._announce_status("No se pudo abrir el portapapeles")
            return False

        try:
            data = wx.FileDataObject()
            data.AddFile(str(path))
            wx.TheClipboard.SetData(data)
            self.status_bar.SetStatusText(f"Archivo copiado: {path.name}")
        finally:
            wx.TheClipboard.Close()
        self.speaker.speak("Archivo copiado")
        return True

    def _describe_media_with_rayoai(self, message: Message) -> None:
        if local_media_path(message) is None:
            self._download_media(message, send_to_rayoai=True)
            return

        self._send_media_to_rayoai(message)

    def _send_media_to_rayoai(self, message: Message) -> None:
        path = local_media_path(message)
        account_jid = self.current_jid
        if path is None or not account_jid:
            self.status_bar.SetStatusText("Descarga el archivo antes de enviarlo a RayoAI")
            return

        self.status_bar.SetStatusText("Enviando a RayoAI para describir...")

        if message.media_kind == "video":
            def worker() -> None:
                sent = rayoai.send_open_path(path)
                wx.CallAfter(self._finish_send_video_to_rayoai, sent)

            threading.Thread(target=worker, daemon=True).start()
            return

        def worker() -> None:
            description = rayoai.request_description(path)
            wx.CallAfter(
                self._finish_send_media_to_rayoai,
                message,
                description,
                account_jid,
            )

        threading.Thread(target=worker, daemon=True).start()

    def _finish_send_video_to_rayoai(self, sent: bool) -> None:
        if sent:
            self.status_bar.SetStatusText("Video enviado a RayoAI para describir")
            return

        self.status_bar.SetStatusText(
            "No se pudo enviar a RayoAI. Verifica que esté abierto y actualizado."
        )

    def _finish_send_media_to_rayoai(
        self,
        message: Message,
        description: str | None,
        account_jid: str,
    ) -> None:
        if description:
            message.media_alt_text = description
            self._persist_message_media_path(message, account_jid=account_jid)
            if self.current_jid == account_jid:
                self.conversation.refresh_message(message)
            self.status_bar.SetStatusText("Descripción guardada desde RayoAI")
            return

        self.status_bar.SetStatusText(
            "RayoAI no devolvió una descripción. Verifica que esté abierto y actualizado."
        )

    def _open_media_path(self, path: object) -> None:
        try:
            os.startfile(path)
        except OSError as exc:
            msg = f"No se pudo abrir el archivo: {exc}"
            self.status_bar.SetStatusText(msg)
            self.speaker.speak(msg)

    def _toggle_starred_message(self, message: Message) -> None:
        message.starred = not message.starred
        self.conversation.refresh_message(message)
        if self.current_jid:
            self._queue_storage_write(
                self.message_store.update_message_starred,
                self.current_jid,
                replace(message),
            )

    def _go_to_quoted_message(self, message: Message) -> None:
        target = self._quoted_message_navigation_target(message)
        if target is not None:
            target_chat, target_message = target
            current_chat = self.conversation.current_chat
            if current_chat is not None and current_chat.jid == target_chat.jid:
                self.conversation.focus_message(target_message)
            else:
                self._open_chat(target_chat, target_message=target_message)
            self.status_bar.SetStatusText("Mensaje citado")
            return

        source_chat_jid = self._quoted_group_chat_jid(message.reply_to_jid)
        source_chat = self._chat_by_jid(source_chat_jid) if source_chat_jid else None
        if source_chat is not None and message.reply_to_id:
            self.status_bar.SetStatusText("Cargando el mensaje citado del grupo...")
            self._load_quoted_group_message_async(source_chat, message.reply_to_id)
            return

        self.status_bar.SetStatusText("El mensaje citado ya no está disponible localmente")

    def _can_go_to_quoted_message(self, message: Message) -> bool:
        if self._quoted_message_navigation_target(message) is not None:
            return True
        source_chat_jid = self._quoted_group_chat_jid(message.reply_to_jid)
        return bool(source_chat_jid and message.reply_to_id and self._chat_by_jid(source_chat_jid))

    def _load_quoted_group_message_async(self, chat: Chat, message_id: str) -> None:
        account_jid = self.current_jid
        if not account_jid:
            self.status_bar.SetStatusText("No hay una cuenta activa para cargar el mensaje citado")
            return

        def worker() -> None:
            try:
                message = self.message_store.load_message_by_id(
                    account_jid,
                    chat.jid,
                    message_id,
                )
            except Exception:
                wx.CallAfter(
                    self.status_bar.SetStatusText,
                    "No se pudo cargar el mensaje citado del grupo",
                )
                return
            wx.CallAfter(self._finish_loading_quoted_group_message, chat, message)

        executor = getattr(self, "storage_executor", None)
        if executor is None:
            threading.Thread(target=worker, daemon=True).start()
            return
        try:
            executor.submit(worker)
        except RuntimeError:
            self.status_bar.SetStatusText("La aplicación se está cerrando")

    def _finish_loading_quoted_group_message(
        self,
        chat: Chat,
        message: Message | None,
    ) -> None:
        if message is None:
            self.status_bar.SetStatusText("El mensaje citado ya no está disponible localmente")
            return
        self._open_chat(chat, target_message=message)
        self.status_bar.SetStatusText("Mensaje citado")

    def _quoted_message_navigation_target(
        self,
        message: Message,
    ) -> tuple[Chat, Message] | None:
        source_chat_jid = self._quoted_group_chat_jid(message.reply_to_jid)
        if source_chat_jid:
            source_chat = self._chat_by_jid(source_chat_jid)
            if source_chat is None:
                return None
            target = self._message_by_id(source_chat_jid, message.reply_to_id)
            if target is None:
                return None
            return source_chat, target

        current_chat = self.conversation.current_chat
        if current_chat is None:
            return None
        target = self.conversation.find_message_by_id(message.reply_to_id)
        return (current_chat, target) if target is not None else None

    @staticmethod
    def _quoted_group_chat_jid(reply_to_jid: str) -> str:
        bare_jid = reply_to_jid.strip().split("/", 1)[0]
        return bare_jid if bare_jid.startswith("#") and "@" in bare_jid else ""

    def _react_to_message(self, message: Message, reaction: str) -> None:
        if not self._require_whatsapp_connection():
            return

        chat = self.conversation.current_chat
        if not chat:
            return

        target_id = message.displayed_marker_id if chat.is_group else message.message_id
        if not target_id:
            self.status_bar.SetStatusText("No se puede reaccionar: el mensaje no tiene ID XMPP")
            return

        sender_id = self.current_jid or "__me__"
        states = list(message.reaction_states)
        if not states and message.reactions:
            states.append(ReactionState(sender_id=sender_id, reactions=message.reactions))
        states = [state for state in states if state.sender_id != sender_id]
        states.append(ReactionState(sender_id=sender_id, reactions=(reaction,)))
        message.reaction_states = tuple(states)
        message.reactions = flattened_reactions(message.reaction_states)
        self.conversation.refresh_message(message)
        self._persist_messages([message])
        self.xmpp.send_reaction(
            chat.jid,
            target_id,
            reaction,
            is_group=chat.is_group,
        )

    def _choose_more_reaction(self, message: Message) -> None:
        dialog = EmojiReactionDialog(self)
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return
            reaction = dialog.selected_reaction()
        finally:
            dialog.Destroy()
            wx.CallAfter(self.conversation.messages.SetFocus)
        if reaction:
            self._react_to_message(message, reaction)

    def _on_xmpp_event(self, event: WxXmppEvent) -> None:
        if event.event is not None:
            self._handle_xmpp_event(event.event)
        else:
            self._drain_xmpp_events()

    def _drain_xmpp_events(self) -> None:
        if self._closing:
            return
        previous_batch = self._processing_xmpp_batch
        self._processing_xmpp_batch = True
        self.chat_list.begin_update_batch()
        try:
            self._xmpp_event_pump.drain()
        finally:
            # A backlog (e.g. the history sent after linking) spans many short
            # turns. Repainting the native list on each of them saturates the
            # UI and the GPU, so turns within the interval share one repaint.
            wait_ms = self._chat_list_repaint_wait_ms()
            try:
                if not wait_ms:
                    self._flush_chat_list_refresh()
            finally:
                try:
                    self.chat_list.end_update_batch(refresh=not wait_ms)
                finally:
                    self._processing_xmpp_batch = previous_batch
                    if wait_ms:
                        self._schedule_chat_list_repaint(wait_ms)
                    else:
                        self._chat_list_repainted_at = time.monotonic()

    def _chat_list_repaint_wait_ms(self) -> int:
        """Return how long the list must still wait, or 0 if it can repaint now."""
        elapsed_ms = (time.monotonic() - self._chat_list_repainted_at) * 1000
        if elapsed_ms >= CHAT_LIST_REPAINT_INTERVAL_MS:
            return 0
        return math.ceil(CHAT_LIST_REPAINT_INTERVAL_MS - elapsed_ms)

    def _schedule_chat_list_repaint(self, wait_ms: int) -> None:
        if self._chat_list_repaint_scheduled:
            return
        self._chat_list_repaint_scheduled = True
        wx.CallLater(wait_ms, self._repaint_deferred_chat_list)

    def _repaint_deferred_chat_list(self) -> None:
        self._chat_list_repaint_scheduled = False
        if self._closing:
            return
        self._chat_list_repainted_at = time.monotonic()
        self._flush_chat_list_refresh()
        if self.chat_list.IsShown() and not self.chat_list.is_searching:
            self.chat_list.refresh_visible_if_stale(preserve_focused_order=True)

    def _request_chat_list_refresh(self) -> None:
        self._chat_list_refresh_pending = True
        if not getattr(self, "_processing_xmpp_batch", False):
            MainWindow._flush_chat_list_refresh(self)

    def _flush_chat_list_refresh(self) -> None:
        if not getattr(self, "_chat_list_refresh_pending", False):
            return
        self._chat_list_refresh_pending = False
        self._refresh_chat_order(preserve_focused_order=True)
        if self.chat_list.IsShown() and not self.chat_list.is_searching:
            selected = self.chat_list.selected_chat()
            self.chat_list.force_refresh_visible(
                selected.jid if selected else "", preserve_focused_order=True,
            )
        self._select_first_chat_if_needed()

    def _on_close(self, event: wx.CloseEvent) -> None:
        if getattr(self, "bridge_update_installing", False) and event.CanVeto():
            message = (
                "La operación del puente local todavía está en curso. "
                "Espera a que termine antes de cerrar WhatsApp CAN."
            )
            self.status_bar.SetStatusText(message)
            self.speaker.speak(message)
            wx.MessageBox(
                message,
                "Actualización del puente local",
                wx.OK | wx.ICON_WARNING,
                self,
            )
            event.Veto()
            return
        self._closing = True
        pump = getattr(self, "_xmpp_event_pump", None)
        if pump is not None:
            pump.close()
        self._close_voice()
        self._shutdown_voice_devices()
        self.manual_history_load = None
        self._close_atajos_api()
        self._close_scheduled_messages()
        self._stop_bridge_update_feedback()
        update_check_timer = getattr(self, "update_check_timer", None)
        if update_check_timer is not None:
            update_check_timer.Stop()
        system_tray = getattr(self, "system_tray", None)
        if system_tray is not None:
            system_tray.Destroy()
            self.system_tray = None
        self.windows_notification_service.close_all()
        self.conversation.close_audio()
        self.audio_recorder.cancel()
        self.xmpp.disconnect()
        local_bridge = getattr(self, "local_bridge", None)
        if local_bridge is not None:
            local_bridge.close()
        storage_executor = getattr(self, "storage_executor", None)
        if storage_executor is not None:
            storage_executor.shutdown(wait=False, cancel_futures=False)
        audio_metadata_executor = getattr(self, "audio_metadata_executor", None)
        if audio_metadata_executor is not None:
            audio_metadata_executor.shutdown(wait=False, cancel_futures=True)
        local_bridge_executor = getattr(self, "local_bridge_executor", None)
        if local_bridge_executor is not None:
            local_bridge_executor.shutdown(wait=False, cancel_futures=True)
        event.Skip()

    def _post_xmpp_event(self, event: XmppEvent) -> None:
        if getattr(self, "_closing", False):
            return
        if isinstance(event, BATCHED_XMPP_EVENTS):
            self._xmpp_event_pump.submit(event)
        else:
            # Connection/voice/linking controls must also work in nested modal
            # loops (e.g. authentication closes the pairing-code dialog).
            wx.PostEvent(self, WxXmppEvent(event))

    def _handle_xmpp_event(self, event: XmppEvent) -> None:
        if VoiceIntegrationMixin._handle_voice_event(self, event):
            return
        if getattr(self, "_storage_reset_in_progress", False):
            return
        match event:
            case XmppConnected():
                self.login_panel.set_connecting(False)
                self.connection_header.set_account(self.current_jid)
                self.connection_header.set_status("Verificando conexión con WhatsApp")
                if not self.workspace_panel.IsShown():
                    if getattr(self, "development_mode", False):
                        self._set_connected_ui(True)
                    else:
                        self._set_startup_wait_ui()
                        self.startup_message.SetValue(
                            "Conexión XMPP lista.\n"
                            "Verificando el estado de vinculación de WhatsApp..."
                        )
                        self.startup_message.SetFocus()
                self._set_whatsapp_remote_actions_enabled(self.whatsapp_verified)
                if self.whatsapp_verified:
                    self._apply_pending_roster_if_ready()
                elif not getattr(self, "development_mode", False):
                    message = "Verificando confirmación de conexión con WhatsApp..."
                    self._show_chat_placeholder(message)
                    self.status_bar.SetStatusText(message)
            case XmppDisconnected(reason=reason, generation=generation):
                if generation and generation < self.whatsapp_link_generation:
                    return
                # Use the producer's boundary, not the time a delayed UI turn
                # processes it (which may be after the next session started).
                self.whatsapp_link_generation = max(
                    getattr(self, "whatsapp_link_generation", 0), generation
                ) + 1
                self.whatsapp_link_protocol = False
                self.whatsapp_link_recovering = False
                self.whatsapp_link_state_key = None
                self.whatsapp_pairing_bootstrap_generation = (
                    getattr(self, "whatsapp_pairing_bootstrap_generation", 0) + 1
                )
                self.whatsapp_qr_context = None
                self.whatsapp_qr_request_in_flight = False
                self.whatsapp_qr_restart_after_cancel = False
                self.whatsapp_link_session = None
                self._close_whatsapp_qr_dialog()
                load = getattr(self, "manual_history_load", None)
                if load is not None:
                    self.history_loading_chats.discard(load.chat_jid)
                    self._stop_manual_history_load(load, "Conexión interrumpida")
                self.whatsapp_verified = False
                self.whatsapp_link_status = "unknown"
                self.whatsapp_pair_phone_pending = ""
                self.pending_roster_chats = None
                self._set_whatsapp_remote_actions_enabled(False)
                # Once chats are on screen, a reconnect must not wipe the list or
                # close the open conversation: sending is already disabled above.
                if (not getattr(self, "development_mode", False)
                        and not getattr(self, "roster_presented", False)):
                    self._show_chat_placeholder("Conexión interrumpida. Esperando reconexión...")
                self.login_panel.set_connecting(False)
                if reason:
                    self.connection_header.set_status(reason)
                    self.status_bar.SetStatusText(reason)
                else:
                    self.connection_header.set_status("Desconectado (Reconectando...)")
                    self.status_bar.SetStatusText("Desconectado")
            case ChatReadFailed(chat_jid=chat_jid):
                # Keep local read state, but allow the remote marker to be retried
                # on the next read. Never remove an optimistic outgoing message.
                self.displayed_marker_ids_by_chat.pop(chat_jid, None)
            case XmppError(message=message):
                load = getattr(self, "manual_history_load", None)
                if (
                    load is not None
                    and load.source == "remote"
                    and message.startswith(f"No se pudo cargar el historial de {load.chat_jid}:")
                ):
                    self.history_loading_chats.discard(load.chat_jid)
                    self._advance_manual_history_load(
                        load, error="No se pudo cargar el historial remoto"
                    )
                self.login_panel.set_connecting(False)
                if self.startup_panel.IsShown():
                    self._set_connected_ui(False)
                if (
                    self.whatsapp_pair_phone_pending
                    and "no se pudo iniciar la revinculacion por qr" in message.casefold()
                ):
                    self._mark_whatsapp_phone_pairing_error()
                elif self.whatsapp_qr_request_in_flight and "vincul" in message.casefold():
                    self._mark_whatsapp_qr_error(message)
                if getattr(self, "development_mode", False) and self.workspace_panel.IsShown():
                    self.connection_header.set_status("Modo de desarrollo sin conexión")
                    self.status_bar.SetStatusText(f"Modo de desarrollo: {message}")
                    return
                self.status_bar.SetStatusText(message)
                wx.MessageBox(message, "XMPP")
            case WhatsAppLinkState():
                self._handle_whatsapp_link_state(event)
            case WhatsAppBridgeStatus(status=status, component_jid=component_jid, detail=detail):
                if getattr(self, "whatsapp_link_protocol", False):
                    return
                self._handle_whatsapp_bridge_status(status, component_jid, detail)
            case WhatsAppLinkCancelResult(
                component_jid=component_jid,
                confirmed=confirmed,
                nothing_to_cancel=nothing_to_cancel,
            ):
                self._handle_whatsapp_link_cancel_result(
                    component_jid, confirmed, nothing_to_cancel,
                )
            case WhatsAppPairingCodeReceived(component_jid=component_jid, code=code):
                self._handle_whatsapp_pairing_code(component_jid, code)
            case WhatsAppLinkSessionStarted(
                component_jid=component_jid,
                command_node=command_node,
                session_id=session_id,
                mode=mode,
            ):
                self._handle_whatsapp_link_session_started(
                    component_jid,
                    command_node,
                    session_id,
                    mode,
                )
            case WhatsAppLinkSessionEnded(
                component_jid=component_jid,
                command_node=command_node,
                session_id=session_id,
                canceled=canceled,
                detail=detail,
            ):
                self._handle_whatsapp_link_session_ended(
                    component_jid,
                    command_node,
                    session_id,
                    canceled,
                    detail,
                )
            case WhatsAppQrImageReceived(
                component_jid=component_jid,
                image_url=image_url,
                mime=mime,
                filename=filename,
            ):
                self._handle_whatsapp_qr_image(component_jid, image_url, mime, filename)
            case WhatsAppQrImageDataReceived(
                component_jid=component_jid,
                image_data=image_data,
                mime=mime,
                filename=filename,
            ):
                self._handle_whatsapp_qr_image_data(component_jid, image_data, mime, filename)
            case RosterLoaded(chats=chats):
                self.pending_roster_chats = chats
                self.roster_jids = {chat.jid for chat in chats}
                self._update_chat_names(chats)
                if self.whatsapp_verified:
                    self._apply_roster_chats(chats)
                elif not getattr(self, "development_mode", False):
                    message = "Verificando confirmación de conexión con WhatsApp..."
                    self._show_chat_placeholder(message)
                    self.status_bar.SetStatusText(message)
            case ChatsDiscovered(chats=chats):
                if not self.whatsapp_verified:
                    # Discovery is not repeated: keep it until WhatsApp is verified.
                    pending = getattr(self, "pending_discovered_chats", None)
                    if pending is None:
                        pending = self.pending_discovered_chats = {}
                    for chat in chats:
                        pending[chat.jid] = chat
                    return
                self._upsert_discovered_chats(chats)
                self._preload_recent_histories()
            case RosterChanged(chats=chats):
                self._handle_roster_changed(chats)
            case WhatsAppUnreadSummary():
                self._handle_whatsapp_unread_summary(event)
            case WhatsAppSyncReady():
                pass  # Announced from the link state; the service completes the sync.
            case GroupParticipantUpdated(participant=participant):
                self._remember_group_participant(participant)
            case GroupParticipantsLoaded(group_jid=group_jid, participants=participants):
                self._replace_group_participants(group_jid, participants)
            case MessageReactionReceived(update=update):
                self._handle_reaction_update(update)
            case MessageReceived(message=message, notify=notify):
                if message.outgoing and is_local_bridge_command(message.body):
                    return
                if self._is_locally_deleted_message(message):
                    return
                if self._cleared_chat_blocks_timestamp(
                    message.chat_jid,
                    self._message_timestamp(message),
                ):
                    return
                if message.poll_update is not None:
                    self._handle_poll_update(message)
                    return
                completed_upload = bool(
                    message.outgoing and message.media_url and any(
                        item.upload_id and item.message_id == message.message_id
                        for item in self.messages_by_chat.get(message.chat_jid, [])
                    )
                )
                message, added_message, hydrated_replies = self._store_message(message)
                if not message.outgoing:
                    self._set_chat_state(message.chat_jid, "")
                suppress_notification = self.loading_initial_chat_activity or not notify
                if not self.whatsapp_verified:
                    return
                if self.loading_initial_chat_activity:
                    pending_activity = self.pending_chat_activity.get(message.chat_jid)
                    self.pending_chat_activity[message.chat_jid] = ChatActivityLoaded(
                        chat_jid=message.chat_jid,
                        sent_at=message.sent_at,
                        preview=self._chat_preview_for_message(message),
                        unread_count=(
                            pending_activity.unread_count if pending_activity is not None else None
                        ),
                        is_group=message.chat_is_group,
                    )

                self._ensure_chat_for_message(message)
                self._observe_atajos_message(
                    message, live=not suppress_notification,
                    added=added_message or completed_upload,
                )
                current_chat_is_open = (
                    self.conversation.IsShown()
                    and self.conversation.current_chat
                    and self.conversation.current_chat.jid == message.chat_jid
                )
                self._update_chat_from_message(
                    message,
                    mark_unread=notify and not message.outgoing and not current_chat_is_open,
                )
                MainWindow._request_chat_list_refresh(self)
                if current_chat_is_open:
                    if added_message:
                        self.conversation.insert_message_sorted(message)
                    else:
                        self.conversation.refresh_message(message)
                    for hydrated_reply in hydrated_replies:
                        if hydrated_reply is not message:
                            self.conversation.refresh_message(hydrated_reply)
                    if notify and not message.outgoing:
                        self._mark_current_chat_displayed(message.chat_jid)
                self._auto_download_media_message(message)
                if (added_message or completed_upload) and not suppress_notification:
                    windows_notification_shown = self._show_windows_notification(
                        message,
                        current_chat_is_open=current_chat_is_open,
                    )
                    if (
                        not windows_notification_shown
                        or self.windows_notification_nvda_announcements_enabled
                    ):
                        self._speak_incoming_message(message)
                    self._play_incoming_message_sound(
                        message,
                        current_chat_is_open,
                        windows_notification_shown=windows_notification_shown,
                    )
            case MessageHistoryLoaded(
                chat_jid=chat_jid,
                messages=messages,
                older=older,
                complete=complete,
                background=background,
            ):
                if not self.whatsapp_verified:
                    return
                messages = [
                    message
                    for message in messages
                    if not (
                        message.outgoing and is_local_bridge_command(message.body)
                    ) and not self._is_locally_deleted_message(message)
                ]
                messages = self._messages_after_chat_clear(chat_jid, messages)
                for message in messages:
                    if message.retracted or message.edited:
                        self._observe_atajos_message(message, live=False, added=False)
                self._handle_message_history_loaded(chat_jid, messages, older, complete, background)
            case WhatsAppPhoneResolved():
                self._handle_whatsapp_phone_resolved(event)
            case TranscriptionSettingsLoaded():
                self._handle_transcription_settings_loaded(event)
            case VoiceTranscriptionFinished():
                self._handle_voice_transcription_finished(event)
            case GroupMessageInfoLoaded():
                self._handle_group_message_info_loaded(event)
            case MessageDeliveryUpdated(
                chat_jid=chat_jid,
                message_id=message_id,
                delivery_state=delivery_state,
                detail=detail,
            ):
                api = getattr(self, "_scheduled_service", None) or getattr(
                    self, "_atajos_api", None
                )
                if api is not None:
                    api.delivery(message_id, delivery_state)
                self._handle_message_delivery_updated(
                    chat_jid,
                    message_id,
                    delivery_state,
                    detail,
                )
            case FileBatchCompleted(
                chat_jid=chat_jid,
                total=total,
                succeeded=succeeded,
                failed=failed,
                detail=detail,
            ):
                self._handle_file_batch_completed(chat_jid, total, succeeded, failed, detail)
            case FileTransferUpdated():
                self._handle_file_transfer_updated(event)
            case ChatDisplayedSynced(chat_jid=chat_jid, message_id=message_id):
                self._handle_synced_chat_displayed(chat_jid, message_id)
            case ContactPresenceUpdated(chat_jid=chat_jid):
                self.contact_presence_by_chat[chat_jid] = event
                self._refresh_current_chat_status_title()
            case ContactAvatarReceived(
                chat_jid=chat_jid,
                data=data,
                mime=mime,
                avatar_id=avatar_id,
            ):
                self._handle_contact_avatar_received(chat_jid, data, mime, avatar_id)
            case ContactAvatarUnavailable(chat_jid=chat_jid, detail=detail):
                self._handle_contact_avatar_unavailable(chat_jid, detail)
            case ChatStateUpdated(chat_jid=chat_jid, state=state, media=media):
                self._set_chat_state(chat_jid, state, media)
            case ChatActivityLoaded(
                chat_jid=chat_jid,
                sent_at=sent_at,
                preview=preview,
                unread_count=unread_count,
                is_group=is_group,
            ):
                if not self.whatsapp_verified:
                    return
                if self._cleared_chat_blocks_timestamp(
                    chat_jid,
                    self._datetime_timestamp(sent_at),
                ):
                    return
                if sent_at or preview or unread_count is not None:
                    if self.loading_initial_chat_activity:
                        self.pending_chat_activity[chat_jid] = event
                        if sent_at:
                            self._update_chat_activity(chat_jid, sent_at.timestamp())

                    if sent_at:
                        self._update_chat_activity(chat_jid, sent_at.timestamp())
                    added = not self.chat_list.has_chat(chat_jid)
                    self._update_chat_summary(
                        chat_jid,
                        preview=preview,
                        sent_at=sent_at,
                        unread_count=unread_count,
                        is_group=is_group,
                    )
                    self._apply_synced_chat_displayed(chat_jid)
                    self._refresh_chat_order()
                    if added:
                        self.loaded_chat_summaries += 1
                    self._select_first_chat_if_needed()
                    self._preload_recent_histories()
                    self.status_bar.SetStatusText(
                        f"{self.loaded_chat_summaries} chats con mensajes cargados"
                    )
            case ChatActivityLoadFinished(loaded_count=loaded_count):
                if not self.whatsapp_verified:
                    return
                if self.loading_initial_chat_activity:
                    self._finish_initial_chat_loading(loaded_count)
                    return

                self.loaded_chat_summaries = max(self.loaded_chat_summaries, loaded_count)
                self._preload_recent_histories()
                self.status_bar.SetStatusText(
                    f"{self.loaded_chat_summaries} chats con mensajes cargados"
                )

    def _handle_message_history_loaded(
        self,
        chat_jid: str,
        messages: list[Message],
        older: bool,
        complete: bool,
        background: bool = False,
    ) -> None:
        previous_count = len(self.messages_by_chat.get(chat_jid, []))
        manual_load = getattr(self, "manual_history_load", None)
        if not (
            manual_load is not None
            and manual_load.chat_jid == chat_jid
            and manual_load.account_jid == self.current_jid
            and manual_load.source == "remote"
            and not background
        ):
            manual_load = None
        if manual_load is not None:
            # Filtered MAM and its fallback can return two overlapping windows.
            # Keep the requested bound; the next page retrieves the older tail.
            messages = messages[-manual_load.page_size:]
        if background:
            self.background_history_loading_chat = ""
            self.background_history_queued_chats.discard(chat_jid)
        else:
            self.history_loading_chats.discard(chat_jid)
        empty_preview_chat = not messages and self._chat_has_preview(chat_jid)
        if empty_preview_chat:
            self.history_loaded_chats.discard(chat_jid)
            self.history_exhausted_chats.discard(chat_jid)
            self.preloaded_history_chats.discard(chat_jid)
        elif not background:
            self.history_loaded_chats.add(chat_jid)
        if complete and not empty_preview_chat:
            self.history_exhausted_chats.add(chat_jid)

        is_visible_chat = bool(
            self.conversation.IsShown()
            and self.conversation.current_chat
            and self.conversation.current_chat.jid == chat_jid
        )
        if (not background or is_visible_chat) and not (manual_load and manual_load.bulk):
            self._normalize_audio_metadata_for_messages(messages)
        merged_updates = self._merge_messages(chat_jid, messages)
        self._flush_pending_reaction_updates(chat_jid)
        regular_messages = [message for message in messages if message.poll_update is None]
        corrections = {message.replaces_id for message in regular_messages if message.replaces_id}
        corrected_messages = [
            message
            for message in self.messages_by_chat.get(chat_jid, [])
            if message.message_id in corrections
        ]
        self._persist_messages(
            [message for message in regular_messages if not message.replaces_id]
            + corrected_messages
            + merged_updates
        )
        activity_messages = [
            message for message in regular_messages if not message.replaces_id
        ]
        activity_messages.extend(corrected_messages)
        if activity_messages:
            self._update_chat_activity_from_messages(chat_jid, activity_messages)
            self._update_chat_preview_from_messages(chat_jid, activity_messages)
            if (not background or is_visible_chat) and not (manual_load and manual_load.bulk):
                self._auto_download_media_messages(activity_messages)
        # A synced read marker may arrive before the corresponding history page.
        # Reapply it after merging messages so the marker can now be resolved.
        self._apply_synced_chat_displayed(chat_jid)
        self._refresh_chat_order()
        if not background and is_visible_chat:
            self._load_conversation(
                self.conversation.current_chat,
                unread_count=self.conversation.unread_marker_count(),
                **({"incremental_history": True} if manual_load is not None else {}),
            )
            if manual_load is not None:
                self._refresh_history_message_rows(messages, merged_updates + corrected_messages)
            self._refresh_load_older_button(chat_jid)
            self._mark_current_chat_displayed(chat_jid)

        if background:
            self._finish_mark_all_read_chat(chat_jid)
            if messages and not complete:
                self._enqueue_background_history_sync([chat_jid])
            wx.CallLater(BACKGROUND_SYNC_DELAY_MS, self._pump_background_history_sync)
            return

        if manual_load is not None:
            self._advance_manual_history_load(
                manual_load,
                loaded=max(0, len(self.messages_by_chat.get(chat_jid, [])) - previous_count),
                complete=complete,
            )
            return
        if older:
            loaded_count = len(messages)
            self.status_bar.SetStatusText(f"{loaded_count} mensajes anteriores cargados")
            if hasattr(self, "speaker") and hasattr(self.speaker, "speak"):
                self.speaker.speak(f"{loaded_count} mensajes anteriores cargados")
        elif chat_jid in self.preloaded_history_chats:
            self.status_bar.SetStatusText("Historial reciente precargado")
        else:
            self.status_bar.SetStatusText(f"{len(messages)} mensajes cargados")

    def _refresh_history_message_rows(
        self, messages: list[Message], updates: list[Message]
    ) -> None:
        chat = self.conversation.current_chat
        if chat is None:
            return
        # Merge may retain the original object while enriching its metadata.
        keys = {self._message_merge_key(message) for message in messages + updates}
        for message in self.messages_by_chat.get(chat.jid, []):
            if self._message_merge_key(message) in keys:
                self.conversation.refresh_message(message)

    def _merge_messages(self, chat_jid: str, messages: list[Message]) -> list[Message]:
        message_by_id = getattr(self, "_message_by_id", None)
        discard_media = getattr(self, "_discard_retracted_message_media", None)
        if callable(message_by_id) and callable(discard_media):
            for incoming in messages:
                if not incoming.retracted:
                    continue
                target = message_by_id(chat_jid, incoming.message_id)
                if target is not None and target is not incoming:
                    discard_media(target)
                discard_media(incoming)

        existing = self.messages_by_chat.get(chat_jid, [])
        if (
            isinstance(existing, _MergedMessages)
            and existing.appendable
            and len(messages) == 1
        ):
            incoming = messages[0]
            key = self._message_merge_key(incoming)
            content_key = self._message_content_key(incoming)
            if (
                not incoming.replaces_id
                and not incoming.retracted
                and incoming.poll_update is None
                and incoming.call is None
                and not incoming.upload_id
                and (not existing or self._message_timestamp(incoming)
                     >= self._message_timestamp(existing[-1]))
                and all(self._message_merge_key(item) != key for item in existing)
                and self._matching_group_self_echo_index(incoming, existing) is None
                and self._matching_content_message_index(
                    incoming,
                    {content_key: [i for i, item in enumerate(existing)
                                   if self._message_content_key(item) == content_key]},
                    existing,
                ) is None
            ):
                # Existing rows are already canonical. Re-running their pairwise
                # deduplication on every live stanza makes a backlog quadratic.
                existing.append(incoming)
                known_state = getattr(self, "delivery_states_by_message", {}).get(
                    (chat_jid, incoming.message_id)
                )
                if known_state:
                    incoming.delivery_state = MainWindow._merge_delivery_state(
                        incoming.delivery_state, known_state,
                    )
                hydrated = MainWindow._hydrate_reply_quotes(existing)
                refresh_preview = getattr(self, "_refresh_file_transfer_preview", None)
                if callable(refresh_preview):
                    refresh_preview(chat_jid)
                return hydrated

        merged = existing + messages
        indexes_by_key: dict[tuple[object, ...], int] = {}
        indexes_by_content: dict[tuple[object, ...], list[int]] = {}
        unique_messages = _MergedMessages()
        updated_polls: list[Message] = []
        for message in sorted(merged, key=self._message_timestamp):
            if message.poll_update is not None:
                updated = MainWindow._apply_poll_update_to_messages(
                    unique_messages,
                    message.poll_update,
                )
                if updated is not None and all(
                    existing is not updated for existing in updated_polls
                ):
                    updated_polls.append(updated)
                continue
            if MainWindow._apply_message_correction(unique_messages, message):
                continue
            key = self._message_merge_key(message)
            existing_index = self._matching_group_self_echo_index(message, unique_messages)
            if existing_index is None:
                existing_index = indexes_by_key.get(key)
            if existing_index is None:
                existing_index = self._matching_content_message_index(
                    message,
                    indexes_by_content,
                    unique_messages,
                    chronological=True,
                )
            if existing_index is not None:
                self._merge_message_metadata(unique_messages[existing_index], message)
                indexes_by_key[key] = existing_index
                continue

            indexes_by_key[key] = len(unique_messages)
            content_key = self._message_content_key(message)
            indexes_by_content.setdefault(content_key, []).append(len(unique_messages))
            unique_messages.append(message)

        delivery_states = getattr(self, "delivery_states_by_message", {})
        for message in unique_messages:
            known_state = delivery_states.get((chat_jid, message.message_id))
            if known_state:
                message.delivery_state = MainWindow._merge_delivery_state(
                    message.delivery_state,
                    known_state,
                )

        hydrated_replies = MainWindow._hydrate_reply_quotes(unique_messages)
        unique_messages.appendable = (
            all(not item.upload_id and item.call is None for item in unique_messages)
            and all(self._message_timestamp(first) <= self._message_timestamp(second)
                    for first, second in zip(unique_messages, unique_messages[1:], strict=False))
        )
        self.messages_by_chat[chat_jid] = unique_messages
        refresh_preview = getattr(self, "_refresh_file_transfer_preview", None)
        if callable(refresh_preview):
            refresh_preview(chat_jid)
        return hydrated_replies + updated_polls

    @staticmethod
    def _apply_poll_update_to_messages(
        messages: list[Message],
        update: PollUpdate,
    ) -> Message | None:
        target = next(
            (
                message
                for message in reversed(messages)
                if message.poll is not None and message.poll.poll_id == update.poll_id
            ),
            None,
        )
        if target is None or target.poll is None:
            return None

        target.poll = apply_poll_update(target.poll, update)
        target.body = poll_display_text(target.poll)
        return target

    @staticmethod
    def _hydrate_reply_quotes(messages: list[Message]) -> list[Message]:
        messages_by_remote_id: dict[str, Message] = {}
        for message in messages:
            for remote_id in (message.message_id, message.displayed_marker_id):
                if remote_id:
                    messages_by_remote_id.setdefault(remote_id, message)

        hydrated: list[Message] = []
        for message in messages:
            if message.reply_quote or not message.reply_to_id:
                continue

            referenced = messages_by_remote_id.get(message.reply_to_id)
            if referenced is None or referenced.retracted:
                continue

            # A captionless photo body is the technical "Foto: <hash>.jpg" label;
            # quote a readable reference instead of the generated file name.
            quote = humanize_reply_quote(referenced.body.strip())
            if not quote and has_media(referenced):
                quote = media_description(referenced).strip()
            if not quote:
                continue

            message.reply_quote = quote
            hydrated.append(message)

        return hydrated

    @staticmethod
    def _merge_delivery_state(current: str, incoming: str) -> str:
        if not incoming or current == incoming:
            return current or incoming
        if current == "failed":
            return current
        if incoming == "failed":
            return incoming

        rank = {
            "pending": 0,
            "sent": 1,
            "delivered": 2,
            "received": 2,
            "read": 3,
            "displayed": 3,
        }
        return incoming if rank.get(incoming, 0) >= rank.get(current, 0) else current

    @staticmethod
    def _apply_message_correction(messages: list[Message], correction: Message) -> bool:
        if not correction.replaces_id:
            return False

        for target in messages:
            if (
                target.message_id != correction.replaces_id
                or target.outgoing != correction.outgoing
            ):
                continue
            if target.retracted:
                return True

            target.body = correction.body
            if correction.reply_quote:
                target.reply_quote = correction.reply_quote
            target.reply_to_jid = correction.reply_to_jid or target.reply_to_jid
            target.reply_to_id = correction.reply_to_id or target.reply_to_id
            target.edited = True
            return True

        return False

    @classmethod
    def _matching_group_self_echo_index(
        cls,
        message: Message,
        candidates: list[Message],
    ) -> int | None:
        if not message.chat_is_group:
            return None

        message_timestamp = cls._message_timestamp(message)
        for index in range(len(candidates) - 1, -1, -1):
            candidate = candidates[index]
            candidate_age = message_timestamp - cls._message_timestamp(candidate)
            if candidate_age > GROUP_SELF_ECHO_WINDOW_SECONDS:
                break
            if cls._messages_are_group_self_echo(candidate, message):
                return index

        return None

    @classmethod
    def _messages_are_group_self_echo(cls, first: Message, second: Message) -> bool:
        outgoing, incoming = (first, second) if first.outgoing else (second, first)
        if not outgoing.outgoing or incoming.outgoing:
            return False
        if not outgoing.chat_is_group or not incoming.chat_is_group:
            return False
        if outgoing.chat_jid != incoming.chat_jid:
            return False
        if not incoming.message_id or not incoming.sender_jid.startswith(
            f"{incoming.chat_jid}/"
        ):
            return False
        if (
            outgoing.body != incoming.body
            or outgoing.audio_url != incoming.audio_url
            or outgoing.media_url != incoming.media_url
            or outgoing.media_kind != incoming.media_kind
            or outgoing.is_sticker != incoming.is_sticker
            or outgoing.is_forwarded != incoming.is_forwarded
        ):
            return False
        if not cls._messages_have_compatible_reply_quotes(outgoing, incoming):
            return False

        return (
            abs(cls._message_timestamp(outgoing) - cls._message_timestamp(incoming))
            <= GROUP_SELF_ECHO_WINDOW_SECONDS
        )

    @staticmethod
    def _message_merge_key(message: Message) -> tuple[object, ...]:
        if message.call is not None:
            # Signaling, accepted and authoritative phases represent one row.
            return "call", message.call.call_id
        if message.message_id:
            return "id", message.message_id

        return "payload", message.sent_at.isoformat(), *MainWindow._message_content_key(message)

    @staticmethod
    def _call_phase_preference(event: CallEvent) -> tuple[int, int, int, int]:
        source_rank = {
            "": 0,
            "signaling": 1,
            "message": 2,
            "history_sync": 3,
            "app_state": 4,
        }.get(event.source, 0)
        terminal_rank = int(
            event.state in {"missed", "rejected", "ended", "failed"}
            or event.outcome not in {"", "ongoing", "upcoming"}
        )
        return (
            event.sequence,
            source_rank,
            terminal_rank,
            int(event.duration_seconds is not None),
        )

    @staticmethod
    def _message_content_key(message: Message) -> tuple[object, ...]:
        return (
            "outgoing" if message.outgoing else message.sender_jid,
            message.body,
            message.outgoing,
            message.audio_url,
            message.media_url,
            message.media_kind,
            message.is_sticker,
            message.is_forwarded,
        )

    @classmethod
    def _matching_content_message_index(
        cls,
        message: Message,
        indexes_by_content: dict[tuple[object, ...], list[int]],
        unique_messages: list[Message],
        *,
        chronological: bool = False,
    ) -> int | None:
        candidates = indexes_by_content.get(cls._message_content_key(message), [])
        timestamp = cls._message_timestamp(message)
        if chronological:
            # Only the temporary lookup expires, never messages. This merge walks
            # sorted input; older candidates cannot match any subsequent item.
            # Upload/call metadata can move timestamps, so retain those entries.
            window = (
                OUTGOING_MESSAGE_DUPLICATE_WINDOW_SECONDS
                if message.outgoing else MESSAGE_DUPLICATE_WINDOW_SECONDS
            )
            candidates[:] = [
                index for index in candidates
                if unique_messages[index].upload_id
                or unique_messages[index].call is not None
                or timestamp - cls._message_timestamp(unique_messages[index]) <= window
            ]
        for index in candidates:
            candidate = unique_messages[index]
            if candidate.upload_id or message.upload_id:
                continue  # Pending files have identity, not a remote message body.
            if cls._messages_are_distinct_local_outgoing(candidate, message):
                continue
            if not message.message_id and not candidate.message_id:
                continue
            if not cls._messages_have_compatible_reply_quotes(candidate, message):
                continue
            duplicate_window = cls._message_duplicate_window_seconds(candidate, message)
            if (
                abs(cls._message_timestamp(candidate) - timestamp)
                <= duplicate_window
            ):
                return index

        return None

    @classmethod
    def _messages_are_distinct_local_outgoing(cls, first: Message, second: Message) -> bool:
        return (
            first.outgoing
            and second.outgoing
            and cls._message_has_local_pending_id(first)
            and cls._message_has_local_pending_id(second)
            and first.message_id != second.message_id
        )

    @staticmethod
    def _message_duplicate_window_seconds(first: Message, second: Message) -> int:
        if (
            first.outgoing
            and second.outgoing
            and (
                MainWindow._message_has_local_pending_id(first)
                or MainWindow._message_has_local_pending_id(second)
            )
        ):
            return OUTGOING_MESSAGE_DUPLICATE_WINDOW_SECONDS
        if first.message_id and second.message_id:
            return MESSAGE_DUPLICATE_WINDOW_SECONDS
        if first.outgoing and second.outgoing:
            return OUTGOING_MESSAGE_DUPLICATE_WINDOW_SECONDS

        return MESSAGE_DUPLICATE_WINDOW_SECONDS

    @staticmethod
    def _message_has_local_pending_id(message: Message) -> bool:
        return message.message_id.startswith("cliente-xmpp-")

    @staticmethod
    def _messages_have_compatible_reply_quotes(first: Message, second: Message) -> bool:
        return (
            not first.reply_quote
            or not second.reply_quote
            or first.reply_quote == second.reply_quote
        )

    @staticmethod
    def _merge_message_metadata(target: Message, incoming: Message) -> None:
        # History can supply the real author missing from the live MUC stanza.
        # Promote only the very same remote message, never a body/time match.
        if (incoming.outgoing and not target.outgoing
                and incoming.chat_jid == target.chat_jid
                and incoming.message_id and incoming.message_id == target.message_id):
            target.outgoing = True
            target.sender_jid = incoming.sender_jid
            target.sender_name = ""
        if target.call is not None and incoming.call is not None:
            if target.call.call_id == incoming.call.call_id:
                incoming_preference = MainWindow._call_phase_preference(incoming.call)
                target_preference = MainWindow._call_phase_preference(target.call)
                if incoming_preference >= target_preference:
                    target.call = replace(
                        incoming.call,
                        answered_at=incoming.call.answered_at or target.call.answered_at,
                        ended_at=incoming.call.ended_at or target.call.ended_at,
                        duration_seconds=(
                            incoming.call.duration_seconds
                            if incoming.call.duration_seconds is not None
                            else target.call.duration_seconds
                        ),
                    )
                    target.sent_at = incoming.sent_at
                    if incoming.body:
                        target.body = incoming.body
                    if incoming.sender_name:
                        target.sender_name = incoming.sender_name
                elif (
                    target.call.duration_seconds is None
                    and incoming.call.duration_seconds is not None
                ):
                    target.call = replace(
                        target.call,
                        duration_seconds=incoming.call.duration_seconds,
                    )
                return
        if incoming.retracted:
            target.retracted = True
            target.body = ""
            target.audio_url = ""
            target.media_url = ""
            target.media_kind = ""
            target.media_mime = ""
            target.media_filename = ""
            target.media_size = 0
            target.media_duration_seconds = 0
            target.media_local_path = ""
            target.media_alt_text = ""
            target.reply_quote = ""
            return
        if target.retracted:
            return
        if target.upload_id and incoming.media_url and incoming.message_id == target.message_id:
            target.upload_id = target.upload_state = target.upload_detail = ""
            target.upload_percent = 0
            target.body = incoming.body
            target.sent_at = incoming.sent_at
            target.media_filename = incoming.media_filename
            target.media_size = incoming.media_size
        if incoming.message_id and (
            not target.message_id or MainWindow._message_has_local_pending_id(target)
        ):
            target.message_id = incoming.message_id
        if incoming.displayed_marker_id and not target.displayed_marker_id:
            target.displayed_marker_id = incoming.displayed_marker_id
        incoming_state = incoming.delivery_state or ("sent" if incoming.outgoing else "")
        target.delivery_state = MainWindow._merge_delivery_state(
            target.delivery_state,
            incoming_state,
        )
        if incoming.sender_name and not target.sender_name:
            target.sender_name = incoming.sender_name
        if incoming.reply_quote and not target.reply_quote:
            target.body = incoming.body
            target.reply_quote = incoming.reply_quote
        if incoming.reply_to_jid and not target.reply_to_jid:
            target.reply_to_jid = incoming.reply_to_jid
        if incoming.reply_to_id and not target.reply_to_id:
            target.reply_to_id = incoming.reply_to_id
        if incoming.body and (
            not target.body
            or MainWindow._generated_file_label_hides_link_text(target, incoming)
        ):
            target.body = incoming.body
        if not target.audio_url and incoming.audio_url:
            target.audio_url = incoming.audio_url
        if not target.media_url and incoming.media_url:
            target.media_url = incoming.media_url
        if not target.media_kind and incoming.media_kind:
            target.media_kind = incoming.media_kind
        if not target.media_mime and incoming.media_mime:
            target.media_mime = incoming.media_mime
        if not target.media_filename and incoming.media_filename:
            target.media_filename = incoming.media_filename
        if target.media_size <= 0 and incoming.media_size > 0:
            target.media_size = incoming.media_size
        if target.media_duration_seconds <= 0 and incoming.media_duration_seconds > 0:
            target.media_duration_seconds = incoming.media_duration_seconds
        if target.poll is None and incoming.poll is not None:
            target.poll = incoming.poll
        if not target.media_local_path and incoming.media_local_path:
            target.media_local_path = incoming.media_local_path
        if not target.media_alt_text and incoming.media_alt_text:
            target.media_alt_text = incoming.media_alt_text
        target.is_sticker = target.is_sticker or incoming.is_sticker
        target.is_forwarded = target.is_forwarded or incoming.is_forwarded
        target.chat_is_group = target.chat_is_group or incoming.chat_is_group
        if target.call is None and incoming.call is not None:
            target.call = incoming.call

    @staticmethod
    def _generated_file_label_hides_link_text(target: Message, incoming: Message) -> bool:
        """Replace an old synthetic file label with the MAM text it hid."""
        if target.media_kind != "file" or not target.media_url:
            return False

        body = target.body.strip()
        expected = "Archivo"
        if target.media_filename:
            expected = f"{expected}: {target.media_filename}"

        return body == expected and target.media_url in incoming.body

    def _request_full_history(self, chat_jid: str) -> None:
        if not self.whatsapp_verified:
            return

        if chat_jid in self.history_loading_chats:
            return

        self.history_loading_chats.add(chat_jid)
        self.history_exhausted_chats.discard(chat_jid)
        self.preloaded_history_chats.discard(chat_jid)
        self._refresh_load_older_button(chat_jid)
        self.xmpp.load_history(chat_jid, limit=50)

    def _request_history_page(
        self,
        chat_jid: str,
        older: bool = False,
        background: bool = False,
        page_size: int = HISTORY_PAGE_SIZE,
    ) -> None:
        if not self.whatsapp_verified:
            return

        if not background and chat_jid in self.history_loading_chats:
            return

        before = self._oldest_message_time(chat_jid) if older else None
        if older and before is None:
            older = False

        if before:
            before = before - timedelta(microseconds=1)

        if not background:
            self.history_loading_chats.add(chat_jid)
            self.preloaded_history_chats.discard(chat_jid)
            self._refresh_load_older_button(chat_jid)
        self.xmpp.load_history(
            chat_jid,
            limit=page_size,
            before=before,
            older=older,
            allow_unfiltered_fallback=not background,
            background=background,
        )

    def _request_older_history_page(
        self,
        chat_jid: str,
        page_size: int = MANUAL_HISTORY_PAGE_SIZE,
        manual_load: ManualHistoryLoad | None = None,
    ) -> None:
        """Prefer a bounded local page before querying the remote archive."""
        if getattr(self, "manual_history_load", None) is not None and manual_load is None:
            return
        if (
            chat_jid in self.history_loading_chats
            or chat_jid in getattr(self, "local_history_loading_chats", set())
        ):
            return

        before = self.local_history_before_by_chat.get(chat_jid)
        if before is None or chat_jid in self.local_history_exhausted_chats:
            if chat_jid in self.history_exhausted_chats:
                self.status_bar.SetStatusText("No hay mensajes anteriores")
                return
            self._request_history_page(
                chat_jid,
                older=True,
                page_size=page_size,
            )
            return

        if not self.current_jid:
            self._request_history_page(
                chat_jid,
                older=True,
                page_size=page_size,
            )
            return

        account_jid = self.current_jid
        cursor = getattr(self, "local_history_cursor_by_chat", {}).get(chat_jid)
        self.local_history_loading_chats.add(chat_jid)
        self._refresh_load_older_button(chat_jid)
        self.status_bar.SetStatusText("Cargando mensajes anteriores de la caché local...")

        def worker() -> None:
            try:
                messages = self.message_store.load_messages_before(
                    account_jid,
                    chat_jid,
                    before,
                    limit=page_size,
                    before_message=cursor,
                )
            except Exception:
                wx.CallAfter(
                    self._finish_loading_local_history_page,
                    account_jid,
                    chat_jid,
                    [],
                    "No se pudo consultar el historial local.",
                    manual_load,
                )
                return
            wx.CallAfter(
                self._finish_loading_local_history_page,
                account_jid,
                chat_jid,
                messages,
                "",
                manual_load,
            )

        # This is a read-only SQLite query.  It must not wait behind the
        # single serialized writer, which can still be persisting a large MAM
        # page while the user is asking to see older cached messages.
        threading.Thread(
            target=worker,
            daemon=True,
            name="cliente-xmpp-history-cache",
        ).start()

    def _finish_loading_local_history_page(
        self,
        account_jid: str,
        chat_jid: str,
        messages: list[Message],
        error: str,
        manual_load: ManualHistoryLoad | None = None,
    ) -> None:
        self.local_history_loading_chats.discard(chat_jid)
        if (
            account_jid != self.current_jid
            or getattr(self, "_closing", False)
            or getattr(self, "_storage_reset_in_progress", False)
        ):
            if manual_load is not None:
                self._stop_manual_history_load(manual_load, "Carga detenida")
            return

        if messages:
            previous_count = len(self.messages_by_chat.get(chat_jid, []))
            previous_objects = {id(message) for message in self.messages_by_chat.get(chat_jid, [])}
            self.local_history_before_by_chat[chat_jid] = messages[0].sent_at
            self.local_history_cursor_by_chat[chat_jid] = replace(messages[0])
            if not (manual_load and manual_load.bulk):
                self._normalize_audio_metadata_for_messages(messages)
            merged_updates = self._merge_messages(chat_jid, messages)
            # The local cursor establishes row order even when timestamps tie.
            # Older cache rows must precede the retained boundary objects.
            self.messages_by_chat[chat_jid].sort(
                key=lambda message: (
                    self._message_timestamp(message), id(message) in previous_objects
                )
            )
            self._flush_pending_reaction_updates(chat_jid)
            self._persist_messages(merged_updates)
            current_chat = self.conversation.current_chat
            if current_chat is not None and current_chat.jid == chat_jid:
                self._load_conversation(
                    current_chat,
                    unread_count=self.conversation.unread_marker_count(),
                    **({"incremental_history": True} if manual_load is not None else {}),
                )
                if manual_load is not None:
                    self._refresh_history_message_rows(messages, merged_updates)
            if manual_load is not None:
                self._advance_manual_history_load(
                    manual_load,
                    loaded=max(0, len(self.messages_by_chat.get(chat_jid, [])) - previous_count),
                )
                self._refresh_load_older_button(chat_jid)
                return
            self.status_bar.SetStatusText(
                f"{len(messages)} mensajes anteriores cargados de la caché local"
            )
            if hasattr(self, "speaker") and hasattr(self.speaker, "speak"):
                self.speaker.speak(f"{len(messages)} mensajes anteriores cargados")
            self._refresh_load_older_button(chat_jid)
            return

        if error:
            self.status_bar.SetStatusText(error)
            self._refresh_load_older_button(chat_jid)
            if manual_load is not None:
                self._advance_manual_history_load(manual_load, error=error)
                return
            self._request_history_page(
                chat_jid,
                older=True,
                page_size=MANUAL_HISTORY_PAGE_SIZE,
            )
            return

        self.local_history_exhausted_chats.add(chat_jid)
        self._refresh_load_older_button(chat_jid)
        if manual_load is not None:
            self._advance_manual_history_load(manual_load)
            return
        if chat_jid not in self.history_exhausted_chats:
            self._request_history_page(
                chat_jid,
                older=True,
                page_size=MANUAL_HISTORY_PAGE_SIZE,
            )

    def _chat_has_preview(self, chat_jid: str) -> bool:
        chat = self.chat_list.chat_by_jid(chat_jid)
        return bool(chat and (chat.last_message_preview or chat.last_message_at))

    def _chat_history_needs_reload(self, chat_jid: str) -> bool:
        if not self._chat_has_preview(chat_jid):
            return False

        messages = self.messages_by_chat.get(chat_jid, [])
        if not messages:
            return True

        return chat_jid in self.preloaded_history_chats and all(
            message.outgoing for message in messages
        )

    def _enqueue_background_history_sync(self, chat_jids: list[str]) -> None:
        for chat_jid in chat_jids:
            if chat_jid in self.history_exhausted_chats:
                continue
            if chat_jid == self.background_history_loading_chat:
                continue
            if chat_jid in self.background_history_queued_chats:
                continue

            self.background_history_queue.append(chat_jid)
            self.background_history_queued_chats.add(chat_jid)

        self._pump_background_history_sync()

    def _pump_background_history_sync(self) -> None:
        if self.background_history_loading_chat:
            return

        while self.background_history_queue:
            chat_jid = self.background_history_queue.popleft()
            self.background_history_queued_chats.discard(chat_jid)
            if chat_jid in self.history_exhausted_chats:
                continue

            self.background_history_loading_chat = chat_jid
            self._request_history_page(
                chat_jid,
                older=bool(self._oldest_message_time(chat_jid)),
                background=True,
            )
            return

    def _preload_recent_histories(self) -> None:
        chats = self._sort_chats_by_recency(self.chat_list.chats())[:PRELOAD_CHAT_LIMIT]
        chat_jids = [
            chat.jid
            for chat in chats
            if chat.jid not in self.preloaded_history_chats
            and chat.jid not in self.history_loading_chats
            and chat.jid not in self.history_loaded_chats
        ]
        if not chat_jids:
            return

        self.preloaded_history_chats.update(chat_jids)
        self._enqueue_background_history_sync(chat_jids)

    def _oldest_message_time(self, chat_jid: str) -> datetime | None:
        messages = self.messages_by_chat.get(chat_jid, [])
        if not messages:
            return None

        return min(messages, key=self._message_timestamp).sent_at

    def _refresh_load_older_button(self, chat_jid: str) -> None:
        current_chat = self.conversation.current_chat
        if current_chat is None or current_chat.jid != chat_jid:
            return
        load = getattr(self, "manual_history_load", None)
        if load is not None and load.chat_jid == chat_jid:
            self.conversation.load_older_button.Enable(True)
            self.conversation.load_older_button.SetLabel(
                f"&Detener carga ({load.loaded} mensajes cargados)"
            )
            return
        loading = (
            chat_jid in self.history_loading_chats
            or chat_jid in self.local_history_loading_chats
        )
        exhausted = chat_jid in self.history_exhausted_chats
        has_local = bool(
            self.local_history_before_by_chat.get(chat_jid)
            and chat_jid not in self.local_history_exhausted_chats
        )
        self.conversation.load_older_button.Enable(
            (has_local or (self.whatsapp_verified and not exhausted)) and not loading
        )
        if loading:
            self.conversation.load_older_button.SetLabel("Cargando mensajes...")
        elif exhausted and not has_local:
            self.conversation.load_older_button.SetLabel("No hay mensajes anteriores")
        else:
            self.conversation.load_older_button.SetLabel("&Cargar mensajes anteriores...")

    def _play_incoming_message_sound(
        self,
        message: Message,
        current_chat_is_open: bool,
        *,
        windows_notification_shown: bool = False,
    ) -> None:
        if message.outgoing or self._message_notifications_muted(message):
            return

        if windows_notification_shown:
            return

        if current_chat_is_open and self.IsActive():
            if getattr(self, "open_chat_message_sound_enabled", True):
                self.open_chat_message_sound.play()
            return

        notification_sound_path_for_chat = getattr(
            self,
            "_notification_sound_path_for_chat",
            None,
        )
        sound_path = (
            notification_sound_path_for_chat(message.chat_jid)
            if callable(notification_sound_path_for_chat)
            else ""
        )
        if sound_path and play_sound_path(sound_path):
            return

        self.new_message_sound.play()

    def _set_connected_ui(self, connected: bool) -> None:
        self.startup_panel.Show(False)
        self.login_panel.Show(not connected)
        self.workspace_panel.Show(connected)
        self.statistics_menu_item.Enable(connected and bool(self.current_jid))
        self.chat_list.Enable(connected)
        self.conversation.Enable(connected)
        self.Layout()

    def _set_startup_wait_ui(self) -> None:
        self.login_panel.Show(False)
        self.workspace_panel.Show(False)
        self.startup_panel.Show(True)
        self.Layout()

    def _store_message(self, message: Message) -> tuple[Message, bool, list[Message]]:
        message.chat_is_group = message.chat_is_group or self._message_jid_may_be_group_chat(
            message.chat_jid
        )
        self._normalize_audio_metadata_for_messages([message])
        existing_messages = self.messages_by_chat.get(message.chat_jid, [])
        # A canonical live merge may append in place. Snapshot membership before
        # merging so a genuinely new row does not suppress unread/notifications.
        existing_objects = {id(existing) for existing in existing_messages}
        existing_keys = {
            self._message_merge_key(existing)
            for existing in existing_messages
        }
        message_key = self._message_merge_key(message)
        existing_group_echo = next(
            (
                existing
                for existing in self.messages_by_chat.get(message.chat_jid, [])
                if self._messages_are_group_self_echo(existing, message)
            ),
            None,
        )
        hydrated_replies = self._merge_messages(message.chat_jid, [message])
        self._flush_pending_reaction_updates(message.chat_jid)
        stored_message = (
            existing_group_echo
            or self._message_by_id(message.chat_jid, message.replaces_id)
            or self._message_by_merge_key(message.chat_jid, message_key)
            or message
        )
        self._remember_message_sender(stored_message)
        self._update_chat_activity(message.chat_jid, self._message_timestamp(message))
        self._persist_messages([stored_message] + hydrated_replies)
        added_message = (
            existing_group_echo is None
            and not message.replaces_id
            and message_key not in existing_keys
            and id(stored_message) not in existing_objects
        )
        return stored_message, added_message, hydrated_replies

    def _handle_poll_update(self, message: Message) -> None:
        update = message.poll_update
        if update is None:
            return

        target = self._apply_poll_update_to_messages(
            self.messages_by_chat.get(message.chat_jid, []),
            update,
        )
        if target is None:
            return

        self._persist_messages([target])
        voter_id = update.voter_lid or update.voter_jid or (
            "me" if update.voter_is_me else ""
        )
        if self.current_jid and voter_id:
            self._queue_storage_write(
                self.message_store.upsert_poll_vote,
                self.current_jid,
                message.chat_jid,
                update.poll_id,
                voter_id,
                update.option_hashes,
            )
        current_chat = self.conversation.current_chat
        if current_chat is not None and current_chat.jid == message.chat_jid:
            self.conversation.refresh_message(target)
        if update.voter_is_me:
            self.status_bar.SetStatusText("Voto confirmado por WhatsApp")
        else:
            self.status_bar.SetStatusText("Se actualizaron los resultados de la encuesta")

    def _handle_reaction_update(self, update: ReactionUpdate) -> None:
        target = self._apply_reaction_update(update)
        if target is None:
            if update.sent_at is None:
                update = replace(update, arrived_at=datetime.now().astimezone())
            pending = self.pending_reaction_updates_by_chat.setdefault(update.chat_jid, [])
            pending[:] = [
                existing
                for existing in pending
                if (existing.target_id, existing.sender_id) != (update.target_id, update.sender_id)
            ]
            pending.append(update)
            self._record_reaction_activity(update, None)
            # The target may only live in SQLite (chat not opened this session):
            # persist there too, so the reaction survives without a reopen.
            self._persist_reaction_for_stored_message(update)
            return

        self._persist_messages([target])
        if MainWindow._reaction_owns_chat_summary(self, update):
            self._record_reaction_activity(update, target)
        current_chat = self.conversation.current_chat
        if current_chat is not None and current_chat.jid == update.chat_jid:
            self.conversation.refresh_message(target)

    def _reaction_owns_chat_summary(self, update: ReactionUpdate) -> bool:
        """Whether resolving *update* late may still rewrite the chat summary.

        An undated reaction already used its arrival time. Once another message
        or reaction took the summary, finding its target is not new activity.
        """
        if update.arrived_at is None:
            return True
        chat = self._visible_chat_by_jid(update.chat_jid) or self.searchable_chats_by_jid.get(
            update.chat_jid
        )
        return chat is not None and chat.last_message_at == update.arrived_at

    def _record_reaction_activity(
        self,
        update: ReactionUpdate,
        target: Message | None,
    ) -> None:
        sent_at = update.sent_at or update.arrived_at
        if update.sent_at is None:
            # The bridge sends live reactions without a timestamp, while messages
            # carry WhatsApp's clock. Arrival time is usually a little later
            # than the next messages' timestamps, so remember what preceded it.
            sent_at = sent_at or datetime.now().astimezone()
            self._remember_undated_reaction_floor(update.chat_jid)
        self._update_chat_activity(update.chat_jid, self._datetime_timestamp(sent_at))
        self._update_chat_summary(
            update.chat_jid,
            preview=self._reaction_preview(update, target),
            sent_at=sent_at,
            force_preview=True,
            is_group=update.is_group,
        )
        MainWindow._request_chat_list_refresh(self)

    def _apply_reaction_update(self, update: ReactionUpdate) -> Message | None:
        target = next(
            (
                message
                for message in self.messages_by_chat.get(update.chat_jid, [])
                if update.target_id in {message.message_id, message.displayed_marker_id}
            ),
            None,
        )
        if target is None:
            return None

        MainWindow._apply_reaction_states(target, update)
        return target

    def _persist_reaction_for_stored_message(self, update: ReactionUpdate) -> None:
        account_jid = self.current_jid
        if not account_jid or getattr(self, "_storage_reset_in_progress", False):
            return
        store = self.message_store

        def worker() -> None:
            try:
                target = store.load_message_by_id(account_jid, update.chat_jid, update.target_id)
                if target is None:
                    return
                MainWindow._apply_reaction_states(target, update)
                store.upsert_messages(account_jid, [target])
            except Exception:
                return

        # The storage executor is serial: later updates for the same target are
        # applied in arrival order.
        self._queue_storage_write(worker)

    @staticmethod
    def _apply_reaction_states(target: Message, update: ReactionUpdate) -> None:
        states = list(target.reaction_states)
        if not states and target.reactions:
            states.append(ReactionState(sender_id="__legacy__", reactions=target.reactions))
        states = [state for state in states if state.sender_id != update.sender_id]
        # A removal keeps an empty state: storage can then tell "this sender
        # withdrew" apart from a history copy that simply carries no reactions.
        states.append(ReactionState(sender_id=update.sender_id, reactions=update.reactions))
        target.reaction_states = tuple(states)
        target.reactions = flattened_reactions(target.reaction_states)

    def _flush_pending_reaction_updates(self, chat_jid: str) -> None:
        pending = self.pending_reaction_updates_by_chat.get(chat_jid, [])
        if not pending:
            return

        # Reactions to messages that are still not loaded were already recorded
        # and persisted on arrival. Replaying them for every incoming message
        # freezes the UI after linking, when hundreds can be waiting.
        wanted = {update.target_id for update in pending}
        loaded = {
            message_id
            for message in self.messages_by_chat.get(chat_jid, [])
            for message_id in (message.message_id, message.displayed_marker_id)
            if message_id in wanted
        }
        if not loaded:
            return
        resolved = [update for update in pending if update.target_id in loaded]
        pending[:] = [update for update in pending if update.target_id not in loaded]
        if not pending:
            self.pending_reaction_updates_by_chat.pop(chat_jid, None)
        for update in resolved:
            self._handle_reaction_update(update)

    def _remember_undated_reaction_floor(self, chat_jid: str) -> None:
        floors = getattr(self, "undated_reaction_summary_floor_by_chat", None)
        if floors is None or chat_jid in floors:
            # Consecutive reactions keep the floor of the first one.
            return
        chat = self._visible_chat_by_jid(chat_jid) or self.searchable_chats_by_jid.get(chat_jid)
        floors[chat_jid] = self._datetime_timestamp(chat.last_message_at) if chat else None

    def _undated_reaction_summary_to_supersede(self, message: Message) -> datetime | None:
        """Return the reaction summary time a later-arriving message replaces.

        Only a message newer than everything summarized before the reaction
        qualifies, so history pages and updates of older messages keep it.
        """
        floors = getattr(self, "undated_reaction_summary_floor_by_chat", None)
        if not floors or message.chat_jid not in floors:
            return None
        timestamp = self._datetime_timestamp(message.sent_at)
        floor = floors[message.chat_jid]
        if timestamp is None or (floor is not None and timestamp <= floor):
            return None
        floors.pop(message.chat_jid, None)
        chat = (
            self._visible_chat_by_jid(message.chat_jid)
            or self.searchable_chats_by_jid.get(message.chat_jid)
        )
        if chat is None or chat.last_message_at is None or self._summary_preview_can_update(
            chat.last_message_at,
            message.sent_at,
            allow_equal=True,
        ):
            return None
        return chat.last_message_at

    def _reaction_preview(self, update: ReactionUpdate, target: Message | None) -> str:
        actor = "Tú" if update.sender_is_me else (
            update.sender_name or self._display_name_for_jid(update.sender_id)
        )
        # A chat summary may describe a different message or a previous reaction.
        # Only quote the actual target, never feed a summary back into itself.
        reference = "un mensaje"
        if target is not None:
            body = media_description(target) if has_media(target) else target.body
            body = " ".join(body.split()) or "mensaje"
            if len(body) > 80:
                body = f"{body[:77]}..."
            reference = f"«{body}»"
        if update.reactions:
            return f"{actor} reaccionó a {reference} con {' '.join(update.reactions)}"
        return f"{actor} quitó su reacción de {reference}"

    @staticmethod
    def _compact_legacy_reaction_preview(preview: str) -> str:
        """Compact the old formatter's self-nesting, not arbitrary quoted text."""
        marker = " reaccionó a «"
        actor, separator, quoted = preview.partition(marker)
        if not actor or not separator or not quoted.startswith(actor + marker):
            return preview
        _, closing, reactions = quoted.rpartition("» con ")
        if (not closing or not reactions
                or not all(is_supported_reaction(emoji) for emoji in reactions.split())):
            return preview
        return f"{actor} reaccionó a un mensaje con {reactions}"

    def _message_by_id(self, chat_jid: str, message_id: str) -> Message | None:
        if not message_id:
            return None

        return next(
            (
                message
                for message in self.messages_by_chat.get(chat_jid, [])
                if message.message_id == message_id
                or message.displayed_marker_id == message_id
            ),
            None,
        )

    def _add_pending_outgoing_message(self, message: Message) -> None:
        message.chat_is_group = message.chat_is_group or self._message_jid_may_be_group_chat(
            message.chat_jid
        )
        self._observe_atajos_message(message, live=True, added=True)
        self._normalize_audio_metadata_for_messages([message])
        self._merge_messages(message.chat_jid, [message])
        stored_message = self._message_by_merge_key(
            message.chat_jid,
            self._message_merge_key(message),
        ) or message
        self._update_chat_activity(stored_message.chat_jid, self._message_timestamp(stored_message))
        self._ensure_chat_for_message(stored_message)
        self._update_chat_from_message(stored_message)
        current_chat_is_open = (
            self.conversation.IsShown()
            and self.conversation.current_chat
            and self.conversation.current_chat.jid == stored_message.chat_jid
        )
        if current_chat_is_open:
            self.conversation.append_message(stored_message)
        self._refresh_chat_order(stored_message.chat_jid)

    def _remember_message_sender(self, message: Message) -> None:
        if not message.chat_is_group or message.outgoing or not message.sender_name:
            return
        known_participants = getattr(self, "group_participants_by_chat", None)
        if known_participants is not None and message.chat_jid not in known_participants:
            return

        remember_participant = getattr(self, "_remember_group_participant", None)
        if callable(remember_participant):
            remember_participant(
                GroupParticipant(
                    group_jid=message.chat_jid,
                    jid=message.sender_jid,
                    nick=message.sender_name,
                )
            )

    def _load_cached_group_participants(self, chat: Chat) -> None:
        if not chat.is_group or not self.current_jid or chat.jid in self.group_participants_by_chat:
            return

        try:
            participants = self.message_store.load_group_participants(self.current_jid, chat.jid)
        except Exception:
            return

        self.group_participants_by_chat[chat.jid] = {
            participant.jid: participant for participant in participants
        }

    def _remember_group_participant(self, participant: GroupParticipant) -> None:
        self._remember_group_participants([participant])

    def _remember_group_participants(self, participants: list[GroupParticipant]) -> None:
        valid_participants = [
            participant
            for participant in participants
            if participant.group_jid and participant.jid and participant.nick
        ]
        if not valid_participants:
            return

        changed_participants: list[GroupParticipant] = []
        for participant in valid_participants:
            known_participants = self.group_participants_by_chat.setdefault(
                participant.group_jid,
                {},
            )
            previous = known_participants.get(participant.jid)
            if previous == participant:
                continue
            known_participants[participant.jid] = participant
            changed_participants.append(participant)

        if not changed_participants or not self.current_jid:
            return

        self._queue_storage_write(
            self.message_store.upsert_group_participants,
            self.current_jid,
            list(changed_participants),
        )

    def _replace_group_participants(
        self,
        group_jid: str,
        participants: list[GroupParticipant],
    ) -> None:
        valid_participants = [
            participant
            for participant in participants
            if participant.group_jid == group_jid and participant.jid and participant.nick
        ]
        self.group_participants_by_chat[group_jid] = {
            participant.jid: participant for participant in valid_participants
        }
        if not self.current_jid:
            return
        self._queue_storage_write(
            self.message_store.replace_group_participants,
            self.current_jid,
            group_jid,
            list(valid_participants),
        )

    def _message_by_merge_key(
        self,
        chat_jid: str,
        key: tuple[object, ...],
    ) -> Message | None:
        for message in self.messages_by_chat.get(chat_jid, []):
            if self._message_merge_key(message) == key:
                return message

        return None

    def _handle_message_delivery_updated(
        self,
        chat_jid: str,
        message_id: str,
        delivery_state: str,
        detail: str = "",
    ) -> None:
        if not message_id:
            return

        if delivery_state == "failed" and self._remove_failed_local_message(
            chat_jid,
            message_id,
        ):
            if detail:
                self.status_bar.SetStatusText(detail)
            return

        state_key = (chat_jid, message_id)
        known_state = self.delivery_states_by_message.get(state_key, "")
        delivery_state = self._merge_delivery_state(known_state, delivery_state)
        self.delivery_states_by_message[state_key] = delivery_state

        for message in self.messages_by_chat.get(chat_jid, []):
            if message.message_id != message_id:
                continue
            previous_delivery_state = message.delivery_state
            message.delivery_state = self._merge_delivery_state(
                message.delivery_state,
                delivery_state,
            )
            self._persist_messages([message])
            self.conversation.refresh_message(message)
            self._update_chat_from_message(message)
            self._refresh_chat_order(chat_jid)
            if (
                message.outgoing
                and delivery_state == "sent"
                and previous_delivery_state != "sent"
                and getattr(self, "sent_message_sound_enabled", True)
            ):
                self.sent_message_sound.play()
            if detail:
                self.status_bar.SetStatusText(detail)
            return

    def _remove_failed_local_message(self, chat_jid: str, message_id: str) -> bool:
        messages = self.messages_by_chat.get(chat_jid, [])
        failed_message = next(
            (
                message
                for message in messages
                if message.message_id == message_id
                and message.outgoing
                and self._message_has_local_pending_id(message)
            ),
            None,
        )
        if failed_message is None:
            return False

        remaining_messages = [message for message in messages if message is not failed_message]
        self.messages_by_chat[chat_jid] = remaining_messages
        self.delivery_states_by_message.pop((chat_jid, message_id), None)
        if self.reply_context is failed_message:
            self._cancel_reply()
        if self.edit_context is failed_message:
            self._cancel_editing()

        current_chat = self.conversation.current_chat
        if current_chat is not None and current_chat.jid == chat_jid:
            self.conversation.set_messages(
                remaining_messages,
                unread_count=self.conversation.unread_marker_count(),
            )

        latest_message = (
            self._latest_message_from_sequence(remaining_messages) if remaining_messages else None
        )
        if latest_message is None:
            self.latest_message_timestamps_by_chat.pop(chat_jid, None)
        else:
            self.latest_message_timestamps_by_chat[chat_jid] = self._message_timestamp(
                latest_message
            )

        chat = self._chat_by_jid(chat_jid)
        if chat is not None:
            updated_chat = replace(
                chat,
                last_message_preview=(
                    self._chat_preview_for_message(latest_message) if latest_message else ""
                ),
                last_message_at=latest_message.sent_at if latest_message else None,
            )
            self._upsert_searchable_chat(updated_chat)
            self.chat_list.upsert_chat(updated_chat)
            self._persist_chat(updated_chat)

        if self.current_jid:
            self._queue_storage_write(
                self.message_store.delete_local_message,
                self.current_jid,
                chat_jid,
                message_id,
            )
        self._refresh_chat_order(chat_jid)
        return True

    def _ensure_chat_for_message(self, message: Message) -> None:
        existing_chat = self._chat_by_jid(message.chat_jid)
        if (
            existing_chat is None
            and self.conversation.current_chat is not None
            and self.conversation.current_chat.jid == message.chat_jid
        ):
            existing_chat = self.conversation.current_chat
            self._upsert_searchable_chat(existing_chat)
            if not existing_chat.is_group:
                self.chat_names_by_jid.setdefault(message.chat_jid, existing_chat.name)
        if existing_chat is not None:
            if not self.chat_list.has_chat(message.chat_jid):
                self.chat_list.upsert_chat(existing_chat)
            return

        is_group = message.chat_is_group or self._message_jid_may_be_group_chat(message.chat_jid)
        name = self._display_name_for_jid(message.chat_jid)
        preview = self._chat_preview_for_message(message)
        chat = Chat(
            jid=message.chat_jid,
            name=name,
            is_group=is_group,
            notifications_muted=self._chat_notifications_muted(message.chat_jid),
            notification_settings_known=self._chat_notification_settings_known(message.chat_jid),
            last_message_preview=preview,
            last_message_at=message.sent_at,
        )
        self._upsert_searchable_chat(chat)
        self.chat_list.upsert_chat(chat)
        if not is_group:
            self.chat_names_by_jid.setdefault(message.chat_jid, name)

    def _select_first_chat(self) -> None:
        chat = self.chat_list.select_first()
        if chat:
            self.chat_list.focus()

    def _select_first_chat_if_needed(self) -> None:
        if not self.chat_list.IsShown():
            return

        if self.chat_list.selected_chat():
            return

        self._select_first_chat()

    def _speak_incoming_message(self, message: Message) -> None:
        if message.outgoing or self._message_notifications_muted(message):
            return

        sender = self._speakable_chat_name(message.chat_jid)
        if message.chat_is_group and message.sender_jid:
            participant_jid = self._message_sender_jid_for_display(message)
            participant = (
                ("" if message.call is not None else message.sender_name)
                or self._display_name_for_jid(participant_jid)
            )
            sender = f"{participant} en {sender}"
        preview = self._message_body_for_display(message)
        if message.is_forwarded:
            preview = f"Reenviado. {preview}"
        preview = " ".join(preview.split())
        if len(preview) > 160:
            preview = f"{preview[:157]}..."
        self.speaker.speak(f"Mensaje de {sender}: {preview}")

    def _show_windows_notification(
        self,
        message: Message,
        *,
        current_chat_is_open: bool,
    ) -> bool:
        if (
            not self.windows_notifications_enabled
            or message.outgoing
            or self._message_notifications_muted(message)
            or (current_chat_is_open and self.IsActive())
        ):
            return False

        chat_name = self._speakable_chat_name(message.chat_jid)
        title = chat_name
        if message.chat_is_group and message.sender_jid:
            participant_jid = MainWindow._message_sender_jid_for_display(message)
            participant = (
                ("" if message.call is not None else message.sender_name)
                or self._display_name_for_jid(participant_jid)
            )
            title = f"{participant} en {chat_name}"

        preview = "Nuevo mensaje"
        if self.windows_notification_previews_enabled:
            preview = MainWindow._message_body_for_display(message)
            if message.is_forwarded:
                preview = f"Reenviado. {preview}"

        return self.windows_notification_service.show_message(
            title=title,
            message=preview,
            chat_jid=message.chat_jid,
            sound_path=self._notification_sound_path_for_chat(message.chat_jid),
        )

    def _open_chat_from_windows_notification(self, chat_jid: str) -> None:
        wx.CallAfter(self._activate_chat_from_windows_notification, chat_jid)

    def _activate_chat_from_windows_notification(self, chat_jid: str) -> None:
        chat = self._chat_by_jid(chat_jid)
        if chat is None:
            self.status_bar.SetStatusText("El chat de la notificación ya no está disponible")
            return

        if self.IsIconized():
            self.Iconize(False)
        if not self.IsShown():
            self.Show()
        self._close_settings()
        self.conversation.Hide()
        self.chat_list.Show()
        if self._search_is_active():
            self._clear_chat_search(selected_jid=chat_jid)
        if not self.chat_list.has_chat(chat_jid):
            self.chat_list.upsert_chat(chat)
        self.chat_list.force_refresh_visible(selected_jid=chat_jid)
        self.chat_list.select_chat_by_jid(chat_jid)
        self._show_selected_chat()
        self.Raise()
        self.RequestUserAttention()

    def _mark_chat_read_from_windows_notification(self, chat_jid: str) -> None:
        wx.CallAfter(self._apply_windows_notification_mark_read, chat_jid)

    def _apply_windows_notification_mark_read(self, chat_jid: str) -> None:
        if not self.whatsapp_verified:
            self.status_bar.SetStatusText(
                "No se marcó como leído porque WhatsApp todavía no confirma la conexión"
            )
            return

        chat = self._chat_by_jid(chat_jid)
        if chat is None:
            return
        self._update_chat_summary(chat_jid, mark_read=True)
        self._mark_chat_displayed(chat)
        if self.chat_list.IsShown() and not self.chat_list.is_searching:
            self.chat_list.force_refresh_visible(selected_jid=chat_jid)
        self.status_bar.SetStatusText(f"{chat.name}: marcado como leído")

    def _speakable_chat_name(self, jid: str) -> str:
        chat = self.chat_list.chat_by_jid(jid)
        if chat is not None and chat.name and chat.name != jid:
            return chat.name

        name = self.chat_names_by_jid.get(jid, "")
        if name and name != jid:
            return name

        return self._fallback_display_name_for_jid(jid)

    def _finish_initial_chat_loading(self, loaded_count: int) -> None:
        started_at = time.perf_counter()
        self.loading_initial_chat_activity = False
        load_started_at = time.perf_counter()
        cached_chats = self._load_cached_chats()
        self._debug_perf(
            "_finish_initial_chat_loading.load_cached_chats",
            load_started_at,
            cached=len(cached_chats),
            pending=len(self.pending_chat_activity),
        )
        chats_by_jid = {chat.jid: chat for chat in cached_chats}

        merge_started_at = time.perf_counter()
        pending_updated_chats: list[Chat] = []
        for activity in self.pending_chat_activity.values():
            chat = chats_by_jid.get(activity.chat_jid)
            if chat is None:
                chat = Chat(
                    jid=activity.chat_jid,
                    name=self._display_name_for_jid(activity.chat_jid),
                    is_group=activity.is_group,
                    notifications_muted=self._chat_notifications_muted(activity.chat_jid),
                )

            updated_chat = self._updated_chat_summary(
                chat,
                preview=activity.preview,
                sent_at=activity.sent_at,
                unread_count=activity.unread_count,
                is_group=activity.is_group,
            )
            chats_by_jid[activity.chat_jid] = updated_chat
            pending_updated_chats.append(updated_chat)
        self._persist_chats(pending_updated_chats)
        self._debug_perf(
            "_finish_initial_chat_loading.merge_pending",
            merge_started_at,
            pending=len(self.pending_chat_activity),
        )

        self.pending_chat_activity = {}
        all_chats = list(chats_by_jid.values())
        merged_chats = self._merge_initial_chat_state(all_chats)
        chats = self._sort_chats_by_recency(self._chats_with_activity(merged_chats))
        self.loaded_chat_summaries = max(len(chats), loaded_count)
        render_started_at = time.perf_counter()
        self._set_searchable_chats(merged_chats)
        self.chat_list.set_chats(chats, preserve_focused_order=False)
        self.chat_list.force_refresh_visible()
        self._debug_perf(
            "_finish_initial_chat_loading.render",
            render_started_at,
            chats=len(chats),
        )
        if not self.chat_list.selected_chat():
            self.chat_list.select_first()
            self.chat_list.focus()
        self._preload_recent_histories()
        self.status_bar.SetStatusText(f"{self.loaded_chat_summaries} chats cargados")
        self._debug_perf(
            "_finish_initial_chat_loading.total",
            started_at,
            chats=len(chats),
            loaded=loaded_count,
        )

    def _finish_initial_chat_loading_if_needed(self) -> None:
        if self.loading_initial_chat_activity:
            self._finish_initial_chat_loading(len(self.pending_chat_activity))

    def _load_cached_chats(self) -> list[Chat]:
        started_at = time.perf_counter()
        if not self.current_jid:
            return []

        try:
            load_chats_started_at = time.perf_counter()
            chats = self.message_store.load_chats(self.current_jid)
            self.notification_sound_paths_by_chat = {
                chat.jid: chat.notification_sound_path
                for chat in chats
                if chat.notification_sound_path
            }
            self._debug_perf(
                "_load_cached_chats.load_chats",
                load_chats_started_at,
                chats=len(chats),
            )
            latest_started_at = time.perf_counter()
            latest_messages = self.message_store.load_latest_messages(self.current_jid)
            self._debug_perf(
                "_load_cached_chats.load_latest_messages",
                latest_started_at,
                messages=len(latest_messages),
            )
        except Exception:
            return []

        normalize_started_at = time.perf_counter()
        group_flag_writes = 0
        chats_by_jid = {chat.jid: chat for chat in chats}
        for message in latest_messages:
            chat = chats_by_jid.get(message.chat_jid)
            if chat is None:
                chat = Chat(
                    jid=message.chat_jid,
                    name=self._display_name_for_jid(message.chat_jid),
                    is_group=message.chat_is_group,
                )
                chats.append(chat)
                chats_by_jid[message.chat_jid] = chat

            if self._summary_preview_can_update(
                chat.last_message_at,
                message.sent_at,
                allow_equal=True,
            ):
                chat.last_message_preview = (
                    self._message_body_for_display(message)
                )
                chat.last_message_at = message.sent_at
            elif chat.last_message_preview != self._message_body_for_display(message):
                # A newer reaction summary can outlive the message it refers to.
                # Repair only its in-memory preview, preserving time and unread state.
                chat.last_message_preview = MainWindow._compact_legacy_reaction_preview(
                    chat.last_message_preview
                )
            self._update_chat_activity(message.chat_jid, self._message_timestamp(message))

        for chat in chats:
            if chat.jid == self.current_jid and chat.is_group:
                chat.is_group = False
                self.message_store.set_chat_group_flag(self.current_jid, chat.jid, False)
                group_flag_writes += 1
            elif chat.is_group and not self._jid_may_be_group_chat(chat.jid):
                chat.is_group = False
                self.message_store.set_chat_group_flag(self.current_jid, chat.jid, False)
                group_flag_writes += 1
            if chat.custom_name:
                chat.name = chat.custom_name
                self.chat_names_by_jid[chat.jid] = chat.custom_name
            else:
                known_name = self.chat_names_by_jid.get(chat.jid, "")
                chat.name = (
                    normalize_chat_name(chat.jid, chat.name)
                    if self._is_fallback_chat_name(known_name, chat.jid)
                    else known_name
                )
                if not self._is_fallback_chat_name(chat.name, chat.jid):
                    self.chat_names_by_jid[chat.jid] = chat.name
        self._debug_perf(
            "_load_cached_chats.normalize",
            normalize_started_at,
            chats=len(chats),
            latest=len(latest_messages),
            group_flag_writes=group_flag_writes,
        )
        self._debug_perf(
            "_load_cached_chats.total",
            started_at,
            chats=len(chats),
            latest=len(latest_messages),
        )
        return chats

    @staticmethod
    def _merge_chat_lists(primary: list[Chat], secondary: list[Chat]) -> list[Chat]:
        chats_by_jid: dict[str, Chat] = {chat.jid: chat for chat in primary}
        for chat in secondary:
            existing = chats_by_jid.get(chat.jid)
            if existing is None:
                chats_by_jid[chat.jid] = chat
                continue

            chats_by_jid[chat.jid] = Chat(
                jid=chat.jid,
                name=MainWindow._preferred_chat_name(existing, chat),
                custom_name=chat.custom_name or existing.custom_name,
                is_group=chat.is_group or existing.is_group,
                notifications_muted=(
                    chat.notifications_muted
                    if chat.notification_settings_known
                    else existing.notifications_muted
                ),
                notification_settings_known=(
                    chat.notification_settings_known or existing.notification_settings_known
                ),
                group_member_count=chat.group_member_count or existing.group_member_count,
                is_self_group=chat.is_self_group or existing.is_self_group,
                unread_count=chat.unread_count,
                last_message_preview=chat.last_message_preview,
                last_message_at=chat.last_message_at,
            )

        return list(chats_by_jid.values())

    def _merge_initial_chat_state(self, refreshed_chats: list[Chat]) -> list[Chat]:
        """Merge activity into canonical chats before rebuilding the visible list."""
        return self._merge_chat_lists(
            list(self.searchable_chats_by_jid.values()),
            refreshed_chats,
        )

    @staticmethod
    def _is_fallback_chat_name(name: str, jid: str) -> bool:
        """Return whether *name* is only the technical label derived from a JID."""
        return is_fallback_chat_name(jid, name)

    @staticmethod
    def _preferred_chat_name(existing: Chat, incoming: Chat) -> str:
        """Keep a known name when the roster or discovery only has the number or JID."""
        if existing.custom_name:
            return existing.custom_name

        incoming_name = incoming.name.strip()
        existing_name = existing.name.strip()
        if (
            MainWindow._is_fallback_chat_name(incoming_name, incoming.jid)
            and not MainWindow._is_fallback_chat_name(existing_name, existing.jid)
        ):
            return existing_name
        return incoming_name or existing_name

    def _load_cached_messages_for_chat(self, chat_jid: str) -> None:
        started_at = time.perf_counter()
        if not self.current_jid:
            return

        self._load_deleted_message_ids_for_chat(chat_jid)
        cache_key = (self.current_jid, chat_jid)
        if cache_key in self.cached_message_loads:
            return

        try:
            load_started_at = time.perf_counter()
            cached_messages = self.message_store.load_recent_messages(
                self.current_jid,
                chat_jid,
                limit=CACHED_CONVERSATION_MESSAGE_LIMIT,
            )
            self._debug_perf(
                "_load_cached_messages_for_chat.load_recent_messages",
                load_started_at,
                chat=chat_jid,
                messages=len(cached_messages),
            )
        except Exception:
            return
        self.cached_message_loads.add(cache_key)

        if len(cached_messages) >= CACHED_CONVERSATION_MESSAGE_LIMIT:
            self.local_history_before_by_chat[chat_jid] = cached_messages[0].sent_at
            self.local_history_cursor_by_chat[chat_jid] = replace(cached_messages[0])
            self.local_history_exhausted_chats.discard(chat_jid)
        else:
            self.local_history_before_by_chat.pop(chat_jid, None)
            self.local_history_cursor_by_chat.pop(chat_jid, None)
            self.local_history_exhausted_chats.add(chat_jid)

        if cached_messages:
            merge_started_at = time.perf_counter()
            self._normalize_audio_metadata_for_messages(cached_messages)
            hydrated_replies = self._merge_messages(chat_jid, cached_messages)
            self._persist_messages(hydrated_replies)
            self._update_chat_activity_from_messages(chat_jid, cached_messages)
            self._update_chat_preview_from_messages(chat_jid, cached_messages)
            for message in cached_messages:
                if self._message_may_be_lottie_sticker(message):
                    self._auto_download_media_message(message)
            self._debug_perf(
                "_load_cached_messages_for_chat.merge",
                merge_started_at,
                chat=chat_jid,
                messages=len(cached_messages),
            )
        self._debug_perf(
            "_load_cached_messages_for_chat.total",
            started_at,
            chat=chat_jid,
            messages=len(cached_messages),
        )

    def _load_deleted_message_ids_for_chat(self, chat_jid: str) -> set[str]:
        current_jid = getattr(self, "current_jid", "")
        if not current_jid or not chat_jid:
            return set()

        deleted_by_chat = getattr(self, "deleted_message_ids_by_chat", None)
        if deleted_by_chat is None:
            deleted_by_chat = self.deleted_message_ids_by_chat = {}
        cache_key = (current_jid, chat_jid)
        cached = deleted_by_chat.get(cache_key)
        if cached is not None:
            return cached

        loader = getattr(getattr(self, "message_store", None), "load_deleted_message_ids", None)
        if not callable(loader):
            deleted_ids: set[str] = set()
        else:
            try:
                deleted_ids = set(loader(current_jid, chat_jid))
            except Exception:
                deleted_ids = set()
        deleted_by_chat[cache_key] = deleted_ids
        return deleted_ids

    def _remember_locally_deleted_messages(self, messages: list[Message]) -> None:
        if not getattr(self, "current_jid", ""):
            return

        for message in messages:
            if not message.message_id:
                continue
            deleted_ids = self._load_deleted_message_ids_for_chat(message.chat_jid)
            deleted_ids.add(message.message_id)

    def _is_locally_deleted_message(self, message: Message) -> bool:
        if not message.message_id:
            return False
        return message.message_id in self._load_deleted_message_ids_for_chat(message.chat_jid)

    def _persist_chat(self, chat: Chat) -> None:
        if not self.current_jid:
            return

        self._queue_storage_write(
            self.message_store.upsert_chat,
            self.current_jid,
            replace(chat),
        )

    def _persist_chats(self, chats: list[Chat]) -> None:
        if not self.current_jid or not chats:
            return

        self._queue_storage_write(
            self.message_store.upsert_chats,
            self.current_jid,
            [replace(chat) for chat in chats],
        )

    def _persist_messages(self, messages: list[Message]) -> None:
        messages = [message for message in messages if not message.upload_id]
        if not self.current_jid or not messages:
            return

        self._queue_storage_write(
            self.message_store.upsert_messages,
            self.current_jid,
            [replace(message) for message in messages],
        )

    def _queue_storage_write(
        self,
        operation: Callable[..., object],
        *args: object,
    ) -> None:
        if getattr(self, "_storage_reset_in_progress", False):
            return
        executor = getattr(self, "storage_executor", None)
        if executor is None:
            self._run_storage_write(operation, *args)
            return

        try:
            executor.submit(self._run_storage_write, operation, *args)
        except RuntimeError:
            return

    @staticmethod
    def _run_storage_write(operation: Callable[..., object], *args: object) -> None:
        try:
            operation(*args)
        except Exception:
            return

    def _normalize_audio_metadata_for_messages(self, messages: list[Message]) -> None:
        candidates: list[tuple[Message, Path, str]] = []
        for message in messages:
            if message.media_kind != "audio" or message.media_duration_seconds > 0:
                continue
            path = local_media_path(message)
            if path is None:
                continue
            key = str(path)
            if key in self.audio_metadata_in_progress:
                continue
            self.audio_metadata_in_progress.add(key)
            candidates.append((message, path, key))

        if not candidates:
            return

        def worker() -> None:
            results = [
                (message, media_duration_seconds(path), key)
                for message, path, key in candidates
            ]
            wx.CallAfter(self._finish_audio_metadata_normalization, results)

        executor = getattr(self, "audio_metadata_executor", None)
        if executor is None:
            threading.Thread(target=worker, daemon=True).start()
            return

        try:
            executor.submit(worker)
        except RuntimeError:
            for _message, _path, key in candidates:
                self.audio_metadata_in_progress.discard(key)

    def _finish_audio_metadata_normalization(
        self,
        results: list[tuple[Message, float, str]],
    ) -> None:
        changed_messages: list[Message] = []
        visible_chat_jid = (
            self.conversation.current_chat.jid
            if self.conversation.IsShown() and self.conversation.current_chat
            else ""
        )
        for message, duration, key in results:
            self.audio_metadata_in_progress.discard(key)
            if duration <= 0 or message.media_duration_seconds > 0:
                continue
            message.media_duration_seconds = duration
            changed_messages.append(message)
            if message.chat_jid == visible_chat_jid:
                self.conversation.refresh_message(message)
            self._update_chat_from_message(message)

        self._persist_messages(changed_messages)
        if changed_messages:
            self._refresh_chat_order()

    def _load_conversation(
        self, chat: Chat, unread_count: int = 0, *, incremental_history: bool = False
    ) -> None:
        started_at = time.perf_counter()
        self._load_cached_messages_for_chat(chat.jid)
        self._load_cached_group_participants(chat)
        preserving_visible_chat = bool(
            self.conversation.IsShown()
            and self.conversation.current_chat
            and self.conversation.current_chat.jid == chat.jid
        )
        if preserving_visible_chat:
            self.conversation.current_chat = chat
        else:
            self.conversation.set_chat(chat)
        self._refresh_conversation_avatar(chat)
        render_started_at = time.perf_counter()
        messages = self.messages_by_chat.get(chat.jid, [])
        if not (
            incremental_history
            and self.conversation.prepend_history_messages(messages, unread_count=unread_count)
        ):
            self.conversation.set_messages(messages, unread_count=unread_count)
        self._debug_perf(
            "_load_conversation.render_messages",
            render_started_at,
            chat=chat.jid,
            messages=len(self.messages_by_chat.get(chat.jid, [])),
        )
        self._sync_recording_ui()
        self._refresh_load_older_button(chat.jid)
        self.conversation.set_contact_summary(
            chat.name,
            self._conversation_status_text(chat.jid),
        )
        self._debug_perf(
            "_load_conversation.total",
            started_at,
            chat=chat.jid,
            unread=unread_count,
        )

    def _sync_recording_ui(self) -> None:
        self.conversation.set_recording_state(
            self.audio_recorder.is_recording,
            self.audio_recorder.is_paused,
        )

    def _refresh_chat_order(
        self,
        selected_jid: str = "",
        preserve_focused_order: bool = True,
    ) -> None:
        selected_chat = self.chat_list.selected_chat()
        selected_jid = selected_jid or (selected_chat.jid if selected_chat else "")
        if not selected_jid and self.conversation.current_chat:
            selected_jid = self.conversation.current_chat.jid
        self.chat_list.set_chats(
            self._sort_chats_by_recency(self._chats_with_activity(self.chat_list.chats())),
            selected_jid=selected_jid,
            preserve_focused_order=preserve_focused_order,
        )
        if self._search_is_active() and self.chat_list.IsShown():
            self._apply_chat_search()

    def _sort_chats_by_recency(self, chats: list[Chat]) -> list[Chat]:
        pinned_positions = {
            chat_jid: index
            for index, chat_jid in enumerate(getattr(self, "pinned_chat_jids", []))
        }
        return sorted(
            chats,
            key=lambda chat: (
                0 if chat.jid in pinned_positions else 1,
                pinned_positions.get(chat.jid, MAX_PINNED_CHATS),
                *self._chat_recency_key(chat),
            ),
        )

    @staticmethod
    def _chats_with_activity(chats: Iterable[Chat]) -> list[Chat]:
        """Keep roster-only contacts searchable without rendering empty chat rows.

        WhatsApp assistants (Meta AI, Muse) stay visible so they can be started.
        """
        return [
            chat
            for chat in chats
            if chat.last_message_at is not None
            or bool(chat.last_message_preview.strip())
            or chat.unread_count > 0
            or is_meta_ai_assistant_jid(chat.jid)
        ]

    def _chat_recency_key(self, chat: Chat) -> tuple[int, float, str]:
        latest = self._latest_message_timestamp(chat.jid)
        if latest is None:
            no_preview_rank = 1 if chat.is_group else 2
            return (no_preview_rank, 0, chat.name.casefold())

        return (0, -latest, chat.name.casefold())

    @staticmethod
    def _jid_may_be_group_chat(jid: str) -> bool:
        bare_jid = jid.split("/", 1)[0]
        if "@" not in bare_jid:
            return False

        local_part = bare_jid.split("@", 1)[0]
        return bool(local_part and not local_part.startswith("+"))

    def _message_jid_may_be_group_chat(self, jid: str) -> bool:
        return jid != self.current_jid and self._jid_may_be_group_chat(jid)

    def _latest_message_timestamp(self, chat_jid: str) -> float | None:
        latest = getattr(self, "latest_message_timestamps_by_chat", {}).get(chat_jid)
        messages = getattr(self, "messages_by_chat", {}).get(chat_jid, [])
        if isinstance(messages, _MergedMessages) and messages.appendable:
            # Chronological and without uploads: sorting the chat list must not
            # walk every loaded message of every chat.
            messages = messages[-1:]
        messages = [item for item in messages if not item.upload_id]
        if not messages:
            return latest

        message_latest = max(self._message_timestamp(message) for message in messages)
        if latest is None:
            return message_latest

        return max(latest, message_latest)

    @staticmethod
    def _message_timestamp(message: Message) -> float:
        try:
            return message.sent_at.timestamp()
        except (OSError, ValueError):
            return 0

    def _update_chat_activity_from_messages(self, chat_jid: str, messages: list[Message]) -> None:
        messages = [message for message in messages if not message.upload_id]
        if not messages:
            return

        self._update_chat_activity(
            chat_jid,
            max(self._message_timestamp(message) for message in messages),
        )

    def _update_chat_activity(self, chat_jid: str, timestamp: float) -> None:
        current = self.latest_message_timestamps_by_chat.get(chat_jid)
        if current is None or timestamp > current:
            self.latest_message_timestamps_by_chat[chat_jid] = timestamp

    def _update_chat_preview_from_messages(self, chat_jid: str, messages: list[Message]) -> None:
        messages = [message for message in messages if not message.upload_id]
        if not messages:
            return

        latest_message = self._latest_message_from_sequence(messages)
        self._update_chat_from_message(latest_message)

    def _recompute_chat_summary_from_messages(self, chat_jid: str) -> None:
        """Replace an in-memory chat summary after local message removal."""
        messages = [item for item in self.messages_by_chat.get(chat_jid, []) if not item.upload_id]
        latest_message = self._latest_message_from_sequence(messages) if messages else None
        latest_timestamps = getattr(self, "latest_message_timestamps_by_chat", None)
        if latest_timestamps is None:
            latest_timestamps = self.latest_message_timestamps_by_chat = {}
        if latest_message is None:
            latest_timestamps.pop(chat_jid, None)
        else:
            latest_timestamps[chat_jid] = self._message_timestamp(
                latest_message
            )

        chat = None
        if hasattr(self, "chat_list"):
            chat = self._visible_chat_by_jid(chat_jid)
        if chat is None:
            chat = getattr(self, "searchable_chats_by_jid", {}).get(chat_jid)
        if chat is None:
            return
        updated_chat = replace(
            chat,
            last_message_preview=(
                self._chat_preview_for_message(latest_message) if latest_message else ""
            ),
            last_message_at=latest_message.sent_at if latest_message else None,
        )
        self._upsert_searchable_chat(updated_chat)
        self.chat_list.upsert_chat(updated_chat)
        self._persist_chat(updated_chat)

    def _latest_message_from_sequence(self, messages: list[Message]) -> Message:
        return max(
            enumerate(messages),
            key=lambda item: (self._message_timestamp(item[1]), item[0]),
        )[1]

    def _update_chat_from_message(self, message: Message, mark_unread: bool = False) -> None:
        preview = self._chat_preview_for_message(message)
        superseded_at = self._undated_reaction_summary_to_supersede(message)
        if superseded_at is not None and self.current_jid:
            # Storage keeps summaries monotonic; replace only this exact row.
            self._queue_storage_write(
                self.message_store.supersede_chat_summary,
                self.current_jid,
                message.chat_jid,
                superseded_at,
                preview,
                message.sent_at,
            )
        self._update_chat_summary(
            message.chat_jid,
            preview=preview,
            sent_at=message.sent_at,
            unread_delta=1 if mark_unread else 0,
            force_preview=True,
            is_group=message.chat_is_group,
            supersede_preview=superseded_at is not None,
        )
        self._apply_synced_chat_displayed(message.chat_jid)

    @staticmethod
    def _message_sender_jid_for_display(message: Message) -> str:
        if message.call is not None and not message.outgoing and message.call.peer_jid:
            return message.call.peer_jid
        return message.sender_jid

    @staticmethod
    def _message_body_for_display(message: Message) -> str:
        preview = media_description(message) if has_media(message) else message.body
        if message.call is not None and not has_media(message):
            preview = format_call_body(
                preview,
                call=message.call,
            )
        return preview

    @staticmethod
    def _chat_preview_for_message(message: Message) -> str:
        if message.retracted:
            return "Eliminaste este mensaje" if message.outgoing else "Este mensaje fue eliminado"
        preview = MainWindow._message_body_for_display(message)
        if message.is_forwarded:
            preview = f"Reenviado. {preview}"
        if message.outgoing and message.delivery_state == "pending":
            return f"{preview} | Enviando"
        if message.outgoing and message.delivery_state == "failed":
            return f"{preview} | No enviado"
        if message.outgoing and message.delivery_state in {"delivered", "received"}:
            return f"{preview} | Entregado"
        if message.outgoing and message.delivery_state in {"displayed", "read"}:
            return f"{preview} | Leído"
        return preview

    def _update_chat_summary(
        self,
        chat_jid: str,
        preview: str = "",
        sent_at: datetime | None = None,
        unread_delta: int = 0,
        unread_count: int | None = None,
        mark_read: bool = False,
        force_preview: bool = False,
        is_group: bool = False,
        supersede_preview: bool = False,
    ) -> None:
        visible_chat = self._visible_chat_by_jid(chat_jid)
        chat = visible_chat or self.searchable_chats_by_jid.get(chat_jid)
        if chat is not None:
            updated_chat = self._updated_chat_summary(
                chat,
                preview=preview,
                sent_at=sent_at,
                unread_delta=unread_delta,
                unread_count=unread_count,
                mark_read=mark_read,
                force_preview=force_preview,
                is_group=is_group,
                supersede_preview=supersede_preview,
            )
            self._upsert_searchable_chat(updated_chat)
            if visible_chat is not None or preview or sent_at is not None:
                self.chat_list.upsert_chat(updated_chat)
            self._persist_chat(updated_chat)
            refresh_preview = getattr(self, "_refresh_file_transfer_preview", None)
            if callable(refresh_preview):
                refresh_preview(chat_jid)
            return

        updated_chat = Chat(
            jid=chat_jid,
            name=self._display_name_for_jid(chat_jid),
            is_group=is_group,
            notifications_muted=self._chat_notifications_muted(chat_jid),
            notification_settings_known=self._chat_notification_settings_known(chat_jid),
            unread_count=self._next_unread_count(
                0,
                unread_delta=unread_delta,
                unread_count=unread_count,
                mark_read=mark_read,
            ),
            last_message_preview=preview,
            last_message_at=sent_at,
        )
        self._upsert_searchable_chat(updated_chat)
        if preview or sent_at is not None:
            self.chat_list.upsert_chat(updated_chat)
        self._persist_chat(updated_chat)
        refresh_preview = getattr(self, "_refresh_file_transfer_preview", None)
        if callable(refresh_preview):
            refresh_preview(chat_jid)
        if not is_group:
            self.chat_names_by_jid.setdefault(chat_jid, self._display_name_for_jid(chat_jid))

    def _updated_chat_summary(
        self,
        chat: Chat,
        preview: str = "",
        sent_at: datetime | None = None,
        unread_delta: int = 0,
        unread_count: int | None = None,
        mark_read: bool = False,
        force_preview: bool = False,
        is_group: bool = False,
        supersede_preview: bool = False,
    ) -> Chat:
        if supersede_preview and preview and sent_at is not None:
            # A reaction stamped on arrival yields to a message that came after
            # it, even when WhatsApp's clock puts that message a bit earlier.
            next_preview, next_at = preview, sent_at
        else:
            next_preview = self._next_chat_preview(
                chat,
                preview,
                sent_at,
                force_preview=force_preview,
            )
            next_at = self._next_chat_timestamp(
                chat,
                sent_at,
                force_preview=force_preview,
            )
        return Chat(
            jid=chat.jid,
            name=chat.name,
            custom_name=chat.custom_name,
            is_group=chat.is_group or is_group,
            notifications_muted=chat.notifications_muted,
            notification_settings_known=chat.notification_settings_known,
            group_member_count=chat.group_member_count,
            is_self_group=chat.is_self_group,
            unread_count=self._next_unread_count(
                chat.unread_count,
                unread_delta=unread_delta,
                unread_count=unread_count,
                mark_read=mark_read,
            ),
            last_message_preview=next_preview,
            last_message_at=next_at,
        )

    @classmethod
    def _next_chat_preview(
        cls,
        chat: Chat,
        preview: str,
        sent_at: datetime | None,
        force_preview: bool = False,
    ) -> str:
        if not preview:
            return chat.last_message_preview

        if force_preview and cls._summary_preview_can_update(
            chat.last_message_at,
            sent_at,
            allow_equal=True,
        ):
            return preview

        if cls._summary_preview_can_update(chat.last_message_at, sent_at):
            return preview

        return chat.last_message_preview

    @classmethod
    def _next_chat_timestamp(
        cls,
        chat: Chat,
        sent_at: datetime | None,
        force_preview: bool = False,
    ) -> datetime | None:
        if sent_at is None:
            return chat.last_message_at

        if cls._summary_preview_can_update(
            chat.last_message_at,
            sent_at,
            allow_equal=force_preview,
        ):
            return sent_at

        return chat.last_message_at

    @classmethod
    def _summary_preview_can_update(
        cls,
        current_sent_at: datetime | None,
        incoming_sent_at: datetime | None,
        allow_equal: bool = False,
    ) -> bool:
        if incoming_sent_at is None:
            return current_sent_at is None

        current_timestamp = cls._datetime_timestamp(current_sent_at)
        if current_timestamp is None:
            return True

        incoming_timestamp = cls._datetime_timestamp(incoming_sent_at)
        if incoming_timestamp is None:
            return False

        if allow_equal:
            return incoming_timestamp >= current_timestamp

        return incoming_timestamp > current_timestamp

    @staticmethod
    def _datetime_timestamp(value: datetime | None) -> float | None:
        if value is None:
            return None

        try:
            return value.timestamp()
        except (OSError, ValueError):
            return None

    @staticmethod
    def _next_unread_count(
        current: int,
        unread_delta: int = 0,
        unread_count: int | None = None,
        mark_read: bool = False,
    ) -> int:
        if mark_read:
            return 0

        if unread_count is not None:
            return unread_count

        return current + unread_delta

    def _mark_current_chat_displayed(self, chat_jid: str) -> None:
        if not self.conversation.IsShown() or not getattr(self, "whatsapp_verified", True):
            return
        chat = self.conversation.current_chat
        if chat is None or chat.jid != chat_jid:
            return

        if chat.unread_count:
            self._update_chat_summary(chat_jid, mark_read=True)
        self._mark_chat_displayed(chat)

    def _handle_synced_chat_displayed(self, chat_jid: str, marker_id: str) -> None:
        if not chat_jid or not marker_id:
            return

        current_marker_id = self.synced_displayed_marker_ids_by_chat.get(chat_jid, "")
        if current_marker_id:
            current_position = self._displayed_marker_position(chat_jid, current_marker_id)
            incoming_position = self._displayed_marker_position(chat_jid, marker_id)
            if current_position is not None and (
                incoming_position is None or incoming_position[1] < current_position[1]
            ):
                return

        self.synced_displayed_marker_ids_by_chat[chat_jid] = marker_id
        self._apply_synced_chat_displayed(chat_jid)

    def _apply_synced_chat_displayed(self, chat_jid: str) -> None:
        marker_id = self.synced_displayed_marker_ids_by_chat.get(chat_jid, "")
        if not marker_id:
            # Without a marker there is nothing to apply: never sort the whole
            # history once per message (bursts after linking were O(n^2 log n)).
            return
        chat = self._chat_by_jid(chat_jid)
        position = self._displayed_marker_position(chat_jid, marker_id)
        if chat is None or position is None:
            return

        remaining_unread, marker_timestamp, latest_known_timestamp = position
        chat_timestamp = self._datetime_timestamp(chat.last_message_at)
        if (
            chat_timestamp is not None
            and chat_timestamp > latest_known_timestamp
            and chat_timestamp > marker_timestamp
        ):
            return

        unread_count = min(chat.unread_count, remaining_unread)
        if unread_count == chat.unread_count:
            return

        self._update_chat_summary(chat_jid, unread_count=unread_count)

    def _displayed_marker_position(
        self,
        chat_jid: str,
        marker_id: str,
    ) -> tuple[int, float, float] | None:
        chat = self._chat_by_jid(chat_jid)
        is_group = bool(chat and chat.is_group)
        ordered_messages = sorted(
            self.messages_by_chat.get(chat_jid, []),
            key=self._message_timestamp,
        )
        if not ordered_messages:
            return None

        marker_index = next(
            (
                index
                for index in range(len(ordered_messages) - 1, -1, -1)
                if (
                    ordered_messages[index].displayed_marker_id
                    if is_group
                    else ordered_messages[index].message_id
                )
                == marker_id
            ),
            None,
        )
        if marker_index is None:
            return None

        return (
            sum(not message.outgoing for message in ordered_messages[marker_index + 1 :]),
            self._message_timestamp(ordered_messages[marker_index]),
            self._message_timestamp(ordered_messages[-1]),
        )

    def _mark_chat_displayed(self, chat: Chat) -> None:
        if not getattr(self, "whatsapp_verified", True):
            return

        chat_jid = chat.jid

        messages = self.messages_by_chat.get(chat_jid, [])
        received_messages = [
            message
            for message in messages
            if message.chat_jid == chat_jid
            and not message.outgoing
            and (message.displayed_marker_id if chat.is_group else message.message_id)
        ]
        if not received_messages:
            return

        latest_message = max(received_messages, key=self._message_timestamp)
        marker_id = (
            latest_message.displayed_marker_id if chat.is_group else latest_message.message_id
        )
        if self.displayed_marker_ids_by_chat.get(chat_jid) == marker_id:
            return

        self.xmpp.mark_chat_displayed(chat_jid, marker_id, is_group=chat.is_group)
        self.displayed_marker_ids_by_chat[chat_jid] = marker_id

    def _show_selected_chat(self) -> None:
        if not self.whatsapp_verified and not getattr(self, "development_mode", False):
            message = "Verificando confirmación de conexión con WhatsApp..."
            self._show_chat_placeholder(message)
            self.status_bar.SetStatusText(message)
            return

        item = self.chat_list.selected_item()
        chat = item.chat if item is not None else self.chat_list.selected_chat()
        if not chat:
            self.status_bar.SetStatusText("Selecciona un chat para abrirlo")
            return

        target_message = item.message if item is not None else None
        self._open_chat(chat, target_message=target_message)

    def _open_chat(
        self,
        chat: Chat,
        *,
        target_message: Message | None = None,
        request_remote_context: bool = True,
    ) -> None:
        load = getattr(self, "manual_history_load", None)
        if load is not None and load.chat_jid != chat.jid:
            self._stop_manual_history_load(load, "Carga detenida")
        if target_message is not None:
            self._merge_messages(chat.jid, [target_message])
            self._update_chat_activity(chat.jid, self._message_timestamp(target_message))

        if request_remote_context:
            if chat.is_group:
                self.xmpp.join_group_chat(chat.jid)
            else:
                self.xmpp.request_contact_presence_subscription(chat.jid)
        self._load_conversation(chat, unread_count=chat.unread_count)
        if not request_remote_context:
            self.conversation.load_older_button.Disable()
            self.conversation.load_older_button.SetLabel("No hay mensajes anteriores")
        self.conversation.set_remote_actions_enabled(True)
        if request_remote_context:
            self._update_chat_summary(chat.jid, mark_read=True)
        self._close_settings()
        self.chat_list.Hide()
        self.conversation.Show()
        self.content_panel.Layout()
        self.workspace_panel.Layout()
        self.Layout()
        self._mark_current_chat_displayed(chat.jid)
        if target_message is not None:
            self.conversation.focus_message(target_message)
        else:
            self.conversation.focus_composer()
        self.status_bar.SetStatusText(f"Chat abierto: {chat.name}")
        self._refresh_current_chat_status_title()
        needs_history = request_remote_context and (
            chat.jid not in self.history_loaded_chats
            or self._chat_history_needs_reload(chat.jid)
        )
        if needs_history:
            self.status_bar.SetStatusText(f"Cargando todo el historial de {chat.name}...")
            self._request_full_history(chat.jid)

    def _show_chat_list(self) -> str:
        selected_jid = self.conversation.current_chat.jid if self.conversation.current_chat else ""
        load = getattr(self, "manual_history_load", None)
        if load is not None:
            self._stop_manual_history_load(load, "Carga detenida")
        if self.audio_recorder.is_recording:
            self.audio_recorder.cancel()
            self.conversation.set_recording_state(False)
        self.reply_context = None
        self.conversation.clear_reply_quote()
        self.edit_context = None
        self.conversation.clear_editing()
        self.conversation.clear_unread_marker()
        self._reset_window_title()
        self._mark_current_chat_displayed(selected_jid)
        self._close_settings()
        self.conversation.Hide()
        self.chat_list.Show()
        if self._search_is_active():
            self._apply_chat_search()
        else:
            self.chat_list.refresh_visible_if_stale()
        self._restore_chat_list_focus(selected_jid)
        self.content_panel.Layout()
        self.workspace_panel.Layout()
        self.Layout()
        wx.CallAfter(self._restore_chat_list_focus, selected_jid)
        return selected_jid

    def _restore_chat_list_focus(self, selected_jid: str) -> None:
        if selected_jid:
            self.chat_list.select_chat_by_jid(selected_jid)
        self.chat_list.focus()

    def _set_chat_state(self, chat_jid: str, state: str, media: str = "") -> None:
        previous_state = self.chat_state_by_chat.get(chat_jid, "")
        next_state = "recording_audio" if state == "composing" and media == "audio" else state
        if next_state in {"composing", "recording_audio"}:
            self.chat_state_by_chat[chat_jid] = next_state
        else:
            self.chat_state_by_chat.pop(chat_jid, None)
        self._refresh_current_chat_status_title()
        if next_state != previous_state:
            if next_state == "recording_audio":
                self._speak_chat_state(chat_jid, "está grabando audio")
            elif next_state == "composing":
                self._speak_chat_state(chat_jid, "está escribiendo")

    def _speak_chat_state(self, chat_jid: str, state_text: str) -> None:
        chat = self.conversation.current_chat
        if chat is None or not self.conversation.IsShown() or chat.jid != chat_jid:
            return

        self.speaker.speak(f"{chat.name} {state_text}")

    def _refresh_current_chat_status_title(self) -> None:
        chat = self.conversation.current_chat
        if chat is None or not self.conversation.IsShown():
            return

        self.conversation.set_contact_summary(
            chat.name,
            self._conversation_status_text(chat.jid),
        )
        self.SetTitle(f"{APP_WINDOW_TITLE} - {chat.name}")

    def _reset_window_title(self) -> None:
        self.SetTitle(APP_WINDOW_TITLE)

    def _conversation_status_text(self, chat_jid: str) -> str:
        if self.chat_state_by_chat.get(chat_jid) == "recording_audio":
            return "contacto grabando audio"
        if self.chat_state_by_chat.get(chat_jid) == "composing":
            return "contacto escribiendo"

        presence = self.contact_presence_by_chat.get(chat_jid)
        if presence is None:
            return ""

        if presence.last_seen is not None:
            return f"últ. vez {self._format_presence_time(presence.last_seen)}"
        if presence.availability == "online":
            return "contacto en línea"
        if presence.availability == "away":
            return "contacto ausente"
        if presence.availability == "busy":
            return "contacto ocupado"
        if presence.status:
            return presence.status
        return ""

    def _contact_connection_status_text(self, chat_jid: str) -> str:
        presence = self.contact_presence_by_chat.get(chat_jid)
        if presence is None:
            return ""

        if presence.last_seen is not None:
            return f"últ. vez {self._format_presence_time(presence.last_seen)}"
        if presence.availability == "online":
            return "en línea"
        if presence.availability == "away":
            return "ausente"
        if presence.availability == "busy":
            return "ocupado"
        if presence.status:
            return presence.status
        return ""

    def _on_contact_info(self, _event: wx.CommandEvent) -> None:
        chat = self.conversation.current_chat
        if chat is None:
            return

        avatar_path = self._contact_avatar_path(chat)
        dialog = ContactInfoDialog(
            self,
            chat=chat,
            status=self._contact_connection_status_text(chat.jid),
            avatar_path=avatar_path,
            on_describe_photo=self._send_contact_photo_to_rayoai,
            on_open_statistics=lambda: self._open_chat_statistics(chat),
            on_open_starred=lambda: self._open_starred_messages(chat),
            on_open_files=lambda: self._open_chat_files(chat),
        )
        self.contact_info_dialog = dialog
        if avatar_path is None:
            self._request_contact_avatar(chat.jid)
        try:
            dialog.ShowModal()
        finally:
            if self.contact_info_dialog is dialog:
                self.contact_info_dialog = None
            dialog.Destroy()

    def _open_starred_messages(self, chat: Chat) -> None:
        parent = self.contact_info_dialog or self
        dialog = StarredMessagesDialog(
            parent,
            chat.name,
            lambda callback: self._load_starred_messages_async(chat.jid, callback),
            on_open_message=self.conversation.open_message_reader,
            on_speak_message=self.conversation.speak_text_message,
            on_play_audio=self.conversation.play_audio_message,
            on_describe=self._describe_browser_item,
            on_context_menu=self._show_browser_message_context_menu,
        )
        selected_message: Message | None = None
        try:
            if dialog.ShowModal() == wx.ID_OK:
                selected_message = dialog.selected_message
        finally:
            dialog.deactivate()
            dialog.Destroy()

        if selected_message is None:
            return
        if self.contact_info_dialog is not None:
            self.contact_info_dialog.EndModal(wx.ID_CANCEL)
        wx.CallAfter(self._focus_message_from_browser, chat.jid, selected_message)

    def _on_open_chat_message_search(self, _event: wx.CommandEvent) -> None:
        self._open_chat_message_search()

    def _open_chat_message_search(self) -> None:
        chat = self.conversation.current_chat
        if chat is None or not self.conversation.IsShown():
            self.status_bar.SetStatusText("Abre un chat para buscar sus mensajes")
            return

        dialog = ChatMessageSearchDialog(
            self,
            chat.name,
            lambda query, sent_on, callback: self._search_chat_messages_async(
                chat.jid,
                query,
                sent_on,
                callback,
            ),
            lambda callback: self._load_chat_message_dates_async(chat.jid, callback),
        )
        selected_message: Message | None = None
        try:
            if dialog.ShowModal() == wx.ID_OK:
                selected_message = dialog.selected_message
        finally:
            dialog.deactivate()
            dialog.Destroy()

        if selected_message is not None:
            wx.CallAfter(self._focus_message_from_browser, chat.jid, selected_message)

    def _open_chat_files(self, chat: Chat) -> None:
        parent = self.contact_info_dialog or self
        dialog = ChatFilesDialog(
            parent,
            chat.name,
            lambda callback: self._load_media_messages_async(chat.jid, callback),
            on_open=self._open_browser_item,
            on_copy=self._copy_browser_item,
            on_delete=self._delete_browser_item,
            on_describe=self._describe_browser_item,
            on_speak_message=self.conversation.speak_text_message,
            on_open_message=self.conversation.open_message_reader,
            on_play_audio=self.conversation.play_audio_message,
            on_play_video=self.conversation.play_video_message,
            on_play_media_from_server=self.conversation.play_media_from_server,
            on_context_menu=self._show_browser_message_context_menu,
        )
        selected_message: Message | None = None
        try:
            if dialog.ShowModal() == wx.ID_OK:
                selected_message = dialog.selected_message
        finally:
            dialog.deactivate()
            dialog.Destroy()

        if selected_message is None:
            return
        if self.contact_info_dialog is not None:
            self.contact_info_dialog.EndModal(wx.ID_CANCEL)
        wx.CallAfter(self._focus_message_from_browser, chat.jid, selected_message)

    def _focus_message_from_browser(self, chat_jid: str, message: Message) -> None:
        chat = self.conversation.current_chat
        if chat is None or chat.jid != chat_jid:
            self.status_bar.SetStatusText("Abre el chat para ir al mensaje destacado")
            return

        self._merge_messages(chat_jid, [message])
        target = self._message_by_id(chat_jid, message.message_id) or message
        self.conversation.set_messages(self.messages_by_chat.get(chat_jid, []))
        self.conversation.focus_message(target)
        self.status_bar.SetStatusText("Mensaje destacado")

    def _open_browser_item(self, message: Message) -> None:
        message = self._browser_message_in_memory(message)
        if has_media(message) and not is_link_preview(message):
            if message.media_kind == "audio":
                self.conversation.play_audio_message(message)
                return
            if message.media_kind == "video":
                self.conversation.play_video_message(message)
                return
            self._open_or_download_media(message)
            return
        self._open_message_link(message)

    def _copy_browser_item(self, message: Message) -> None:
        message = self._browser_message_in_memory(message)
        if local_media_path(message) is not None:
            self._copy_media_file(message)
            return
        self._copy_message_text(message)

    def _describe_browser_item(self, message: Message) -> Message:
        message = self._browser_message_in_memory(message)
        self._describe_media_with_rayoai(message)
        return message

    def _delete_browser_item(self, message: Message) -> None:
        message = self._browser_message_in_memory(message)
        path = local_media_path(message)
        if path is None:
            self.status_bar.SetStatusText("No hay archivo local para eliminar")
            return
        result = wx.MessageBox(
            f"¿Eliminar el archivo local {path.name}? El mensaje seguirá disponible para "
            "descargarlo otra vez.",
            "Eliminar archivo local",
            wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
            self,
        )
        if result != wx.YES:
            return
        deleted_path, error = delete_local_media_file(message, managed_only=True)
        if error is not None:
            self.status_bar.SetStatusText("Windows no permitió eliminar el archivo local")
            return
        if deleted_path is None:
            self.status_bar.SetStatusText(
                "No se puede eliminar desde aquí un archivo externo a la carpeta de la aplicación"
            )
            return
        self._persist_message_media_path(message)
        self.conversation.discard_message_media(message, str(deleted_path or ""))
        self.conversation.refresh_message(message)
        self.status_bar.SetStatusText("Archivo local eliminado")

    def _browser_message_in_memory(self, message: Message) -> Message:
        if message.message_id:
            current = self._message_by_id(message.chat_jid, message.message_id)
            if current is not None:
                return current
        return message

    def _contact_avatar_path(self, chat: Chat) -> Path | None:
        path = self.contact_avatar_paths_by_chat.get(chat.jid)
        if path is not None and path.exists():
            return path

        avatar_prefix = self._avatar_filename_prefix(chat.jid)
        existing_paths = sorted(CONTACT_AVATARS_DIR.glob(f"{avatar_prefix}.*"))
        for existing_path in existing_paths:
            if existing_path.is_file():
                self.contact_avatar_paths_by_chat[chat.jid] = existing_path
                return existing_path

        return None

    def _request_contact_avatar(self, chat_jid: str) -> None:
        if not self.whatsapp_verified:
            return
        if chat_jid in self.contact_avatar_requests_in_progress:
            return

        self.contact_avatar_requests_in_progress.add(chat_jid)
        self.status_bar.SetStatusText("Buscando foto de perfil...")
        self.xmpp.fetch_contact_avatar(chat_jid)

    def _handle_contact_avatar_received(
        self,
        chat_jid: str,
        data: bytes,
        mime: str,
        avatar_id: str,
    ) -> None:
        self.contact_avatar_requests_in_progress.discard(chat_jid)
        try:
            path = self._save_contact_avatar(chat_jid, data, mime, avatar_id)
        except OSError as exc:
            self.status_bar.SetStatusText(f"No se pudo guardar la foto de perfil: {exc}")
            return

        self.contact_avatar_paths_by_chat[chat_jid] = path
        current_chat = self.conversation.current_chat
        if (
            current_chat is not None
            and self.conversation.IsShown()
            and current_chat.jid == chat_jid
        ):
            self.conversation.set_contact_avatar(path)
        if (
            self.contact_info_dialog is not None
            and self.contact_info_dialog.chat_jid == chat_jid
        ):
            self.contact_info_dialog.set_avatar_path(path)
        self.status_bar.SetStatusText("Foto de perfil descargada")

    def _handle_contact_avatar_unavailable(self, chat_jid: str, detail: str) -> None:
        self.contact_avatar_requests_in_progress.discard(chat_jid)
        message = detail or "Foto de perfil no disponible."
        current_chat = self.conversation.current_chat
        if (
            current_chat is not None
            and self.conversation.IsShown()
            and current_chat.jid == chat_jid
        ):
            self.conversation.set_contact_avatar(None)
        if (
            self.contact_info_dialog is not None
            and self.contact_info_dialog.chat_jid == chat_jid
        ):
            self.contact_info_dialog.set_avatar_unavailable(message)
        self.status_bar.SetStatusText(message)

    def _refresh_conversation_avatar(self, chat: Chat) -> None:
        avatar_path = self._contact_avatar_path(chat)
        self.conversation.set_contact_avatar(avatar_path)
        if avatar_path is None:
            self._request_contact_avatar(chat.jid)

    def _save_contact_avatar(
        self,
        chat_jid: str,
        data: bytes,
        mime: str,
        avatar_id: str,
    ) -> Path:
        CONTACT_AVATARS_DIR.mkdir(parents=True, exist_ok=True)
        filename = (
            f"{self._avatar_filename_prefix(chat_jid)}-"
            f"{self._safe_avatar_token(avatar_id or hashlib.sha256(data).hexdigest()[:16])}"
            f"{self._avatar_extension(mime)}"
        )
        path = CONTACT_AVATARS_DIR / filename
        path.write_bytes(data)
        return path

    @staticmethod
    def _avatar_filename_prefix(chat_jid: str) -> str:
        return hashlib.sha256(chat_jid.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _safe_avatar_token(value: str) -> str:
        cleaned = "".join(
            character if character.isalnum() or character in ("-", "_") else "-"
            for character in value.strip()
        ).strip("-")
        return cleaned[:48] or "avatar"

    @staticmethod
    def _avatar_extension(mime: str) -> str:
        normalized = mime.lower().split(";", 1)[0].strip()
        if normalized in {"image/jpeg", "image/jpg"}:
            return ".jpg"
        if normalized == "image/png":
            return ".png"
        if normalized == "image/webp":
            return ".webp"
        if normalized == "image/gif":
            return ".gif"
        return ".jpg"

    def _send_contact_photo_to_rayoai(self, path: Path) -> None:
        if rayoai.send_open_path(path):
            self.status_bar.SetStatusText("Foto enviada a RayoAI")
            return

        self.status_bar.SetStatusText("No se pudo enviar a RayoAI. Verifica que esté abierto.")

    @staticmethod
    def _format_presence_time(value: datetime, *, now: datetime | None = None) -> str:
        if value.tzinfo is not None:
            value = value.astimezone()

        if now is None:
            now = datetime.now(value.tzinfo) if value.tzinfo else datetime.now()
        elif value.tzinfo is not None and now.tzinfo is not None:
            now = now.astimezone(value.tzinfo)

        hour = value.hour
        minute = value.minute
        suffix = "a. m." if hour < 12 else "p. m."
        hour_12 = hour % 12 or 12
        today = now.date()
        if value.date() == today:
            return f"hoy {hour_12}:{minute:02d} {suffix}"
        if value.date() == today - timedelta(days=1):
            return f"ayer a las {hour_12}:{minute:02d} {suffix}"
        return (
            f"{value.day:02d}/{value.month:02d}/{value.year:04d}, "
            f"{hour_12}:{minute:02d} {suffix}"
        )

    def _upsert_discovered_chats(self, chats: list[Chat], *, update_status: bool = True) -> None:
        if not chats:
            return

        added = 0
        merged_chats: list[Chat] = []
        for chat in chats:
            if self._chat_is_cleared_without_new_activity(chat):
                continue
            already_visible = self.chat_list.has_chat(chat.jid)
            existing = self._chat_by_jid(chat.jid)
            if existing is not None:
                merged_chat = Chat(
                    jid=existing.jid,
                    name=self._preferred_chat_name(existing, chat),
                    custom_name=existing.custom_name,
                    is_group=existing.is_group or chat.is_group,
                    notifications_muted=(
                        chat.notifications_muted
                        if chat.notification_settings_known
                        else existing.notifications_muted
                    ),
                    notification_settings_known=(
                        existing.notification_settings_known
                        or chat.notification_settings_known
                    ),
                    group_member_count=chat.group_member_count or existing.group_member_count,
                    is_self_group=chat.is_self_group or existing.is_self_group,
                    unread_count=existing.unread_count,
                    last_message_preview=existing.last_message_preview,
                    last_message_at=existing.last_message_at,
                )
            else:
                merged_chat = chat

            if not self._is_fallback_chat_name(merged_chat.name, merged_chat.jid):
                self.chat_names_by_jid[merged_chat.jid] = merged_chat.name
            self._upsert_searchable_chat(merged_chat)
            if already_visible or self._chats_with_activity([merged_chat]):
                if not already_visible:
                    added += 1
                self.chat_list.upsert_chat(merged_chat)
            merged_chats.append(merged_chat)

        self._persist_chats(merged_chats)

        self.loaded_chat_summaries += added
        self._refresh_chat_order()
        if added and self.loading_initial_chat_activity and not self.chat_list.is_searching:
            self.chat_list.force_refresh_visible()
        self._select_first_chat_if_needed()
        if update_status:
            self.status_bar.SetStatusText(f"{self.loaded_chat_summaries} chats disponibles")

    def _chat_by_jid(self, jid: str) -> Chat | None:
        return (
            self._visible_chat_by_jid(jid)
            or getattr(self, "searchable_chats_by_jid", {}).get(jid)
        )

    def _visible_chat_by_jid(self, jid: str) -> Chat | None:
        chat_list = getattr(self, "chat_list", None)
        lookup = getattr(chat_list, "chat_by_jid", None)
        return lookup(jid) if callable(lookup) else None

    def _chat_notifications_muted(self, jid: str) -> bool:
        chat = self._chat_by_jid(jid)
        return bool(chat and chat.notifications_muted)

    def _chat_notification_settings_known(self, jid: str) -> bool:
        chat = self._chat_by_jid(jid)
        return bool(chat and chat.notification_settings_known)

    def _message_notifications_muted(self, message: Message) -> bool:
        return self._chat_notifications_muted(message.chat_jid)

    def _notification_sound_path_for_chat(self, chat_jid: str) -> str:
        path = self.notification_sound_paths_by_chat.get(chat_jid, "")
        if path:
            return path
        chat = self._chat_by_jid(chat_jid)
        if chat is not None and chat.notification_sound_path:
            self.notification_sound_paths_by_chat[chat_jid] = chat.notification_sound_path
            return chat.notification_sound_path
        return self.incoming_notification_sound_path

    def _update_chat_names(self, chats: list[Chat]) -> None:
        for chat in chats:
            name = normalize_chat_name(chat.jid, chat.name)
            # After linking again the bridge can list contacts without a name:
            # that must not replace the one already known (or stored locally).
            if self._is_fallback_chat_name(name, chat.jid):
                continue
            self.chat_names_by_jid[chat.jid] = name

    def _display_name_for_jid(self, jid: str) -> str:
        bare_jid = jid.strip().split("/", 1)[0]
        candidate_jids = [jid, bare_jid]
        local, separator, domain = bare_jid.partition("@")
        if separator and local.startswith("+"):
            try:
                normalized = normalize_phone_number(local)
                candidate_jids.extend(
                    whatsapp_contact_jid_candidates(normalized.e164, domain)
                )
            except ValueError:
                pass

        for candidate in candidate_jids:
            name = self.chat_names_by_jid.get(candidate, "")
            if name and name != candidate:
                return name

        return self._fallback_display_name_for_jid(jid)

    @staticmethod
    def _fallback_display_name_for_jid(jid: str) -> str:
        return display_label_from_jid(jid) or jid


class ContactInfoDialog(wx.Dialog):
    def __init__(
        self,
        parent: wx.Window,
        chat: Chat,
        status: str,
        avatar_path: Path | None = None,
        on_describe_photo: Callable[[Path], None] | None = None,
        on_open_statistics: Callable[[], None] | None = None,
        on_open_starred: Callable[[], None] | None = None,
        on_open_files: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(parent, title=f"Información de {chat.name}", size=(860, 420))
        self._chat = chat
        self._status = status
        self._avatar_path = avatar_path
        self._avatar_status = ""
        self._on_describe_photo = on_describe_photo
        self._on_open_statistics = on_open_statistics
        self._on_open_starred = on_open_starred
        self._on_open_files = on_open_files

        body = self._format_contact_info(chat, status, avatar_path, self._avatar_status)
        self._text = wx.TextCtrl(
            self,
            value=body,
            style=wx.TE_MULTILINE | wx.TE_READONLY,
        )
        self._text.SetInsertionPoint(0)

        self._describe_button = wx.Button(self, label="Describir foto con RayoAI")
        self._describe_button.Enable(avatar_path is not None and on_describe_photo is not None)
        self._statistics_button = wx.Button(self, label="Estadísticas locales del chat")
        self._statistics_button.Enable(on_open_statistics is not None)
        self._starred_button = wx.Button(self, label="Ver mensajes destacados")
        self._starred_button.Enable(on_open_starred is not None)
        self._files_button = wx.Button(self, label="Ver archivos...")
        self._files_button.Enable(on_open_files is not None)
        close_button = wx.Button(self, wx.ID_OK, "Cerrar")

        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.Add(self._describe_button, 0, wx.RIGHT, 8)
        buttons.Add(self._statistics_button, 0, wx.RIGHT, 8)
        buttons.Add(self._starred_button, 0, wx.RIGHT, 8)
        buttons.Add(self._files_button, 0, wx.RIGHT, 8)
        buttons.Add(close_button, 0)

        box = wx.BoxSizer(wx.VERTICAL)
        box.Add(self._text, 1, wx.ALL | wx.EXPAND, 12)
        box.Add(buttons, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM | wx.ALIGN_RIGHT, 12)
        self.SetSizer(box)
        apply_theme(self)
        self.Bind(wx.EVT_BUTTON, self._on_describe_photo_clicked, self._describe_button)
        self.Bind(wx.EVT_BUTTON, self._on_open_statistics_clicked, self._statistics_button)
        self.Bind(wx.EVT_BUTTON, self._on_open_starred_clicked, self._starred_button)
        self.Bind(wx.EVT_BUTTON, self._on_open_files_clicked, self._files_button)
        self.Bind(wx.EVT_BUTTON, lambda _event: self.EndModal(wx.ID_OK), close_button)
        self.Bind(wx.EVT_CHAR_HOOK, self._on_key_down)
        wx.CallAfter(self._text.SetFocus)

    @property
    def chat_jid(self) -> str:
        return self._chat.jid

    def set_avatar_path(self, path: Path) -> None:
        self._avatar_path = path
        self._avatar_status = ""
        self._text.SetValue(
            self._format_contact_info(self._chat, self._status, path, self._avatar_status)
        )
        self._text.SetInsertionPoint(0)
        self._describe_button.Enable(self._on_describe_photo is not None)

    def set_avatar_unavailable(self, detail: str) -> None:
        self._avatar_path = None
        self._avatar_status = detail
        self._text.SetValue(
            self._format_contact_info(
                self._chat,
                self._status,
                self._avatar_path,
                self._avatar_status,
            )
        )
        self._text.SetInsertionPoint(0)
        self._describe_button.Enable(False)

    @classmethod
    def _format_contact_info(
        cls,
        chat: Chat,
        status: str,
        avatar_path: Path | None = None,
        avatar_status: str = "",
    ) -> str:
        lines = [
            f"Nombre: {chat.name}",
            f"Tipo: {'grupo' if chat.is_group else 'contacto'}",
        ]
        if status:
            lines.append(f"Estado: {status}")
        phone = cls._phone_from_jid(chat.jid)
        if phone:
            lines.append(f"Número: {phone}")
        if chat.custom_name:
            lines.append(f"Nombre personalizado: {chat.custom_name}")
        if chat.notifications_muted:
            lines.append("Notificaciones: silenciadas")
        if chat.is_group and chat.group_member_count:
            lines.append(f"Participantes: {chat.group_member_count}")

        lines.extend(
            (
                "",
                (
                    "Foto de perfil: lista para describir con RayoAI"
                    if avatar_path is not None
                    else f"Foto de perfil: {avatar_status or 'pendiente de consulta'}"
                ),
                "Mensaje de estado: no disponible por ahora",
            )
        )
        return "\n".join(lines)

    def _on_describe_photo_clicked(self, _event: wx.CommandEvent) -> None:
        if self._avatar_path is None or self._on_describe_photo is None:
            return

        self._on_describe_photo(self._avatar_path)

    def _on_open_statistics_clicked(self, _event: wx.CommandEvent) -> None:
        if self._on_open_statistics is not None:
            self._on_open_statistics()

    def _on_open_starred_clicked(self, _event: wx.CommandEvent) -> None:
        if self._on_open_starred is not None:
            self._on_open_starred()

    def _on_open_files_clicked(self, _event: wx.CommandEvent) -> None:
        if self._on_open_files is not None:
            self._on_open_files()

    def _on_key_down(self, event: wx.KeyEvent) -> None:
        if event.GetKeyCode() == wx.WXK_ESCAPE:
            self.EndModal(wx.ID_CANCEL)
            return
        event.Skip()

    @staticmethod
    def _phone_from_jid(jid: str) -> str:
        local = jid.split("@", 1)[0].strip()
        if not local.startswith("+"):
            return ""
        return local
