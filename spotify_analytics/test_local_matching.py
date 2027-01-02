#!/usr/bin/env python3
"""Unit tests for local matching, genre membership (TJW-334) and song warnings."""
# pylint: disable=missing-function-docstring,protected-access

import tempfile
import unittest
from pathlib import Path

from main import PlaylistData, PlaylistTrackRef, SpotifyAnalyzer, Track


class FakeCab:
    """Capture Cabinet log messages."""

    def __init__(self):
        self.msgs = []

    def log(self, msg, level="info", **_kwargs):
        self.msgs.append((level, msg))


class TestLocalMatching(unittest.TestCase):
    """Local files are compared by title + artist + album; catalog by URL."""

    def setUp(self):
        self.analyzer = object.__new__(SpotifyAnalyzer)

    def test_local_identity_case_insensitive(self):
        a = self.analyzer._local_identity("Song", "Artist", "Album")
        b = self.analyzer._local_identity("song", "artist", "album")
        self.assertEqual(a, b)

    def test_local_identity_requires_same_album(self):
        a = self.analyzer._local_identity("99 Red Balloons", "Nena", "Album A")
        b = self.analyzer._local_identity("99 Red Balloons", "Nena", "Album B")
        self.assertNotEqual(a, b)

    def test_local_identity_different_title_not_equal(self):
        a = self.analyzer._local_identity("99 Red Balloons", "Nena", "99 Luftballons")
        b = self.analyzer._local_identity("99 Luftballoons", "Nena", "99 Luftballons")
        self.assertNotEqual(a, b)

    def test_local_genre_key_includes_album(self):
        key = self.analyzer._local_genre_key("Song", "Artist", "Album")
        self.assertTrue(key.startswith("local:"))
        self.assertIn("album", key)

    def test_extract_track_id_uri_and_url(self):
        self.assertEqual(
            self.analyzer._extract_track_id("spotify:track:4ZhPLoMzZwewHLLjV1J15c"),
            "4ZhPLoMzZwewHLLjV1J15c",
        )
        self.assertEqual(
            self.analyzer._extract_track_id(
                "https://open.spotify.com/track/4ZhPLoMzZwewHLLjV1J15c"
            ),
            "4ZhPLoMzZwewHLLjV1J15c",
        )
        self.assertIsNone(
            self.analyzer._extract_track_id("spotify:local:Nena::99+Red+Balloons:230")
        )


class TestGenreAssignmentNoPolicing(unittest.TestCase):
    """Exactly one genre playlist is enough; AI must not reassign."""

    def setUp(self):
        self.analyzer = object.__new__(SpotifyAnalyzer)
        self.analyzer._genre_cache = {}
        self.analyzer._song_issues = {}
        self.analyzer.cab = FakeCab()
        self.analyzer.VALID_GENRES = SpotifyAnalyzer.VALID_GENRES
        self.analyzer.playlist_data = [
            PlaylistData("Tyler Radio", [], None, []),
            PlaylistData("Last 25", [], None, []),
            PlaylistData("Chill and Lofi", [], "c", []),
            PlaylistData("Hip-Hop and Rap", [], "h", []),
            PlaylistData("Party and EDM", [], "p", []),
            PlaylistData("Pop", [], "o", []),
            PlaylistData("R&B", [], "r", []),
            PlaylistData("Rock", [], "k", []),
        ]

    def test_cookie_cutter_in_rnb_not_moved_to_ai_genre(self):
        track = Track(
            1,
            "Quasian",
            "Cookie Cutter",
            "",
            "",
            genre="Hip-Hop and Rap",
            is_local=True,
            album="[standalone recordings]",
        )
        self.analyzer.main_tracks = [track]
        self.analyzer.playlist_data[6] = PlaylistData(
            "R&B",
            [],
            "r",
            [
                PlaylistTrackRef(
                    "spotify:local:Quasian:[standalone recordings]:Cookie+Cutter:180",
                    "Cookie Cutter",
                    "Quasian",
                    "[standalone recordings]",
                    True,
                )
            ],
        )

        self.analyzer._validate_genre_assignments()

        self.assertEqual(track.genre, "R&B")
        joined = " ".join(msg for _, msg in self.analyzer.cab.msgs)
        self.assertNotIn("should be in", joined)
        self.assertNotIn("missing from", joined)

    def test_sparse_metadata_still_counts_as_one_genre(self):
        track = Track(
            1,
            "",
            "Cookie Cutter",
            "",
            "",
            genre="Chill and Lofi",
            is_local=True,
            album="",
            local_uri="spotify:local:::Cookie+Cutter:180",
        )
        self.analyzer.main_tracks = [track]
        self.analyzer.playlist_data[6] = PlaylistData(
            "R&B",
            [],
            "r",
            [PlaylistTrackRef("spotify:local:x", "Cookie Cutter", "Quasian", "Alb", True)],
        )

        self.assertEqual(self.analyzer._find_genre_playlists_for_track(track), ["R&B"])
        self.analyzer._validate_genre_assignments()
        self.assertEqual(track.genre, "R&B")
        self.assertFalse(
            any("should be in" in msg or "missing from" in msg for _, msg in self.analyzer.cab.msgs)
        )

    def test_catalog_already_in_one_genre_is_not_moved(self):
        url = "https://open.spotify.com/track/abc123abc123abc123abc1"
        track = Track(
            1,
            "Artist",
            "Song",
            "",
            url,
            genre="Rock",
            is_local=False,
            album="Album",
        )
        self.analyzer.main_tracks = [track]
        self.analyzer.playlist_data[5] = PlaylistData("Pop", [url], "o", [])

        self.analyzer._validate_genre_assignments()

        self.assertEqual(track.genre, "Pop")
        self.assertEqual(self.analyzer.playlist_data[5].tracks, [url])
        self.assertEqual(self.analyzer.playlist_data[7].tracks, [])
        joined = " ".join(msg for _, msg in self.analyzer.cab.msgs)
        self.assertNotIn("Adding track", joined)
        self.assertNotIn("Removing track", joined)
        self.assertNotIn("should be in", joined)

    def test_local_missing_all_genre_playlists_is_flagged(self):
        track = Track(
            1,
            "Quasian",
            "Cookie Cutter",
            "",
            "",
            genre="Hip-Hop and Rap",
            is_local=True,
            album="[standalone recordings]",
        )
        self.analyzer.main_tracks = [track]

        self.analyzer._validate_genre_assignments()
        self.analyzer.report_song_issues()

        self.assertTrue(
            any("missing from 'Hip-Hop and Rap'" in msg for _, msg in self.analyzer.cab.msgs)
        )


