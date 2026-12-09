from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from cliente_xmpp.media import downloads
from cliente_xmpp.media.downloads import delete_local_media_file, media_description
from cliente_xmpp.media.sound_stickers import (
    is_sound_sticker_message,
    looks_like_sound_sticker,
    sound_sticker_audio_path,
    sound_sticker_display_text,
    unpack_sound_sticker,
)
from cliente_xmpp.models.chat import Message
from cliente_xmpp.storage.manager import StorageManager, _path_key
from cliente_xmpp.storage.message_store import StorageMediaRecord
from cliente_xmpp.xmpp.client import BridgeXmppClient

# Fictitious media: a minimal WebP/Ogg header is enough for the package validation.
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 ficticio"
OGG = b"OggS\x00ficticio-audio"
PACKAGE_NAME = "a" * 64 + ".cansoundsticker"


def build_package(
    *,
    metadata: dict | None = None,
    entries: dict[str, bytes] | None = None,
) -> bytes:
    meta = {
        "version": 1,
        "sticker": "sticker.webp",
        "sticker_mime": "image/webp",
        "audio": "audio.ogg",
        "audio_mime": "audio/ogg; codecs=opus",
        "seconds": 6,
        "animated": False,
        "lottie": False,
        "description": "gato que saluda",
    }
    if metadata is not None:
        meta.update(metadata)
    files = {"metadata.json": json.dumps(meta).encode(), "sticker.webp": WEBP, "audio.ogg": OGG}
    if entries is not None:
        files = entries
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def sound_message(**changes) -> Message:
    values = {
        "chat_jid": "contacto@whatsapp.example.test",
        "sender_jid": "contacto@whatsapp.example.test",
        "body": "Sticker con sonido: gato que saluda",
        "media_url": f"https://upload.example.test/x/{PACKAGE_NAME}",
        "media_kind": "file",
        "media_mime": "application/x-can-sound-sticker",
        "media_filename": PACKAGE_NAME,
        "is_sticker": True,
    }
    values.update(changes)
    return Message(**values)


class SoundStickerDetectionTests(unittest.TestCase):
    def test_detects_by_mime_filename_or_url(self) -> None:
        self.assertTrue(looks_like_sound_sticker(media_mime="application/x-can-sound-sticker"))
        self.assertTrue(looks_like_sound_sticker(media_filename=PACKAGE_NAME.upper()))
        self.assertTrue(
            looks_like_sound_sticker(media_url=f"https://upload.example.test/x/{PACKAGE_NAME}")
        )
        self.assertFalse(looks_like_sound_sticker(media_filename="sticker.webp"))
        self.assertFalse(looks_like_sound_sticker(media_mime="application/zip"))

    def test_display_text_is_explicit_and_not_duplicated(self) -> None:
        self.assertEqual(sound_sticker_display_text(""), "Sticker con sonido")
        self.assertEqual(sound_sticker_display_text("gato"), "Sticker con sonido: gato")
        self.assertEqual(
            sound_sticker_display_text("Sticker con sonido: gato"),
            "Sticker con sonido: gato",
        )
        self.assertEqual(sound_sticker_display_text("Sticker: gato"), "Sticker con sonido: gato")

    def test_incoming_xmpp_sticker_is_announced_with_sound(self) -> None:
        text = BridgeXmppClient._message_body_for_display(
            "gato que saluda",
            f"https://upload.example.test/x/{PACKAGE_NAME}",
            "file",
            PACKAGE_NAME,
            is_sticker=True,
        )
        self.assertEqual(text, "Sticker con sonido: gato que saluda")
        plain = BridgeXmppClient._message_body_for_display(
            "gato", "https://upload.example.test/x/b.webp", "image", "b.webp", is_sticker=True
        )
        self.assertEqual(plain, "Sticker: gato")


class SoundStickerLabelTests(unittest.TestCase):
    def test_label_keeps_the_sound_with_or_without_a_user_description(self) -> None:
        self.assertEqual(
            media_description(sound_message(body="Sticker con sonido")), "Sticker con sonido"
        )
        described = sound_message(body="Sticker con sonido", media_alt_text="cara triste")
        self.assertEqual(media_description(described), "Sticker con sonido: cara triste")
        remote = sound_message(body="Sticker con sonido: gato que saluda")
        self.assertEqual(media_description(remote), "Sticker con sonido: gato que saluda")

    def test_plain_sticker_label_is_unchanged(self) -> None:
        plain = sound_message(
            media_mime="image/webp",
            media_filename="b.webp",
            media_url="https://upload.example.test/b.webp",
            media_kind="image",
            body="Sticker",
            media_alt_text="cara triste",
        )
        self.assertEqual(media_description(plain), "Sticker: cara triste")


class SoundStickerUnpackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write_package(self, data: bytes, name: str = PACKAGE_NAME) -> Path:
        path = self.root / name
        path.write_bytes(data)
        return path

    def test_extracts_image_and_audio_and_removes_package(self) -> None:
        source = self.write_package(build_package())
        sound = unpack_sound_sticker(source)
        self.assertIsNotNone(sound)
        assert sound is not None
        self.assertEqual(sound.image, source.with_suffix(".webp"))
        self.assertEqual(sound.audio.name, f"{source.stem}.sound.ogg")
        self.assertEqual(sound.image.read_bytes(), WEBP)
        self.assertEqual(sound.audio.read_bytes(), OGG)
        self.assertEqual((sound.description, sound.seconds), ("gato que saluda", 6))
        self.assertFalse(source.exists())
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), sorted(
            [sound.image.name, sound.audio.name]
        ))

    def test_never_overwrites_an_existing_plain_sticker(self) -> None:
        source = self.write_package(build_package())
        existing = source.with_suffix(".webp")
        existing.write_bytes(b"otro mensaje")
        sound = unpack_sound_sticker(source)
        assert sound is not None
        self.assertEqual(existing.read_bytes(), b"otro mensaje")
        self.assertNotEqual(sound.image, existing)
        self.assertEqual(sound.audio.name, f"{sound.image.stem}.sound.ogg")

    def test_rejects_unsafe_or_inconsistent_packages_without_leftovers(self) -> None:
        bad_packages = {
            "ruta": build_package(metadata={"sticker": "../sticker.webp"}),
            "version": build_package(metadata={"version": 2}),
            "audio": build_package(
                entries={
                    "metadata.json": json.dumps(
                        {"version": 1, "sticker": "sticker.webp", "audio": "audio.ogg"}
                    ).encode(),
                    "sticker.webp": WEBP,
                    "audio.ogg": b"no es ogg",
                }
            ),
            "imagen": build_package(
                entries={
                    "metadata.json": json.dumps(
                        {"version": 1, "sticker": "sticker.webp", "audio": "audio.ogg"}
                    ).encode(),
                    "sticker.webp": b"no es webp",
                    "audio.ogg": OGG,
                }
            ),
            "faltante": build_package(
                entries={
                    "metadata.json": json.dumps(
                        {"version": 1, "sticker": "sticker.webp", "audio": "audio.ogg"}
                    ).encode(),
                    "sticker.webp": WEBP,
                }
            ),
            "no-zip": b"texto plano",
        }
        for label, data in bad_packages.items():
            with self.subTest(label):
                source = self.write_package(data, f"{label}.cansoundsticker")
                self.assertIsNone(unpack_sound_sticker(source))
                self.assertTrue(source.exists())
                self.assertEqual(
                    [p.name for p in self.root.iterdir() if p.stem.startswith(label)],
                    [source.name],
                )

    def test_audio_path_belongs_only_to_downloaded_sound_stickers(self) -> None:
        sound = unpack_sound_sticker(self.write_package(build_package()))
        assert sound is not None
        message = sound_message(media_local_path=str(sound.image))
        self.assertTrue(is_sound_sticker_message(message))
        self.assertEqual(sound_sticker_audio_path(message), sound.audio)
        plain = sound_message(
            media_mime="image/webp",
            media_filename="b.webp",
            media_url="https://upload.example.test/b.webp",
            media_local_path=str(sound.image),
        )
        self.assertIsNone(sound_sticker_audio_path(plain))
        message.retracted = True
        self.assertIsNone(sound_sticker_audio_path(message))


class SoundStickerLifecycleTests(unittest.TestCase):
    def test_retraction_deletes_image_and_audio_inside_managed_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch.object(downloads, "DOWNLOADS_DIR", root):
                sound = unpack_sound_sticker(_write(root / PACKAGE_NAME, build_package()))
                assert sound is not None
                message = sound_message(media_local_path=str(sound.image))
                deleted, error = delete_local_media_file(message, managed_only=True)
            self.assertIsNone(error)
            self.assertEqual(deleted, sound.image)
            self.assertFalse(sound.image.exists())
            self.assertFalse(sound.audio.exists())
            self.assertEqual(message.media_local_path, "")

    def test_storage_cleanup_treats_audio_as_referenced(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            sound = unpack_sound_sticker(_write(Path(temp_dir) / PACKAGE_NAME, build_package()))
            assert sound is not None
            record = StorageMediaRecord(
                account_jid="yo@example.test",
                chat_jid="contacto@whatsapp.example.test",
                local_path=str(sound.image),
                media_kind="file",
                is_sticker=True,
            )
            by_path = StorageManager._media_records_by_path([record])
            self.assertIs(by_path[_path_key(sound.audio)], record)
            self.assertIs(by_path[_path_key(sound.image)], record)


def _write(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    return path


if __name__ == "__main__":
    unittest.main()
