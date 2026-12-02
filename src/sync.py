#!/usr/bin/env python3
"""
unraid_ipod_sync: Incremental music sync engine for iPod Classic (6th/7th Gen).

Features:
- True mirror of source music library to iPod (incremental on subsequent plugs)
- Smart integer downsampling to 16-bit ALAC (44.1/88.2/176.4 -> 44.1kHz, 48/96/192 -> 48kHz)
- Direct copy for MP3, AAC, and standard-res ALAC (<=16-bit, <=48kHz)
- Transcodes unsupported lossy formats (OGG/Opus/WMA) to 256kbps AAC
- Parallel transcoding across CPU cores
- Embedded & folder/cover.jpg album artwork extraction (deduplicated)
- M3U/M3U8 playlist import
- Free-space safety guard
- Hands final track/playlist manifest to native libgpod helper (ipod-db-sync)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote

import mutagen
from mutagen.asf import ASF
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("ipod-sync")

MANIFEST_VERSION = 1
MANIFEST_REL_PATH = Path("iPod_Control") / ".ipod_sync_manifest.json"
IPOD_MUSIC_FOLDERS = 50  # F00 .. F49

LOSSLESS_TRANSCODE_EXTS = {".flac", ".wav", ".aif", ".aiff"}
DIRECT_OR_CHECK_EXTS = {".mp3", ".m4a", ".aac", ".mp4"}
LOSSY_TRANSCODE_EXTS = {".ogg", ".oga", ".opus", ".wma"}
ALL_AUDIO_EXTS = LOSSLESS_TRANSCODE_EXTS | DIRECT_OR_CHECK_EXTS | LOSSY_TRANSCODE_EXTS
PLAYLIST_EXTS = {".m3u", ".m3u8"}

IGNORED_DIRS = {"@eaDir", "#recycle", ".Trash-1000", ".Spotlight-V100", ".fseventsd", "__MACOSX"}
COVER_FILENAMES = (
    "cover.jpg",
    "cover.jpeg",
    "cover.png",
    "folder.jpg",
    "folder.jpeg",
    "folder.png",
    "front.jpg",
    "front.jpeg",
    "front.png",
    "album.jpg",
    "album.png",
)


@dataclass
class AudioProbe:
    codec: str
    sample_rate: int
    bit_depth: int
    channels: int
    bitrate_kbps: int
    duration_ms: int


@dataclass
class TrackMeta:
    title: str
    artist: str
    album: str
    albumartist: str
    genre: str
    composer: str
    comment: str
    filetype: str
    track_nr: int
    tracks_total: int
    disc_nr: int
    discs_total: int
    year: int
    compilation: bool
    duration_ms: int
    bitrate: int
    samplerate: int


@dataclass
class SyncStats:
    total_source: int = 0
    kept: int = 0
    added: int = 0
    updated: int = 0
    removed: int = 0
    skipped_space: int = 0
    failed: int = 0
    playlists: int = 0
    elapsed_sec: float = 0.0
    dry_run: bool = False


def compute_target_sample_rate(sample_rate: int) -> int:
    """Smart integer downsampling for iPod Classic (max 48kHz, 16-bit).

    - <= 48000 Hz: keep original sample rate
    - 88200 / 176400 / 352800 Hz (multiples of 44100): 44100 Hz
    - 96000 / 192000 / 384000 Hz (multiples of 48000): 48000 Hz
    - Any other rate > 48000 Hz: fallback to 44100 Hz
    """
    if sample_rate <= 0:
        return 44100
    if sample_rate <= 48000:
        return sample_rate
    if sample_rate % 44100 == 0:
        return 44100
    if sample_rate % 48000 == 0:
        return 48000
    return 44100


def decide_action(ext: str, probe: AudioProbe) -> tuple[str, str, int]:
    """Determine (action, target_ext, target_sr).

    action is one of:
      - 'copy': copy file directly as-is
      - 'alac': transcode/downsample to 16-bit ALAC (.m4a)
      - 'aac':  transcode to 256kbps AAC (.m4a)
    """
    ext = ext.lower()
    target_sr = compute_target_sample_rate(probe.sample_rate)

    if ext in LOSSLESS_TRANSCODE_EXTS:
        return ("alac", ".m4a", target_sr)

    if ext in LOSSY_TRANSCODE_EXTS:
        return ("aac", ".m4a", target_sr)

    if ext in DIRECT_OR_CHECK_EXTS:
        # Check if M4A/MP4 contains high-res ALAC (>16-bit or >48kHz or >2ch)
        if probe.codec == "alac":
            if probe.bit_depth > 16 or probe.sample_rate > 48000 or probe.channels > 2:
                return ("alac", ".m4a", target_sr)
            return ("copy", ".m4a", probe.sample_rate or 44100)
        # MP3 / AAC: check for >48kHz or >2ch edge cases
        if probe.sample_rate > 48000 or probe.channels > 2:
            return ("aac", ".m4a", target_sr)
        out_ext = ".m4a" if ext in {".m4a", ".aac", ".mp4"} else ".mp3"
        return ("copy", out_ext, probe.sample_rate or 44100)

    return ("aac", ".m4a", target_sr)


def probe_audio(path: Path) -> AudioProbe:
    """Use ffprobe to inspect codec, sample rate, bit depth, channels, bitrate, duration."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream=codec_name,sample_rate,bits_per_raw_sample,bits_per_sample,channels,bit_rate,duration:format=duration,bit_rate",
        "-of",
        "json",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path}: {res.stderr.strip()}")

    data = json.loads(res.stdout or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    s = streams[0] if streams else {}

    codec = (s.get("codec_name") or "").lower()
    sample_rate = int(s.get("sample_rate") or 44100)
    raw_bits = s.get("bits_per_raw_sample") or s.get("bits_per_sample") or 0
    try:
        bit_depth = int(raw_bits)
    except (ValueError, TypeError):
        bit_depth = 0
    channels = int(s.get("channels") or 2)

    br_raw = s.get("bit_rate") or fmt.get("bit_rate") or 0
    try:
        bitrate_kbps = max(0, int(float(br_raw) / 1000))
    except (ValueError, TypeError):
        bitrate_kbps = 0

    dur_raw = s.get("duration") or fmt.get("duration") or 0
    try:
        duration_ms = max(0, int(float(dur_raw) * 1000))
    except (ValueError, TypeError):
        duration_ms = 0

    return AudioProbe(
        codec=codec,
        sample_rate=sample_rate,
        bit_depth=bit_depth,
        channels=channels,
        bitrate_kbps=bitrate_kbps,
        duration_ms=duration_ms,
    )


def _parse_int_pair(val: Any) -> tuple[int, int]:
    """Parse track/disc number values like '3/12', (3, 12), or '3'."""
    if val is None:
        return (0, 0)
    if isinstance(val, (tuple, list)):
        if len(val) >= 2:
            return (int(val[0] or 0), int(val[1] or 0))
        if len(val) == 1:
            return _parse_int_pair(val[0])
        return (0, 0)
    s = str(val).strip()
    if "/" in s:
        a, b = s.split("/", 1)
        return (_safe_int(a), _safe_int(b))
    return (_safe_int(s), 0)


def _safe_int(val: Any) -> int:
    if val is None:
        return 0
    m = re.search(r"\d+", str(val))
    return int(m.group(0)) if m else 0


def _first_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, list):
        return str(val[0]).strip() if val else ""
    return str(val).strip()