class TestOneWarningPerSong(unittest.TestCase):
    """All problems with a song are combined into a single warning."""

    URL = "https://open.spotify.com/track/5hMvSN0b78HpZIWxU8MnxA"

    def setUp(self):
        self.analyzer = object.__new__(SpotifyAnalyzer)
        self.analyzer.cab = FakeCab()
        self.analyzer._song_issues = {}
        self.analyzer._unplayable_tracks = []
        self.analyzer.playlist_data = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.analyzer.MUSIC_DIR = Path(tmp.name)
        (self.analyzer.MUSIC_DIR / "Other - Someone.mp3").touch()

    def block(self, playlist, name="Desert", artist="T-DX", url=URL):
        self.analyzer._report_unplayable_track(
            playlist,
            {
                "name": name,
                "artists": [{"name": artist}],
                "external_urls": {"spotify": url},
                "restrictions": {"reason": "market"},
            },
            "is_playable=false",
        )

    def warnings(self):
        self.analyzer.report_song_issues()
        return [msg for level, msg in self.analyzer.cab.msgs if level == "warning"]

    def test_several_playlists_and_checks_give_one_warning(self):
        self.block("Chill and Lofi")
        self.block("Rock")
        ref = PlaylistTrackRef(self.URL, "Desert", "T-DX", "")
        self.analyzer._check_playlist_subset(
            PlaylistData("Rock", [self.URL], None, [ref]), PlaylistData("Tyler Radio", [])
        )
        warnings = self.warnings()
        self.assertEqual(len(warnings), 1)
        for text in (
            "'Desert' by T-DX",
            "market restriction",
            "listed in Chill and Lofi, Rock",
            "no local copy found",
            "in Rock but missing from Tyler Radio",
        ):
            self.assertIn(text, warnings[0])

    def test_different_songs_are_not_merged(self):
        self.block("Rock")
        self.block("Rock", name="Desert", url="https://open.spotify.com/track/abc")
        self.assertEqual(len(self.warnings()), 2)

    def test_removed_playlist_is_ignored(self):
        self.block("Removed")
        self.assertEqual(self.warnings(), [])

    def test_local_file_available(self):
        (self.analyzer.MUSIC_DIR / "Desert - T-DX.mp3").touch()
        self.block("Rock")
        self.assertIn("local file available (Desert - T-DX.mp3)", self.warnings()[0])

    def test_local_file_named_by_mp3_helper_is_possible(self):
        for song, filename in (
            ("Desert", "Desert.mp3"),
            ("Love Again - Eat More Cake Remix", "Love Again (Remix).mp3"),
            ("Love Again (Eat More Cake Remix)", "Love Again (Remix).mp3"),
        ):
            with self.subTest(song=song):
                self.analyzer.cab.msgs.clear()
                (self.analyzer.MUSIC_DIR / filename).touch()
                self.block("Rock", name=song)
                self.assertIn(f"possible local file ({filename})", self.warnings()[0])

    def test_original_song_is_not_a_copy_of_its_remix(self):
        (self.analyzer.MUSIC_DIR / "Desert.mp3").touch()
        self.block("Rock", name="Desert - Dune Remix")
        self.assertIn("no local copy found", self.warnings()[0])

    def test_local_copy_in_playlist(self):
        local = PlaylistTrackRef("spotify:local:T-DX::Desert:103", "Desert", "T-DX", "", True)
        self.analyzer.playlist_data = [PlaylistData("Tyler Radio", [], None, [local])]
        self.block("Rock")
        self.assertIn("local copy already in Tyler Radio", self.warnings()[0])

    def test_other_artist_is_not_a_local_copy(self):
        local = PlaylistTrackRef("spotify:local:Hole::Desert:103", "Desert", "Hole", "", True)
        self.analyzer.playlist_data = [PlaylistData("Tyler Radio", [], None, [local])]
        self.block("Rock")
        self.assertIn("no local copy found", self.warnings()[0])

    def test_untitled_song_and_null_entry(self):
        self.block("Rock", name="", artist="")
        self.analyzer._report_unplayable_track("Pop", None, "null track entry")
        warnings = self.warnings()
        self.assertEqual(len(warnings), 2)
        self.assertTrue(all("'(unknown)'" in msg for msg in warnings))


if __name__ == "__main__":
    unittest.main()
