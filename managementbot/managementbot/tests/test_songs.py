"""Unit tests for the userbot song module (!find / !play) pure helpers."""
import os
import tempfile
import unittest
from datetime import datetime, timedelta

from telethon.tl.types import Document, MessageMediaDocument

from modules import songs
from tiers import _now as tiers_now


class _Doc:
    def __init__(self, doc_id, ah, fr, name="song"):
        self.id = doc_id
        self.access_hash = ah
        self.file_reference = fr


class _Media:
    def __init__(self, doc):
        self.document = doc


class TestSongsHelpers(unittest.TestCase):
    def test_norm_query(self):
        self.assertEqual(songs.norm_query("  Main   Hoon   Na "), "main hoon na")
        self.assertEqual(songs.norm_query(None), "")
        self.assertEqual(songs.norm_query("365"), "365")

    def test_fmt_duration(self):
        self.assertEqual(songs.fmt_duration(154), "2:34")
        self.assertEqual(songs.fmt_duration(7), "0:07")
        self.assertEqual(songs.fmt_duration(None), "?:??")
        self.assertEqual(songs.fmt_duration(0), "?:??")
        self.assertEqual(songs.fmt_duration("bad"), "?:??")

    def test_safe_key(self):
        self.assertEqual(songs._safe_key("Main Hoon Na!"), "main_hoon_na")
        self.assertEqual(songs._safe_key(""), "song")
        self.assertEqual(len(songs._safe_key("x" * 200)), 80)

    def test_caption_premium_none(self):
        db = type("DB", (), {"is_platform_owner": lambda s, u: False,
                             "is_dynamic_owner": lambda s, u: False,
                             "premium_until": lambda s, u: None,
                             "trial_started_at": lambda s, u: None})()
        inst = type("I", (), {"db": db, "owner_id": 123})()
        self.assertEqual(songs._song_caption(inst), songs.FREE_CAPTION)

    def test_caption_active_premium_empty(self):
        db = type("DB", (), {
            "is_platform_owner": lambda s, u: False,
            "is_dynamic_owner": lambda s, u: False,
            "premium_until": lambda s, u: (tiers_now() + timedelta(days=5)).isoformat(),
            "trial_started_at": lambda s, u: None})()
        inst = type("I", (), {"db": db, "owner_id": 123})()
        self.assertEqual(songs._song_caption(inst), "")

    def test_caption_none_db_watermark_fallback(self):
        inst = type("I", (), {"db": None, "owner_id": 123})()
        self.assertEqual(songs._song_caption(inst), songs.FREE_CAPTION)

    def test_media_cache_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            old_root = songs.CACHE_DIR_NAME
            songs._cache_root = lambda: td
            try:
                doc = _Doc(123456, 987654321, b"ref-bytes")
                self.assertTrue(songs._media_save("main hoon na",
                                                  _Media(doc), "T", "P", 5))
                got = songs._media_load("MAIN HOON NA")
                self.assertIsNotNone(got)
                self.assertEqual(got["input"].id, 123456)
                self.assertEqual(got["input"].access_hash, 987654321)
                self.assertEqual(got["input"].file_reference, b"ref-bytes")
                self.assertEqual(got["title"], "T")
                self.assertEqual(got["performer"], "P")
                self.assertEqual(got["duration"], 5)
                self.assertIsNone(songs._media_load("kuch aur"))
            finally:
                songs.CACHE_DIR_NAME = old_root

    def test_cleanup_audio(self):
        with tempfile.TemporaryDirectory() as td:
            songs._cache_root = lambda: td
            with open(os.path.join(td, "song_abc.mp3"), "w") as fh:
                fh.write("x")
            with open(os.path.join(td, "abc.json"), "w") as fh:
                fh.write("{}")
            songs._cleanup_audio("abc")
            self.assertFalse(os.path.exists(os.path.join(td, "song_abc.mp3")))
            self.assertTrue(os.path.exists(os.path.join(td, "abc.json")))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()