def extract_metadata(path: Path, probe: AudioProbe, target_ext: str, action: str) -> TrackMeta:
    """Extract normalized audio metadata using mutagen, with sensible fallbacks."""
    title = path.stem
    artist = ""
    album = ""
    albumartist = ""
    genre = ""
    composer = ""
    comment = ""
    track_nr, tracks_total = 0, 0
    disc_nr, discs_total = 0, 0
    year = 0
    compilation = False

    try:
        audio = mutagen.File(str(path), easy=True)
        if audio is not None and audio.tags:
            tags = audio.tags
            title = _first_str(tags.get("title")) or title
            artist = _first_str(tags.get("artist"))
            album = _first_str(tags.get("album"))
            albumartist = _first_str(tags.get("albumartist"))
            genre = _first_str(tags.get("genre"))
            composer = _first_str(tags.get("composer"))
            track_nr, tracks_total = _parse_int_pair(tags.get("tracknumber"))
            disc_nr, discs_total = _parse_int_pair(tags.get("discnumber"))
            year = _safe_int(_first_str(tags.get("date") or tags.get("originaldate")))
            comp_raw = _first_str(tags.get("compilation")).lower()
            compilation = comp_raw in {"1", "true", "yes"}
    except Exception as exc:
        log.debug("mutagen easy tag read failed for %s: %s", path, exc)

    if target_ext == ".mp3":
        filetype = "MPEG audio file"
    elif action == "alac" or (action == "copy" and probe.codec == "alac"):
        filetype = "Apple Lossless audio file"
    else:
        filetype = "AAC audio file"

    return TrackMeta(
        title=title,
        artist=artist,
        album=album,
        albumartist=albumartist,
        genre=genre,
        composer=composer,
        comment=comment,
        filetype=filetype,
        track_nr=track_nr,
        tracks_total=tracks_total,
        disc_nr=disc_nr,
        discs_total=discs_total,
        year=year,
        compilation=compilation,
        duration_ms=probe.duration_ms,
        bitrate=probe.bitrate_kbps,
        samplerate=probe.sample_rate or 44100,
    )


