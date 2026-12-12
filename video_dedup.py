#!/usr/bin/env python3
"""Scalable, review-first video duplicate finder.

The scanner uses FFmpeg/FFprobe and only Python's standard library.  It first
extracts inexpensive key-frame fingerprints to build an index, then decodes
fixed-interval frames only for likely pairs. Scanning and saving decisions
leave videos untouched. Applying a plan or moving a file changes the library.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import heapq
import http.server
import json
import math
import mimetypes
import os
import re
import shlex
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
import zlib
import run_store
import audio_semantics
from openai_credit_meter import CreditBudgetError
from array import array
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator, Sequence

VERSION = "1.6.0"
DEFAULT_MINIMUM_VIDEO_DURATION = 10.0
FRAME_WIDTH = 9
FRAME_HEIGHT = 8
FRAME_BYTES = FRAME_WIDTH * FRAME_HEIGHT
REGION_GRID = 3
REGION_COUNT = REGION_GRID * REGION_GRID
REGION_REQUIRED = REGION_COUNT - 2
EXTRACT_WIDTH = FRAME_WIDTH * REGION_GRID
EXTRACT_HEIGHT = FRAME_HEIGHT * REGION_GRID
EXTRACT_BYTES = EXTRACT_WIDTH * EXTRACT_HEIGHT
DEFAULT_EXTENSIONS = {
    ".3gp",
    ".asf",
    ".avi",
    ".divx",
    ".flv",
    ".m1v",
    ".m2ts",
    ".m2v",
    ".m4peg",
    ".mpe",
    ".m4v",
    ".mkv",
    ".mov",
    ".mp2",
    ".mp4",
    ".mp4v",
    ".mpeg",
    ".mpeg4",
    ".mpg",
    ".mpv",
    ".mts",
    ".ogv",
    ".ts",
    ".vob",
    ".webm",
    ".wmv",
}
SAMPLE_STRUCT = struct.Struct("<QQBf")  # dHash, aHash, mean luma, time
# Regional hashes need a fresh extraction; exact file hashes remain reusable.
FAST_CACHE_KIND = "fast-regions-v2"
DETAILED_CACHE_KIND = "detailed-regions-v2"
CACHE_COMMIT_BATCH = 100
PTS_TIME_PATTERN = re.compile(rb"pts_time:([+-]?(?:\d+(?:\.\d*)?|\.\d+))")
REVIEW_STRATEGIES = (
    "manual",
    "delete-shallower",
    "delete-shorter-name",
    "delete-numbered-name",
    "delete-fully-covered",
)

# Containers and video codecs that current desktop browsers can generally play
# without conversion. Everything else is converted to a fragmented MP4 preview
# as it is requested, so review does not require a pre-transcoding pass.
BROWSER_NATIVE_VIDEO_CODECS = {
    ".mp4": {"av1", "h264", "hevc", "vp9"},
    ".m4v": {"av1", "h264", "hevc", "vp9"},
    ".mov": {"av1", "h264", "hevc", "vp9"},
    ".ogv": {"theora"},
    ".webm": {"av1", "vp8", "vp9"},
}


class DedupError(RuntimeError):
    pass


@dataclass
class ReviewDecision:
    keepers: set[int]
    removal_order: list[int]
    method: str


@dataclass(frozen=True)
class Sample:
    dhash: int
    ahash: int
    mean: int
    timestamp: float
    regions: tuple[Sample, ...] = ()


@dataclass
class VideoRecord:
    id: int
    path: str
    size: int
    mtime_ns: int
    duration: float
    width: int
    height: int
    codec: str
    fast_samples: list[Sample]
    sha256: str | None = None
    detailed_samples: list[Sample] | None = None
    fast_token_index: dict[int, list[int]] | None = field(
        default=None, init=False, repr=False
    )

    def public(self) -> dict:
        return {
            "id": self.id,
            "path": self.path,
            "size_bytes": self.size,
            "mtime_ns": self.mtime_ns,
            "duration_seconds": round(self.duration, 3),
            "width": self.width,
            "height": self.height,
            "codec": self.codec,
            "sha256": self.sha256,
            "fast_sample_count": len(self.fast_samples),
            "detailed_sample_count": (
                len(self.detailed_samples)
                if self.detailed_samples is not None
                else None
            ),
        }


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def run_process(
    command: Sequence[str],
    *,
    timeout: float | None = None,
    media_path: Path | str | None = None,
) -> subprocess.CompletedProcess[bytes]:
    try:
        proc = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except FileNotFoundError as exc:
        raise DedupError(f"Required command not found: {command[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        target = media_path if media_path is not None else command[-1]
        raise DedupError(f"Timed out while reading media: {target}") from exc
    if proc.returncode:
        detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()
        tail = detail[-1] if detail else f"exit code {proc.returncode}"
        target = media_path if media_path is not None else command[-1]
        raise DedupError(f"{command[0]} failed for {target}: {tail}")
    return proc


def run_checked(
    command: Sequence[str],
    *,
    timeout: float | None = None,
    media_path: Path | str | None = None,
) -> bytes:
    return run_process(command, timeout=timeout, media_path=media_path).stdout


def executable_version(name: str) -> str | None:
    path = shutil.which(name)
    if not path:
        return None
    try:
        output = run_checked([path, "-version"], timeout=15).decode("utf-8", "replace")
        return output.splitlines()[0] if output else path
    except DedupError:
        return path


def discover_videos(
    roots: Sequence[str], depth: int, extensions: set[str], follow_symlinks: bool
) -> list[Path]:
    found: dict[str, Path] = {}
    for raw_root in roots:
        root = Path(raw_root).expanduser().resolve()
        if not root.exists():
            raise DedupError(f"Folder does not exist: {root}")
        if root.is_file():
            candidates = [root]
        else:
            candidates = []
            visited: set[tuple[int, int] | Path] = set()
            for current, dirs, files in os.walk(root, followlinks=follow_symlinks):
                current_path = Path(current)
                if follow_symlinks:
                    info = current_path.stat()
                    identity = (info.st_dev, info.st_ino) if info.st_ino else current_path.resolve()
                    if identity in visited:
                        dirs.clear()
                        continue
                    visited.add(identity)
                # Avoid using a nested quarantine as a source of retained copies.
                dirs[:] = [d for d in dirs if not d.lower().startswith("video-dedup-quarantine-")]
                relative_depth = len(current_path.relative_to(root).parts)
                if depth >= 0 and relative_depth >= depth:
                    dirs[:] = []
                if not follow_symlinks:
                    dirs[:] = [d for d in dirs if not (current_path / d).is_symlink()]
                candidates.extend(current_path / name for name in files if Path(name).suffix.lower() in extensions)
        for path in candidates:
            if path.suffix.lower() not in extensions or (
                path.is_symlink() and not follow_symlinks
            ):
                continue
            try:
                resolved = path.resolve(strict=True)
            except OSError:
                continue
            key = os.path.normcase(str(resolved))
            found[key] = resolved
    return sorted(found.values(), key=lambda p: os.path.normcase(str(p)))


def _parse_float(value: object, default: float = 0.0) -> float:
    try:
        parsed = float(value)  # type: ignore[arg-type]
        return parsed if math.isfinite(parsed) else default
    except (TypeError, ValueError):
        return default


def probe_video(path: Path, include_keyframes: bool) -> tuple[dict, list[float]]:
    try:
        return _probe_video(path, include_keyframes, thorough=False)
    except (
        DedupError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ) as first_error:
        # Some MPEG transport streams and files with large headers need a wider
        # analyze window. Keep the normal path cheap and pay for this only after
        # the ordinary probe fails.
        try:
            return _probe_video(path, include_keyframes, thorough=True)
        except (
            DedupError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
            ValueError,
        ) as retry_error:
            if isinstance(retry_error, DedupError):
                raise retry_error from first_error
            raise DedupError(
                f"ffprobe returned invalid metadata for {path}: {retry_error}"
            ) from first_error


def _probe_video(
    path: Path, include_keyframes: bool, thorough: bool
) -> tuple[dict, list[float]]:
    entries = "format=duration:stream=codec_name,width,height,duration"
    command = ["ffprobe", "-v", "error"]
    if thorough:
        command += ["-analyzeduration", "100M", "-probesize", "100M"]
    if include_keyframes:
        command += ["-skip_frame", "nokey", "-show_frames"]
        entries += ":frame=best_effort_timestamp_time"
    command += [
        "-select_streams",
        "v:0",
        "-show_entries",
        entries,
        "-of",
        "json",
        str(path),
    ]
    payload = json.loads(
        run_checked(command, timeout=300 if thorough else 180, media_path=path).decode(
            "utf-8", "replace"
        )
    )
    streams = payload.get("streams") or []
    if not streams:
        raise DedupError(f"No video stream found: {path}")
    stream = streams[0]
    duration = _parse_float(stream.get("duration")) or _parse_float(
        (payload.get("format") or {}).get("duration")
    )
    if duration <= 0:
        raise DedupError(f"Could not determine a positive duration: {path}")
    metadata = {
        "duration": duration,
        "width": int(stream.get("width") or 0),
        "height": int(stream.get("height") or 0),
        "codec": str(stream.get("codec_name") or "unknown"),
    }
    timestamps = []
    for frame in payload.get("frames") or []:
        value = _parse_float(frame.get("best_effort_timestamp_time"), -1.0)
        if value >= 0:
            timestamps.append(value)
    return metadata, timestamps


def frame_sample(frame: bytes, timestamp: float) -> Sample:
    if len(frame) != FRAME_BYTES:
        raise ValueError("Unexpected raw frame size")
    dhash = 0
    for row in range(FRAME_HEIGHT):
        start = row * FRAME_WIDTH
        for col in range(FRAME_WIDTH - 1):
            dhash = (dhash << 1) | (frame[start + col] > frame[start + col + 1])
    pixels = [
        frame[row * FRAME_WIDTH + col]
        for row in range(FRAME_HEIGHT)
        for col in range(8)
    ]
    mean = sum(pixels) // len(pixels)
    ahash = 0
    for value in pixels:
        ahash = (ahash << 1) | (value >= mean)
    return Sample(dhash=dhash, ahash=ahash, mean=mean, timestamp=timestamp)


def regional_frame_sample(frame: bytes, timestamp: float) -> Sample:
    """Keep a whole-frame hash plus independently normalized spatial tiles."""
    if len(frame) != EXTRACT_BYTES:
        raise ValueError("Unexpected regional raw frame size")
    whole = bytes(
        sum(
            frame[(row * REGION_GRID + dy) * EXTRACT_WIDTH + col * REGION_GRID + dx]
            for dy in range(REGION_GRID)
            for dx in range(REGION_GRID)
        ) // REGION_COUNT
        for row in range(FRAME_HEIGHT)
        for col in range(FRAME_WIDTH)
    )
    base = frame_sample(whole, timestamp)
    regions = tuple(
        frame_sample(bytes(
            frame[(tile_y * FRAME_HEIGHT + row) * EXTRACT_WIDTH + tile_x * FRAME_WIDTH + col]
            for row in range(FRAME_HEIGHT)
            for col in range(FRAME_WIDTH)
        ), timestamp)
        for tile_y in range(REGION_GRID)
        for tile_x in range(REGION_GRID)
    )
    return Sample(base.dhash, base.ahash, base.mean, timestamp, regions)


def _samples_from_raw(
    raw: bytes, source: Path | str, timestamps: Sequence[float] | None, interval: float
) -> list[Sample]:
    count = len(raw) // EXTRACT_BYTES
    if count == 0:
        raise DedupError(f"FFmpeg produced no frames: {source}")
    if len(raw) % EXTRACT_BYTES:
        log(
            f"warning: ignoring {len(raw) % EXTRACT_BYTES} trailing raw bytes for {source}"
        )
    if timestamps is not None and len(timestamps) != count:
        usable = min(len(timestamps), count)
        if usable == 0:
            timestamps = None
        else:
            count = usable
    result = []
    for index in range(count):
        stamp = timestamps[index] if timestamps is not None else index * interval
        frame = raw[index * EXTRACT_BYTES : (index + 1) * EXTRACT_BYTES]
        result.append(regional_frame_sample(frame, float(stamp)))
    return result


def extract_fast(path: Path, max_frames: int) -> tuple[dict, list[Sample]]:
    metadata, _ = probe_video(path, include_keyframes=False)
    spacing = max(0.001, metadata["duration"] / max_frames)
    command = [
        "ffmpeg",
        "-hide_banner",
        "-nostats",
        "-loglevel",
        "info",
        "-skip_frame",
        "nokey",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-vf",
        (
            f"select=isnan(prev_selected_t)+gte(t-prev_selected_t\\,{spacing:.9g}),"
            f"scale={EXTRACT_WIDTH}:{EXTRACT_HEIGHT}:flags=area,format=gray,showinfo"
        ),
        "-fps_mode",
        "passthrough",
        "-frames:v",
        str(max_frames),
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "pipe:1",
    ]
    process = run_process(command, timeout=3600, media_path=path)
    timestamps = [
        float(match.group(1)) for match in PTS_TIME_PATTERN.finditer(process.stderr)
    ]
    fallback_interval = metadata["duration"] / max(
        1, len(process.stdout) // EXTRACT_BYTES - 1
    )
    samples = _samples_from_raw(
        process.stdout, path, timestamps or None, fallback_interval
    )
    return metadata, samples


def extract_detailed(path: Path, interval: float) -> list[Sample]:
    command = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-vf",
        f"fps=1/{interval:g},scale={EXTRACT_WIDTH}:{EXTRACT_HEIGHT}:flags=area,format=gray",
        "-fps_mode",
        "passthrough",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "pipe:1",
    ]
    raw = run_checked(command, timeout=3600, media_path=path)
    return _samples_from_raw(raw, path, None, interval)


def encode_samples(samples: Sequence[Sample]) -> bytes:
    raw = bytearray()
    for sample in samples:
        if len(sample.regions) not in (0, REGION_COUNT):
            raise ValueError("Unexpected fingerprint region count")
        raw.append(len(sample.regions))
        raw += SAMPLE_STRUCT.pack(
            sample.dhash, sample.ahash, sample.mean, sample.timestamp
        )
        for region in sample.regions:
            raw += SAMPLE_STRUCT.pack(
                region.dhash, region.ahash, region.mean, sample.timestamp
            )
    return zlib.compress(bytes(raw), level=6)


def decode_samples(blob: bytes) -> list[Sample]:
    raw = zlib.decompress(blob)
    result = []
    offset = 0
    while offset < len(raw):
        region_count = raw[offset]
        offset += 1
        end = offset + (region_count + 1) * SAMPLE_STRUCT.size
        if region_count not in (0, REGION_COUNT) or end > len(raw):
            raise DedupError("Fingerprint cache is corrupt")
        dhash, ahash, mean, timestamp = SAMPLE_STRUCT.unpack_from(raw, offset)
        regions = tuple(
            Sample(
                dhash=region_dhash,
                ahash=region_ahash,
                mean=region_mean,
                timestamp=region_timestamp,
            )
            for region_dhash, region_ahash, region_mean, region_timestamp in (
                SAMPLE_STRUCT.unpack_from(raw, offset + index * SAMPLE_STRUCT.size)
                for index in range(1, region_count + 1)
            )
        )
        result.append(
            Sample(
                dhash=dhash,
                ahash=ahash,
                mean=mean,
                timestamp=timestamp,
                regions=regions,
            )
        )
        offset = end
    return result


class FingerprintCache:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path)
        self._pending_writes = 0
        self.connection.execute("PRAGMA busy_timeout=5000")
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=NORMAL")
        self.connection.execute("""
            CREATE TABLE IF NOT EXISTS fingerprints (
                path TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                kind TEXT NOT NULL,
                interval REAL NOT NULL,
                metadata TEXT NOT NULL,
                samples BLOB NOT NULL,
                PRIMARY KEY(path, size, mtime_ns, kind, interval)
            )
            """)
        self.connection.execute("""
            CREATE TABLE IF NOT EXISTS failures (
                path TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                kind TEXT NOT NULL,
                error TEXT NOT NULL,
                PRIMARY KEY(path, size, mtime_ns, kind)
            )
            """)
        self.connection.execute("""
            CREATE TABLE IF NOT EXISTS file_hashes (
                path TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                algorithm TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY(path, size, mtime_ns, algorithm)
            )
            """)

    def _changed(self) -> None:
        self._pending_writes += 1
        if self._pending_writes >= CACHE_COMMIT_BATCH:
            self.flush()

    def flush(self) -> None:
        if self._pending_writes:
            self.connection.commit()
            self._pending_writes = 0

    def get(
        self, path: str, size: int, mtime_ns: int, kind: str, interval: float
    ) -> tuple[dict, list[Sample]] | None:
        row = self.connection.execute(
            "SELECT metadata, samples FROM fingerprints WHERE path=? AND size=? AND mtime_ns=? AND kind=? AND interval=?",
            (path, size, mtime_ns, kind, interval),
        ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row[0]), decode_samples(row[1])
        except (DedupError, json.JSONDecodeError, TypeError, ValueError, zlib.error, struct.error):
            # A partial/corrupt row should cost one recomputation, not abort the
            # entire library scan.
            self.connection.execute(
                "DELETE FROM fingerprints WHERE path=? AND size=? AND mtime_ns=? AND kind=? AND interval=?",
                (path, size, mtime_ns, kind, interval),
            )
            self._changed()
            return None

    def put(
        self,
        path: str,
        size: int,
        mtime_ns: int,
        kind: str,
        interval: float,
        metadata: dict,
        samples: Sequence[Sample],
    ) -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO fingerprints(path,size,mtime_ns,kind,interval,metadata,samples) VALUES(?,?,?,?,?,?,?)",
            (
                path,
                size,
                mtime_ns,
                kind,
                interval,
                json.dumps(metadata, separators=(",", ":")),
                encode_samples(samples),
            ),
        )
        self.connection.execute(
            "DELETE FROM failures WHERE path=? AND size=? AND mtime_ns=? AND kind=?",
            (path, size, mtime_ns, kind),
        )
        self._changed()

    def get_failure(self, path: str, size: int, mtime_ns: int, kind: str) -> str | None:
        row = self.connection.execute(
            "SELECT error FROM failures WHERE path=? AND size=? AND mtime_ns=? AND kind=?",
            (path, size, mtime_ns, kind),
        ).fetchone()
        return str(row[0]) if row else None

    def put_failure(
        self, path: str, size: int, mtime_ns: int, kind: str, error: str
    ) -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO failures(path,size,mtime_ns,kind,error) VALUES(?,?,?,?,?)",
            (path, size, mtime_ns, kind, error),
        )
        self._changed()

    def get_file_hash(
        self, path: str, size: int, mtime_ns: int, algorithm: str
    ) -> str | None:
        row = self.connection.execute(
            "SELECT value FROM file_hashes WHERE path=? AND size=? AND mtime_ns=? AND algorithm=?",
            (path, size, mtime_ns, algorithm),
        ).fetchone()
        return str(row[0]) if row else None

    def put_file_hash(
        self, path: str, size: int, mtime_ns: int, algorithm: str, value: str
    ) -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO file_hashes(path,size,mtime_ns,algorithm,value) VALUES(?,?,?,?,?)",
            (path, size, mtime_ns, algorithm, value),
        )
        self._changed()

    def close(self) -> None:
        self.flush()
        self.connection.close()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024 * 4):
            digest.update(chunk)
    return digest.hexdigest()


def splitmix64(value: int) -> int:
    value = (value + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
    value = ((value ^ (value >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
    value = ((value ^ (value >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
    return value ^ (value >> 31)


def sample_tokens(sample: Sample) -> Iterator[int]:
    # Eight independent 16-bit bands. The band number is part of the key.
    for band in range(4):
        yield (band << 16) | ((sample.dhash >> (band * 16)) & 0xFFFF)
    for band in range(4):
        yield ((band + 4) << 16) | ((sample.ahash >> (band * 16)) & 0xFFFF)
    # Position is part of the key: a shared logo in one tile only retrieves
    # candidates; it cannot stand in for matching the rest of the picture.
    for position, region in enumerate(sample.regions):
        if informative_sample(region):
            for token in sample_tokens(region):
                yield ((position + 1) * 8 << 16) + token


def informative_sample(sample: Sample) -> bool:
    return (
        not (sample.dhash == 0 and sample.ahash in (0, 0xFFFFFFFFFFFFFFFF))
        or any(informative_sample(region) for region in sample.regions)
    )


def selected_tokens(samples: Sequence[Sample], limit: int) -> list[int]:
    tokens: set[int] = set()
    for sample in samples:
        # Flat frames generate extremely common, low-information keys.
        if not informative_sample(sample):
            continue
        tokens.update(sample_tokens(sample))
    if len(tokens) <= limit:
        return list(tokens)
    # Reserve space for whole-frame keys so regional keys cannot crowd out
    # existing re-encode/compilation retrieval within the same memory budget.
    whole = {token for token in tokens if token < (8 << 16)}
    retained = heapq.nsmallest((limit + 1) // 2, whole, key=splitmix64)
    return retained + heapq.nsmallest(limit - len(retained), tokens - set(retained), key=splitmix64)


def build_candidates(
    videos: Sequence[VideoRecord],
    token_limit: int,
    minimum_shared: int,
    max_frequency: int,
    per_video_limit: int,
) -> set[tuple[int, int]]:
    index: dict[int, array] = {}
    selected: list[list[int]] = []
    for video in videos:
        keys = selected_tokens(video.fast_samples, token_limit)
        selected.append(keys)
        for key in keys:
            index.setdefault(key, array("I")).append(video.id)
    candidates: set[tuple[int, int]] = set()
    for video in videos:
        scores: dict[int, int] = defaultdict(int)
        for key in selected[video.id]:
            owners = index[key]
            if len(owners) > max_frequency:
                continue
            for other in owners:
                if other != video.id:
                    scores[other] += 1
        ranked = sorted(
            (
                (score, other)
                for other, score in scores.items()
                if score >= minimum_shared
            ),
            reverse=True,
        )[:per_video_limit]
        candidates.update(
            (min(video.id, other), max(video.id, other)) for _, other in ranked
        )
    return candidates


def whole_sample_distance(left: Sample, right: Sample) -> int:
    # Mean luma is a small penalty, while the two perceptual hashes dominate.
    return (
        (left.dhash ^ right.dhash).bit_count()
        + (left.ahash ^ right.ahash).bit_count()
        + min(8, abs(left.mean - right.mean) // 16)
    )


def sample_distance(left: Sample, right: Sample) -> int:
    whole = whole_sample_distance(left, right)
    if len(left.regions) != REGION_COUNT or len(right.regions) != REGION_COUNT:
        return whole
    distances = sorted(
        whole_sample_distance(a, b)
        for a, b in zip(left.regions, right.regions)
        if informative_sample(a) and informative_sample(b)
    )
    if len(distances) < REGION_REQUIRED:
        return whole
    # Compare the best seven of nine textured tiles. Discarded tiles can
    # change on every frame, allowing floating as well as static watermarks.
    # Average the retained distances to soften logo edges crossing tile borders,
    # but still require a majority of all nine tiles to agree individually.
    # A small penalty keeps threshold=0 strict and favors whole-frame matches.
    regional = max(
        math.ceil(sum(distances[:REGION_REQUIRED]) / REGION_REQUIRED),
        distances[REGION_COUNT // 2],
    )
    return min(whole, regional + 4)


def matching_points(
    left: Sequence[Sample], right: Sequence[Sample], threshold: int
) -> list[tuple[int, int, int]]:
    band_index: dict[int, list[int]] = defaultdict(list)
    for index, sample in enumerate(right):
        if not informative_sample(sample):
            continue
        for token in sample_tokens(sample):
            band_index[token].append(index)
    points: list[tuple[int, int, int]] = []
    for left_index, sample in enumerate(left):
        if not informative_sample(sample):
            continue
        possible: set[int] = set()
        for token in sample_tokens(sample):
            possible.update(band_index.get(token, ()))
        for right_index in possible:
            distance = sample_distance(sample, right[right_index])
            if distance <= threshold:
                points.append((left_index, right_index, distance))
    return points


def fast_candidate_likely(
    left: VideoRecord, right: VideoRecord, threshold: int, min_segment: float
) -> bool:
    tolerance = 2.0
    required = 1 if min(left.duration, right.duration) < min_segment else 2
    if right.fast_token_index is None:
        right.fast_token_index = defaultdict(list)
        for right_index, sample in enumerate(right.fast_samples):
            if not informative_sample(sample):
                continue
            for token in sample_tokens(sample):
                right.fast_token_index[token].append(right_index)
    bucket_left: dict[int, set[int]] = defaultdict(set)
    bucket_right: dict[int, set[int]] = defaultdict(set)
    for left_index, sample in enumerate(left.fast_samples):
        if not informative_sample(sample):
            continue
        possible: set[int] = set()
        for token in sample_tokens(sample):
            possible.update(right.fast_token_index.get(token, ()))
        for right_index in possible:
            other = right.fast_samples[right_index]
            if sample_distance(sample, other) > threshold:
                continue
            bucket = round((other.timestamp - sample.timestamp) / tolerance)
            bucket_left[bucket].add(left_index)
            bucket_right[bucket].add(right_index)
            if min(len(bucket_left[bucket]), len(bucket_right[bucket])) >= required:
                return True
    return False


def _runs(values: Sequence[int]) -> list[list[int]]:
    if not values:
        return []
    runs = [[values[0]]]
    for value in values[1:]:
        if value <= runs[-1][-1] + 2:  # tolerate one missed sample
            runs[-1].append(value)
        else:
            runs.append([value])
    return runs


def normalize_coverage_bins(values: set[int], sample_count: int) -> set[int]:
    """Treat one-sample holes and boundary misses as sampling uncertainty."""
    if not values:
        return set()
    normalized = set(values)
    ordered = sorted(values)
    for left, right in zip(ordered, ordered[1:]):
        if right - left == 2:
            normalized.add(left + 1)
    if min(normalized) <= 1:
        normalized.update(range(0, min(normalized)))
    if max(normalized) >= sample_count - 2:
        normalized.update(range(max(normalized) + 1, sample_count))
    return normalized


def detailed_match(
    left: VideoRecord,
    right: VideoRecord,
    interval: float,
    threshold: int,
    min_segment: float,
) -> dict | None:
    assert left.detailed_samples is not None and right.detailed_samples is not None
    a = left.detailed_samples
    b = right.detailed_samples
    points = matching_points(a, b, threshold)
    if not points:
        return None
    offset_counts: dict[int, int] = defaultdict(int)
    point_lookup: dict[tuple[int, int], int] = {}
    for i, j, distance in points:
        offset_counts[j - i] += 1
        point_lookup[(i, j)] = distance
    offsets = [
        item[1]
        for item in heapq.nlargest(
            20, ((count, offset) for offset, count in offset_counts.items())
        )
    ]
    min_samples = max(1, math.ceil(min_segment / interval))
    used_a: set[int] = set()
    used_b: set[int] = set()
    chosen: list[tuple[int, int, int]] = []
    for base_offset in offsets:
        available: list[tuple[int, int, int]] = []
        for i in range(len(a)):
            options = []
            for offset in (base_offset - 1, base_offset, base_offset + 1):
                j = i + offset
                candidate_distance = point_lookup.get((i, j))
                if (
                    candidate_distance is not None
                    and i not in used_a
                    and j not in used_b
                ):
                    options.append((abs(offset - base_offset), candidate_distance, j))
            if options:
                # Prefer the established temporal alignment over a lower-distance
                # neighboring frame. Overlays can otherwise make the greedy
                # matcher skip/reuse frames even when every aligned frame matches.
                _, distance, j = min(options)
                available.append((i, j, distance))
        by_i = {i: (j, distance) for i, j, distance in available}
        for run in _runs(sorted(by_i)):
            span = run[-1] - run[0] + 1
            if len(run) < min_samples or span < min_samples:
                continue
            run_points = [(i, by_i[i][0], by_i[i][1]) for i in run]
            # Enforce forward order and one-to-one matches.
            run_points.sort()
            monotonic: list[tuple[int, int, int]] = []
            last_j = -1
            for point in run_points:
                if point[1] > last_j:
                    monotonic.append(point)
                    last_j = point[1]
            if len(monotonic) < min_samples:
                continue
            for i, j, distance in monotonic:
                used_a.add(i)
                used_b.add(j)
                chosen.append((i, j, distance))
    if len(chosen) < min_samples:
        return None
    covered_a = normalize_coverage_bins(used_a, len(a))
    covered_b = normalize_coverage_bins(used_b, len(b))
    overlap = min(len(covered_a), len(covered_b)) * interval
    a_percent = min(100.0, 100.0 * len(covered_a) / max(1, len(a)))
    b_percent = min(100.0, 100.0 * len(covered_b) / max(1, len(b)))
    confidence = max(
        0.0, 1.0 - (sum(p[2] for p in chosen) / len(chosen)) / max(1, threshold + 8)
    )
    return {
        "a_id": left.id,
        "b_id": right.id,
        "kind": "perceptual",
        "overlap_seconds": round(min(overlap, left.duration, right.duration), 3),
        "a_duplicated_percent": round(a_percent, 2),
        "b_duplicated_percent": round(b_percent, 2),
        "confidence": round(confidence, 4),
        "a_sample_ranges": compress_ranges(covered_a),
        "b_sample_ranges": compress_ranges(covered_b),
        # Preserve paired segments. Independent coverage unions cannot recover
        # alignment when a compilation reorders clips or contains gaps.
        "aligned_ranges": aligned_time_ranges(chosen, a, b, interval, left.duration, right.duration),
    }


def aligned_time_ranges(points, a, b, interval, a_duration, b_duration) -> list[dict]:
    runs: list[list[tuple[int, int, int]]] = []
    for point in sorted(points):
        if runs and point[0] == runs[-1][-1][0] + 1 and point[1] == runs[-1][-1][1] + 1:
            runs[-1].append(point)
        else:
            runs.append([point])
    result = []
    for run in runs:
        first_a, first_b, _ = run[0]
        last_a, last_b, _ = run[-1]
        a_start, b_start = a[first_a].timestamp, b[first_b].timestamp
        seconds = min(a[last_a].timestamp + interval, a_duration) - a_start
        seconds = min(seconds, min(b[last_b].timestamp + interval, b_duration) - b_start)
        if seconds > 0:
            result.append({"a_start_seconds": round(a_start, 3),
                           "b_start_seconds": round(b_start, 3),
                           "duration_seconds": round(seconds, 3)})
    return result


def compress_ranges(values: Iterable[int]) -> list[list[int]]:
    ordered = sorted(set(values))
    if not ordered:
        return []
    ranges = [[ordered[0], ordered[0]]]
    for value in ordered[1:]:
        if value == ranges[-1][1] + 1:
            ranges[-1][1] = value
        else:
            ranges.append([value, value])
    return ranges


def expand_ranges(ranges: Sequence[Sequence[int]]) -> set[int]:
    result: set[int] = set()
    for start, end in ranges:
        result.update(range(int(start), int(end) + 1))
    return result


def load_fast_records(
    paths: Sequence[Path],
    cache: FingerprintCache,
    workers: int,
    max_fast_frames: int,
    retry_failures: bool = False,
) -> tuple[list[VideoRecord], list[dict]]:
    records: list[VideoRecord | None] = [None] * len(paths)
    failures: list[dict] = []
    pending: dict[concurrent.futures.Future, tuple[int, Path, os.stat_result]] = {}
    completed = 0
    cache_hits = 0
    cached_failures = 0
    lock = threading.Lock()

    def worker(path: Path) -> tuple[dict, list[Sample]]:
        return extract_fast(path, max_fast_frames)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for index, path in enumerate(paths):
            try:
                stat = path.stat()
            except OSError as exc:
                failures.append({"path": str(path), "error": f"stat failed: {exc}"})
                completed += 1
                continue
            cached_failure = (
                None
                if retry_failures
                else cache.get_failure(
                    str(path), stat.st_size, stat.st_mtime_ns, FAST_CACHE_KIND
                )
            )
            if cached_failure:
                failures.append(
                    {"path": str(path), "error": cached_failure, "cached": True}
                )
                completed += 1
                cached_failures += 1
                continue
            cached = cache.get(
                str(path), stat.st_size, stat.st_mtime_ns, FAST_CACHE_KIND, 0.0
            )
            if cached:
                metadata, samples = cached
                records[index] = VideoRecord(
                    index,
                    str(path),
                    stat.st_size,
                    stat.st_mtime_ns,
                    **metadata,
                    fast_samples=samples,
                )
                completed += 1
                cache_hits += 1
            else:
                pending[pool.submit(worker, path)] = (index, path, stat)
        if cache_hits:
            log(f"Loaded {cache_hits:,} fingerprints from cache")
        if cached_failures:
            log(f"Skipped {cached_failures:,} unchanged files with cached failures")
        for future in concurrent.futures.as_completed(pending):
            index, path, stat = pending[future]
            try:
                metadata, samples = future.result()
                records[index] = VideoRecord(
                    index,
                    str(path),
                    stat.st_size,
                    stat.st_mtime_ns,
                    **metadata,
                    fast_samples=samples,
                )
                cache.put(
                    str(path),
                    stat.st_size,
                    stat.st_mtime_ns,
                    FAST_CACHE_KIND,
                    0.0,
                    metadata,
                    samples,
                )
            except Exception as exc:  # one corrupt file must not abort a 10k-file run
                error = str(exc)
                failures.append({"path": str(path), "error": error})
                cache.put_failure(
                    str(path), stat.st_size, stat.st_mtime_ns, FAST_CACHE_KIND, error
                )
            with lock:
                completed += 1
                if completed % 25 == 0 or completed == len(paths):
                    log(f"Fast fingerprints: {completed:,}/{len(paths):,}")
    valid = [record for record in records if record is not None]
    # Failed records create holes; compact IDs are required by the indexes.
    for new_id, record in enumerate(valid):
        record.id = new_id
    return valid, failures


def compute_exact_groups(
    videos: Sequence[VideoRecord],
    workers: int,
    cache: FingerprintCache | None = None,
    failures: list[dict] | None = None,
) -> list[list[int]]:
    by_size: dict[int, list[VideoRecord]] = defaultdict(list)
    for video in videos:
        by_size[video.size].append(video)
    suspects = [
        video for group in by_size.values() if len(group) > 1 for video in group
    ]
    if not suspects:
        return []
    log(f"Hashing {len(suspects):,} same-size files for byte-exact duplicates")
    pending = []
    cached_count = 0
    for video in suspects:
        cached = (
            cache.get_file_hash(video.path, video.size, video.mtime_ns, "sha256")
            if cache
            else None
        )
        if cached:
            video.sha256 = cached
            cached_count += 1
        else:
            pending.append(video)
    if cached_count:
        log(f"Loaded {cached_count:,} exact hashes from cache")
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(file_sha256, Path(video.path)): video for video in pending
        }
        for future in concurrent.futures.as_completed(futures):
            video = futures[future]
            try:
                video.sha256 = future.result()
                if cache:
                    cache.put_file_hash(
                        video.path, video.size, video.mtime_ns, "sha256", video.sha256
                    )
            except Exception as exc:
                if failures is not None:
                    failures.append(
                        {"path": video.path, "error": f"exact hashing: {exc}"}
                    )
    by_hash: dict[str, list[int]] = defaultdict(list)
    for video in suspects:
        if video.sha256 is not None:
            by_hash[video.sha256].append(video.id)
    return [ids for ids in by_hash.values() if len(ids) > 1]


def exact_matches(
    groups: Sequence[Sequence[int]], videos: Sequence[VideoRecord]
) -> list[dict]:
    matches = []
    for group in groups:
        anchor = group[0]
        for other in group[1:]:
            overlap = min(videos[anchor].duration, videos[other].duration)
            matches.append(
                {
                    "a_id": anchor,
                    "b_id": other,
                    "kind": "exact",
                    "overlap_seconds": round(overlap, 3),
                    "a_duplicated_percent": 100.0,
                    "b_duplicated_percent": 100.0,
                    "confidence": 1.0,
                    "a_sample_ranges": [],
                    "b_sample_ranges": [],
                }
            )
    return matches


def filter_duplicate_matches(
    matches: Sequence[dict], minimum_percent: float
) -> tuple[list[dict], int]:
    """Keep pairs where either video's timeline meets the requested coverage."""
    eligible = [
        match
        for match in matches
        if max(
            float(match.get("a_duplicated_percent", 100.0 if match.get("kind") == "exact" else 0.0)),
            float(match.get("b_duplicated_percent", 100.0 if match.get("kind") == "exact" else 0.0)),
        )
        + 1e-9
        >= minimum_percent
    ]
    return eligible, len(matches) - len(eligible)


