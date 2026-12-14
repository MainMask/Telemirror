"""Cuts a video over Telegram's upload limit into parts, without re-encoding."""

import errno
import math
import os
import subprocess
import threading
from pathlib import Path
from typing import List, NamedTuple, Optional

from telemirror.watermark.processor import _ffmpeg_job, _run_ffmpeg

# Copying 4 GB, then moving each part's index to its start: a disk's work, no encode.
_TIMEOUT_SEC = 3600.0
# A part aims below the limit: it's cut at the next keyframe, and the bitrate isn't even.
_FILL = 0.95
_EXTRA_PARTS = 5  # more parts tried when one still came out over the limit


class VideoPart(NamedTuple):
    path: Path
    duration: float


def _duration(path: str) -> float:
    """The file's own: the post's may be 0."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        capture_output=True, check=True, timeout=60,
    ).stdout
    return float(out)


def split_video(
    path: str, out_dir: str, limit: int, cancel: Optional[threading.Event] = None
) -> List[VideoPart]:
    """``path`` as MP4 parts in ``out_dir``, each at most ``limit`` bytes: as
    few as it takes, in order, cut at keyframes — nothing lost or re-encoded."""
    duration = _duration(path)
    fewest = math.ceil(Path(path).stat().st_size / (limit * _FILL))
    for count in range(fewest, fewest + _EXTRA_PARTS + 1):
        for old in Path(out_dir).iterdir():  # the try before: parts too big
            old.unlink()
        listing = Path(out_dir, "parts.csv")
        code, err = _run_ffmpeg([
            "ffmpeg", "-y", "-v", "error", "-i", path,
            "-map", "0:v:0", "-map", "0:a?", "-c", "copy",
            "-f", "segment", "-segment_time", str(duration / count), "-reset_timestamps", "1",
            "-segment_list", str(listing), "-segment_list_type", "csv",
            "-segment_format", "mp4", "-segment_format_options", "movflags=+faststart",
            str(Path(out_dir, "%03d.mp4")),
        ], _TIMEOUT_SEC, cancel)
        if b"No space left on device" in err:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        if code != 0:
            raise RuntimeError(f"ffmpeg split failed (code {code}): {err.decode(errors='replace')}")
        parts = []
        for line in listing.read_text().splitlines():
            name, start, end = line.rsplit(",", 2)
            parts.append(VideoPart(Path(out_dir, name), float(end) - float(start)))
        if all(part.path.stat().st_size <= limit for part in parts):
            return parts
    raise RuntimeError(f"the video can't be cut into parts of {limit} bytes")


async def async_split_video(path: str, out_dir: str, limit: int) -> List[VideoPart]:
    return await _ffmpeg_job(split_video, path, out_dir, limit)