def extract_embedded_art(path: Path) -> Optional[bytes]:
    """Return raw image bytes from embedded tags, or None."""
    try:
        audio = mutagen.File(str(path))
        if audio is None:
            return None

        if isinstance(audio, FLAC) and audio.pictures:
            return audio.pictures[0].data

        if isinstance(audio, MP4) and audio.tags:
            covr = audio.tags.get("covr")
            if covr:
                return bytes(covr[0])

        if isinstance(audio, MP3) or isinstance(audio.tags, ID3):
            tags = audio.tags
            if tags:
                for key in tags.keys():
                    if key.startswith("APIC"):
                        return tags[key].data

        if isinstance(audio, (OggVorbis, OggOpus)) and audio.tags:
            pics = audio.tags.get("metadata_block_picture")
            if pics:
                import base64
                from mutagen.flac import Picture

                pic = Picture(base64.b64decode(pics[0]))
                return pic.data

        if isinstance(audio, ASF) and audio.tags:
            pics = audio.tags.get("WM/Picture")
            if pics:
                # WM/Picture has a header before image bytes; skip to JPEG/PNG magic
                raw = bytes(pics[0].value)
                for magic in (b"\xff\xd8\xff", b"\x89PNG"):
                    idx = raw.find(magic)
                    if idx != -1:
                        return raw[idx:]
    except Exception as exc:
        log.debug("Failed extracting embedded art from %s: %s", path, exc)
    return None


def find_folder_art(directory: Path, dir_cache: dict[Path, Optional[Path]]) -> Optional[Path]:
    """Find cover.jpg/folder.jpg/etc. in a directory (case-insensitive, cached)."""
    if directory in dir_cache:
        return dir_cache[directory]

    found: Optional[Path] = None
    try:
        entries = {p.name.lower(): p for p in directory.iterdir() if p.is_file()}
        for name in COVER_FILENAMES:
            if name in entries:
                found = entries[name]
                break
    except OSError:
        found = None

    dir_cache[directory] = found
    return found


def resolve_artwork_file(
    source_file: Path,
    art_dir: Path,
    dir_art_cache: dict[Path, Optional[Path]],
    art_lock: threading.Lock,
) -> Optional[str]:
    """Extract embedded art (or fallback to folder art) and store deduplicated by SHA256."""
    raw = extract_embedded_art(source_file)
    if raw is None:
        folder_img = find_folder_art(source_file.parent, dir_art_cache)
        if folder_img is not None:
            try:
                raw = folder_img.read_bytes()
            except OSError:
                raw = None

    if not raw:
        return None

    digest = hashlib.sha256(raw).hexdigest()[:24]
    ext = ".png" if raw.startswith(b"\x89PNG") else ".jpg"
    dest = art_dir / f"{digest}{ext}"

    with art_lock:
        if not dest.exists():
            dest.write_bytes(raw)

    return str(dest)