def load_detailed_records(
    videos: Sequence[VideoRecord],
    video_ids: Sequence[int],
    cache: FingerprintCache,
    interval: float,
    workers: int,
    failures: list[dict],
) -> None:
    """Load/decode confirmation samples while keeping SQLite on its owner thread."""
    pending_ids = []
    for video_id in video_ids:
        video = videos[video_id]
        cached = cache.get(
            video.path, video.size, video.mtime_ns, DETAILED_CACHE_KIND, interval
        )
        if cached:
            video.detailed_samples = cached[1]
        else:
            pending_ids.append(video_id)
    cached_count = len(video_ids) - len(pending_ids)
    if cached_count:
        log(f"Loaded {cached_count:,} detailed fingerprints from cache")
    completed = cached_count
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                extract_detailed, Path(videos[video_id].path), interval
            ): video_id
            for video_id in pending_ids
        }
        for future in concurrent.futures.as_completed(futures):
            video_id = futures[future]
            video = videos[video_id]
            try:
                samples = future.result()
                video.detailed_samples = samples
                metadata = {
                    "duration": video.duration,
                    "width": video.width,
                    "height": video.height,
                    "codec": video.codec,
                }
                cache.put(
                    video.path,
                    video.size,
                    video.mtime_ns,
                    DETAILED_CACHE_KIND,
                    interval,
                    metadata,
                    samples,
                )
            except Exception as exc:
                failures.append(
                    {"path": video.path, "error": f"detailed verification: {exc}"}
                )
            completed += 1
            if completed % 10 == 0 or completed == len(video_ids):
                log(f"Detailed fingerprints: {completed:,}/{len(video_ids):,}")


