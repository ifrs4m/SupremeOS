"""Unit tests for the !instalink auto IG->video module.

Covers: URL/shortcode/kind extraction, canonical URL building, group `-c`
marker gating, DM auto-convert gating, caption extraction (DM before-link /
group after-marker), owner-only rule (event.out), global on/off respect,
per-chat cooldown, yt-dlp availability helper, file-id capture/load/cleanup,
and Insta state persistence round-trip.
"""
import asyncio
import unittest
import unittest.mock
import time as time_module
import os
import tempfile

from types import SimpleNamespace

from telethon.tl.types import (Document, DocumentAttributeFilename,
                               DocumentAttributeVideo, MessageMediaDocument)

from modules import insta
from modules.insta import (as_ig_url, cache_path_for, cache_size_info,
                           clear_cache, cooldown_ok, extract_caption,
                           extract_kind, extract_shortcode, extract_url,
                           has_group_marker, should_convert, ytdlp_available)
from modules.state import UserState

REEL = "https://www.instagram.com/reel/AbC123_xyz/"
POST = "https://www.instagram.com/p/DEF456mn/"
SHARE = "https://www.instagram.com/share/reel/GHI789abc/"
SHORT = "https://instagr.am/reels/JKL012/"
MOBILE = "https://m.instagram.com/tv/MNO345_/"


def _ev(text, out=True, is_private=False):
    return SimpleNamespace(text=text, out=out, is_private=is_private, chat_id=1)


def _inst(now=None):
    return SimpleNamespace(_insta_last={})


class ExtrasTests(unittest.TestCase):
    def test_extract_url(self):
        self.assertTrue(extract_url(REEL).startswith("https://www.instagram.com/reel/"))
        self.assertEqual(extract_url(POST), "https://www.instagram.com/p/DEF456mn")
        self.assertEqual(extract_url(SHORT), "https://instagr.am/reels/JKL012")
        self.assertIsNone(extract_url("just some text https://example.com/x"))
        self.assertIsNone(extract_url(""))

    def test_extract_url_includes_glued_query(self):
        self.assertEqual(extract_url(REEL + "?stkn=d3RxMTl4Y3ZjMmZ1"),
                         "https://www.instagram.com/reel/AbC123_xyz/?stkn=d3RxMTl4Y3ZjMmZ1")
        self.assertEqual(extract_url(POST + "?igshid=aqzb"),
                         "https://www.instagram.com/p/DEF456mn/?igshid=aqzb")
        self.assertEqual(extract_url("hi " + REEL + "?utm_source=ig yes"),
                         "https://www.instagram.com/reel/AbC123_xyz/?utm_source=ig")

    def test_caption_drops_glued_query(self):
        self.assertEqual(extract_caption(REEL + "?stkn=d3RxMTl4Y3ZjMmZ1 dekho", True),
                         "dekho")
        self.assertEqual(extract_caption(REEL + "?utm_source=ig&igsh=abc caption", True),
                         "caption")
        self.assertEqual(extract_caption(REEL + "/?igshid=abc v", True), "v")
        self.assertEqual(extract_caption(REEL + "?stkn=x", True), "")

    def test_caption_drops_split_query_token(self):
        # phones sometimes split long links: the ?stkn=... part lands as its
        # own space-separated token right after the link — must not be caption
        self.assertEqual(extract_caption(REEL + " ?stkn=d3RxMTl4Y3ZjMmZ1 dekho", True),
                         "dekho")
        self.assertEqual(extract_caption(f"{REEL} -c ?igsh=meh caption", False),
                         "caption")
        self.assertEqual(extract_caption(f"{REEL} -c maza ?stkn=x hai", False),
                         "maza hai")

    def test_extract_shortcode(self):
        self.assertEqual(extract_shortcode(REEL), "AbC123_xyz")
        self.assertEqual(extract_shortcode(POST), "DEF456mn")
        self.assertEqual(extract_shortcode(SHARE), "GHI789abc")
        self.assertEqual(extract_shortcode(SHORT), "JKL012")
        self.assertEqual(extract_shortcode(MOBILE), "MNO345_")
        self.assertIsNone(extract_shortcode("no link here"))

    def test_extract_kind(self):
        self.assertEqual(extract_kind(REEL), "reel")
        self.assertEqual(extract_kind(POST), "p")
        self.assertEqual(extract_kind(SHARE), "reel")
        self.assertEqual(extract_kind(SHORT), "reels")

    def test_marker(self):
        self.assertTrue(has_group_marker(f"{REEL} -c"))
        self.assertTrue(has_group_marker(f"{REEL}  -C  "))
        self.assertTrue(has_group_marker(f"{REEL} -c look at this"))
        self.assertFalse(has_group_marker(REEL))
        self.assertFalse(has_group_marker(""))

    def test_caption_private_is_after_link(self):
        self.assertEqual(extract_caption(REEL + " maza aa gaya", True), "maza aa gaya")
        self.assertEqual(extract_caption(f"{REEL} dekho ye", True), "dekho ye")
        self.assertEqual(extract_caption(f"hi {REEL} bye", True), "bye")
        self.assertEqual(extract_caption(REEL, True), "")
        self.assertIsInstance(extract_caption(REEL + " x", True), str)

    def test_caption_group_is_after_marker(self):
        self.assertEqual(extract_caption(f"{REEL} -c dekho ye reel", False), "dekho ye reel")
        self.assertEqual(extract_caption(f"{POST} -C  Hello", False), "Hello")
        self.assertEqual(extract_caption(f"{REEL} -c", False), "")
        self.assertEqual(extract_caption(REEL, False), "")
        self.assertEqual(extract_caption("", False), "")

    def test_caption_truncated_to_1024(self):
        cap = extract_caption(REEL + "Hi " * 700, True)
        self.assertLessEqual(len(cap), 1024)

    def test_caption_strips_urls_and_markdown(self):
        self.assertEqual(extract_caption(REEL + " [dekho ye](https://t.me/x)", True),
                         "dekho ye")
        self.assertEqual(extract_caption(REEL + " maza https://t.me/x baat", True),
                         "maza baat")
        self.assertEqual(extract_caption(REEL + " kya mst](https://t.me/x)", True),
                         "kya mst")
        self.assertEqual(extract_caption(REEL + " See](https://t.me/x)", True),
                         "See")
        self.assertEqual(extract_caption(f"{REEL} -c ye dekho https://t.me/x", False),
                         "ye dekho")

    def test_canonical_url(self):
        self.assertEqual(as_ig_url("reel", "AbC123_xyz"),
                         "https://www.instagram.com/reel/AbC123_xyz/")
        self.assertEqual(as_ig_url("p", "DEF456mn"),
                         "https://www.instagram.com/p/DEF456mn/")
        self.assertEqual(as_ig_url("reels", "JKL012"),
                         "https://www.instagram.com/reels/JKL012/")