def make_ipod_rel_path(rel_source: str, target_ext: str) -> str:
    """Deterministic FAT32-safe path under iPod_Control/Music/F00..F49."""
    h = hashlib.sha1(rel_source.encode("utf-8")).hexdigest().upper()
    folder_idx = int(h[:4], 16) % IPOD_MUSIC_FOLDERS
    filename = f"{h[4:12]}{target_ext.lower()}"
    return f"iPod_Control/Music/F{folder_idx:02d}/{filename}"


def rel_to_ipod_colon_path(ipod_rel_path: str) -> str:
    """Convert 'iPod_Control/Music/F00/ABCD.m4a' -> ':iPod_Control:Music:F00:ABCD.m4a'."""
    return ":" + ipod_rel_path.replace("\\", "/").lstrip("/").replace("/", ":")


def transcode_to_temp(
    source_file: Path,
    action: str,
    target_sr: int,
    channels: int,
    temp_dest: Path,
) -> None:
    """Transcode source_file into temp_dest using ffmpeg."""
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(source_file), "-map", "0:a:0", "-vn"]

    if action == "alac":
        cmd += ["-c:a", "alac", "-sample_fmt", "s16p", "-ar", str(target_sr)]
    elif action == "aac":
        cmd += ["-c:a", "aac", "-b:a", "256k", "-ar", str(target_sr)]
    else:
        raise ValueError(f"Unsupported transcode action: {action}")

    if channels > 2:
        cmd += ["-ac", "2"]

    # Copy metadata tags and place moov atom at start for fast iPod seeking
    cmd += ["-map_metadata", "0", "-movflags", "+faststart", str(temp_dest)]

    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed on {source_file}: {res.stderr.strip()}")


def scan_library(source_root: Path) -> tuple[dict[str, tuple[int, int]], list[Path]]:
    """Walk source_root and return (audio_files_map, playlist_files).

    audio_files_map maps POSIX relative path -> (mtime_ns, size).
    """
    audio_files: dict[str, tuple[int, int]] = {}
    playlists: list[Path] = []

    for dirpath, dirnames, filenames in os.walk(source_root):
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and d not in IGNORED_DIRS
        )
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            fpath = Path(dirpath) / fname
            ext = fpath.suffix.lower()
            if ext in ALL_AUDIO_EXTS:
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                rel = fpath.relative_to(source_root).as_posix()
                audio_files[rel] = (st.st_mtime_ns, st.st_size)
            elif ext in PLAYLIST_EXTS:
                playlists.append(fpath)

    return audio_files, playlists


def parse_m3u_playlist(
    m3u_path: Path,
    source_root: Path,
    rel_to_index: dict[str, int],
) -> list[int]:
    """Parse an M3U/M3U8 file and return matched track indices in order."""
    indices: list[int] = []
    seen: set[int] = set()

    # Build lowercase lookup + basename/suffix fallback for cross-platform M3U paths
    lower_lookup = {k.lower(): v for k, v in rel_to_index.items()}

    try:
        raw_lines = m3u_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError as exc:
        log.warning("Could not read playlist %s: %s", m3u_path, exc)
        return []

    pl_dir = m3u_path.parent
    for line in raw_lines:
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if entry.startswith("file://"):
            entry = unquote(entry[7:])
        entry_norm = entry.replace("\\", "/")

        matched_idx: Optional[int] = None

        # 1. Resolve relative to playlist directory
        if not entry_norm.startswith("/") and not re.match(r"^[A-Za-z]:/", entry_norm):
            candidate = (pl_dir / entry_norm).resolve()
            try:
                rel = candidate.relative_to(source_root.resolve()).as_posix()
                matched_idx = rel_to_index.get(rel) or lower_lookup.get(rel.lower())
            except ValueError:
                pass

        # 2. Direct relative match against source_root
        if matched_idx is None:
            stripped = entry_norm.lstrip("/")
            matched_idx = rel_to_index.get(stripped) or lower_lookup.get(stripped.lower())

        # 3. Suffix match (handles playlists generated on another OS/mount prefix)
        if matched_idx is None:
            parts = [p for p in entry_norm.split("/") if p]
            for depth in range(min(4, len(parts)), 0, -1):
                suffix = "/".join(parts[-depth:]).lower()
                if suffix in lower_lookup:
                    matched_idx = lower_lookup[suffix]
                    break

        if matched_idx is not None and matched_idx not in seen:
            indices.append(matched_idx)
            seen.add(matched_idx)

    return indices