def check_output_paths(report: dict, *outputs: Path) -> None:
    """Check reported paths, including failed inputs, before writing outputs."""
    destinations = set(outputs)
    for section in ("files", "failures"):
        for item in report.get(section) or []:
            if isinstance(item, dict) and item.get("path") and Path(item["path"]) in destinations:
                raise DedupError("Choose an output path that does not overwrite a source video.")


def check_plan_path(report: dict, plan_path: Path, *reports: Path) -> None:
    result_path = plan_path.with_name(plan_path.stem + ".result.json")
    if plan_path in reports or result_path in reports:
        raise DedupError("Choose different paths for the plan, its result and the scan report.")
    check_output_paths(report, plan_path, result_path)


def scan(args: argparse.Namespace) -> int:
    """Keep each attempt, including failures, separate from the compatibility export."""
    output = Path(args.report).expanduser().resolve()
    root = Path(getattr(args, "runs_dir", None) or output.parent / "runs").expanduser().resolve()
    options = {key: value for key, value in vars(args).items() if not callable(value)}
    directory = run_store.create_run(root, {
        "status": "running", "tool_version": VERSION, "options": options,
        "roots": [str(Path(folder).expanduser().resolve()) for folder in args.folders],
        "export_report": str(output),
    })
    metadata = run_store.read_json(directory / "run.json")
    try:
        report = _scan(args)
        report.update(run_id=directory.name, run_directory=str(directory))
        run_store.write_json(directory / "report.json", report)
        run_store.write_json(directory / "scan-report.json", report)
        run_store.write_json(output, report)
        metadata.update(status="completed", summary=report["summary"], settings=report["settings"])
    except BaseException as exc:
        metadata.update(status="interrupted" if isinstance(exc, KeyboardInterrupt) else "failed", error=str(exc))
        raise
    finally:
        metadata["finished_at"] = run_store.timestamp()
        run_store.write_json(directory / "run.json", metadata)
    log(f"Report written to {output}")
    print(json.dumps({"ok": True, "report": str(output), **report["summary"]}, indent=2))
    return 0


def _scan(args: argparse.Namespace) -> dict:
    extensions = {
        item.lower() if item.startswith(".") else f".{item.lower()}"
        for item in args.extensions.split(",")
    }
    paths = discover_videos(args.folders, args.depth, extensions, args.follow_symlinks)
    if not paths:
        raise DedupError("No supported video files found")
    cache_path = Path(args.cache).expanduser().resolve()
    output = Path(args.report).expanduser().resolve()
    if output == cache_path or output in paths or cache_path in paths:
        raise DedupError("Choose separate paths for the report, cache and input videos.")
    log(f"Discovered {len(paths):,} videos")
    cache = FingerprintCache(cache_path)
    started = time.monotonic()
    try:
        videos, failures = load_fast_records(
            paths, cache, args.workers, args.max_fast_frames, args.retry_failures
        )
        if not videos:
            raise DedupError("Every discovered video failed to decode")
        short_video_count = sum(
            video.duration < args.min_duration for video in videos
        )
        if short_video_count:
            log(
                f"Ignoring {short_video_count:,} video(s) shorter than "
                f"{args.min_duration:g} seconds"
            )
            videos = [
                video for video in videos if video.duration >= args.min_duration
            ]
            for video_id, video in enumerate(videos):
                video.id = video_id
        if not videos:
            raise DedupError(
                f"No videos are at least {args.min_duration:g} seconds long"
            )
        exact_groups = compute_exact_groups(videos, args.workers, cache, failures)
        exact_class = {file_id: group[0] for group in exact_groups for file_id in group}
        matches = exact_matches(exact_groups, videos)
        log("Building the perceptual candidate index")
        candidates = build_candidates(
            videos,
            args.candidate_tokens,
            args.candidate_shared,
            args.max_token_frequency,
            args.max_candidates_per_video,
        )
        candidates = {
            (left, right) for left, right in candidates
            if exact_class.get(left, left) != exact_class.get(right, right)
        }
        log(f"Candidate index narrowed the search to {len(candidates):,} pairs")
        likely = []
        for number, (a_id, b_id) in enumerate(sorted(candidates), 1):
            if fast_candidate_likely(
                videos[a_id], videos[b_id], args.hash_distance, args.min_segment
            ):
                likely.append((a_id, b_id))
            if number % 5000 == 0:
                log(f"Key-frame verification: {number:,}/{len(candidates):,}")
        log(f"{len(likely):,} pairs need fixed-interval verification")
        detailed_ids = sorted({video_id for pair in likely for video_id in pair})
        load_detailed_records(
            videos, detailed_ids, cache, args.sample_interval, args.workers, failures
        )
        for number, (a_id, b_id) in enumerate(likely, 1):
            if (
                videos[a_id].detailed_samples is None
                or videos[b_id].detailed_samples is None
            ):
                continue
            result = detailed_match(
                videos[a_id],
                videos[b_id],
                args.sample_interval,
                args.hash_distance,
                args.min_segment,
            )
            if result and max(
                result["a_duplicated_percent"], result["b_duplicated_percent"]
            ) + 1e-9 >= args.min_duplicate_percent:
                matches.append(result)
            if number % 1000 == 0:
                log(f"Pair verification: {number:,}/{len(likely):,}")
        summary: dict[str, object] = {
            "discovered_files": len(paths),
            "scanned_files": len(videos),
            "short_files_filtered": short_video_count,
            "failed_files": len(failures),
            "candidate_pairs": len(candidates),
            "verified_pairs": len(likely),
            "duplicate_pairs": len(matches),
            "cached_failure_files": sum(
                1 for failure in failures if failure.get("cached")
            ),
            "elapsed_seconds": round(time.monotonic() - started, 2),
        }
        report = {
            "schema_version": 1,
            "tool_version": VERSION,
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "settings": {
                "roots": [
                    str(Path(folder).expanduser().resolve()) for folder in args.folders
                ],
                "depth": args.depth,
                "sample_interval_seconds": args.sample_interval,
                "minimum_segment_seconds": args.min_segment,
                "minimum_video_duration_seconds": args.min_duration,
                "minimum_duplicate_percent": args.min_duplicate_percent,
                "hash_distance": args.hash_distance,
                "cache_path": str(Path(args.cache).expanduser().resolve()),
                "workers": args.workers,
                "candidate_tokens": args.candidate_tokens,
                "candidate_shared": args.candidate_shared,
                "max_token_frequency": args.max_token_frequency,
                "max_candidates_per_video": args.max_candidates_per_video,
                "max_fast_frames": args.max_fast_frames,
                "extensions": args.extensions,
                "follow_symlinks": args.follow_symlinks,
            },
            "summary": summary,
            "files": [video.public() for video in videos],
            "matches": sorted(
                matches,
                key=lambda item: (
                    -max(item["a_duplicated_percent"], item["b_duplicated_percent"]),
                    item["a_id"],
                    item["b_id"],
                ),
            ),
            "failures": failures,
        }
        return report
    finally:
        cache.close()


def load_json(path: str) -> tuple[Path, dict]:
    resolved = Path(path).expanduser().resolve()
    try:
        return resolved, run_store.read_json(resolved)
    except (OSError, ValueError) as exc:
        raise DedupError(f"Could not read JSON file {resolved}: {exc}") from exc


class DuplicateGroup(list[int]):
    """A clip-coherent file group with the match records that formed it."""

    def __init__(self, file_ids: Iterable[int], matches: Sequence[dict]) -> None:
        super().__init__(sorted(file_ids))
        self.matches = list(matches)


def connected_components(
    file_ids: Iterable[int], matches: Sequence[dict]
) -> list[list[int]]:
    """Group relationships that describe the same duplicated timeline clip.

    A plain graph component incorrectly joins unrelated clips whenever a long
    compilation matches different videos at disjoint points on its timeline.
    Match edges are therefore connected only when their ranges overlap on a
    shared video. Byte-exact files are timeline aliases and are expanded into
    every clip-specific group that contains one of them.
    """
    known_ids = {int(file_id) for file_id in file_ids}
    exact_parent = {file_id: file_id for file_id in known_ids}

    def exact_find(value: int) -> int:
        while exact_parent[value] != value:
            exact_parent[value] = exact_parent[exact_parent[value]]
            value = exact_parent[value]
        return value

    def exact_union(left: int, right: int) -> None:
        left_root, right_root = exact_find(left), exact_find(right)
        if left_root != right_root:
            exact_parent[right_root] = left_root

    for match in matches:
        left, right = int(match["a_id"]), int(match["b_id"])
        if left not in known_ids or right not in known_ids:
            raise KeyError(f"Match references unknown file ids {left} and {right}")
        if match.get("kind") == "exact":
            exact_union(left, right)

    exact_members: dict[int, set[int]] = defaultdict(set)
    for file_id in known_ids:
        exact_members[exact_find(file_id)].add(file_id)
    exact_match_indexes: dict[int, set[int]] = defaultdict(set)
    for match_index, match in enumerate(matches):
        if match.get("kind") == "exact":
            exact_match_indexes[exact_find(int(match["a_id"]))].add(match_index)

    perceptual = [
        (match_index, match)
        for match_index, match in enumerate(matches)
        if match.get("kind") != "exact"
    ]
    match_parent = list(range(len(perceptual)))

    def match_find(value: int) -> int:
        while match_parent[value] != value:
            match_parent[value] = match_parent[match_parent[value]]
            value = match_parent[value]
        return value

    def match_union(left: int, right: int) -> None:
        left_root, right_root = match_find(left), match_find(right)
        if left_root != right_root:
            match_parent[right_root] = left_root

    bin_owner: dict[int, dict[int, int]] = defaultdict(dict)
    wildcard_edges: dict[int, list[int]] = defaultdict(list)
    seen_edges: dict[int, list[int]] = defaultdict(list)
    for edge_index, (_, match) in enumerate(perceptual):
        processed_classes: set[int] = set()
        for side in ("a", "b"):
            file_id = int(match[f"{side}_id"])
            exact_class = exact_find(file_id)
            if exact_class in processed_classes:
                continue
            processed_classes.add(exact_class)
            raw_ranges = match.get(f"{side}_sample_ranges") or []
            bins = expand_ranges(raw_ranges) if raw_ranges else None
            if bins is None:
                for other_edge in seen_edges[exact_class]:
                    match_union(edge_index, other_edge)
                wildcard_edges[exact_class].append(edge_index)
            else:
                for other_edge in wildcard_edges[exact_class]:
                    match_union(edge_index, other_edge)
                for sample_bin in bins:
                    other_edge = bin_owner[exact_class].get(sample_bin)
                    if other_edge is not None:
                        match_union(edge_index, other_edge)
                    else:
                        bin_owner[exact_class][sample_bin] = edge_index
            seen_edges[exact_class].append(edge_index)

    component_match_indexes: dict[int, set[int]] = defaultdict(set)
    component_file_ids: dict[int, set[int]] = defaultdict(set)
    component_exact_classes: dict[int, set[int]] = defaultdict(set)
    used_exact_classes: set[int] = set()
    for edge_index, (match_index, match) in enumerate(perceptual):
        component = match_find(edge_index)
        component_match_indexes[component].add(match_index)
        for key in ("a_id", "b_id"):
            exact_class = exact_find(int(match[key]))
            used_exact_classes.add(exact_class)
            component_exact_classes[component].add(exact_class)
            component_file_ids[component].update(exact_members[exact_class])

    groups_by_files: dict[frozenset[int], set[int]] = defaultdict(set)
    for component, members in component_file_ids.items():
        group_key = frozenset(members)
        groups_by_files[group_key].update(component_match_indexes[component])
        for exact_class in component_exact_classes[component]:
            groups_by_files[group_key].update(exact_match_indexes[exact_class])

    for exact_class, members in exact_members.items():
        if len(members) < 2 or exact_class in used_exact_classes:
            continue
        group_key = frozenset(members)
        groups_by_files[group_key].update(exact_match_indexes[exact_class])

    ordered_keys = sorted(
        groups_by_files,
        key=lambda members: (min(members), len(members), tuple(sorted(members))),
    )
    return [
        DuplicateGroup(
            members,
            [matches[index] for index in sorted(groups_by_files[members])],
        )
        for members in ordered_keys
    ]


def filter_short_videos(
    files: dict[int, dict], matches: Sequence[dict], minimum_duration: float
) -> tuple[dict[int, dict], list[dict], int]:
    """Remove short video files and every match connected to them."""
    eligible_ids = {
        file_id
        for file_id, item in files.items()
        if float(item.get("duration_seconds") or 0.0) >= minimum_duration
    }
    filtered_matches = [
        match
        for match in matches
        if int(match["a_id"]) in eligible_ids and int(match["b_id"]) in eligible_ids
    ]
    return (
        {file_id: item for file_id, item in files.items() if file_id in eligible_ids},
        filtered_matches,
        len(files) - len(eligible_ids),
    )


def relation_bins(match: dict, file_id: int, sample_count: int) -> set[int]:
    if match["kind"] == "exact":
        return set(range(sample_count))
    if int(match["a_id"]) == file_id:
        return expand_ranges(match.get("a_sample_ranges") or [])
    return expand_ranges(match.get("b_sample_ranges") or [])


def duplicate_time_ranges(
    file_id: int,
    matches: Sequence[dict],
    duration: float,
    interval: float,
    sample_count: int | None = None,
) -> list[dict[str, float]]:
    """Return merged, timeline-ready ranges duplicated by any related file."""
    effective_sample_count = sample_count or max(1, math.ceil(duration / interval))
    bins: set[int] = set()
    for match in matches:
        if file_id in {int(match["a_id"]), int(match["b_id"])}:
            bins.update(relation_bins(match, file_id, effective_sample_count))
    return [
        {
            "startSeconds": round(max(0.0, start * interval), 3),
            "endSeconds": round(min(duration, (end + 1) * interval), 3),
        }
        for start, end in compress_ranges(bins)
        if start * interval < duration
    ]