class ShouldConvertTests(unittest.TestCase):
    def test_dm_outgoing_converts_automatically(self):
        st = SimpleNamespace(insta_auto=True)
        self.assertIsNotNone(should_convert(_ev(REEL, out=True, is_private=True), st))

    def test_dm_outgoing_with_marker_still_converts(self):
        st = SimpleNamespace(insta_auto=True)
        self.assertIsNotNone(should_convert(_ev(f"{REEL} -c", out=True,
                                                is_private=True), st))

    def test_group_without_marker_is_ignored(self):
        st = SimpleNamespace(insta_auto=True)
        self.assertIsNone(should_convert(_ev(REEL, out=True, is_private=False), st))

    def test_group_with_marker_converts(self):
        st = SimpleNamespace(insta_auto=True)
        self.assertEqual(should_convert(_ev(f"{POST} -c", out=True,
                                            is_private=False), st), "DEF456mn")

    def test_incoming_never_converts(self):
        st = SimpleNamespace(insta_auto=True)
        self.assertIsNone(should_convert(_ev(f"{REEL} -c", out=False,
                                             is_private=False), st))
        self.assertIsNone(should_convert(_ev(REEL, out=False,
                                             is_private=True), st))

    def test_toggle_off_blocks_everything(self):
        st = SimpleNamespace(insta_auto=False)
        self.assertIsNone(should_convert(_ev(REEL, out=True, is_private=True), st))
        self.assertIsNone(should_convert(_ev(f"{REEL} -c", out=True,
                                             is_private=False), st))

    def test_non_ig_text_ignored(self):
        st = SimpleNamespace(insta_auto=True)
        self.assertIsNone(should_convert(_ev("hello world https://t.me/x",
                                             out=True, is_private=True), st))


class CooldownTests(unittest.TestCase):
    def test_first_message_ok(self):
        self.assertTrue(cooldown_ok(_inst(), 1))

    def test_recent_message_blocked(self):
        inst = _inst()
        inst._insta_last[1] = 10.0
        self.assertFalse(cooldown_ok(inst, 1, now=10.5))

    def test_expired_cooldown_allowed(self):
        inst = _inst()
        inst._insta_last[1] = 10.0
        self.assertTrue(cooldown_ok(inst, 1, now=10.0 + insta.COOLDOWN_SECS + 1))

    def test_premium_ignores_cooldown(self):
        inst = _inst()
        inst._insta_last[1] = time_module.monotonic()
        self.assertTrue(cooldown_ok(inst, 1, premium=True))


