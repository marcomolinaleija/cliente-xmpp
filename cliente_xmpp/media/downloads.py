from __future__ import annotations

import mimetypes
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen

from cliente_xmpp.config.settings import APP_DIR
from cliente_xmpp.formatting import format_duration
from cliente_xmpp.media.links import is_link_preview, link_description
from cliente_xmpp.media.sound_stickers import (
    is_sound_sticker_message,
    sound_sticker_audio_path,
    sound_sticker_display_text,
)
from cliente_xmpp.models.chat import Message

DOWNLOADS_DIR = APP_DIR / "downloads"
CHUNK_SIZE = 1024 * 256
DEFAULT_TIMEOUT_SECONDS = 30
ALBUM_PHOTO_WINDOW_SECONDS = 30
ALBUM_PHOTO_PATTERN = re.compile(
    r"^\s*[aá]lbum:\s*(\d+)\s+(?:photos|fotos)\s*$",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class DownloadedMedia:
    path: Path
    size: int
    mime: str
    filename: str


def has_media(message: Message) -> bool:
    return bool(message.media_url or message.audio_url)


def can_describe_with_rayoai(message: Message) -> bool:
    return (
        has_media(message)
        and not is_link_preview(message)
        and (message.media_kind in {"image", "video"} or message.is_sticker)
    )


def album_photo_count(message: Message) -> int:
    match = ALBUM_PHOTO_PATTERN.fullmatch(message.body)
    if match is None:
        return 0
    return int(match.group(1))


def album_photo_messages(messages: list[Message], album: Message) -> list[Message]:
    """Return the consecutive photos announced by a Slidge album marker."""
    expected_count = album_photo_count(album)
    if expected_count <= 0:
        return []

    album_index = next(
        (
            index
            for index, candidate in enumerate(messages)
            if candidate is album
            or (
                album.message_id
                and candidate.message_id == album.message_id
                and candidate.chat_jid == album.chat_jid
            )
        ),
        -1,
    )
    if album_index < 0:
        return []

    photos: list[Message] = []
    for candidate in messages[album_index + 1 :]:
        elapsed = (candidate.sent_at - album.sent_at).total_seconds()
        if elapsed < 0:
            continue
        if elapsed > ALBUM_PHOTO_WINDOW_SECONDS:
            break
        if (
            candidate.chat_jid != album.chat_jid
            or candidate.outgoing != album.outgoing
            or candidate.sender_jid.casefold() != album.sender_jid.casefold()
            or candidate.media_kind != "image"
            or candidate.is_sticker
            or candidate.retracted
            or not candidate.media_url
        ):
            break

        photos.append(candidate)
        if len(photos) == expected_count:
            return photos

    return []


def media_url(message: Message) -> str:
    return message.media_url or message.audio_url


def media_filename(message: Message) -> str:
    if message.media_filename:
        return sanitize_filename(message.media_filename)

    url = media_url(message)
    parsed_name = unquote(Path(urlparse(url).path).name) if url else ""
    if parsed_name:
        return sanitize_filename(parsed_name)

    extension = mimetypes.guess_extension(message.media_mime or "") or ""
    prefix = message.media_kind or "archivo"
    return sanitize_filename(f"{prefix}{extension}")


def media_display_name(message: Message) -> str:
    filename = media_filename(message)
    return filename or "archivo"


def is_opaque_media_filename(filename: str) -> bool:
    """Reconoce los nombres hash que el bridge genera para notas de video."""
    path = Path(filename)
    return bool(re.fullmatch(r"[0-9a-f]{64}", path.stem, flags=re.IGNORECASE))


_TECHNICAL_MEDIA_STEM = re.compile(
    r"(?:sticker-)?(?:[0-9a-f]{16,}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})",
    flags=re.IGNORECASE,
)
_LEGACY_MEDIA_QUOTE = re.compile(
    r"^(?P<label>Foto|Imagen|Video|Archivo|Sticker):\s*(?P<name>[^,]+?)"
    r"(?:,\s*(?P<size>\d+(?:[.,]\d+)?\s*(?:B|KB|MB|GB)))?$",
    flags=re.IGNORECASE,
)


def is_technical_media_filename(filename: str) -> bool:
    """Reconoce nombres generados (hash, UUID o ID de WhatsApp) sin valor para leer."""
    stem = Path(filename.strip()).stem
    return bool(stem) and bool(_TECHNICAL_MEDIA_STEM.fullmatch(stem))


def humanize_reply_quote(quote: str) -> str:
    """Convierte la cita de un adjunto con nombre técnico en una referencia legible.

    Las fotos de WhatsApp llegan con nombres hash. Al citarlas, el cuerpo técnico
    «Foto: 3eb0…jpg, 80 KB» se leía como un identificador interno.
    """
    match = _LEGACY_MEDIA_QUOTE.fullmatch(quote.strip())
    if match is None or not is_technical_media_filename(match["name"]):
        return quote
    label = match["label"].casefold()
    label = {"imagen": "foto", "archivo": "archivo"}.get(label, label)
    size = match["size"]
    return f"{label}, {size}" if size else label


def media_size_label(size: int) -> str:
    if size <= 0:
        return "peso desconocido"

    units = ("B", "KB", "MB", "GB")
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}"
        value /= 1024

    return f"{size} B"