class CoverageIndex:
    """Share exact-copy components and direct matches across keeper queries."""

    def __init__(self, matches: Sequence[dict]):
        self.direct: dict[int, list[dict]] = defaultdict(list)
        self.exact: dict[int, set[int]] = {}
        neighbors: dict[int, set[int]] = defaultdict(set)
        for match in matches:
            left, right = int(match["a_id"]), int(match["b_id"])
            self.direct[left].append(match)
            self.direct[right].append(match)
            if match["kind"] == "exact":
                neighbors[left].add(right)
                neighbors[right].add(left)
        for start in neighbors:
            if start in self.exact:
                continue
            component = {start}
            stack = [start]
            while stack:
                current = stack.pop()
                self.exact[current] = component
                unseen = neighbors[current] - component
                component.update(unseen)
                stack.extend(unseen)


def covered_by(
    file_id: int,
    keeper_ids: set[int],
    matches: Sequence[dict] | CoverageIndex,
    files: dict[int, dict],
    interval: float,
) -> tuple[float, list[int]]:
    sample_count = int(files[file_id].get("detailed_sample_count") or 0)
    if sample_count <= 0:
        sample_count = max(
            1, math.ceil(float(files[file_id]["duration_seconds"]) / interval)
        )
    bins: set[int] = set()
    sources = []
    index = matches if isinstance(matches, CoverageIndex) else CoverageIndex(matches)
    exact_keepers = (index.exact.get(file_id, set()) & keeper_ids) - {file_id}
    if exact_keepers:
        return 100.0, sorted(exact_keepers)
    for match in index.direct.get(file_id, ()):
        left = int(match["a_id"])
        other = int(match["b_id"]) if left == file_id else left
        if other in keeper_ids:
            bins.update(relation_bins(match, file_id, sample_count))
            sources.append(other)
    return min(100.0, 100.0 * len(bins) / sample_count), sorted(set(sources))


def relative_folder_depth(path_value: str, roots: Sequence[str]) -> int:
    path = Path(path_value)
    depths = []
    for raw_root in roots:
        root = Path(raw_root)
        try:
            relative = path.relative_to(root)
        except ValueError:
            continue
        depths.append(max(0, len(relative.parts) - 1))
    if depths:
        return min(depths)
    return max(0, len(path.parent.parts) - 1)


def mixed_alphanumeric_filename(path_value: str) -> bool:
    stem = Path(path_value).stem
    return any(character.isalpha() for character in stem) and any(
        character.isdigit() for character in stem
    )


def _lower_quality_key(item: dict) -> tuple[int, int, float, str]:
    pixels = int(item.get("width") or 0) * int(item.get("height") or 0)
    return (
        pixels,
        int(item.get("size_bytes") or 0),
        float(item.get("duration_seconds") or 0.0),
        os.path.normcase(str(item.get("path") or "")),
    )


def automatic_removal_order(
    group: Sequence[int],
    strategy: str,
    matches: Sequence[dict],
    files: dict[int, dict],
    interval: float,
    minimum_coverage: float,
    roots: Sequence[str],
) -> list[int]:
    """Choose a coverage-safe removal order for one duplicate group."""
    if strategy not in REVIEW_STRATEGIES or strategy == "manual":
        raise ValueError(f"Not an automatic review strategy: {strategy}")

    initial_keepers = set(group)
    relations_by_file = CoverageIndex(matches)
    coverage_by_file = {
        file_id: covered_by(
            file_id, initial_keepers - {file_id}, relations_by_file, files, interval
        )[0]
        for file_id in group
    }
    contained_counts: dict[int, int] = defaultdict(int)
    if strategy == "delete-fully-covered":
        pair_matches: dict[tuple[int, int], list[dict]] = defaultdict(list)
        for match in matches:
            left, right = sorted((int(match["a_id"]), int(match["b_id"])))
            if left != right and {left, right}.issubset(initial_keepers):
                pair_matches[(left, right)].append(match)
        for (left, right), relations in pair_matches.items():
            left_covered = covered_by(left, {right}, relations, files, interval)[0]
            right_covered = covered_by(right, {left}, relations, files, interval)[0]
            # Only asymmetric containment earns a preference. Equivalent copies
            # still use quality tie-breaks rather than counting each other.
            if left_covered + 1e-9 >= minimum_coverage > right_covered + 1e-9:
                contained_counts[right] += 1
            elif right_covered + 1e-9 >= minimum_coverage > left_covered + 1e-9:
                contained_counts[left] += 1

    def priority(file_id: int) -> tuple:
        item = files[file_id]
        quality = _lower_quality_key(item)
        if strategy == "delete-shallower":
            return (relative_folder_depth(str(item["path"]), roots), *quality)
        if strategy == "delete-shorter-name":
            name = Path(str(item["path"])).name
            return (len(name), *quality)
        if strategy == "delete-numbered-name":
            return (
                0 if mixed_alphanumeric_filename(str(item["path"])) else 1,
                *quality,
            )
        # Try contained clips before compilations, even when the clips together
        # cover the compilation and it has lower resolution or a smaller file.
        return (contained_counts[file_id], -coverage_by_file[file_id], *quality)

    keepers = set(group)
    removals = []
    for file_id in sorted(group, key=priority):
        if len(keepers) <= 1:
            break
        remaining = keepers - {file_id}
        coverage, _ = covered_by(file_id, remaining, relations_by_file, files, interval)
        if coverage + 1e-9 >= minimum_coverage:
            keepers.remove(file_id)
            removals.append(file_id)
    return removals


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TiB"


def parse_number_spec(value: str, maximum: int, label: str) -> list[int]:
    """Parse one-based values such as ``1,3-5`` while preserving order."""
    if maximum < 1:
        return []
    normalized = value.strip().lower()
    if normalized == "all":
        return list(range(1, maximum + 1))
    result: list[int] = []
    seen: set[int] = set()
    try:
        for raw_part in normalized.split(","):
            part = raw_part.strip()
            if not part:
                raise ValueError
            if "-" in part:
                start_raw, end_raw = part.split("-", 1)
                start, end = int(start_raw), int(end_raw)
                if start > end:
                    raise ValueError
                values = range(start, end + 1)
            else:
                values = (int(part),)
            for number in values:
                if not 1 <= number <= maximum:
                    raise ValueError
                if number not in seen:
                    seen.add(number)
                    result.append(number)
    except ValueError as exc:
        raise ValueError(
            f"Invalid {label} '{value}'. Use values from 1 to {maximum}, "
            "for example 1,3-5 or all."
        ) from exc
    return result


def group_matches_for(group: Sequence[int], matches: Sequence[dict]) -> list[dict]:
    if isinstance(group, DuplicateGroup):
        return list(group.matches)
    members = set(group)
    return [
        match
        for match in matches
        if int(match["a_id"]) in members and int(match["b_id"]) in members
    ]


def print_review_group(
    group_number: int,
    groups: Sequence[Sequence[int]],
    files: dict[int, dict],
    matches: Sequence[dict],
    interval: float,
) -> None:
    group = groups[group_number - 1]
    group_matches = CoverageIndex(group_matches_for(group, matches))
    print(f"Set {group_number}/{len(groups)} ({len(group)} files)")
    for display, file_id in enumerate(group, 1):
        item = files[file_id]
        coverage, _ = covered_by(
            file_id, set(group) - {file_id}, group_matches, files, interval
        )
        print(
            f"  {display}. {item['path']}\n"
            f"     {float(item['duration_seconds']):.1f}s | {item['width']}x{item['height']} | "
            f"{human_size(int(item['size_bytes']))} | covered by set: {coverage:.1f}%"
        )


def strategy_decision(
    group: Sequence[int],
    strategy: str,
    matches: Sequence[dict],
    files: dict[int, dict],
    interval: float,
    minimum_coverage: float,
    roots: Sequence[str],
) -> ReviewDecision:
    removal_order = automatic_removal_order(
        group,
        strategy,
        group_matches_for(group, matches),
        files,
        interval,
        minimum_coverage,
        roots,
    )
    return ReviewDecision(set(group) - set(removal_order), removal_order, strategy)


def _decision_payload(
    groups: Sequence[Sequence[int]],
    decisions: dict[int, ReviewDecision],
    files: dict[int, dict],
) -> list[dict]:
    payload = []
    for group_index, group in enumerate(groups, 1):
        decision = decisions.get(group_index)
        if decision is None:
            continue
        payload.append(
            {
                "set": group_index,
                "group_paths": [files[file_id]["path"] for file_id in group],
                "keeper_paths": [
                    files[file_id]["path"]
                    for file_id in group
                    if file_id in decision.keepers
                ],
                "removal_order_paths": [
                    files[file_id]["path"] for file_id in decision.removal_order
                ],
                "method": decision.method,
            }
        )
    return payload


def load_review_decisions(
    plan_value: str,
    report_path: Path,
    groups: Sequence[Sequence[int]],
    files: dict[int, dict],
) -> dict[int, ReviewDecision]:
    plan_path, plan = load_json(plan_value)
    by_path = {str(item["path"]): file_id for file_id, item in files.items()}
    group_by_paths = {
        frozenset(str(files[file_id]["path"]) for file_id in group): (index, group)
        for index, group in enumerate(groups, 1)
    }
    loaded: dict[int, ReviewDecision] = {}
    stored_decisions = plan.get("decisions") or []
    for item in stored_decisions:
        stored_method = str(item.get("method") or "")
        if stored_method.split(":")[-1] == "web-unresolved-kept":
            continue
        group_paths = frozenset(str(path) for path in item.get("group_paths") or [])
        target = group_by_paths.get(group_paths)
        if target is None:
            continue
        group_index, group = target
        try:
            keepers = {by_path[str(path)] for path in item.get("keeper_paths") or []}
            removal_order = [
                by_path[str(path)] for path in item.get("removal_order_paths") or []
            ]
        except KeyError:
            continue
        if not keepers.issubset(set(group)):
            continue
        if set(removal_order) != set(group) - keepers:
            removal_order = [file_id for file_id in group if file_id not in keepers]
        loaded[group_index] = ReviewDecision(
            keepers,
            removal_order,
            f"edited:{item.get('method') or 'manual'}",
        )

    if not stored_decisions:
        action_paths = [str(action.get("path")) for action in plan.get("actions") or []]
        action_order = {path: index for index, path in enumerate(action_paths)}
        for group_index, group in enumerate(groups, 1):
            removals = [
                file_id
                for file_id in group
                if str(files[file_id]["path"]) in action_order
            ]
            if not removals:
                continue
            removals.sort(key=lambda file_id: action_order[str(files[file_id]["path"])])
            keepers = set(group) - set(removals)
            if keepers:
                loaded[group_index] = ReviewDecision(
                    keepers, removals, "edited:legacy-plan"
                )

    source_report = plan.get("source_report")
    if source_report and Path(str(source_report)).expanduser().resolve() != report_path:
        print(
            f"Warning: {plan_path} names a different source report; matched decisions by file path."
        )
    print(f"Loaded {len(loaded)} editable set decision(s) from {plan_path}.")
    return loaded


def _batch_help() -> None:
    print(
        "Batch commands:\n"
        "  list [SETS]                  Compact list (default: next 20 unresolved)\n"
        "  show SET                     Show every file and its number in one set\n"
        "  keep SETS FILES              Keep file number(s), e.g. keep 1-100 1\n"
        "  strategy SETS NAME           Apply an automatic strategy to many sets\n"
        "  skip SETS                    Keep every file in the selected sets\n"
        "  unset SETS                   Mark selected sets unresolved\n"
        "  undo                          Undo the last keep/strategy/skip/unset command\n"
        "  status                        Show decision progress\n"
        "  done / save                   Save; unresolved sets are safely kept\n"
        "  quit                          Exit without writing a plan\n"
        "SETS accepts all or ranges such as 1,4-25. Strategy names: "
        + ", ".join(REVIEW_STRATEGIES[1:])
    )


def batch_review(
    groups: Sequence[Sequence[int]],
    files: dict[int, dict],
    matches: Sequence[dict],
    interval: float,
    roots: Sequence[str],
    minimum_coverage: float,
    initial: dict[int, ReviewDecision] | None = None,
) -> dict[int, ReviewDecision] | None:
    decisions = dict(initial or {})
    history: list[list[tuple[int, ReviewDecision | None]]] = []

    def status() -> None:
        unresolved = len(groups) - len(decisions)
        selected_removals = sum(
            len(decision.removal_order) for decision in decisions.values()
        )
        print(
            f"Decided {len(decisions)}/{len(groups)} sets; {unresolved} unresolved; "
            f"{selected_removals} selected removal(s) before coverage checks."
        )

    print("Batch review is active. No files are changed here; this only builds a plan.")
    _batch_help()
    status()
    while True:
        try:
            raw = input("batch> ")
        except EOFError:
            print("Input ended; no plan was written. Use 'done' to save safely.")
            return None
        try:
            parts = shlex.split(raw)
        except ValueError as exc:
            print(f"Could not parse command: {exc}")
            continue
        if not parts:
            continue
        command = parts[0].lower()
        try:
            if command in {"help", "?"}:
                _batch_help()
            elif command == "status":
                status()
            elif command == "list":
                if len(parts) > 2:
                    raise ValueError("Usage: list [SETS]")
                if len(parts) == 2:
                    selected = parse_number_spec(parts[1], len(groups), "set range")
                else:
                    selected = [
                        index
                        for index in range(1, len(groups) + 1)
                        if index not in decisions
                    ][:20]
                    if not selected:
                        selected = list(range(1, min(len(groups), 20) + 1))
                for group_index in selected:
                    group = groups[group_index - 1]
                    decision = decisions.get(group_index)
                    state = decision.method if decision else "unresolved"
                    sample_names = ", ".join(
                        Path(str(files[file_id]["path"])).name for file_id in group[:2]
                    )
                    if len(group) > 2:
                        sample_names += f", +{len(group) - 2} more"
                    print(
                        f"  {group_index:>4}: {len(group):>4} files | {state} | {sample_names}"
                    )
            elif command == "show":
                if len(parts) != 2:
                    raise ValueError("Usage: show SET")
                selected = parse_number_spec(parts[1], len(groups), "set number")
                if len(selected) != 1:
                    raise ValueError(
                        "show accepts exactly one set number; use list for ranges."
                    )
                print_review_group(selected[0], groups, files, matches, interval)
                decision = decisions.get(selected[0])
                print(f"Decision: {decision.method if decision else 'unresolved'}")
            elif command in {"keep", "strategy", "skip", "unset"}:
                required = 3 if command in {"keep", "strategy"} else 2
                if len(parts) != required:
                    usage = {
                        "keep": "keep SETS FILES",
                        "strategy": "strategy SETS NAME",
                        "skip": "skip SETS",
                        "unset": "unset SETS",
                    }[command]
                    raise ValueError(f"Usage: {usage}")
                selected = parse_number_spec(parts[1], len(groups), "set range")
                changes = [
                    (group_index, decisions.get(group_index))
                    for group_index in selected
                ]
                if command == "keep":
                    file_positions: dict[int, list[int]] = {}
                    for group_index in selected:
                        file_positions[group_index] = parse_number_spec(
                            parts[2],
                            len(groups[group_index - 1]),
                            f"file selection for set {group_index}",
                        )
                    for group_index in selected:
                        group = groups[group_index - 1]
                        keepers = {
                            group[position - 1]
                            for position in file_positions[group_index]
                        }
                        decisions[group_index] = ReviewDecision(
                            keepers,
                            [file_id for file_id in group if file_id not in keepers],
                            "manual-batch",
                        )
                elif command == "strategy":
                    strategy = parts[2].lower()
                    if strategy not in REVIEW_STRATEGIES[1:]:
                        raise ValueError(
                            "Unknown strategy. Choose: "
                            + ", ".join(REVIEW_STRATEGIES[1:])
                        )
                    for group_index in selected:
                        decisions[group_index] = strategy_decision(
                            groups[group_index - 1],
                            strategy,
                            matches,
                            files,
                            interval,
                            minimum_coverage,
                            roots,
                        )
                elif command == "skip":
                    for group_index in selected:
                        group = groups[group_index - 1]
                        decisions[group_index] = ReviewDecision(
                            set(group), [], "keep-all"
                        )
                else:
                    for group_index in selected:
                        decisions.pop(group_index, None)
                history.append(changes)
                print(f"Updated {len(selected)} set(s).")
                status()
            elif command == "undo":
                if not history:
                    print("Nothing to undo.")
                    continue
                for group_index, old_decision in history.pop():
                    if old_decision is None:
                        decisions.pop(group_index, None)
                    else:
                        decisions[group_index] = old_decision
                print("Undid the last batch edit.")
                status()
            elif command in {"done", "save"}:
                unresolved = [
                    index
                    for index in range(1, len(groups) + 1)
                    if index not in decisions
                ]
                if unresolved:
                    answer = (
                        input(
                            f"Keep all files in {len(unresolved)} unresolved set(s) and save? [y/N]: "
                        )
                        .strip()
                        .lower()
                    )
                    if answer not in {"y", "yes"}:
                        print("Continue editing; use list to see unresolved sets.")
                        continue
                    for group_index in unresolved:
                        group = groups[group_index - 1]
                        decisions[group_index] = ReviewDecision(
                            set(group), [], "unresolved-kept"
                        )
                return decisions
            elif command in {"quit", "exit"}:
                print("No plan was written.")
                return None
            else:
                print(f"Unknown command '{command}'. Type help for available commands.")
        except ValueError as exc:
            print(exc)