def load_manifest(ipod_root: Path) -> dict[str, Any]:
    path = ipod_root / MANIFEST_REL_PATH
    if not path.is_file():
        return {"version": MANIFEST_VERSION, "entries": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == MANIFEST_VERSION:
            return data
    except Exception as exc:
        log.warning("Existing manifest unreadable (%s); starting fresh mirror.", exc)
    return {"version": MANIFEST_VERSION, "entries": {}}


def save_manifest(ipod_root: Path, entries: dict[str, Any]) -> None:
    path = ipod_root / MANIFEST_REL_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    payload = {"version": MANIFEST_VERSION, "entries": entries}
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(path)


def cleanup_orphan_files(ipod_root: Path, keep_rel_paths: set[str], dry_run: bool) -> int:
    """Remove any audio files in iPod_Control/Music/F* not in keep_rel_paths."""
    music_dir = ipod_root / "iPod_Control" / "Music"
    if not music_dir.exists():
        return 0

    removed = 0
    for dirpath, _dirnames, filenames in os.walk(music_dir):
        for fname in filenames:
            fpath = Path(dirpath) / fname
            rel = fpath.relative_to(ipod_root).as_posix()
            if rel not in keep_rel_paths:
                removed += 1
                if not dry_run:
                    try:
                        fpath.unlink()
                    except OSError as exc:
                        log.warning("Failed deleting %s: %s", fpath, exc)
    return removed


def get_free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def sync_library(args: argparse.Namespace) -> SyncStats:
    t0 = time.monotonic()
    stats = SyncStats(dry_run=args.dry_run)

    source_root = Path(args.source)
    ipod_root = Path(args.ipod)
    reserve_bytes = args.reserve_mb * 1024 * 1024

    if not source_root.is_dir():
        raise FileNotFoundError(f"Source directory not found: {source_root}")
    if not ipod_root.is_dir():
        raise FileNotFoundError(f"iPod mountpoint not found: {ipod_root}")

    log.info("Scanning source library: %s", source_root)
    source_files, playlist_files = scan_library(source_root)
    stats.total_source = len(source_files)
    log.info("Found %d audio files and %d playlists", stats.total_source, len(playlist_files))

    old_manifest = load_manifest(ipod_root)
    old_entries: dict[str, Any] = old_manifest.get("entries", {})

    kept_entries: dict[str, Any] = {}
    to_process: list[tuple[str, int, int, bool]] = []  # (rel, mtime_ns, size, is_update)

    for rel, (mtime_ns, size) in source_files.items():
        prev = old_entries.get(rel)
        if prev and prev.get("mtime_ns") == mtime_ns and prev.get("size") == size:
            ipod_file = ipod_root / prev["ipod_rel_path"]
            if ipod_file.is_file():
                kept_entries[rel] = prev
                stats.kept += 1
                continue
        to_process.append((rel, mtime_ns, size, prev is not None))

    # Delete removed / stale / non-managed tracks FIRST to free space on the iPod
    keep_ipod_paths = {e["ipod_rel_path"] for e in kept_entries.values()}
    removed_files = cleanup_orphan_files(ipod_root, keep_ipod_paths, args.dry_run)
    stats.removed = removed_files
    log.info(
        "Plan: %d kept, %d to add/update, %d removed from iPod",
        stats.kept,
        len(to_process),
        stats.removed,
    )

    if not args.dry_run:
        for i in range(IPOD_MUSIC_FOLDERS):
            (ipod_root / "iPod_Control" / "Music" / f"F{i:02d}").mkdir(
                parents=True, exist_ok=True
            )

    new_entries: dict[str, Any] = dict(kept_entries)
    space_lock = threading.Lock()
    art_lock = threading.Lock()
    dir_art_cache: dict[Path, Optional[Path]] = {}

    with tempfile.TemporaryDirectory(prefix="ipod_sync_") as tmpdir:
        work_dir = Path(tmpdir) / "work"
        art_dir = Path(tmpdir) / "art"
        work_dir.mkdir()
        art_dir.mkdir()

        def process_one(item: tuple[str, int, int, bool]) -> tuple[str, Optional[dict[str, Any]], str]:
            rel, mtime_ns, size, is_update = item
            src_path = source_root / rel
            try:
                probe = probe_audio(src_path)
                action, target_ext, target_sr = decide_action(src_path.suffix, probe)
                ipod_rel = make_ipod_rel_path(rel, target_ext)

                if args.dry_run:
                    meta = extract_metadata(src_path, probe, target_ext, action)
                    entry = {
                        "mtime_ns": mtime_ns,
                        "size": size,
                        "ipod_rel_path": ipod_rel,
                        "ipod_size": size,
                        "metadata": asdict(meta),
                    }
                    return (rel, entry, "updated" if is_update else "added")

                if action == "copy":
                    staged_path = src_path
                    cleanup_staged = False
                else:
                    staged_path = work_dir / f"{hashlib.sha1(rel.encode()).hexdigest()}{target_ext}"
                    transcode_to_temp(src_path, action, target_sr, probe.channels, staged_path)
                    cleanup_staged = True

                try:
                    out_size = staged_path.stat().st_size
                    # Check free space atomically before writing to iPod
                    with space_lock:
                        free_now = get_free_bytes(ipod_root)
                        if free_now - out_size < reserve_bytes:
                            log.warning(
                                "Skipping %s: insufficient space on iPod (free=%.1fMB, need=%.1fMB + %dMB reserve)",
                                rel,
                                free_now / (1024 * 1024),
                                out_size / (1024 * 1024),
                                args.reserve_mb,
                            )
                            return (rel, None, "skipped_space")

                        dest_path = ipod_root / ipod_rel
                        dest_path.parent.mkdir(parents=True, exist_ok=True)
                        tmp_dest = dest_path.with_suffix(dest_path.suffix + ".tmp")
                        shutil.copyfile(staged_path, tmp_dest)
                        tmp_dest.replace(dest_path)

                    # Re-probe output if transcoded so iTunesDB gets exact bitrate/samplerate
                    out_probe = probe_audio(staged_path) if action != "copy" else probe
                    meta = extract_metadata(src_path, out_probe, target_ext, action)
                    entry = {
                        "mtime_ns": mtime_ns,
                        "size": size,
                        "ipod_rel_path": ipod_rel,
                        "ipod_size": out_size,
                        "metadata": asdict(meta),
                    }
                    return (rel, entry, "updated" if is_update else "added")
                finally:
                    if cleanup_staged and staged_path.exists():
                        staged_path.unlink(missing_ok=True)

            except Exception as exc:
                log.error("Failed processing %s: %s", rel, exc)
                return (rel, None, "failed")

        if to_process:
            log.info("Processing %d tracks with %d worker(s)...", len(to_process), args.jobs)
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
                for rel, entry, status in pool.map(process_one, to_process):
                    if status == "added" and entry is not None:
                        new_entries[rel] = entry
                        stats.added += 1
                    elif status == "updated" and entry is not None:
                        new_entries[rel] = entry
                        stats.updated += 1
                    elif status == "skipped_space":
                        stats.skipped_space += 1
                    else:
                        stats.failed += 1

        # Build sorted track list + resolve artwork for all synced tracks
        sorted_rels = sorted(new_entries.keys())
        rel_to_index = {rel: idx for idx, rel in enumerate(sorted_rels)}
        db_tracks: list[dict[str, Any]] = []

        log.info("Extracting artwork for %d synced tracks...", len(sorted_rels))
        for rel in sorted_rels:
            entry = new_entries[rel]
            meta = entry["metadata"]
            src_path = source_root / rel
            art_path = (
                resolve_artwork_file(src_path, art_dir, dir_art_cache, art_lock)
                if not args.dry_run
                else None
            )
            db_tracks.append(
                {
                    **meta,
                    "ipod_path": rel_to_ipod_colon_path(entry["ipod_rel_path"]),
                    "size": entry["ipod_size"],
                    "mtime": int(entry["mtime_ns"] // 1_000_000_000),
                    "artwork_path": art_path or "",
                }
            )

        # Parse M3U/M3U8 playlists
        db_playlists: list[dict[str, Any]] = []
        for pl_file in sorted(playlist_files):
            indices = parse_m3u_playlist(pl_file, source_root, rel_to_index)
            if indices:
                db_playlists.append({"name": pl_file.stem, "track_indices": indices})
        stats.playlists = len(db_playlists)

        if not args.dry_run:
            db_manifest_path = Path(tmpdir) / "db_manifest.json"
            db_manifest_path.write_text(
                json.dumps(
                    {
                        "ipod_name": args.ipod_name,
                        "tracks": db_tracks,
                        "playlists": db_playlists,
                    }
                ),
                encoding="utf-8",
            )

            cmd = [
                args.db_helper,
                "--mountpoint",
                str(ipod_root),
                "--manifest",
                str(db_manifest_path),
                "--model",
                args.model,
            ]
            if args.guid:
                cmd += ["--guid", args.guid]

            log.info("Invoking %s...", args.db_helper)
            res = subprocess.run(cmd, check=False)
            if res.returncode != 0:
                raise RuntimeError(f"ipod-db-sync failed with exit code {res.returncode}")

            save_manifest(ipod_root, new_entries)

    stats.elapsed_sec = round(time.monotonic() - t0, 1)
    log.info(
        "Sync complete in %.1fs: %d added, %d updated, %d kept, %d removed, %d skipped (space), %d failed, %d playlists",
        stats.elapsed_sec,
        stats.added,
        stats.updated,
        stats.kept,
        stats.removed,
        stats.skipped_space,
        stats.failed,
        stats.playlists,
    )

    if args.summary_file:
        Path(args.summary_file).write_text(json.dumps(asdict(stats), indent=2), encoding="utf-8")

    return stats


def build_arg_parser() -> argparse.ArgumentParser:
    default_jobs = max(1, min((os.cpu_count() or 2) // 2, 4))
    p = argparse.ArgumentParser(description="Sync music library to iPod Classic.")
    p.add_argument("--source", default=os.environ.get("MUSIC_DIR", "/music"))
    p.add_argument("--ipod", default=os.environ.get("IPOD_DIR", "/ipod"))
    p.add_argument("--guid", default=os.environ.get("IPOD_GUID", ""))
    p.add_argument("--model", default=os.environ.get("IPOD_MODEL", "xC297"))
    p.add_argument("--ipod-name", default=os.environ.get("IPOD_NAME", "iPod"))
    p.add_argument("--jobs", type=int, default=int(os.environ.get("SYNC_JOBS", default_jobs)))
    p.add_argument(
        "--reserve-mb", type=int, default=int(os.environ.get("RESERVE_MB", "256"))
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        default=os.environ.get("DRY_RUN", "false").lower() in {"1", "true", "yes"},
    )
    p.add_argument(
        "--db-helper", default=os.environ.get("DB_HELPER", "/usr/local/bin/ipod-db-sync")
    )
    p.add_argument("--summary-file", default=os.environ.get("SUMMARY_FILE", ""))
    return p


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()
    try:
        stats = sync_library(args)
        if stats.failed > 0 and (stats.added + stats.updated + stats.kept) == 0:
            return 1
        return 0
    except Exception as exc:
        log.exception("Fatal sync error: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