def media_description(message: Message) -> str:
    if is_link_preview(message):
        return link_description(message)

    alt_text = message.media_alt_text.strip()
    if message.is_sticker and is_sound_sticker_message(message):
        # The sound must stay audible in the label, whatever description replaces the text.
        return sound_sticker_display_text(alt_text or message.body)

    if alt_text and (message.is_sticker or message.media_kind == "image"):
        label = "Sticker" if message.is_sticker else "Foto"
        return f"{label}: {alt_text}"

    if message.is_sticker:
        body = message.body.strip()
        if body.casefold().startswith("sticker: "):
            return body
        return "Sticker"

    if message.media_kind == "audio":
        if message.media_duration_seconds > 0:
            return f"voz, {format_duration(message.media_duration_seconds)}"

        return "voz"

    if message.media_kind == "video" and is_opaque_media_filename(media_filename(message)):
        return f"Nota de video, {media_size_label(message.media_size)}"

    # WhatsApp/Slidge suele asignar a las fotos nombres tecnicos (hashes o IDs)
    # que no aportan nada al usuario. El nombre remoto se conserva en Message
    # para descargar, reenviar y deduplicar, pero no forma parte de la etiqueta
    # visible ni accesible de una imagen.
    if message.media_kind == "image":
        return f"foto, {media_size_label(message.media_size)}"

    kind = {
        "audio": "audio",
        "video": "video",
        "file": "archivo",
    }.get(message.media_kind, "archivo")
    return f"{kind}, {media_display_name(message)}, {media_size_label(message.media_size)}"


def audio_description(message: Message) -> str:
    if message.media_duration_seconds > 0:
        return f"Mensaje de voz, {format_duration(message.media_duration_seconds)}"

    return "Mensaje de voz"


def local_media_path(message: Message) -> Path | None:
    if not message.media_local_path:
        return None

    path = Path(message.media_local_path)
    if path.exists():
        return path

    return None


def delete_local_media_file(
    message: Message,
    *,
    managed_only: bool = False,
) -> tuple[Path | None, OSError | None]:
    """Delete the exact local file associated with a retracted message.

    The model path is cleared even when the file has already disappeared or Windows
    refuses the deletion.  That prevents a deleted message from remaining playable.
    """
    raw_path = message.media_local_path
    if not raw_path:
        return None, None

    path = Path(raw_path)
    # A sound sticker's audio is part of the same local copy as its image.
    companion = sound_sticker_audio_path(message)
    if managed_only:
        managed_roots = (DOWNLOADS_DIR, APP_DIR / "clipboard")

        def is_managed(candidate: Path) -> bool:
            resolved = candidate.resolve(strict=False)
            return any(
                resolved == root.resolve(strict=False)
                or root.resolve(strict=False) in resolved.parents
                for root in managed_roots
            )

        if not is_managed(path):
            return None, None
        if companion is not None and not is_managed(companion):
            companion = None
    message.media_local_path = ""
    try:
        path.unlink(missing_ok=True)
        if companion is not None and not companion.is_symlink():
            companion.unlink(missing_ok=True)
    except OSError as exc:
        return path, exc
    return path, None


