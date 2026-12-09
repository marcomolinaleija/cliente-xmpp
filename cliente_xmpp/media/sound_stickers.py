"""WhatsApp sound stickers delivered by the bridge as one bounded package.

The bridge sends ``<sha256>.cansoundsticker``: an uncompressed ZIP with ``metadata.json``,
``sticker.<ext>`` and ``audio.<ext>``. Once downloaded, the client extracts the sticker image
(the message's local media path, like any sticker) and keeps its audio next to it as
``<image stem>.sound<ext>``, so the pair shares the message identity and lifecycle.
"""

from __future__ import annotations

import json
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlparse

from cliente_xmpp.media.stickers import convert_lottie_sticker_package
from cliente_xmpp.models.chat import Message

SOUND_STICKER_EXTENSION = ".cansoundsticker"
SOUND_STICKER_MIME = "application/x-can-sound-sticker"
MAX_SOUND_STICKER_PACKAGE_BYTES = 12 * 1024 * 1024
MAX_SOUND_STICKER_IMAGE_BYTES = 6 * 1024 * 1024
MAX_SOUND_STICKER_AUDIO_BYTES = 4 * 1024 * 1024
MAX_SOUND_STICKER_METADATA_BYTES = 16 * 1024
MAX_SOUND_STICKER_ENTRIES = 8
MAX_DESCRIPTION_CHARS = 1000

# Fixed names only: the package never decides where files are written.
_IMAGE_NAMES = {"sticker.webp": ".webp", "sticker.png": ".png", "sticker.was": ".was"}
_AUDIO_NAMES = {
    "audio.ogg": ".ogg",
    "audio.opus": ".opus",
    "audio.m4a": ".m4a",
    "audio.mp3": ".mp3",
}
SOUND_AUDIO_SUFFIXES = tuple(dict.fromkeys(_AUDIO_NAMES.values()))


@dataclass(frozen=True, slots=True)
class SoundSticker:
    image: Path
    audio: Path
    description: str = ""
    seconds: int = 0


def looks_like_sound_sticker(
    *,
    media_mime: str = "",
    media_filename: str = "",
    media_url: str = "",
) -> bool:
    mime = media_mime.partition(";")[0].strip().casefold()
    if mime == SOUND_STICKER_MIME:
        return True
    names = [media_filename.strip()]
    if media_url:
        names.append(PurePosixPath(unquote(urlparse(media_url).path)).name)
    return any(name.casefold().endswith(SOUND_STICKER_EXTENSION) for name in names if name)


def is_sound_sticker_message(message: Message) -> bool:
    return looks_like_sound_sticker(
        media_mime=message.media_mime,
        media_filename=message.media_filename,
        media_url=message.media_url,
    )


def sound_sticker_display_text(description: str = "") -> str:
    description = description.strip()
    for prefix in ("sticker con sonido: ", "sticker: "):
        if description.casefold().startswith(prefix):
            description = description[len(prefix) :].strip()
    if not description or description.casefold() in {"sticker", "sticker con sonido"}:
        return "Sticker con sonido"
    return f"Sticker con sonido: {description}"


def sound_audio_candidates(image: Path) -> tuple[Path, ...]:
    return tuple(image.with_name(f"{image.stem}.sound{suffix}") for suffix in SOUND_AUDIO_SUFFIXES)


def sound_sticker_audio_path(message: Message) -> Path | None:
    """Return the extracted audio of a downloaded sound sticker, if it is present."""
    if message.retracted or not message.media_local_path:
        return None
    if not is_sound_sticker_message(message):
        return None
    image = Path(message.media_local_path)
    for candidate in sound_audio_candidates(image):
        if candidate.is_file():
            return candidate
    return None