def build_review_actions(
    groups: Sequence[Sequence[int]],
    decisions: dict[int, ReviewDecision],
    files: dict[int, dict],
    matches: Sequence[dict],
    interval: float,
    minimum_coverage: float,
    *,
    verbose: bool,
) -> list[dict]:
    keeper_ids = {
        file_id
        for decision in decisions.values()
        for file_id in decision.keepers
    }
    removal_order = []
    seen_removals: set[int] = set()
    for group_index, group in enumerate(groups, 1):
        decision = decisions[group_index]
        for file_id in decision.removal_order:
            if file_id in keeper_ids or file_id in seen_removals:
                continue
            seen_removals.add(file_id)
            removal_order.append(file_id)

    if not removal_order:
        return []
    relations_by_file = CoverageIndex(matches)
    actions = []
    for file_id in removal_order:
        coverage, sources = covered_by(
            file_id, keeper_ids, relations_by_file, files, interval
        )
        if not sources or coverage + 1e-9 < minimum_coverage:
            if verbose:
                print(
                    f"  Retaining {files[file_id]['path']} (only {coverage:.1f}% covered by selected keepers)."
                )
            continue
        actions.append(
            {
                "path": files[file_id]["path"],
                "size_bytes": files[file_id]["size_bytes"],
                "mtime_ns": files[file_id]["mtime_ns"],
                "covered_percent": round(coverage, 2),
                "kept_source_paths": [files[source]["path"] for source in sources],
                "kept_source_stamps": {
                    files[source]["path"]: {
                        "size_bytes": files[source]["size_bytes"],
                        "mtime_ns": files[source]["mtime_ns"],
                    }
                    for source in sources
                },
            }
        )
        if verbose:
            print(
                f"  Planned removal: {files[file_id]['path']} ({coverage:.1f}% covered)"
            )
    return actions


def check_file_stamp(path: Path, expected: dict, label: str = "file") -> None:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode)
            or info.st_size != int(expected["size_bytes"])
            or info.st_mtime_ns != int(expected["mtime_ns"])):
        raise DedupError(f"{label} changed since the report; refusing the operation")


def check_permanent_keepers(action: dict, removals: set[Path]) -> None:
    paths = action.get("kept_source_paths")
    stamps = action.get("kept_source_stamps")
    if (not isinstance(paths, list) or not paths or not isinstance(stamps, dict)
            or set(paths) != stamps.keys()):
        raise DedupError("Missing retained copy metadata. Review and save the plan again before permanent deletion.")
    for name in paths:
        keeper = Path(name)
        if keeper.resolve() in removals:
            raise DedupError("A retained copy is also scheduled for removal.")
        try:
            check_file_stamp(keeper, stamps[name], "retained copy")
        except OSError as exc:
            raise DedupError(f"Cannot verify retained copy: {exc}") from exc


def browser_can_play_source(path: Path, codec: object) -> bool:
    """Return whether the review UI can safely serve a source without conversion."""
    native_codecs = BROWSER_NATIVE_VIDEO_CODECS.get(path.suffix.lower())
    return native_codecs is not None and str(codec).lower() in native_codecs


def reveal_file_in_folder(path: Path) -> None:
    """Open the platform file manager with ``path`` selected when supported."""
    if not path.is_file():
        raise ValueError("Video file is no longer available.")
    if sys.platform == "win32":
        command = ["explorer.exe", f"/select,{path}"]
    elif sys.platform == "darwin":
        command = ["open", "-R", str(path)]
    else:
        # There is no portable Linux file-selection protocol, so open the
        # containing folder as the closest supported behavior.
        command = ["xdg-open", str(path.parent)]
    try:
        subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
        )
    except OSError as exc:
        raise DedupError(f"Could not open the file manager: {exc}") from exc