class CacheTests(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.mkdtemp()
        self._env = unittest.mock.patch.dict(
            os.environ, {"IGL_CACHE_DIR": self._d})

    def tearDown(self):
        self._env.stop()
        import shutil
        shutil.rmtree(self._d, ignore_errors=True)

    def test_path_is_shortcode_based(self):
        with self._env:
            p = cache_path_for("AbC123_xyz")
            self.assertEqual(p, os.path.join(self._d, "AbC123_xyz.mp4"))

    def test_size_and_clear(self):
        with self._env:
            p = cache_path_for("AbC123_xyz")
            with open(p, "wb") as fh:
                fh.write(b"0" * 4096)
            n, size = cache_size_info()
            self.assertEqual(n, 1)
            self.assertEqual(size, 4096)
            self.assertEqual(clear_cache(), 1)
            self.assertEqual(cache_size_info()[0], 0)


def _fake_video_media():
    doc = Document(id=123456789, access_hash=987654321,
                   file_reference=b"\x01\x02\x03", date=None,
                   mime_type="video/mp4", size=1024, dc_id=1,
                   attributes=[DocumentAttributeVideo(duration=5, w=720, h=1280,
                                                      supports_streaming=True),
                               DocumentAttributeFilename("ig.mp4")])
    return MessageMediaDocument(document=doc)


class FileRefTests(unittest.TestCase):
    def setUp(self):
        self._d = tempfile.mkdtemp()
        self._env = unittest.mock.patch.dict(
            os.environ, {"IGL_CACHE_DIR": self._d})

    def tearDown(self):
        self._env.stop()
        import shutil
        shutil.rmtree(self._d, ignore_errors=True)

    def test_save_and_load_round_trip(self):
        with self._env:
            self.assertTrue(insta._file_ref_save("SC1", _fake_video_media()))
            got = insta._file_ref_load("SC1")
            self.assertIsNotNone(got)
            d, fr = got
            self.assertEqual(int(d["id"]), 123456789)
            self.assertEqual(int(d["ah"]), 987654321)
            self.assertEqual(fr, b"\x01\x02\x03")

    def test_save_ignores_non_media(self):
        with self._env:
            self.assertFalse(insta._file_ref_save("SC2", None))
            self.assertIsNone(insta._file_ref_load("SC2"))

    def test_clear_removes_sidecar_too(self):
        with self._env:
            self.assertTrue(insta._file_ref_save("SC3", _fake_video_media()))
            self.assertTrue(os.path.exists(insta._sidecar_path("SC3")))
            clear_cache()
            self.assertFalse(os.path.exists(insta._sidecar_path("SC3")))
            self.assertIsNone(insta._file_ref_load("SC3"))

    def test_scheduled_delete_removes_file(self):
        with self._env:
            p = cache_path_for("SC4")
            with open(p, "wb") as fh:
                fh.write(b"x")

            async def main():
                insta._schedule_file_delete(p, 0.01)
                await asyncio.sleep(0.05)

            asyncio.run(main())
            self.assertFalse(os.path.exists(p))

    def test_cleanup_expired_removes_stale_mp4_keeps_sidecar(self):
        with self._env:
            self.assertTrue(insta._file_ref_save("SC5", _fake_video_media()))
            p = cache_path_for("SC5")
            with open(p, "wb") as fh:
                fh.write(b"x")
            old = time_module.time() - insta.FILE_TTL_SECS - 10
            os.utime(p, (old, old))
            insta._cleanup_expired_cache()
            self.assertFalse(os.path.exists(p))
            self.assertIsNotNone(insta._file_ref_load("SC5"))

    def test_cleanup_keeps_fresh_file(self):
        with self._env:
            self.assertTrue(insta._file_ref_save("SC6", _fake_video_media()))
            p = cache_path_for("SC6")
            with open(p, "wb") as fh:
                fh.write(b"x")
            insta._cleanup_expired_cache()
            self.assertTrue(os.path.exists(p))


class YtDlpTests(unittest.TestCase):
    def test_dependency_detection_does_not_raise(self):
        self.assertIsInstance(ytdlp_available(), bool)


class InstaStatePersistenceTests(unittest.TestCase):
    class FakeDB:
        def __init__(self):
            self.settings = {}

        def get_settings(self, owner_id):
            return dict(self.settings.get(owner_id, {}))

        def save_settings(self, owner_id, data):
            self.settings[owner_id] = dict(data)

    def test_default_on(self):
        st = UserState(1, self.FakeDB(), __import__("pathlib").Path("."))
        self.assertTrue(st.insta_auto)

    def test_off_survives_round_trip(self):
        db = self.FakeDB()
        st = UserState(1, db, __import__("pathlib").Path("."))
        st.insta_auto = False
        st.save()
        st2 = UserState(1, db, __import__("pathlib").Path("."))
        self.assertFalse(st2.insta_auto)

    def test_missing_key_defaults_to_on(self):
        db = self.FakeDB()
        db.settings[7] = {"ai_prompt": "x"}
        st = UserState(7, db, __import__("pathlib").Path("."))
        self.assertTrue(st.insta_auto)


if __name__ == "__main__":
    unittest.main()