def unpack_sound_sticker(source: Path) -> SoundSticker | None:
    """Validate and extract a sound-sticker package next to itself.

    Returns ``None`` when the package is invalid; nothing partial is left behind. The package is
    removed once both files are in place, because the extracted pair fully replaces it.
    """
    try:
        if not source.is_file() or source.stat().st_size > MAX_SOUND_STICKER_PACKAGE_BYTES:
            return None
        if not zipfile.is_zipfile(source):
            return None
        with zipfile.ZipFile(source) as archive:
            infos = archive.infolist()
            if not infos or len(infos) > MAX_SOUND_STICKER_ENTRIES:
                return None
            by_name = {info.filename: info for info in infos}
            if len(by_name) != len(infos) or any(info.flag_bits & 0x1 for info in infos):
                return None
            metadata = _read_metadata(archive, by_name)
            if metadata is None:
                return None
            image_name, audio_name, description, seconds = metadata
            image_info, audio_info = by_name.get(image_name), by_name.get(audio_name)
            if image_info is None or audio_info is None:
                return None
            if not 0 < image_info.file_size <= MAX_SOUND_STICKER_IMAGE_BYTES:
                return None
            if not 0 < audio_info.file_size <= MAX_SOUND_STICKER_AUDIO_BYTES:
                return None
            image_data = archive.read(image_info)
            audio_data = archive.read(audio_info)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, RuntimeError):
        return None

    if not _valid_image(image_name, image_data) or not _valid_audio(audio_name, audio_data):
        return None

    # Never reuse another message's file: a plain sticker with the same hash may already exist.
    written: list[Path] = []
    try:
        image_path = _free_path(source.with_suffix(_IMAGE_NAMES[image_name]))
        _write_atomically(image_path, image_data)
        written.append(image_path)
        if image_name == "sticker.was":
            rendered = convert_lottie_sticker_package(image_path)
            if rendered is None:
                raise ValueError("El sticker Lottie no se pudo representar.")
            if rendered != image_path:
                written.append(rendered)
            image_path.unlink(missing_ok=True)
            image_path = rendered
        audio_path = image_path.with_name(f"{image_path.stem}.sound{_AUDIO_NAMES[audio_name]}")
        _write_atomically(audio_path, audio_data)
        written.append(audio_path)
    except (OSError, ValueError, RuntimeError):  # FileExistsError is an OSError
        for path in written:
            path.unlink(missing_ok=True)
        return None

    if source != image_path:
        source.unlink(missing_ok=True)
    return SoundSticker(
        image=image_path, audio=audio_path, description=description, seconds=seconds
    )


def _read_metadata(
    archive: zipfile.ZipFile,
    by_name: dict[str, zipfile.ZipInfo],
) -> tuple[str, str, str, int] | None:
    info = by_name.get("metadata.json")
    if info is None or not 0 < info.file_size <= MAX_SOUND_STICKER_METADATA_BYTES:
        return None
    data = json.loads(archive.read(info).decode("utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        return None
    image_name, audio_name = data.get("sticker"), data.get("audio")
    if image_name not in _IMAGE_NAMES or audio_name not in _AUDIO_NAMES:
        return None
    description = data.get("description", "")
    if not isinstance(description, str):
        description = ""
    description = description.strip()[:MAX_DESCRIPTION_CHARS]
    seconds = data.get("seconds", 0)
    seconds = seconds if isinstance(seconds, int) and 0 <= seconds <= 3600 else 0
    return image_name, audio_name, description, seconds


def _valid_image(name: str, data: bytes) -> bool:
    if name == "sticker.webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if name == "sticker.png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    return data.startswith(b"PK")


def _valid_audio(name: str, data: bytes) -> bool:
    if name in {"audio.ogg", "audio.opus"}:
        return data.startswith(b"OggS")
    return len(data) >= 4


def _free_path(path: Path) -> Path:
    def taken(candidate: Path) -> bool:
        stems = (candidate, candidate.with_suffix(".webp"), *sound_audio_candidates(candidate))
        return any(item.exists() for item in stems)

    if not taken(path):
        return path
    for index in range(1, 1000):
        candidate = path.with_name(f"{path.stem} ({index}){path.suffix}")
        if not taken(candidate):
            return candidate
    raise FileExistsError(f"No se pudo generar un nombre para {path}")


def _write_atomically(path: Path, data: bytes) -> None:
    temp = path.with_name(f"{path.name}.part")
    try:
        temp.write_bytes(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