def choose_destination_folder(initial_directory: Path) -> Path | None:
    """Show the OS folder browser in an isolated process and return its choice."""
    picker_script = """
import json
import os
import tkinter as tk
from tkinter import filedialog

root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
root.update()
try:
    selected = filedialog.askdirectory(
        parent=root,
        title="Choose a folder",
        initialdir=os.environ.get("VIDEO_DEDUP_INITIAL_FOLDER") or None,
        mustexist=True,
    )
    print(json.dumps(selected), end="")
finally:
    root.destroy()
"""
    environment = os.environ.copy()
    environment["VIDEO_DEDUP_INITIAL_FOLDER"] = str(initial_directory)
    environment["PYTHONIOENCODING"] = "utf-8"
    try:
        completed = subprocess.run(
            [sys.executable, "-c", picker_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=environment,
            creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
        )
    except OSError as exc:
        raise DedupError(f"Could not open the folder browser: {exc}") from exc
    if completed.returncode:
        detail = completed.stderr.strip().splitlines()[-1:] or []
        raise DedupError(
            "Could not open the folder browser"
            + (f": {detail[0]}" if detail else ".")
        )
    try:
        selected = json.loads(completed.stdout)
    except (json.JSONDecodeError, TypeError) as exc:
        raise DedupError("The folder browser returned an invalid destination.") from exc
    if not isinstance(selected, str):
        raise DedupError("The folder browser returned an invalid destination.")
    return Path(selected) if selected else None


def serialize_plan_saves(method):
    def guarded(self, *args, **kwargs):
        with self.save_queue_lock:
            return method(self, *args, **kwargs)
    return guarded


def exclusive_review_operation(method):
    """Reject overlapping mutations instead of queuing stale review decisions."""
    def guarded(self, *args, **kwargs):
        if not self.operation_lock.acquire(blocking=False):
            raise ValueError("Wait for the active scan or file operation to finish.")
        try:
            # Existing API clients may omit the revision. The bundled UI always
            # sends it with decisions and file IDs, which can be reused after a rescan.
            if kwargs.pop("expected_revision", self.revision) != self.revision:
                raise ValueError("This review changed. Reload the page before continuing.")
            return method(self, *args, **kwargs)
        finally:
            self.operation_lock.release()
    return guarded


@dataclass
class WebReviewState:
    report_path: Path
    plan_path: Path
    files: dict[int, dict]
    matches: list[dict]
    groups: list[list[int]]
    interval: float
    roots: list[str]
    minimum_coverage: float
    minimum_duration: float = 0.0
    filtered_short_file_count: int = 0
    decisions: dict[int, ReviewDecision] = field(default_factory=dict)
    minimum_duplicate_percent: float = 0.0
    report_minimum_duplicate_percent: float = 0.0
    hash_distance: int = 20
    minimum_segment: float = 9.0
    scan_options: dict = field(default_factory=dict, repr=False)
    runs_root: Path = field(default_factory=lambda: Path("runs"), repr=False)
    run_directory: Path | None = field(default=None, repr=False)
    revision: str = field(init=False)
    group_matches: dict[int, list[dict]] = field(init=False, repr=False)
    group_payloads: list[dict] = field(init=False, repr=False)
    source_files: dict[int, dict] = field(init=False, repr=False)
    source_matches: list[dict] = field(init=False, repr=False)
    filtered_match_count: int = field(default=0, init=False)
    rescan_status: dict = field(
        default_factory=lambda: {"state": "idle"}, init=False, repr=False
    )
    rescan_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    save_lock: threading.Lock = field(
        default_factory=threading.Lock,
        init=False,
        repr=False,
    )

    save_queue_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    operation_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    apply_status: dict = field(default_factory=lambda: {"state": "idle"}, init=False)
    audio_reviewer: audio_semantics.AudioReviewer | None = field(default=None, init=False, repr=False)
    audio_configuration_error: str | None = field(default=None, init=False, repr=False)

    def get_apply_status(self) -> dict:
        with self.rescan_lock:
            return dict(self.apply_status)

    def _apply_progress(self, **values) -> None:
        with self.rescan_lock:
            self.apply_status = {**self.apply_status, **values}

    def __post_init__(self) -> None:
        if not self.runs_root.is_absolute():
            self.runs_root = (self.report_path.parent / self.runs_root).resolve()
        self.source_files = dict(self.files)
        self.source_matches = list(self.matches)
        self._rebuild_review_data()
        try:
            self.audio_reviewer = audio_semantics.AudioReviewer.from_env(self.runs_root / "audio-evidence")
        except (ValueError, CreditBudgetError, OSError, sqlite3.Error) as exc:
            # A broken optional feature must not take the local review offline.
            self.audio_configuration_error = str(exc)

    def _rebuild_review_data(self) -> None:
        # Filters can renumber sets. Even an empty keeper list is a real
        # decision, so keeper membership alone cannot identify the old set.
        previous = {
            frozenset(self.groups[number - 1]): decision
            for number, decision in self.decisions.items()
            if 1 <= number <= len(self.groups)
        }
        self.files, duration_matches, self.filtered_short_file_count = filter_short_videos(
            self.source_files, self.source_matches, self.minimum_duration
        )
        self.matches, self.filtered_match_count = filter_duplicate_matches(
            duration_matches, self.minimum_duplicate_percent
        )
        self.groups = connected_components(self.files, self.matches)
        self.decisions = {
            number: previous[frozenset(group)]
            for number, group in enumerate(self.groups, 1)
            if frozenset(group) in previous
        }
        self.group_matches = {
            group_number: group_matches_for(group, self.matches)
            for group_number, group in enumerate(self.groups, 1)
        }
        revision = run_store.new_id()
        group_payloads = []
        for group_number, group in enumerate(self.groups, 1):
            group_matches = self.group_matches[group_number]
            relations_by_file = CoverageIndex(group_matches)
            file_payloads = []
            for file_id in group:
                item = self.files[file_id]
                coverage, _ = covered_by(
                    file_id,
                    set(group) - {file_id},
                    relations_by_file,
                    self.files,
                    self.interval,
                )
                path = Path(str(item["path"]))
                direct_preview = browser_can_play_source(path, item.get("codec"))
                file_payloads.append(
                    {
                        "id": file_id,
                        "name": path.name,
                        "path": str(item["path"]),
                        "folder": str(path.parent),
                        "sizeBytes": int(item["size_bytes"]),
                        "durationSeconds": float(item["duration_seconds"]),
                        "width": int(item.get("width") or 0),
                        "height": int(item.get("height") or 0),
                        "codec": str(item.get("codec") or "unknown"),
                        "coveredPercent": round(coverage, 2),
                        "duplicateRanges": duplicate_time_ranges(
                            file_id,
                            relations_by_file.direct.get(file_id, ()),
                            float(item["duration_seconds"]),
                            self.interval,
                            int(item.get("detailed_sample_count") or 0) or None,
                        ),
                        "videoUrl": f"/api/{'video' if direct_preview else 'preview'}/{file_id}?revision={revision}",
                        "previewMode": "direct" if direct_preview else "transcoded",
                    }
                )
            group_payloads.append(
                {
                    "id": group_number,
                    "fileCount": len(group),
                    "matchCount": len(group_matches),
                    "files": file_payloads,
                    "audioReviewKey": audio_semantics.group_key(
                        {file_id: self.files[file_id] for file_id in group}, group_matches, self.interval
                    ),
                }
            )

        self.group_payloads = group_payloads
        self.revision = revision

    def audio_availability(self) -> dict:
        return {"enabled": self.audio_reviewer is not None,
                "reason": self.audio_configuration_error or (
                    None if self.audio_reviewer else "Optional audio review is disabled. See README for configuration."),
                "model": audio_semantics.MODEL,
                "maxClipPairs": audio_semantics.MAX_REVIEW_CLIPS,
                "budget": self.audio_reviewer.meter.snapshot() if self.audio_reviewer else None}

    def _audio_group(self, payload: dict) -> tuple[dict[int, dict], list[dict], str]:
        group_id = payload.get("groupId")
        if type(group_id) is not int or not 1 <= group_id <= len(self.groups):
            raise ValueError("Select a valid duplicate set for audio review.")
        files = {file_id: self.files[file_id] for file_id in self.groups[group_id - 1]}
        matches = self.group_matches[group_id]
        key = audio_semantics.group_key(files, matches, self.interval)
        if payload.get("groupKey") != key:
            raise ValueError("This duplicate set changed. Refresh before audio review.")
        return files, matches, key

    @exclusive_review_operation
    def review_audio(self, payload: dict) -> dict:
        if self.audio_reviewer is None:
            raise ValueError(self.audio_configuration_error or "Optional audio review is disabled.")
        files, matches, _ = self._audio_group(payload)
        if payload.get("confirmUpload") is not True:
            raise ValueError("Confirm upload of matched audio clips to OpenAI before audio review.")
        return self.audio_reviewer.review(files, matches, self.interval)

    @exclusive_review_operation
    def saved_audio(self, payload: dict) -> dict:
        files, _, key = self._audio_group(payload)
        if self.audio_reviewer:
            for item in files.values():
                audio_semantics.validate_source(item)
        return {"result": self.audio_reviewer.saved(key) if self.audio_reviewer else None}

    @staticmethod
    def _percentage(value: object, label: str) -> float:
        try:
            parsed = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label} must be a number from 0 to 100.") from exc
        if not math.isfinite(parsed) or not 0 <= parsed <= 100:
            raise ValueError(f"{label} must be a number from 0 to 100.")
        return parsed

    @exclusive_review_operation
    def update_settings(self, payload: dict) -> dict:
        minimum_coverage = self._percentage(
            payload.get("minimumDeleteCoverage"), "Minimum delete coverage"
        )
        minimum_duplicate_percent = self._percentage(
            payload.get("minimumDuplicatePercent"), "Minimum duplicate percentage"
        )
        try:
            minimum_duration = float(payload.get("minimumDuration"))  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError("Minimum video duration must be zero or greater.") from exc
        if not math.isfinite(minimum_duration) or minimum_duration < 0:
            raise ValueError("Minimum video duration must be zero or greater.")
        if minimum_duplicate_percent + 1e-9 < self.report_minimum_duplicate_percent:
            raise ValueError(
                "Lowering the duplicate percentage below the report's scan threshold requires a rescan."
            )
        self.minimum_coverage = minimum_coverage
        self.minimum_duplicate_percent = minimum_duplicate_percent
        self.minimum_duration = minimum_duration
        self._rebuild_review_data()
        return self.session_payload()

    def _rescan_command(self, payload: dict) -> tuple[list[str], dict]:
        minimum_coverage = self._percentage(
            payload.get("minimumDeleteCoverage"), "Minimum delete coverage"
        )
        minimum_duplicate_percent = self._percentage(
            payload.get("minimumDuplicatePercent"), "Minimum duplicate percentage"
        )
        try:
            minimum_duration = float(payload.get("minimumDuration"))  # type: ignore[arg-type]
            sample_interval = float(payload.get("sampleInterval"))  # type: ignore[arg-type]
            minimum_segment = float(payload.get("minimumSegment"))  # type: ignore[arg-type]
            hash_distance = int(payload.get("hashDistance"))  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError("Scan settings contain an invalid number.") from exc
        if not math.isfinite(minimum_duration) or minimum_duration < 0:
            raise ValueError("Minimum video duration must be zero or greater.")
        if not math.isfinite(sample_interval) or sample_interval <= 0:
            raise ValueError("Sample interval must be greater than zero.")
        if not math.isfinite(minimum_segment) or minimum_segment <= 0:
            raise ValueError("Minimum matching segment must be greater than zero.")
        if not 0 <= hash_distance <= 136:
            raise ValueError("Watermark tolerance must be between 0 and 136.")
        roots = payload.get("roots", self.roots)
        if not isinstance(roots, list) or not roots or any(not isinstance(root, str) or not root.strip() for root in roots):
            raise ValueError("Choose at least one scan folder.")
        roots = list(dict.fromkeys(str(Path(root).expanduser().resolve()) for root in roots))
        if any(not Path(root).is_dir() for root in roots):
            raise ValueError("Every scan folder must be an existing directory on this computer.")

        cache_path = str(
            self.scan_options.get("cache_path")
            or (self.report_path.parent / ".video-dedup-cache.sqlite3")
        )
        command = [
            sys.executable,
            str(Path(__file__).resolve()),
            "scan",
            *roots,
            "--depth",
            str(int(self.scan_options.get("depth", 2))),
            "--report",
            str(self.runs_root / "latest-report.json"),
            "--runs-dir",
            str(self.runs_root),
            "--cache",
            cache_path,
            "--workers",
            str(int(self.scan_options.get("workers", min(4, max(1, os.cpu_count() or 1))))),
            "--sample-interval",
            f"{sample_interval:g}",
            "--min-duration",
            f"{minimum_duration:g}",
            "--min-segment",
            f"{minimum_segment:g}",
            "--min-duplicate-percent",
            f"{minimum_duplicate_percent:g}",
            "--hash-distance",
            str(hash_distance),
            "--candidate-tokens",
            str(int(self.scan_options.get("candidate_tokens", 512))),
            "--candidate-shared",
            str(int(self.scan_options.get("candidate_shared", 2))),
            "--max-token-frequency",
            str(int(self.scan_options.get("max_token_frequency", 200))),
            "--max-candidates-per-video",
            str(int(self.scan_options.get("max_candidates_per_video", 50))),
            "--max-fast-frames",
            str(int(self.scan_options.get("max_fast_frames", 2000))),
            "--extensions",
            str(self.scan_options.get("extensions") or ",".join(sorted(DEFAULT_EXTENSIONS))),
        ]
        if bool(self.scan_options.get("follow_symlinks")):
            command.append("--follow-symlinks")
        settings = {
            "minimumDeleteCoverage": minimum_coverage,
            "minimumDuplicatePercent": minimum_duplicate_percent,
            "minimumDuration": minimum_duration,
            "sampleInterval": sample_interval,
            "minimumSegment": minimum_segment,
            "hashDistance": hash_distance,
        }
        return command, settings

    def start_rescan(self, payload: dict) -> dict:
        command, settings = self._rescan_command(payload)
        if not self.operation_lock.acquire(blocking=False):
            raise ValueError("Wait for the active scan or file operation to finish.")
        with self.rescan_lock:
            self.rescan_status = {"state": "running", "message": "Scanning the configured folders…"}

        def run_rescan() -> None:
            try:
                with subprocess.Popen(
                    command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace", bufsize=1,
                    creationflags=(subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0),
                ) as process:
                    assert process.stdout is not None
                    last_line = ""
                    for line in process.stdout:
                        last_line = line.strip()
                        if not last_line or not re.match(r"[A-Za-z]", last_line):
                            continue
                        progress = re.search(r"([\d,]+)/([\d,]+)", last_line)
                        with self.rescan_lock:
                            self.rescan_status = {"state": "running", "message": last_line}
                            if progress:
                                self.rescan_status.update(completed=int(progress[1].replace(",", "")), total=int(progress[2].replace(",", "")))
                    if process.wait():
                        raise DedupError(last_line or "Scan failed.")
                _, report = load_json(str(self.runs_root / "latest-report.json"))
                self.run_directory = Path(report["run_directory"])
                self.report_path = self.run_directory / "report.json"
                self.plan_path = self.run_directory / "review-plan.json"
                report_settings = report.get("settings") or {}
                self.source_files = {
                    int(item["id"]): item for item in report.get("files") or []
                }
                self.source_matches = list(report.get("matches") or [])
                self.roots = [str(root) for root in report_settings.get("roots") or self.roots]
                self.scan_options = dict(report_settings)
                self.interval = settings["sampleInterval"]
                self.minimum_segment = settings["minimumSegment"]
                self.hash_distance = settings["hashDistance"]
                self.minimum_coverage = settings["minimumDeleteCoverage"]
                self.minimum_duplicate_percent = settings["minimumDuplicatePercent"]
                self.report_minimum_duplicate_percent = settings["minimumDuplicatePercent"]
                self.minimum_duration = settings["minimumDuration"]
                self.decisions = {}
                self._rebuild_review_data()
                with self.rescan_lock:
                    self.rescan_status = {
                        "state": "completed",
                        "message": "Rescan complete. Review data has been refreshed.",
                    }
            except Exception as exc:
                with self.rescan_lock:
                    self.rescan_status = {"state": "failed", "message": str(exc)}

            finally:
                self.operation_lock.release()

        threading.Thread(target=run_rescan, daemon=True, name="video-dedup-rescan").start()
        return self.get_rescan_status()

    def get_rescan_status(self) -> dict:
        with self.rescan_lock:
            return dict(self.rescan_status)

    def _active_file(self, raw_file_id: object) -> tuple[int, dict, Path]:
        try:
            file_id = int(raw_file_id)  # type: ignore[arg-type]
            item = self.files[file_id]
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Unknown video.") from exc
        path = Path(str(item["path"]))
        if not path.is_file():
            raise ValueError("Video file is no longer available.")
        return file_id, item, path

    @exclusive_review_operation
    def open_in_folder(self, raw_file_id: object) -> dict:
        _, _, path = self._active_file(raw_file_id)
        reveal_file_in_folder(path)
        return {"ok": True, "path": str(path)}

    def _rewrite_report_file_path(self, file_id: int, destination: Path) -> None:
        _, report = load_json(str(self.report_path))
        report_files = report.get("files")
        if not isinstance(report_files, list):
            raise DedupError("The source report does not contain a files list.")
        report_item = next(
            (
                item
                for item in report_files
                if isinstance(item, dict) and int(item.get("id", -1)) == file_id
            ),
            None,
        )
        if report_item is None:
            raise DedupError("The video is no longer present in the source report.")
        report_item["path"] = str(destination)
        run_store.write_json(self.report_path, report)

    @exclusive_review_operation
    def move_to_folder(self, raw_file_id: object) -> dict:
        if self.get_rescan_status().get("state") == "running":
            raise ValueError("Wait for the active rescan to finish before moving a video.")
        file_id, _, source = self._active_file(raw_file_id)
        destination_folder = choose_destination_folder(source.parent)
        if destination_folder is None:
            return {"ok": True, "cancelled": True, "moved": False}
        if not destination_folder.is_dir():
            raise ValueError("The selected destination folder is no longer available.")

        destination = destination_folder / source.name
        source_key = os.path.normcase(os.path.abspath(source))
        destination_key = os.path.normcase(os.path.abspath(destination))
        if source_key == destination_key:
            return {
                "ok": True,
                "cancelled": False,
                "moved": False,
                "sourcePath": str(source),
                "destinationPath": str(destination),
                "session": self.session_payload(),
            }
        if os.path.lexists(destination):
            raise ValueError(
                f'A file named "{source.name}" already exists in the selected folder.'
            )

        with self.save_lock:
            _, current_item, current_source = self._active_file(file_id)
            if os.path.normcase(os.path.abspath(current_source)) != source_key:
                raise ValueError("The video location changed while the folder browser was open.")
            check_file_stamp(current_source, current_item)
            shutil.move(str(current_source), str(destination))
            original_item = dict(current_item)
            try:
                updated_item = dict(current_item)
                updated_item["path"] = str(destination)
                self.source_files[file_id] = updated_item
                self._rebuild_review_data()
                self._rewrite_report_file_path(file_id, destination)
                if self.decisions and self.plan_path.exists():
                    refreshed_plan, _, _ = self._web_plan_payload(self.decisions)
                    self._write_plan(refreshed_plan)
            except Exception:
                self.source_files[file_id] = original_item
                self._rebuild_review_data()
                report_rollback_error: OSError | RuntimeError | ValueError | None = None
                try:
                    self._rewrite_report_file_path(file_id, current_source)
                except (OSError, RuntimeError, ValueError) as exc:
                    report_rollback_error = exc
                try:
                    if destination.exists() and not current_source.exists():
                        shutil.move(str(destination), str(current_source))
                except OSError as rollback_error:
                    raise DedupError(
                        f"The move could not be recorded and rollback failed: {rollback_error}"
                    ) from rollback_error
                if report_rollback_error is not None:
                    raise DedupError(
                        "The move could not be recorded and the report could not be restored: "
                        f"{report_rollback_error}"
                    ) from report_rollback_error
                raise

        return {
            "ok": True,
            "cancelled": False,
            "moved": True,
            "sourcePath": str(source),
            "destinationPath": str(destination),
            "session": self.session_payload(),
        }

    def session_payload(self) -> dict:
        revision = self.revision
        initial_decisions = []
        for group_number, decision in sorted(self.decisions.items()):
            group = self.groups[group_number - 1]
            initial_decisions.append(
                {
                    "groupId": group_number,
                    "keeperIds": [
                        file_id for file_id in group if file_id in decision.keepers
                    ],
                    "method": decision.method,
                }
            )
        grouped_file_ids = {
            file_id for group in self.groups for file_id in group
        }
        return {
            "revision": revision,
            "reportPath": str(self.report_path),
            "planPath": str(self.plan_path),
            "minimumCoverage": self.minimum_coverage,
            "minimumDuration": self.minimum_duration,
            "settings": {
                "minimumDuplicatePercent": self.minimum_duplicate_percent,
                "reportMinimumDuplicatePercent": self.report_minimum_duplicate_percent,
                "minimumDeleteCoverage": self.minimum_coverage,
                "minimumDuration": self.minimum_duration,
                "sampleInterval": self.interval,
                "minimumSegment": self.minimum_segment,
                "hashDistance": self.hash_distance,
                "rescanAvailable": True,
                "roots": self.roots,
            },
            "summary": {
                "groupCount": len(self.groups),
                "fileCount": len(grouped_file_ids),
                "matchCount": len(self.matches),
                "decidedCount": len(self.decisions),
                "totalBytes": sum(
                    int(self.files[file_id]["size_bytes"])
                    for file_id in grouped_file_ids
                ),
                "filteredShortFileCount": self.filtered_short_file_count,
                "filteredMatchCount": self.filtered_match_count,
            },
            "groups": self.group_payloads,
            "initialDecisions": initial_decisions,
        }

    @exclusive_review_operation
    def recommend(self, group_ids: Sequence[int], strategy: str) -> list[dict]:
        if strategy not in REVIEW_STRATEGIES[1:]:
            raise ValueError("Unknown review strategy.")
        unique_group_ids = list(dict.fromkeys(int(value) for value in group_ids))
        if not unique_group_ids:
            raise ValueError("Select at least one duplicate set.")
        recommendations = []
        for group_number in unique_group_ids:
            if not 1 <= group_number <= len(self.groups):
                raise ValueError(f"Unknown duplicate set {group_number}.")
            group = self.groups[group_number - 1]
            decision = strategy_decision(
                group,
                strategy,
                self.matches,
                self.files,
                self.interval,
                self.minimum_coverage,
                self.roots,
            )
            recommendations.append(
                {
                    "groupId": group_number,
                    "keeperIds": [
                        file_id for file_id in group if file_id in decision.keepers
                    ],
                    "method": strategy,
                }
            )
        return recommendations

    def _parse_web_decisions(self, raw_decisions: object) -> dict[int, ReviewDecision]:
        if not isinstance(raw_decisions, list):
            raise ValueError("decisions must be a list.")
        submitted: dict[int, ReviewDecision] = {}
        for raw_decision in raw_decisions:
            if not isinstance(raw_decision, dict):
                raise ValueError("Each decision must be an object.")
            try:
                group_number = int(raw_decision["groupId"])
                keeper_values = raw_decision["keeperIds"]
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(
                    "Each decision needs a valid groupId and keeperIds."
                ) from exc
            if group_number in submitted:
                raise ValueError(f"Duplicate decision for set {group_number}.")
            if not 1 <= group_number <= len(self.groups):
                raise ValueError(f"Unknown duplicate set {group_number}.")
            if not isinstance(keeper_values, list):
                raise ValueError(f"keeperIds for set {group_number} must be a list.")
            try:
                keepers = {int(value) for value in keeper_values}
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"keeperIds for set {group_number} must contain integers."
                ) from exc
            group = self.groups[group_number - 1]
            # Shared file choices can leave a clip set with no local keeper.
            # Removal still requires coverage by retained files globally.
            if not keepers.issubset(set(group)):
                raise ValueError(
                    f"Keepers for set {group_number} must belong to that set."
                )
            method = str(raw_decision.get("method") or "web-manual")[:80]
            submitted[group_number] = ReviewDecision(
                keepers,
                [file_id for file_id in group if file_id not in keepers],
                method,
            )
        return submitted

    def _web_plan_payload(
        self,
        submitted: dict[int, ReviewDecision],
    ) -> tuple[dict, list[dict], int]:
        unresolved_count = len(self.groups) - len(submitted)
        complete_decisions = dict(submitted)
        requested_removals = {
            file_id
            for decision in submitted.values()
            for file_id in decision.removal_order
        }
        for group_number, group in enumerate(self.groups, 1):
            if group_number not in complete_decisions:
                complete_decisions[group_number] = ReviewDecision(
                    # Unreviewed files stay retained unless a reviewed set
                    # requests their removal. Explicit keepers still take
                    # precedence globally in build_review_actions.
                    set(group) - requested_removals,
                    [],
                    "web-unresolved-kept",
                )
        actions = build_review_actions(
            self.groups,
            complete_decisions,
            self.files,
            self.matches,
            self.interval,
            self.minimum_coverage,
            verbose=False,
        )
        plan = {
            "schema_version": 1,
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "source_report": str(self.report_path),
            "minimum_delete_coverage": self.minimum_coverage,
            "minimum_video_duration_seconds": self.minimum_duration,
            "strategy": "web",
            "decisions": _decision_payload(self.groups, submitted, self.files),
            "actions": actions,
        }
        return plan, actions, unresolved_count

    def _write_plan(self, plan: dict) -> None:
        run_store.write_json(self.plan_path, plan)

    @serialize_plan_saves
    @exclusive_review_operation
    def save_plan(self, raw_decisions: object, name: object = None) -> dict:
        name = run_store.validate_name(name if name is not None else "Review " + run_store.timestamp())
        submitted = self._parse_web_decisions(raw_decisions)
        plan, actions, unresolved_count = self._web_plan_payload(submitted)
        with self.save_lock:
            if self.run_directory is None:
                source = run_store.read_json(self.report_path)
                self.run_directory = run_store.create_run(self.runs_root, {
                    "status": "imported", "tool_version": VERSION,
                    "source_report": str(self.report_path), "roots": self.roots,
                    "finished_at": run_store.timestamp(),
                })
                source.update(run_id=self.run_directory.name, run_directory=str(self.run_directory))
                run_store.write_json(self.run_directory / "scan-report.json", source)
                run_store.write_json(self.run_directory / "report.json", source)
            plan_id = run_store.new_id()
            plan.update(name=name, plan_id=plan_id, run_id=self.run_directory.name,
                        updated_at=plan["created_at"], review_context=self._review_context(),
                        web_decisions=raw_decisions)
            run_store.write_json(self.run_directory / "plans" / (plan_id + ".json"), plan)
            self._write_plan(plan)
            self.decisions = submitted
        return {
            "ok": True,
            "planPath": str(self.plan_path),
            "actionCount": len(actions),
            "unresolvedKeptCount": unresolved_count,
            "reclaimBytes": sum(int(action["size_bytes"]) for action in actions),
        }

    def _review_context(self) -> dict:
        return {
            "files": list(self.source_files.values()), "matches": self.source_matches,
            "roots": self.roots, "scan_options": self.scan_options,
            "interval": self.interval, "minimum_coverage": self.minimum_coverage,
            "minimum_duration": self.minimum_duration,
            "minimum_duplicate_percent": self.minimum_duplicate_percent,
            "report_minimum_duplicate_percent": self.report_minimum_duplicate_percent,
            "hash_distance": self.hash_distance, "minimum_segment": self.minimum_segment,
        }

    @exclusive_review_operation
    def rename_saved_plan(self, payload: dict) -> dict:
        name = run_store.validate_name(payload.get("name"))
        path = run_store.plan_path(self.runs_root, payload.get("runId"), payload.get("id"))
        plan = run_store.read_json(path)
        plan.update(name=name, updated_at=run_store.timestamp())
        run_store.write_json(path, plan)
        return {"ok": True}

    @exclusive_review_operation
    def load_saved_plan(self, payload: dict) -> dict:
        path = run_store.plan_path(self.runs_root, payload.get("runId"), payload.get("id"))
        plan = run_store.read_json(path)
        context = plan["review_context"]
        directory = path.parent.parent
        candidate = WebReviewState(
            report_path=directory / "report.json", plan_path=directory / "review-plan.json",
            files={int(item["id"]): item for item in context["files"]},
            matches=context["matches"], groups=[], runs_root=self.runs_root,
            run_directory=directory,
            **{key: context[key] for key in (
                "roots", "scan_options", "interval", "minimum_coverage", "minimum_duration",
                "minimum_duplicate_percent", "report_minimum_duplicate_percent", "hash_distance", "minimum_segment",
            )},
        )
        # Use saved group IDs only against the exact saved report and filters.
        candidate.decisions = candidate._parse_web_decisions(plan["web_decisions"])
        candidate._write_plan(plan)
        for key in ("report_path", "plan_path", "run_directory", "source_files", "source_matches",
                    "roots", "scan_options", "interval", "minimum_coverage", "minimum_duration",
                    "minimum_duplicate_percent", "report_minimum_duplicate_percent", "hash_distance", "minimum_segment"):
            setattr(self, key, getattr(candidate, key))
        self.decisions = {}
        self._rebuild_review_data()
        self.decisions = candidate.decisions
        return self.session_payload()

    @exclusive_review_operation
    def apply_reviewed(self, raw_decisions: object, permanent: bool = False, confirmation: str = "") -> dict:
        if permanent and confirmation != "DELETE":
            raise ValueError("Type DELETE to confirm permanent deletion.")
        self._apply_progress(state="running", message="Checking reviewed files…", completed=0, total=None)
        try:
            result = self._apply_reviewed(raw_decisions, permanent)
            self._apply_progress(state="completed", message=f"{result['appliedFileCount']} files {'deleted' if permanent else 'quarantined'}; {result['failedFileCount']} refused; {result['skippedFileCount']} missing.")
            return result
        except Exception as exc:
            self._apply_progress(state="failed", message=str(exc))
            raise

    def _apply_reviewed(self, raw_decisions: object, permanent: bool) -> dict:
        submitted = self._parse_web_decisions(raw_decisions)
        if not submitted:
            raise ValueError("Review at least one duplicate set before applying the plan.")

        original_groups = {
            group_number: self.groups[group_number - 1]
            for group_number in submitted
        }
        _, actions, _ = self._web_plan_payload(submitted)
        removals = {Path(action["path"]).resolve() for action in actions} if permanent else set()
        path_to_file_id = {
            str(item["path"]): file_id for file_id, item in self.files.items()
        }
        actions_by_file_id = {
            path_to_file_id[str(action["path"])]: action for action in actions
        }
        requested_by_group = {
            group_number: {
                file_id
                for file_id in decision.removal_order
                if file_id in actions_by_file_id
            }
            for group_number, decision in submitted.items()
        }
        requested_by_group = {
            group_number: file_ids
            for group_number, file_ids in requested_by_group.items()
            if file_ids
        }
        if not requested_by_group:
            raise ValueError(
                "The reviewed sets contain no coverage-safe files to remove."
            )
        action_requesters: dict[int, list[int]] = defaultdict(list)
        for group_number, file_ids in requested_by_group.items():
            for file_id in file_ids:
                action_requesters[file_id].append(group_number)
        actions_by_group: dict[int, list[dict]] = defaultdict(list)
        for file_id, requesters in action_requesters.items():
            actions_by_group[min(requesters)].append(actions_by_file_id[file_id])

        applied: list[dict] = []
        skipped: list[dict] = []
        failures: list[dict] = []
        completed_groups: set[int] = set()
        moved_file_ids: set[int] = set()
        missing_file_ids: set[int] = set()
        quarantine: Path | None = None

        with self.save_lock:
            ready_groups: dict[int, list[dict]] = {}
            for group_number, actions in actions_by_group.items():
                group_failures = []
                ready_actions = []
                for action in actions:
                    path = Path(str(action["path"]))
                    try:
                        check_file_stamp(path, action)
                        ready_actions.append(action)
                    except FileNotFoundError:
                        skipped.append(
                            {"groupId": group_number, "path": str(path), "reason": "file no longer exists"}
                        )
                        missing_file_ids.add(path_to_file_id[str(path)])
                    except Exception as exc:
                        group_failures.append(
                            {"groupId": group_number, "path": str(path), "error": str(exc)}
                        )
                if group_failures:
                    failures.extend(group_failures)
                elif ready_actions:
                    ready_groups[group_number] = ready_actions

            total = sum(len(items) for items in ready_groups.values())
            completed_count = 0
            self._apply_progress(total=total, completed=0)
            if ready_groups and not permanent:
                timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                quarantine = self.plan_path.parent / f"video-dedup-quarantine-{timestamp}"
                quarantine.mkdir(parents=True, exist_ok=False)

            for group_number, actions in ready_groups.items():
                for action in actions:
                    path = Path(str(action["path"]))
                    try:
                        # Recheck at execution time, including the retained copies.
                        if permanent:
                            check_permanent_keepers(action, removals)
                        check_file_stamp(path, action)
                        self._apply_progress(message=f"{'Deleting' if permanent else 'Quarantining'} {path.name}")
                        destination = None
                        if permanent:
                            path.unlink()
                        else:
                            assert quarantine is not None
                            destination = quarantine / f"{len(applied) + 1:05d}-{path.name}"
                            shutil.move(str(path), str(destination))
                        applied.append(
                            {
                                "groupId": group_number,
                                "source": str(path),
                                "destination": str(destination) if destination else None,
                                "sizeBytes": int(action["size_bytes"]),
                            }
                        )
                        file_id = path_to_file_id.get(str(path))
                        if file_id is not None:
                            moved_file_ids.add(file_id)
                    except Exception as exc:
                        if isinstance(exc, FileNotFoundError) and not path.exists():
                            skipped.append(
                                {"groupId": group_number, "path": str(path), "reason": "file no longer exists"}
                            )
                            missing_file_ids.add(path_to_file_id[str(path)])
                            continue
                        failures.append(
                            {"groupId": group_number, "path": str(path), "error": str(exc)}
                        )

                    finally:
                        completed_count += 1
                        self._apply_progress(completed=completed_count)

            resolved_file_ids = moved_file_ids | missing_file_ids
            completed_groups = {
                group_number
                for group_number, file_ids in requested_by_group.items()
                if file_ids <= resolved_file_ids
            }

            hidden_file_ids = set(resolved_file_ids)
            active_file_ids = {
                file_id
                for group_number, group in enumerate(self.groups, 1)
                if group_number not in completed_groups
                for file_id in group
            }
            for group_number in completed_groups:
                hidden_file_ids.update(
                    set(original_groups[group_number]) - active_file_ids
                )
            if hidden_file_ids:
                self.source_files = {
                    file_id: item
                    for file_id, item in self.source_files.items()
                    if file_id not in hidden_file_ids
                }
                self.source_matches = [
                    match
                    for match in self.source_matches
                    if int(match["a_id"]) not in hidden_file_ids
                    and int(match["b_id"]) not in hidden_file_ids
                ]

            remaining = {
                group_number: decision
                for group_number, decision in submitted.items()
                if group_number not in completed_groups
            }
            self.decisions = {}
            self._rebuild_review_data()
            for new_group_number, group in enumerate(self.groups, 1):
                group_ids = set(group)
                for old_group_number, decision in remaining.items():
                    old_remaining_ids = set(original_groups[old_group_number]) - resolved_file_ids
                    if not group_ids.issubset(old_remaining_ids):
                        continue
                    keepers = decision.keepers & group_ids
                    self.decisions[new_group_number] = ReviewDecision(
                        keepers,
                        [file_id for file_id in decision.removal_order if file_id in group_ids],
                        decision.method,
                    )
                    break

            remaining_plan, _, _ = self._web_plan_payload(self.decisions)
            self._write_plan(remaining_plan)
            if hidden_file_ids:
                # Persist the global queue cleanup so a restart cannot bring
                # quarantined/deleted files back in unreviewed sets. Preserve
                # the immutable scan-report.json kept in run history.
                working_report = run_store.read_json(self.report_path)
                working_report.update(
                    files=list(self.source_files.values()),
                    matches=self.source_matches,
                )
                run_store.write_json(self.report_path, working_report)
                if self.run_directory is not None:
                    run_report_path = self.run_directory / "report.json"
                    if run_report_path != self.report_path:
                        run_store.write_json(run_report_path, working_report)

            result_path = self.plan_path.with_name(self.plan_path.stem + ".result.json")
            result = {
                "applied_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "permanent": permanent,
                "partial": True,
                "quarantine": str(quarantine) if quarantine else None,
                "applied": applied,
                "skipped": skipped,
                "failures": failures,
                "completed_sets": sorted(completed_groups),
            }
            run_store.write_json(result_path, result)

        failed_groups = set(requested_by_group) - completed_groups
        return {
            "ok": not failures,
            "planPath": str(self.plan_path),
            "resultPath": str(result_path),
            "quarantinePath": str(quarantine) if quarantine else None,
            "reviewedSetCount": len(requested_by_group),
            "appliedSetCount": len(completed_groups),
            "failedSetCount": len(failed_groups),
            "appliedFileCount": len(applied),
            "skippedFileCount": len(skipped),
            "failedFileCount": len(failures),
            "reclaimBytes": sum(int(item["sizeBytes"]) for item in applied),
            "failures": failures,
            "skipped": skipped,
            "session": self.session_payload(),
        }


