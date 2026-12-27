import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import playlist_builder as builder


def entry(name="Sample", url="https://example.invalid/video.m3u8"):
    return f'#EXTINF:-1 tvg-name="{name}" group-title="Movies / Telugu / 2026",{name}\n{url}\n'


class PlaylistTests(unittest.TestCase):
    def test_missing_header_is_repaired(self):
        restored = builder.normalize_m3u(entry())
        self.assertTrue(restored.startswith("#EXTM3U\n"))
        self.assertEqual(builder.validate_m3u(restored), 1)
        self.assertIn(entry(), restored)

    def test_duplicate_headers_removed(self):
        result = builder.normalize_m3u("#EXTM3U\n" + entry() + "#EXTM3U\n")
        self.assertEqual(result.count("#EXTM3U"), 1)
        self.assertEqual(builder.normalize_m3u(result), result)

    def test_empty_and_malformed_are_rejected(self):
        for content in ("#EXTM3U\n", entry(), "#EXTM3U\n#EXTINF:-1,Test\n", "#EXTM3U\nhttps://example.invalid/video\n"):
            with self.subTest(content=content):
                with self.assertRaises(ValueError):
                    builder.validate_m3u(content)

    def test_merge_preserves_original_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "playlist.m3u"
            path.write_text(entry(), encoding="utf-8")
            result = builder.merge_with_existing("#EXTM3U\n" + entry() + entry("Second", "https://example.invalid/second.m3u8"), path)
            self.assertEqual(builder.validate_m3u(result), 2)
            self.assertEqual(result.count("https://example.invalid/video.m3u8"), 1)
            self.assertIn(entry(), result)
            self.assertEqual(path.read_text(), entry())

    def test_no_new_entries_repairs_header(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "playlist.m3u"
            path.write_text(entry(), encoding="utf-8")
            result = builder.merge_with_existing("#EXTM3U\n", path)
            self.assertEqual(builder.validate_m3u(result), 1)
            self.assertIn(entry(), result)

    def test_stale_success_cache_does_not_hide_missing_entry(self):
        movie = {"title": "Second", "url": "https://example.invalid/second.html", "year": 2026, "language": "Telugu"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "playlist.m3u"
            path.write_text(entry(), encoding="utf-8")
            with patch.object(builder, "MOVIERULZ_DOMAINS", ["https://example.invalid"]), \
                 patch.object(builder, "load_cache", return_value={builder._make_entry_id(movie["url"]): movie}), \
                 patch.object(builder, "load_page_cache", return_value={}), \
                 patch.object(builder, "discover_listing_pages", return_value=(["page"], {})), \
                 patch.object(builder, "extract_movie_links", return_value=([movie], {})), \
                 patch.object(builder, "extract_streams", return_value=[dict(movie, stream_url="https://example.invalid/second.m3u8")]) as extract, \
                 patch.object(builder, "save_cache"), patch.object(builder, "save_page_cache"):
                result = builder.run(output=path, append=True, cache_file="unused")
            extract.assert_called_once()
            self.assertEqual(builder.validate_m3u(result), 2)

    def test_pending_without_streams_fails_without_overwriting(self):
        movie = {"title": "Second", "url": "https://example.invalid/second.html", "year": 2026, "language": "Telugu"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "playlist.m3u"
            original = "#EXTM3U\n" + entry()
            path.write_text(original, encoding="utf-8")
            with patch.object(builder, "MOVIERULZ_DOMAINS", ["https://example.invalid"]), \
                 patch.object(builder, "load_cache", return_value={}), \
                 patch.object(builder, "load_page_cache", return_value={}), \
                 patch.object(builder, "discover_listing_pages", return_value=(["page"], {})), \
                 patch.object(builder, "extract_movie_links", return_value=([movie], {})), \
                 patch.object(builder, "extract_streams", return_value=[]), \
                 patch.object(builder, "save_cache"), patch.object(builder, "save_page_cache"):
                with self.assertRaisesRegex(RuntimeError, "produced no streams"):
                    builder.run(output=path, append=True, cache_file="unused")
            self.assertEqual(path.read_text(), original)


if __name__ == "__main__":
    unittest.main()