def download_media(
    message: Message,
    account_jid: str,
    *,
    maximum_bytes: int | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> DownloadedMedia:
    url = media_url(message)
    if not url:
        raise ValueError("El mensaje no tiene URL de archivo.")
    if maximum_bytes is not None and urlparse(url).scheme.lower() not in {"http", "https"}:
        raise ValueError("El adjunto no tiene una dirección HTTP válida.")

    target_dir = (
        DOWNLOADS_DIR
        / sanitize_filename(account_jid or "cuenta")
        / sanitize_filename(message.chat_jid or "chat")
    )
    if maximum_bytes is not None and any(
        path.is_symlink() or path.is_junction() for path in (target_dir, *target_dir.parents)
    ):
        raise ValueError("El almacenamiento del adjunto contiene enlaces.")
    target_dir.mkdir(parents=True, exist_ok=True)
    target_path = unique_path(target_dir / media_filename(message))
    temp_path = target_path.with_name(f"{target_path.name}.part")

    request = Request(url, headers={"User-Agent": "cliente-xmpp/0.1"})
    try:
        with urlopen(request, timeout=DEFAULT_TIMEOUT_SECONDS) as response:
            mime = str(response.headers.get("Content-Type") or message.media_mime or "")
            size = int(response.headers.get("Content-Length") or 0)
            if size <= 0 and message.media_size > 0:
                size = message.media_size
            if maximum_bytes is not None and size > maximum_bytes:
                raise ValueError("El adjunto supera el tamaño permitido.")
            with temp_path.open("wb") as target:
                total = 0
                if progress:
                    progress(0, size)
                while chunk := response.read(CHUNK_SIZE):
                    total += len(chunk)
                    if maximum_bytes is not None and total > maximum_bytes:
                        raise ValueError("El adjunto supera el tamaño permitido.")
                    target.write(chunk)
                    if progress:
                        progress(total, size)

        actual_size = temp_path.stat().st_size
        if actual_size <= 0:
            raise OSError("El servidor devolvio un archivo vacio.")
        if size > 0 and actual_size != size:
            raise OSError(
                f"La descarga quedo incompleta: se esperaban {size} bytes y llegaron {actual_size}."
            )
        if progress:
            progress(actual_size, size or actual_size)
        temp_path.replace(target_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise

    return DownloadedMedia(
        path=target_path,
        size=size or actual_size,
        mime=mime,
        filename=target_path.name,
    )


def sanitize_upload_filename(filename: str) -> str:
    """Normalize a filename for safe HTTP File Upload (XEP-0363) and WhatsApp delivery.

    Removes commas, semicolons, quotes, apostrophes (both ASCII and typographic),
    and normalizes unsafe characters while preserving extensions and accents.
    """
    raw_path = Path(filename.strip().replace("\\", "/"))
    raw_name = raw_path.name or filename.strip()
    if "." in raw_name:
        if raw_name.startswith("."):
            stem = ""
            suffix = raw_name
        else:
            stem, suffix = raw_name.rsplit(".", 1)
            suffix = f".{suffix}"
    else:
        stem, suffix = raw_name, ""

    stem = unicodedata.normalize("NFC", stem)
    # Strip quotes and apostrophes (ASCII and typographic like ’)
    stem = re.sub(r"['\"’‘‚‛“”„‟`´]+", "", stem)
    # Strip commas and semicolons which break Content-Disposition and header parsing
    stem = re.sub(r"[,;]+", "", stem)
    # Convert typographic dashes/minuses to ASCII hyphen
    stem = re.sub(r"[–—―−]", "-", stem)
    # Replace filesystem, URL, and control unsafe characters with underscore
    stem = re.sub(r'[\x00-\x1f\x7f-\x9f\\/:*?<>|\"#%&+{}~^]+', "_", stem)
    # Suffix: clean to safe alphanumeric + dot
    suffix = re.sub(r"[^a-zA-Z0-9.]", "", suffix)
    if not suffix.strip("."):
        suffix = ""
    # Collapse multiple spaces and underscores
    stem = re.sub(r" +", " ", stem)
    stem = re.sub(r"_+", "_", stem)
    stem = stem.strip(" ._-")
    if not stem:
        stem = "archivo"
    stem = stem[:200].rstrip(" ._-")
    return f"{stem}{suffix}"


def sanitize_filename(value: str) -> str:
    value = unquote(value).strip().replace("\\", "_").replace("/", "_")
    value = re.sub(r"[\x00-\x1f<>:\"|?*]+", "_", value)
    value = value.strip(" .")
    return value[:180] or "archivo"


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path

    stem = path.stem
    suffix = path.suffix
    for index in range(1, 1000):
        candidate = path.with_name(f"{stem} ({index}){suffix}")
        if not candidate.exists():
            return candidate

    raise FileExistsError(f"No se pudo generar un nombre libre para {path}")