def make_web_review_handler(
    state: WebReviewState,
    html: bytes,
) -> type[http.server.BaseHTTPRequestHandler]:
    class ReviewHandler(http.server.BaseHTTPRequestHandler):
        server_version = "VideoDedupReview/1.0"

        def log_message(self, format: str, *args: object) -> None:
            if len(args) > 1 and str(args[1]).isdigit() and int(str(args[1])) < 400:
                return
            log(f"Web review: {format % args}")

        def _send_json(self, payload: object, status: int = 200) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_error_json(self, status: int, message: str) -> None:
            self._send_json({"ok": False, "error": message}, status)

        def _serve_html(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self' data: blob:; script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; media-src 'self' blob:; "
                "img-src 'self' data: blob:; connect-src 'self'",
            )
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(html)

        def _serve_video(self, path_value: str) -> None:
            try:
                file_id = int(path_value.rsplit("/", 1)[-1])
                item = state.files[file_id]
            except (KeyError, ValueError):
                self._send_error_json(404, "Unknown video.")
                return
            video_path = Path(str(item["path"]))
            if not video_path.is_file():
                self._send_error_json(404, "Video file is no longer available.")
                return
            size = video_path.stat().st_size
            start, end = 0, max(0, size - 1)
            status = 200
            range_value = self.headers.get("Range")
            if range_value:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_value.strip())
                if not match or size == 0:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                start_raw, end_raw = match.groups()
                if not start_raw:
                    suffix = int(end_raw or 0)
                    if suffix <= 0:
                        start = size
                    else:
                        start = max(0, size - suffix)
                    end = size - 1
                else:
                    start = int(start_raw)
                    end = min(size - 1, int(end_raw)) if end_raw else size - 1
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                status = 206
            content_length = 0 if size == 0 else end - start + 1
            content_type = (
                mimetypes.guess_type(video_path.name)[0] or "application/octet-stream"
            )
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(content_length))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "private, no-store")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD" or content_length == 0:
                return
            try:
                with video_path.open("rb") as handle:
                    handle.seek(start)
                    remaining = content_length
                    while remaining:
                        chunk = handle.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

        def _serve_compatibility_preview(self, path_value: str) -> None:
            try:
                file_id = int(path_value.rsplit("/", 1)[-1])
                item = state.files[file_id]
            except (KeyError, ValueError):
                self._send_error_json(404, "Unknown video.")
                return
            video_path = Path(str(item["path"]))
            if not video_path.is_file():
                self._send_error_json(404, "Video file is no longer available.")
                return
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                self._send_error_json(503, "FFmpeg is required for this preview format.")
                return

            # A fragmented MP4 can be consumed while FFmpeg is still converting
            # it. AAC plus H.264/yuv420p provides a conservative browser target,
            # including for MPEG program streams, AVI, MKV, and legacy codecs.
            command = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(video_path),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-sn",
                "-dn",
                "-map_metadata",
                "-1",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-tune",
                "zerolatency",
                "-pix_fmt",
                "yuv420p",
                "-force_key_frames",
                "expr:gte(t,n_forced*2)",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+frag_keyframe+empty_moov+default_base_moof",
                "-f",
                "mp4",
                "pipe:1",
            ]
            if self.command == "HEAD":
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                return
            try:
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                    creationflags=(
                        subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                    ),
                )
            except OSError as exc:
                self._send_error_json(500, f"Could not start compatibility preview: {exc}")
                return

            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Disposition", "inline")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            disconnected = False
            try:
                assert process.stdout is not None
                while True:
                    chunk = process.stdout.read(256 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                disconnected = True
            finally:
                if process.stdout is not None:
                    process.stdout.close()
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                elif process.returncode and not disconnected:
                    log(f"Web review: FFmpeg preview failed for {video_path}")

        def do_HEAD(self) -> None:
            self.do_GET()

        def do_GET(self) -> None:
            path_value = urllib.parse.urlsplit(self.path).path
            if path_value in {"/", "/index.html"}:
                self._serve_html()
            elif path_value == "/favicon.ico":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif path_value == "/api/session":
                self._send_json(state.session_payload())
            elif path_value == "/api/audio-review/availability":
                try:
                    self._send_json(state.audio_availability())
                except (CreditBudgetError, OSError, sqlite3.Error):
                    self._send_error_json(503, "Audio review budget storage is unavailable.")
            elif path_value == "/api/plans":
                try:
                    query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                    self._send_json(run_store.list_plans(state.runs_root, int(query.get("page", ["1"])[0]), int(query.get("pageSize", ["25"])[0])))
                except ValueError as exc:
                    self._send_error_json(400, str(exc))
            elif path_value == "/api/apply-status":
                self._send_json(state.get_apply_status())
            elif path_value == "/api/rescan-status":
                self._send_json(state.get_rescan_status())
            elif path_value.startswith(("/api/video/", "/api/preview/")):
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query, keep_blank_values=True)
                if "revision" in query and query["revision"] != [state.revision]:
                    self._send_error_json(409, "This review changed. Reload the page before previewing.")
                elif path_value.startswith("/api/video/"):
                    self._serve_video(path_value)
                else:
                    self._serve_compatibility_preview(path_value)
            else:
                self._send_error_json(404, "Not found.")

        def do_POST(self) -> None:
            path_value = urllib.parse.urlsplit(self.path).path
            if self.headers.get("X-Video-Dedup-Review") != "1":
                self._send_error_json(403, "Missing local review request header.")
                return
            try:
                content_length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._send_error_json(400, "Invalid content length.")
                return
            if not 0 < content_length <= 16 * 1024 * 1024:
                self._send_error_json(400, "Request body is empty or too large.")
                return
            try:
                payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("Request body must be an object.")
                version = {"expected_revision": payload["revision"]} if "revision" in payload else {}
                if path_value == "/api/recommendations":
                    result = state.recommend(
                        payload.get("groupIds") or [],
                        str(payload.get("strategy") or ""),
                        **version,
                    )
                    self._send_json({"ok": True, "decisions": result})
                elif path_value == "/api/plan":
                    self._send_json(state.save_plan(payload.get("decisions"), payload.get("name"), **version))
                elif path_value == "/api/plans/load":
                    self._send_json(state.load_saved_plan(payload))
                elif path_value == "/api/plans/rename":
                    self._send_json(state.rename_saved_plan(payload))
                elif path_value == "/api/apply-reviewed":
                    if payload.get("permanent") is True:
                        self._send_json(state.apply_reviewed(payload.get("decisions"), True, payload.get("confirmation", ""), **version))
                    else:
                        self._send_json(state.apply_reviewed(payload.get("decisions"), **version))
                elif path_value == "/api/choose-scan-folder":
                    folder = choose_destination_folder(Path(state.roots[0]) if state.roots else Path.home())
                    self._send_json({"path": str(folder) if folder else None})
                elif path_value == "/api/open-in-folder":
                    self._send_json(state.open_in_folder(payload.get("fileId"), **version))
                elif path_value == "/api/move-to-folder":
                    self._send_json(state.move_to_folder(payload.get("fileId"), **version))
                elif path_value == "/api/settings":
                    self._send_json(state.update_settings(payload, **version))
                elif path_value == "/api/rescan":
                    self._send_json(state.start_rescan(payload), status=202)
                elif path_value == "/api/audio-review":
                    self._send_json(state.review_audio(payload))
                elif path_value == "/api/audio-review/saved":
                    self._send_json(state.saved_audio(payload))
                else:
                    self._send_error_json(404, "Not found.")
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_error_json(400, str(exc))
            except (KeyError, TypeError) as exc:
                self._send_error_json(400, "Saved plan data is incomplete or invalid.")
            except FileNotFoundError:
                self._send_error_json(404, "Saved plan was not found.")
            except DedupError as exc:
                self._send_error_json(500, str(exc))
            except CreditBudgetError as exc:
                self._send_error_json(409, str(exc))
            except sqlite3.Error:
                self._send_error_json(503, "Local review storage is unavailable.")
            except OSError as exc:
                self._send_error_json(500, f"Could not complete the request: {exc}")

    return ReviewHandler


def web_review(args: argparse.Namespace) -> int:
    report_path, report = load_json(args.report)
    export_path = report_path
    run_directory = Path(report["run_directory"]) if report.get("run_directory") else None
    if run_directory is not None and (run_directory / "report.json").is_file():
        report_path, report = load_json(str(run_directory / "report.json"))
    files = {int(item["id"]): item for item in report.get("files") or []}
    matches = list(report.get("matches") or [])
    report_settings = report.get("settings") or {}
    interval = float(report_settings.get("sample_interval_seconds") or 3.0)
    roots = [str(root) for root in report_settings.get("roots") or []]
    report_minimum_duplicate_percent = float(
        report_settings.get("minimum_duplicate_percent") or 0.0
    )
    minimum_duplicate_percent = (
        float(args.min_duplicate_percent)
        if args.min_duplicate_percent is not None
        else report_minimum_duplicate_percent
    )
    if minimum_duplicate_percent + 1e-9 < report_minimum_duplicate_percent:
        raise DedupError(
            "Lowering --min-duplicate-percent below the report's scan threshold requires a rescan."
        )
    plan_path = Path(args.plan).expanduser().resolve()
    if run_directory is not None and args.plan == "video-dedup-plan.json":
        plan_path = run_directory / "review-plan.json"
    check_plan_path(report, plan_path, report_path, export_path)
    bundle_path = Path(__file__).resolve().parent / "review-ui" / "bundle.html"
    if not bundle_path.is_file():
        raise DedupError(
            f"Web review bundle is missing at {bundle_path}. Build it from review-ui first."
        )
    state = WebReviewState(
        report_path,
        plan_path,
        files,
        matches,
        [],
        interval,
        roots,
        args.minimum_delete_coverage,
        minimum_duration=args.min_duration,
        minimum_duplicate_percent=minimum_duplicate_percent,
        report_minimum_duplicate_percent=report_minimum_duplicate_percent,
        hash_distance=int(report_settings.get("hash_distance", 20)),
        minimum_segment=float(report_settings.get("minimum_segment_seconds") or 9.0),
        scan_options=dict(report_settings),
        run_directory=run_directory,
        runs_root=run_directory.parent if run_directory else report_path.parent / "runs",
    )
    if plan_path.is_file():
        stored_plan = run_store.read_json(plan_path)
        if stored_plan.get("review_context") and stored_plan.get("plan_id"):
            state.load_saved_plan({"runId": stored_plan["run_id"], "id": stored_plan["plan_id"]})
        else:
            state.decisions = load_review_decisions(
                str(plan_path), report_path, state.groups, state.files
            )
    try:
        server = http.server.ThreadingHTTPServer(
            (args.host, args.port),
            make_web_review_handler(state, bundle_path.read_bytes()),
        )
    except OSError as exc:
        raise DedupError(
            f"Could not start web review on {args.host}:{args.port}: {exc}"
        ) from exc
    actual_port = int(server.server_address[1])
    display_host = "127.0.0.1" if args.host in {"0.0.0.0", "::"} else args.host
    url = f"http://{display_host}:{actual_port}/"
    print(f"Web review is ready: {url}")
    print(f"Report: {state.report_path}")
    print(f"Plan:   {state.plan_path}")
    print(
        "Browser apply defaults to quarantine. Permanent deletion requires typing DELETE."
    )
    if not args.no_browser:
        opener = threading.Timer(0.4, webbrowser.open, args=(url,))
        opener.daemon = True
        opener.start()
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


