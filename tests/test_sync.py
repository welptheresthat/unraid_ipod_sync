"""Unit tests for unraid_ipod_sync (compatible with both pytest and unittest)."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# Allow running pure unit tests even if mutagen isn't installed on the dev host
try:
    import mutagen  # noqa: F401
except ModuleNotFoundError:
    _m = mock.MagicMock()
    for _sub in (
        "mutagen",
        "mutagen.asf",
        "mutagen.flac",
        "mutagen.id3",
        "mutagen.mp3",
        "mutagen.mp4",
        "mutagen.oggopus",
        "mutagen.oggvorbis",
    ):
        sys.modules[_sub] = _m

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
import sync  # noqa: E402


class TestDownsamplingAndDecisions(unittest.TestCase):
    def test_compute_target_sample_rate(self) -> None:
        cases = [
            (22050, 22050),
            (44100, 44100),
            (48000, 48000),
            (88200, 44100),
            (176400, 44100),
            (352800, 44100),
            (96000, 48000),
            (192000, 48000),
            (384000, 48000),
            (64000, 44100),
            (0, 44100),
        ]
        for sr, expected in cases:
            with self.subTest(sr=sr):
                self.assertEqual(sync.compute_target_sample_rate(sr), expected)

    def test_flac_24_96_to_alac_48(self) -> None:
        probe = sync.AudioProbe("flac", 96000, 24, 2, 2800, 180000)
        self.assertEqual(sync.decide_action(".flac", probe), ("alac", ".m4a", 48000))

    def test_flac_24_882_to_alac_441(self) -> None:
        probe = sync.AudioProbe("flac", 88200, 24, 2, 2400, 180000)
        self.assertEqual(sync.decide_action(".flac", probe), ("alac", ".m4a", 44100))

    def test_standard_alac_is_copied(self) -> None:
        probe = sync.AudioProbe("alac", 44100, 16, 2, 900, 180000)
        self.assertEqual(sync.decide_action(".m4a", probe), ("copy", ".m4a", 44100))

    def test_hires_alac_is_downsampled(self) -> None:
        probe = sync.AudioProbe("alac", 96000, 24, 2, 3000, 180000)
        self.assertEqual(sync.decide_action(".m4a", probe), ("alac", ".m4a", 48000))

    def test_24bit_441_alac_is_downsampled(self) -> None:
        probe = sync.AudioProbe("alac", 44100, 24, 2, 1600, 180000)
        self.assertEqual(sync.decide_action(".m4a", probe), ("alac", ".m4a", 44100))

    def test_mp3_is_copied(self) -> None:
        probe = sync.AudioProbe("mp3", 44100, 0, 2, 320, 200000)
        self.assertEqual(sync.decide_action(".mp3", probe), ("copy", ".mp3", 44100))

    def test_opus_and_ogg_to_aac(self) -> None:
        probe = sync.AudioProbe("opus", 48000, 0, 2, 160, 200000)
        self.assertEqual(sync.decide_action(".opus", probe), ("aac", ".m4a", 48000))
        self.assertEqual(sync.decide_action(".ogg", probe), ("aac", ".m4a", 48000))
        self.assertEqual(sync.decide_action(".wma", probe), ("aac", ".m4a", 48000))


class TestPathsAndPlaylists(unittest.TestCase):
    def test_ipod_rel_path_deterministic_and_valid(self) -> None:
        p1 = sync.make_ipod_rel_path("Artist/Album/01 Track.flac", ".m4a")
        p2 = sync.make_ipod_rel_path("Artist/Album/01 Track.flac", ".m4a")
        self.assertEqual(p1, p2)
        self.assertTrue(p1.startswith("iPod_Control/Music/F"))
        self.assertTrue(p1.endswith(".m4a"))
        self.assertTrue(sync.rel_to_ipod_colon_path(p1).startswith(":iPod_Control:Music:F"))

    def test_parse_m3u_playlist(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            music = tmp_path / "music"
            album = music / "Artist" / "Album"
            album.mkdir(parents=True)
            (album / "01 Song.flac").write_bytes(b"fake")
            (album / "02 Song.mp3").write_bytes(b"fake")

            pl_dir = music / "Playlists"
            pl_dir.mkdir()
            pl_file = pl_dir / "Favorites.m3u8"
            pl_file.write_text(
                "#EXTM3U\n"
                "#EXTINF:180,Song 1\n"
                "../Artist/Album/01 Song.flac\n"
                "/mnt/other/library/Artist/Album/02 Song.mp3\n"
                "..\\Artist\\Album\\01 Song.flac\n"
                "nonexistent.mp3\n",
                encoding="utf-8",
            )

            rel_to_index = {
                "Artist/Album/01 Song.flac": 0,
                "Artist/Album/02 Song.mp3": 1,
            }
            indices = sync.parse_m3u_playlist(pl_file, music, rel_to_index)
            self.assertEqual(indices, [0, 1])


class TestIncrementalSyncAndSpaceGuard(unittest.TestCase):
    def _make_args(self, source: Path, ipod: Path, **overrides) -> argparse.Namespace:
        defaults = dict(
            source=str(source),
            ipod=str(ipod),
            guid="000A270012345678",
            model="xC297",
            ipod_name="TestPod",
            jobs=2,
            reserve_mb=10,
            dry_run=False,
            db_helper="/fake/ipod-db-sync",
            summary_file="",
        )
        defaults.update(overrides)
        return argparse.Namespace(**defaults)

    def test_incremental_mirror_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            source = tmp_path / "music"
            ipod = tmp_path / "ipod"
            (source / "Band").mkdir(parents=True)
            ipod.mkdir()

            # Pre-existing unmanaged file on iPod (e.g. old iTunes track)
            old_dir = ipod / "iPod_Control" / "Music" / "F00"
            old_dir.mkdir(parents=True)
            old_track = old_dir / "OLD1.mp3"
            old_track.write_bytes(b"old-itunes-data")

            t1 = source / "Band" / "01.mp3"
            t2 = source / "Band" / "02.flac"
            t1.write_bytes(b"mp3-bytes")
            t2.write_bytes(b"flac-bytes")

            captured_manifests: list[dict] = []

            def fake_subprocess_run(cmd, *args, **kwargs):
                if cmd[0] == "/fake/ipod-db-sync":
                    m_idx = cmd.index("--manifest") + 1
                    captured_manifests.append(json.loads(Path(cmd[m_idx]).read_text()))
                    return mock.Mock(returncode=0, stdout="", stderr="")
                raise AssertionError(f"Unexpected command: {cmd}")

            def fake_probe(path: Path) -> sync.AudioProbe:
                if path.suffix == ".flac":
                    return sync.AudioProbe("flac", 96000, 24, 2, 2400, 120000)
                return sync.AudioProbe("mp3", 44100, 0, 2, 320, 150000)

            def fake_transcode(src, action, target_sr, channels, temp_dest: Path):
                self.assertEqual(action, "alac")
                self.assertEqual(target_sr, 48000)
                temp_dest.write_bytes(b"alac-bytes")

            args = self._make_args(source, ipod)

            with (
                mock.patch.object(sync, "probe_audio", side_effect=fake_probe),
                mock.patch.object(sync, "transcode_to_temp", side_effect=fake_transcode),
                mock.patch.object(sync, "get_free_bytes", return_value=500 * 1024 * 1024),
                mock.patch.object(sync, "resolve_artwork_file", return_value=None),
                mock.patch.object(sync.subprocess, "run", side_effect=fake_subprocess_run),
            ):
                # First sync: removes OLD1.mp3, adds 01.mp3 and 02.flac
                stats1 = sync.sync_library(args)
                self.assertEqual(stats1.added, 2)
                self.assertEqual(stats1.removed, 1)
                self.assertEqual(stats1.kept, 0)
                self.assertFalse(old_track.exists())
                self.assertEqual(len(captured_manifests[0]["tracks"]), 2)

                # Second sync (no changes): keeps both, adds 0, removes 0
                stats2 = sync.sync_library(args)
                self.assertEqual(stats2.kept, 2)
                self.assertEqual(stats2.added, 0)
                self.assertEqual(stats2.removed, 0)

                # Delete 01.mp3 from source -> third sync removes it from iPod
                t1.unlink()
                stats3 = sync.sync_library(args)
                self.assertEqual(stats3.kept, 1)
                self.assertEqual(stats3.removed, 1)
                self.assertEqual(len(captured_manifests[2]["tracks"]), 1)

    def test_space_guard_skips_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            source = tmp_path / "music"
            ipod = tmp_path / "ipod"
            source.mkdir()
            ipod.mkdir()
            (source / "big.mp3").write_bytes(b"x" * 2048)

            args = self._make_args(source, ipod, reserve_mb=10)

            with (
                mock.patch.object(
                    sync,
                    "probe_audio",
                    return_value=sync.AudioProbe("mp3", 44100, 0, 2, 320, 100000),
                ),
                mock.patch.object(sync, "get_free_bytes", return_value=5 * 1024 * 1024),
                mock.patch.object(sync, "resolve_artwork_file", return_value=None),
                mock.patch.object(
                    sync.subprocess, "run", return_value=mock.Mock(returncode=0)
                ),
            ):
                stats = sync.sync_library(args)
                self.assertEqual(stats.skipped_space, 1)
                self.assertEqual(stats.added, 0)


if __name__ == "__main__":
    unittest.main()
