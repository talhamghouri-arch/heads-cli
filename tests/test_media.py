"""Image attachment validation, persistence, and token accounting."""

from __future__ import annotations

import base64
import tempfile
import unittest
from pathlib import Path

from heads.context import estimate_message_tokens
from heads.media import (
    IMAGE_TOKEN_ESTIMATE,
    MAX_IMAGES,
    ImageError,
    attachment_from_bytes,
    decode_base64,
    describe,
    image_path_from_text,
    load_image,
    normalize_images,
)
from heads.session import Session

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff" + b"\x00" * 32
GIF = b"GIF89a" + b"\x00" * 32


class MediaTests(unittest.TestCase):
    def test_sniffs_supported_formats(self):
        self.assertEqual(attachment_from_bytes(PNG, "a.png")["media_type"], "image/png")
        self.assertEqual(attachment_from_bytes(JPEG, "a.jpg")["media_type"], "image/jpeg")
        self.assertEqual(attachment_from_bytes(GIF, "a.gif")["media_type"], "image/gif")

    def test_rejects_non_images(self):
        with self.assertRaises(ImageError):
            attachment_from_bytes(b"not an image", "notes.txt")

    def test_rejects_empty_payload(self):
        with self.assertRaises(ImageError):
            attachment_from_bytes(b"", "empty.png")

    def test_defaults_media_type_from_magic_bytes(self):
        attachment = attachment_from_bytes(PNG, "pasted")
        self.assertEqual(attachment["media_type"], "image/png")
        self.assertEqual(attachment["name"], "pasted")

    def test_names_are_sanitized(self):
        attachment = attachment_from_bytes(PNG, "..\\..\\evil\x07.png")
        self.assertEqual(attachment["name"], "evil.png")

    def test_load_image_relative_to_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "shot.png").write_bytes(PNG)
            attachment = load_image("shot.png", root)
            self.assertEqual(attachment["bytes"], len(PNG))
            self.assertEqual(base64.b64decode(attachment["data"]), PNG)

    def test_load_image_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ImageError):
                load_image("missing.png", Path(tmp))

    def test_image_path_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "shot.png").write_bytes(PNG)
            (root / "notes.txt").write_text("hi", encoding="utf-8")
            self.assertIsNotNone(image_path_from_text("shot.png", root))
            self.assertIsNone(image_path_from_text("fix the failing tests", root))
            self.assertIsNone(image_path_from_text("notes.txt", root))

    def test_decode_rejects_invalid_base64(self):
        with self.assertRaises(ImageError):
            decode_base64("not base64!")

    def test_decode_strips_data_url(self):
        encoded = base64.b64encode(PNG).decode("ascii")
        self.assertEqual(decode_base64(f"data:image/png;base64,{encoded}"), PNG)

    def test_normalize_accepts_client_payload(self):
        payload = [
            {
                "name": "a.png",
                "mediaType": "image/png",
                "data": base64.b64encode(PNG).decode("ascii"),
            }
        ]
        normalized = normalize_images(payload)
        self.assertEqual(len(normalized), 1)
        self.assertEqual(normalized[0]["media_type"], "image/png")

    def test_normalize_rejects_too_many(self):
        payload = [
            {"name": f"{i}.png", "data": base64.b64encode(PNG).decode("ascii")}
            for i in range(MAX_IMAGES + 1)
        ]
        with self.assertRaises(ImageError):
            normalize_images(payload)

    def test_describe_includes_name_and_size(self):
        attachment = attachment_from_bytes(PNG, "a.png")
        rendered = describe(attachment)
        self.assertIn("a.png", rendered)
        self.assertIn("PNG", rendered)

    def test_token_estimate_counts_images(self):
        plain = estimate_message_tokens({"role": "user", "content": "hi"})
        with_image = estimate_message_tokens(
            {"role": "user", "content": "hi", "images": [{"name": "a.png", "data": "x"}]}
        )
        self.assertEqual(with_image - plain, IMAGE_TOKEN_ESTIMATE)


class SessionImageTests(unittest.TestCase):
    def test_images_persist_and_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = Session.create(root, "fake", "model")
            attachment = attachment_from_bytes(PNG, "a.png")
            session.append({"role": "user", "content": "look", "images": [attachment]})
            reloaded = Session.load(root, session.id)
            self.assertEqual(len(reloaded.messages), 1)
            self.assertEqual(reloaded.messages[0]["images"][0]["name"], "a.png")

    def test_image_only_message_sets_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = Session.create(Path(tmp), "fake", "model")
            session.append(
                {"role": "user", "content": "", "images": [attachment_from_bytes(PNG, "a.png")]}
            )
            self.assertEqual(session.data["title"], "[1 image]")

    def test_images_ignored_on_assistant_messages(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = Session.create(Path(tmp), "fake", "model")
            session.append({"role": "assistant", "content": "hi", "images": [{"name": "x"}]})
            self.assertNotIn("images", session.messages[0])

    def test_export_mentions_attachment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = Session.create(root, "fake", "model")
            session.append(
                {"role": "user", "content": "look", "images": [attachment_from_bytes(PNG, "a.png")]}
            )
            text = session.export_markdown(root / "out.md").read_text(encoding="utf-8")
            self.assertIn("a.png", text)


if __name__ == "__main__":
    unittest.main()