def review(args: argparse.Namespace) -> int:
    report_path, report = load_json(args.report)
    plan_value = args.plan or args.edit_plan or "video-dedup-plan.json"
    plan_path = Path(plan_value).expanduser().resolve()
    check_plan_path(report, plan_path, report_path)
    files = {int(item["id"]): item for item in report.get("files") or []}
    matches = report.get("matches") or []
    files, matches, filtered_short_file_count = filter_short_videos(
        files, matches, args.min_duration
    )
    report_settings = report.get("settings") or {}
    report_minimum_duplicate_percent = float(
        report_settings.get("minimum_duplicate_percent") or 0.0
    )
    minimum_duplicate_percent = (
        float(args.min_duplicate_percent)
        if args.min_duplicate_percent is not None
        else report_minimum_duplicate_percent
    )
    if minimum_duplicate_percent + 1e-9 < report_minimum_duplicate_percent:
        raise DedupError(
            "Lowering --min-duplicate-percent below the report's scan threshold requires a rescan."
        )
    matches, filtered_match_count = filter_duplicate_matches(
        matches, minimum_duplicate_percent
    )
    if filtered_short_file_count:
        print(
            f"Ignoring {filtered_short_file_count:,} video(s) shorter than "
            f"{args.min_duration:g} seconds."
        )
    if filtered_match_count:
        print(
            f"Ignoring {filtered_match_count:,} match(es) below "
            f"{minimum_duplicate_percent:g}% duplicated."
        )
    if not matches:
        print("No eligible duplicate matches were found; no plan was created.")
        return 0
    interval = float(
        (report.get("settings") or {}).get("sample_interval_seconds") or 3.0
    )
    roots = [str(root) for root in (report.get("settings") or {}).get("roots") or []]
    groups = connected_components(files, matches)
    print(f"Reviewing {len(groups)} duplicate set(s) from {report_path}\n")
    decisions: dict[int, ReviewDecision]
    initial = (
        load_review_decisions(args.edit_plan, report_path, groups, files)
        if args.edit_plan
        else {}
    )
    if args.batch or args.edit_plan:
        if args.strategy != "manual":
            for group_number, group in enumerate(groups, 1):
                if group_number not in initial:
                    initial[group_number] = strategy_decision(
                        group,
                        args.strategy,
                        matches,
                        files,
                        interval,
                        args.minimum_delete_coverage,
                        roots,
                    )
            print(
                f"Prefilled undecided sets with {args.strategy}; batch commands can override them."
            )
        batch_decisions = batch_review(
            groups,
            files,
            matches,
            interval,
            roots,
            args.minimum_delete_coverage,
            initial,
        )
        if batch_decisions is None:
            return 1
        decisions = batch_decisions
    elif args.strategy == "manual":
        decisions = {}
        for group_number, group in enumerate(groups, 1):
            print_review_group(group_number, groups, files, matches, interval)
            while True:
                answer = (
                    input("Keep which file number(s)? [all / comma-separated / skip]: ")
                    .strip()
                    .lower()
                )
                if answer in {"all", "skip", ""}:
                    keepers = set(group)
                    break
                try:
                    selections = {int(part.strip()) for part in answer.split(",")}
                except ValueError:
                    print("Enter 'all', 'skip', or numbers such as 1 or 1,2.")
                    continue
                if selections and all(1 <= value <= len(group) for value in selections):
                    keepers = {group[value - 1] for value in selections}
                    break
                print("Selection is outside this set.")
            decisions[group_number] = ReviewDecision(
                keepers,
                [file_id for file_id in group if file_id not in keepers],
                "manual",
            )
            print()
    else:
        decisions = {}
        for group_number, group in enumerate(groups, 1):
            decision = strategy_decision(
                group,
                args.strategy,
                matches,
                files,
                interval,
                args.minimum_delete_coverage,
                roots,
            )
            decisions[group_number] = decision
            print(
                f"Set {group_number}/{len(groups)}: {len(decision.removal_order)} removal(s), "
                f"{len(decision.keepers)} keeper(s) using {args.strategy}"
            )
    verbose_actions = not (args.batch or args.edit_plan or args.strategy != "manual")
    actions = build_review_actions(
        groups,
        decisions,
        files,
        matches,
        interval,
        args.minimum_delete_coverage,
        verbose=verbose_actions,
    )
    plan = {
        "schema_version": 1,
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "source_report": str(report_path),
        "minimum_delete_coverage": args.minimum_delete_coverage,
        "minimum_video_duration_seconds": args.min_duration,
        "minimum_duplicate_percent": minimum_duplicate_percent,
        "strategy": "batch" if args.batch or args.edit_plan else args.strategy,
        "decisions": _decision_payload(groups, decisions, files),
        "actions": actions,
    }
    run_store.write_json(plan_path, plan)
    print(f"Saved a plan with {len(actions)} removal(s) to {plan_path}")
    print(
        f'Nothing has been changed. Review the JSON, then run: python video_dedup.py apply "{plan_path}"'
    )
    return 0


def apply_plan(args: argparse.Namespace) -> int:
    plan_path, plan = load_json(args.plan)
    actions = plan.get("actions", [])
    if not isinstance(actions, list) or any(
        not isinstance(action, dict) or not isinstance(action.get("path"), str)
        or not action["path"] or any(type(action.get(key)) is not int for key in ("size_bytes", "mtime_ns"))
        for action in actions
    ):
        raise DedupError("Invalid plan actions. Each removal needs a path, size and modification time.")
    if not actions:
        print(json.dumps({"ok": True, "applied": 0, "skipped": 0, "failed": 0, "quarantine": None, "result": None}))
        return 0
    removals = {Path(action["path"]).resolve() for action in actions}
    result_path = plan_path.with_name(plan_path.stem + ".result.json")
    if plan_path in removals or result_path in removals:
        raise DedupError("A removal path conflicts with the plan or its result.")
    if args.permanent and not args.yes:
        confirmation = input(
            f"Permanently delete {len(actions)} file(s)? Type DELETE to continue: "
        ).strip()
        if confirmation != "DELETE":
            print("Cancelled; no files were changed.")
            return 1
    quarantine = None
    if not args.permanent:
        quarantine = (
            Path(args.quarantine).expanduser().resolve()
            if args.quarantine
            else plan_path.parent
            / f"video-dedup-quarantine-{dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')}"
        )
        quarantine.mkdir(parents=True, exist_ok=False)
    applied = []
    skipped = []
    failures = []
    for index, action in enumerate(actions, 1):
        path = Path(action["path"])
        try:
            check_file_stamp(path, action)
            if args.permanent:
                check_permanent_keepers(action, removals)
                check_file_stamp(path, action)
                path.unlink()
                destination = None
            else:
                assert quarantine is not None
                destination = quarantine / f"{index:05d}-{path.name}"
                shutil.move(str(path), str(destination))
            applied.append(
                {
                    "source": str(path),
                    "destination": str(destination) if destination else None,
                }
            )
        except Exception as exc:
            if isinstance(exc, FileNotFoundError) and not path.exists():
                skipped.append({"path": str(path), "reason": "file no longer exists"})
                continue
            failures.append({"path": str(path), "error": str(exc)})
    result = {
        "applied_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "permanent": args.permanent,
        "quarantine": str(quarantine) if quarantine else None,
        "applied": applied,
        "skipped": skipped,
        "failures": failures,
    }
    run_store.write_json(result_path, result)
    print(
        json.dumps(
            {
                "ok": not failures,
                "applied": len(applied),
                "skipped": len(skipped),
                "failed": len(failures),
                "quarantine": str(quarantine) if quarantine else None,
                "result": str(result_path),
            },
            indent=2,
        )
    )
    return 0 if not failures else 2


def doctor(_args: argparse.Namespace) -> int:
    result = {
        "ok": bool(shutil.which("ffmpeg") and shutil.which("ffprobe")),
        "tool_version": VERSION,
        "python": sys.version.split()[0],
        "ffmpeg": executable_version("ffmpeg"),
        "ffprobe": executable_version("ffprobe"),
        "write_actions_default": "quarantine",
    }
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 2


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def nonnegative_depth(value: str) -> int:
    parsed = int(value)
    if parsed < -1:
        raise argparse.ArgumentTypeError("must be -1 (unlimited) or zero/greater")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="video-dedup",
        description="Find exact, re-encoded, partial, and concatenated video duplicates without deleting anything automatically.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser(
        "doctor", help="Check Python, FFmpeg, and safe-write defaults."
    ).set_defaults(func=doctor)

    scan_parser = sub.add_parser(
        "scan", help="Scan folders and write a read-only JSON duplicate report."
    )
    scan_parser.add_argument(
        "folders", nargs="+", help="One or more folders (or individual video files)."
    )
    scan_parser.add_argument(
        "--depth",
        type=nonnegative_depth,
        default=2,
        help="Subfolder depth: 0=root only, 1=one level, -1=unlimited (default: 2).",
    )
    scan_parser.add_argument(
        "--report", default="video-dedup-report.json", help="Output JSON report path."
    )
    scan_parser.add_argument("--runs-dir", help="Scan history folder (default: runs beside the report).")
    scan_parser.add_argument(
        "--cache",
        default=".video-dedup-cache.sqlite3",
        help="Persistent incremental fingerprint cache.",
    )
    scan_parser.add_argument(
        "--workers",
        type=positive_int,
        default=min(4, max(1, os.cpu_count() or 1)),
        help="Concurrent FFmpeg processes (default: up to 4).",
    )
    scan_parser.add_argument(
        "--sample-interval",
        type=float,
        default=3.0,
        help="Seconds between confirmation frames (default: 3).",
    )
    scan_parser.add_argument(
        "--min-duration",
        type=float,
        default=DEFAULT_MINIMUM_VIDEO_DURATION,
        help="Ignore videos shorter than this many seconds (default: 10).",
    )
    scan_parser.add_argument(
        "--min-segment",
        type=float,
        default=9.0,
        help="Smallest duplicated segment to report, in seconds (default: 9).",
    )
    scan_parser.add_argument(
        "--min-duplicate-percent",
        type=float,
        default=0.0,
        help="Only report pairs where either video meets this duplicated percentage (default: 0).",
    )
    scan_parser.add_argument(
        "--hash-distance",
        type=int,
        default=20,
        help="Perceptual distance threshold; larger is more permissive (default: 20).",
    )
    scan_parser.add_argument(
        "--candidate-tokens",
        type=positive_int,
        default=512,
        help="Index tokens retained per video (default: 512).",
    )
    scan_parser.add_argument(
        "--candidate-shared",
        type=positive_int,
        default=2,
        help="Shared index tokens required for a candidate (default: 2).",
    )
    scan_parser.add_argument(
        "--max-token-frequency",
        type=positive_int,
        default=200,
        help="Ignore visual tokens occurring in more videos (default: 200).",
    )
    scan_parser.add_argument(
        "--max-candidates-per-video",
        type=positive_int,
        default=50,
        help="Safety cap for confirmation candidates per video (default: 50).",
    )
    scan_parser.add_argument(
        "--max-fast-frames",
        type=positive_int,
        default=2000,
        help="Maximum key frames retained per video (default: 2000).",
    )
    scan_parser.add_argument(
        "--retry-failures",
        action="store_true",
        help="Retry unchanged files that previously failed instead of using cached errors.",
    )
    scan_parser.add_argument(
        "--extensions",
        default=",".join(sorted(DEFAULT_EXTENSIONS)),
        help="Comma-separated extensions to scan.",
    )
    scan_parser.add_argument(
        "--follow-symlinks",
        action="store_true",
        help="Follow symlinked files and directories.",
    )
    scan_parser.set_defaults(func=scan)

    review_parser = sub.add_parser(
        "review", help="Interactively choose keepers and save a non-destructive plan."
    )
    review_parser.add_argument("report", help="JSON report produced by scan.")
    review_parser.add_argument(
        "--plan",
        help="Output decision-plan path (default: edited plan or video-dedup-plan.json).",
    )
    review_parser.add_argument(
        "--strategy",
        choices=REVIEW_STRATEGIES,
        default="manual",
        help="Keeper/removal strategy; manual remains the safe default.",
    )
    review_parser.add_argument(
        "--minimum-delete-coverage",
        type=float,
        default=95.0,
        help="Only plan removal when selected keepers cover at least this percentage (default: 95).",
    )
    review_parser.add_argument(
        "--min-duration",
        type=float,
        default=DEFAULT_MINIMUM_VIDEO_DURATION,
        help="Hide videos shorter than this many seconds (default: 10).",
    )
    review_parser.add_argument(
        "--min-duplicate-percent",
        type=float,
        default=None,
        help="Hide pairs below this directional duplicate percentage (default: report setting).",
    )
    review_parser.add_argument(
        "--batch",
        action="store_true",
        help="Open a batch command shell for range edits, undo, and compact review.",
    )
    review_parser.add_argument(
        "--edit-plan",
        help="Load decisions from an existing plan into batch review; writes back to it unless --plan is set.",
    )
    review_parser.set_defaults(func=review)

    web_review_parser = sub.add_parser(
        "web-review",
        help="Review duplicate sets visually in a local browser and save a plan.",
    )
    web_review_parser.add_argument("report", help="JSON report produced by scan.")
    web_review_parser.add_argument(
        "--plan",
        default="video-dedup-plan.json",
        help="Plan to create or resume (default: video-dedup-plan.json).",
    )
    web_review_parser.add_argument(
        "--minimum-delete-coverage",
        type=float,
        default=95.0,
        help="Only plan removal when selected keepers cover at least this percentage (default: 95).",
    )
    web_review_parser.add_argument(
        "--min-duration",
        type=float,
        default=DEFAULT_MINIMUM_VIDEO_DURATION,
        help="Hide videos shorter than this many seconds (default: 10).",
    )
    web_review_parser.add_argument(
        "--min-duplicate-percent",
        type=float,
        default=None,
        help="Hide pairs below this directional duplicate percentage (default: report setting).",
    )
    web_review_parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Interface for the local review server (default: 127.0.0.1).",
    )
    web_review_parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port for the local review server; use 0 to select a free port (default: 8765).",
    )
    web_review_parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not open the browser automatically.",
    )
    web_review_parser.set_defaults(func=web_review)

    apply_parser = sub.add_parser(
        "apply", help="Apply a reviewed plan; quarantine is the default."
    )
    apply_parser.add_argument("plan", help="JSON plan produced by review.")
    apply_parser.add_argument(
        "--quarantine",
        help="Directory to move files into (default: timestamped folder beside the plan).",
    )
    apply_parser.add_argument(
        "--permanent",
        action="store_true",
        help="Permanently delete instead of moving to quarantine.",
    )
    apply_parser.add_argument(
        "--yes", action="store_true", help="Skip the DELETE prompt with --permanent."
    )
    apply_parser.set_defaults(func=apply_plan)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if any(isinstance(value, float) and not math.isfinite(value) for value in vars(args).values()):
        parser.error("Numeric settings must be finite.")
    if (
        getattr(args, "sample_interval", 1.0) <= 0
        or getattr(args, "min_segment", 1.0) <= 0
    ):
        parser.error("--sample-interval and --min-segment must be positive")
    if getattr(args, "min_duration", 0.0) < 0:
        parser.error("--min-duration must be zero or greater")
    if not 0 <= getattr(args, "hash_distance", 0) <= 136:
        parser.error("--hash-distance must be between 0 and 136")
    if not 0 <= getattr(args, "minimum_delete_coverage", 0) <= 100:
        parser.error("--minimum-delete-coverage must be between 0 and 100")
    minimum_duplicate_percent = getattr(args, "min_duplicate_percent", 0.0)
    if minimum_duplicate_percent is not None and not 0 <= minimum_duplicate_percent <= 100:
        parser.error("--min-duplicate-percent must be between 0 and 100")
    if not 0 <= getattr(args, "port", 0) <= 65535:
        parser.error("--port must be between 0 and 65535")
    try:
        return int(args.func(args))
    except DedupError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        if getattr(args, "command", None) == "web-review":
            print("Web review stopped. Saved plans remain available.", file=sys.stderr)
        else:
            print(
                "Interrupted. Completed fingerprints remain safely cached.",
                file=sys.stderr,
            )
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
