"""stamp_watermark_on_video: the ffmpeg command carries the configured libx264
params and a timeout scaled to the clip length (existing filter tests mock the
whole call, so nothing else exercises the command build)."""

import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest
from telethon.tl import types

import telemirror.messagefilters.watermarkfilter as wf
from telemirror.watermark import processor
from telemirror.watermark.processor import (
    WatermarkConfig,
    remove_watermark_from_video,
    stamp_watermark_on_video,
)
from tests.conftest import make_message, run


class _Cap:
    """cv2.VideoCapture stub: 1920x1080, 30 fps, 3600 frames → 120 s."""

    def __init__(self, *_a):
        pass

    def get(self, prop):
        return {
            processor.cv2.CAP_PROP_FRAME_WIDTH: 1920.0,
            processor.cv2.CAP_PROP_FRAME_HEIGHT: 1080.0,
            processor.cv2.CAP_PROP_FPS: 30.0,
            processor.cv2.CAP_PROP_FRAME_COUNT: 3600.0,
        }.get(prop, 0.0)

    def release(self):
        pass


def _capture_cmd(monkeypatch):
    seen = {}

    def _fake_run(cmd, timeout, cancel=None):
        seen["cmd"] = cmd
        seen["timeout"] = timeout
        return 0, b""

    monkeypatch.setattr(processor.cv2, "VideoCapture", _Cap)
    monkeypatch.setattr(processor, "_run_ffmpeg", _fake_run)
    return seen


def test_ffmpeg_command_uses_configured_codec_params(monkeypatch):
    seen = _capture_cmd(monkeypatch)
    config = WatermarkConfig(stamp_video_preset="faster", stamp_video_crf="20")

    assert stamp_watermark_on_video("in.mp4", config, "out.mp4") is True

    cmd = seen["cmd"]
    assert cmd[cmd.index("-c:v") + 1] == "libx264"
    assert cmd[cmd.index("-preset") + 1] == "faster"
    assert cmd[cmd.index("-crf") + 1] == "20"
    assert cmd[cmd.index("-pix_fmt") + 1] == "yuv420p"
    assert cmd[cmd.index("-c:a") + 1] == "copy"


def test_ffmpeg_timeout_scales_with_duration(monkeypatch):
    seen = _capture_cmd(monkeypatch)
    stamp_watermark_on_video("in.mp4", WatermarkConfig(), "out.mp4")
    # 120 s clip → max(300, 120*4 + 120) = 600
    assert seen["timeout"] == 600.0


def test_bad_preset_rejected_at_config_time():
    with pytest.raises(ValueError, match="x264 preset"):
        WatermarkConfig(stamp_video_preset="fastest")


def test_zero_max_concurrent_video_encodes_rejected_at_config_time():
    """0 would make every `async with semaphore:` block forever (Pass 14) —
    reject it at config time instead of hanging the pipeline silently."""
    with pytest.raises(ValueError, match="max_concurrent_video_encodes"):
        WatermarkConfig(max_concurrent_video_encodes=0)


def test_remove_watermark_timeout_scales_with_duration(monkeypatch):
    """`remove_watermark_from_video`'s delogo re-encode is not cheaper than the
    stamp step (no `-c:v copy`), so it must use the same duration-scaled budget
    instead of a flat 300s that a long clip's real ffmpeg run can outlast (see
    deploy/README.md's measured 6-13 min stamp time on the production host)."""
    seen = _capture_cmd(monkeypatch)
    monkeypatch.setattr(_Cap, "set", lambda self, prop, value: None, raising=False)

    class _Frame:
        shape = (1080, 1920)  # fh, fw

    monkeypatch.setattr(_Cap, "read", lambda self: (True, _Frame()), raising=False)
    monkeypatch.setattr(processor, "_detect_watermark", lambda frame, config: (10, 10, 50, 20))

    assert remove_watermark_from_video("in.mp4", WatermarkConfig(), "out.mp4") is True
    # 120 s clip (3600 frames / 30 fps) → max(300, 120*4 + 120) = 600
    assert seen["timeout"] == 600.0


# ── max_concurrent_video_encodes (Pass 13) ──────────────────────────────────
# On a 1 vCPU host, several concurrent ffmpeg encodes don't run faster — they
# only multiply peak RSS inside the same systemd MemoryMax cgroup. The
# semaphore in watermarkfilter.py must actually bound concurrency, not just
# happen to look serial for an unrelated reason.

class _EncodeClient:
    async def download_media(self, message, file):
        return b"raw"

    async def upload_file(self, data, file_name=None):
        return "HANDLE"


def _encode_video_message(doc_id):
    media = types.MessageMediaDocument(
        document=types.Document(
            id=doc_id, access_hash=0, file_reference=b"", date=None,
            mime_type="video/mp4", size=1024, dc_id=1,
            attributes=[types.DocumentAttributeVideo(duration=1, w=2, h=2)],
        )
    )
    msg = make_message(media=media, channel_id=1000)
    msg._client = _EncodeClient()
    return msg


def _tracking_stamp(monkeypatch, state):
    async def _stamp(src, config, out, remove=False):
        state["in_flight"] += 1
        state["max_seen"] = max(state["max_seen"], state["in_flight"])
        await asyncio.sleep(0.01)
        state["in_flight"] -= 1
        return True

    monkeypatch.setattr(wf, "async_stamp_watermark_on_video", _stamp)


def test_concurrent_video_encodes_are_serialized(monkeypatch):
    monkeypatch.setattr(wf, "_video_encode_semaphore", None)
    monkeypatch.setattr(wf, "_video_encode_semaphore_limit", None)
    state = {"in_flight": 0, "max_seen": 0}
    _tracking_stamp(monkeypatch, state)

    f = wf.WatermarkRemovalFilter(
        remove_watermark=False, max_concurrent_video_encodes=1
    )
    msg1, msg2 = _encode_video_message(1), _encode_video_message(2)

    async def both():
        await asyncio.gather(
            f._process_video(msg1, f._config, msg1.media.document),
            f._process_video(msg2, f._config, msg2.media.document),
        )

    run(both())
    assert state["max_seen"] == 1


def test_max_concurrent_video_encodes_raises_the_cap(monkeypatch):
    monkeypatch.setattr(wf, "_video_encode_semaphore", None)
    monkeypatch.setattr(wf, "_video_encode_semaphore_limit", None)
    state = {"in_flight": 0, "max_seen": 0}
    _tracking_stamp(monkeypatch, state)

    f = wf.WatermarkRemovalFilter(
        remove_watermark=False, max_concurrent_video_encodes=2
    )
    msg1, msg2 = _encode_video_message(1), _encode_video_message(2)

    async def both():
        await asyncio.gather(
            f._process_video(msg1, f._config, msg1.media.document),
            f._process_video(msg2, f._config, msg2.media.document),
        )

    run(both())
    assert state["max_seen"] == 2


def test_mismatched_limit_logs_a_warning_instead_of_silently_ignoring_it(
    monkeypatch, caplog
):
    """The cap is process-wide, not per-direction (Pass 14): whichever config
    is seen first wins silently unless a later, differently-configured call
    is at least logged so an operator can notice."""
    monkeypatch.setattr(wf, "_video_encode_semaphore", None)
    monkeypatch.setattr(wf, "_video_encode_semaphore_limit", None)

    with caplog.at_level("WARNING", logger="telemirror.messagefilters.watermarkfilter"):
        first = wf._get_video_encode_semaphore(1)
        second = wf._get_video_encode_semaphore(3)

    assert first is second  # still the same, process-wide semaphore
    assert any("ignored" in r.message for r in caplog.records)


# ── odd frame dimensions (Pass 21) ──────────────────────────────────────────
# libx264 with yuv420p refuses an odd width/height ("width not divisible by
# 2"), so such a video used to be mirrored without the stamp. Real ffmpeg here:
# the failure lives in the encoder, which the command-capturing stubs above
# can't see.

_needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)


def _odd_clip(tmp_path) -> str:
    path = str(tmp_path / "odd.mp4")
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi",
         "-i", "testsrc=size=853x481:rate=10", "-t", "1",
         "-c:v", "libx264", "-pix_fmt", "yuv444p", path],
        check=True,
    )
    return path


def _dims(path: str) -> str:
    return subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


@_needs_ffmpeg
def test_stamp_handles_odd_frame_dimensions(tmp_path):
    out = str(tmp_path / "out.mp4")
    config = WatermarkConfig(remove_watermark=False)

    assert stamp_watermark_on_video(_odd_clip(tmp_path), config, out) is True
    assert _dims(out) == "852,480"


@_needs_ffmpeg
def test_delogo_handles_odd_frame_dimensions(tmp_path, monkeypatch):
    monkeypatch.setattr(
        processor, "_detect_watermark", lambda frame, config: (10, 10, 50, 20)
    )
    out = str(tmp_path / "out.mp4")

    assert remove_watermark_from_video(_odd_clip(tmp_path), WatermarkConfig(), out) is True
    assert _dims(out) == "852,480"


# ── moov before mdat (Pass 24) ──────────────────────────────────────────────
# The upload keeps the source's DocumentAttributeVideo, supports_streaming
# included; an MP4 is only streamable with its index (moov) ahead of the media
# data (mdat), and ffmpeg writes it at the end unless told otherwise.

def _moov_before_mdat(path: str) -> bool:
    data = Path(path).read_bytes()
    return 0 <= data.find(b"moov") < data.find(b"mdat")


@_needs_ffmpeg
def test_stamp_output_is_faststart(tmp_path):
    out = str(tmp_path / "out.mp4")
    config = WatermarkConfig(remove_watermark=False)

    assert stamp_watermark_on_video(_odd_clip(tmp_path), config, out) is True
    assert _moov_before_mdat(out)


@_needs_ffmpeg
def test_delogo_output_is_faststart(tmp_path, monkeypatch):
    monkeypatch.setattr(
        processor, "_detect_watermark", lambda frame, config: (10, 10, 50, 20)
    )
    out = str(tmp_path / "out.mp4")

    assert remove_watermark_from_video(_odd_clip(tmp_path), WatermarkConfig(), out) is True
    assert _moov_before_mdat(out)


# ── a cancelled or stuck encode (pass 27) ───────────────────────────────────


def test_a_cancelled_encode_kills_ffmpeg_before_returning(monkeypatch):
    """Cancelling the coroutine used to leave ffmpeg running in its thread
    (the core busy for minutes, writing into files about to be deleted)."""
    import threading
    import time

    monkeypatch.setattr(processor, "_FFMPEG_POLL_SEC", 0.02)
    started, done = threading.Event(), {}

    def job(*, cancel):
        started.set()
        t0 = time.monotonic()
        done["code"] = processor._run_ffmpeg(["sleep", "30"], 60, cancel)[0]
        done["took"] = time.monotonic() - t0

    async def scenario():
        task = asyncio.create_task(processor._ffmpeg_job(job))
        while not started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    assert done["code"] == -9 and done["took"] < 5  # killed, and awaited before the cancel propagated


def test_a_stuck_encode_times_out(monkeypatch):
    monkeypatch.setattr(processor, "_FFMPEG_POLL_SEC", 0.02)
    with pytest.raises(subprocess.TimeoutExpired):
        processor._run_ffmpeg(["sleep", "30"], 0.1)


def test_photos_are_processed_one_at_a_time(monkeypatch):
    import threading
    import time

    active, peak, lock = [0], [0], threading.Lock()

    def slow(image_bytes, config):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return None

    monkeypatch.setattr(processor, "remove_watermark_from_image", slow)
    monkeypatch.setattr(processor, "_photo_jobs", asyncio.Semaphore(1))

    async def scenario():
        await asyncio.gather(*(processor.async_remove_watermark_from_image(b"", WatermarkConfig()) for _ in range(4)))

    run(scenario())
    assert peak[0] == 1


def test_a_watermark_box_at_the_frame_edge_skips_ffmpeg(monkeypatch):
    """Right at the edge the clamped box is empty: no ffmpeg run (it would only
    fail), the video is left as is."""
    seen = _capture_cmd(monkeypatch)
    monkeypatch.setattr(_Cap, "set", lambda self, prop, value: None, raising=False)

    class _Frame:
        shape = (1080, 1920)  # fh, fw

    monkeypatch.setattr(_Cap, "read", lambda self: (True, _Frame()), raising=False)
    monkeypatch.setattr(processor, "_detect_watermark", lambda frame, config: (1919, 10, 5, 20))
    # no dilation: x stays 1919 — nothing of the box fits before the frame's last column
    assert remove_watermark_from_video("in.mp4", WatermarkConfig(inpaint_dilate_px=0), "out.mp4") is False
    assert "cmd" not in seen


# ── removal inside the stamp's encode ───────────────────────────────────────


def _record_runs(monkeypatch, codes):
    runs = []

    def _fake_run(cmd, timeout, cancel=None):
        runs.append(cmd[cmd.index("-filter_complex") + 1])
        return codes[len(runs) - 1], b""

    monkeypatch.setattr(processor.cv2, "VideoCapture", _Cap)
    monkeypatch.setattr(processor, "_run_ffmpeg", _fake_run)
    monkeypatch.setattr(processor, "_delogo_filter", lambda path, config: ("delogo=x=1:y=1:w=9:h=9", 120.0))
    return runs


def test_remove_and_stamp_is_one_encode(monkeypatch):
    runs = _record_runs(monkeypatch, [0])
    assert stamp_watermark_on_video("in.mp4", WatermarkConfig(), "out.mp4", remove=True) is True
    assert len(runs) == 1
    assert runs[0].startswith("[0:v]delogo=x=1:y=1:w=9:h=9[v];") and "[v][wm]overlay=" in runs[0]


def test_a_failed_combined_encode_still_stamps(monkeypatch):
    runs = _record_runs(monkeypatch, [1, 0])
    assert stamp_watermark_on_video("in.mp4", WatermarkConfig(), "out.mp4", remove=True) is True
    assert len(runs) == 2 and "delogo" not in runs[1] and "[0:v][wm]overlay=" in runs[1]


def test_stamp_alone_skips_detection(monkeypatch):
    runs = _record_runs(monkeypatch, [0])
    monkeypatch.setattr(processor, "_delogo_filter", lambda *a: pytest.fail("detection ran"))
    assert stamp_watermark_on_video("in.mp4", WatermarkConfig(), "out.mp4") is True
    assert len(runs) == 1


def test_remove_and_stamp_photo_stamps_the_inpainted_image(monkeypatch, tmp_path):
    import io

    from PIL import Image

    stamp = tmp_path / "wm.png"
    Image.new("RGBA", (10, 10), (255, 255, 255, 255)).save(stamp)
    monkeypatch.setattr(processor, "_inpaint", lambda data, config: Image.new("RGB", (100, 80), (0, 255, 0)))
    out = processor.stamp_watermark_on_image(b"not an image", WatermarkConfig(stamp_watermark_path=str(stamp)),
                                              remove=True)
    assert Image.open(io.BytesIO(out)).size == (100, 80)  # the inpainted image, never the raw bytes


def test_inpaint_keeps_the_photos_size(monkeypatch):
    """Regression: SimpleLama pads to a multiple of 8 and gives the padded image
    back — a mirrored strip at the edges, another aspect ratio."""
    import cv2
    import numpy as np
    from PIL import Image

    _ok, png = cv2.imencode(".png", np.zeros((853, 1277, 3), np.uint8))
    monkeypatch.setattr(processor, "_detect_watermark", lambda image, config: (10, 10, 20, 20))
    monkeypatch.setattr(processor, "_get_lama", lambda: lambda image, mask: Image.new("RGB", (1280, 856)))
    assert processor._inpaint(png.tobytes(), WatermarkConfig()).size == (1277, 853)


def _delogo_found(monkeypatch, codes):
    """A watermark found; each encode returns the next of ``codes``."""
    calls = []

    def _fake_run(cmd, timeout, cancel=None):
        calls.append(cmd)
        return codes[len(calls) - 1], b"err"

    monkeypatch.setattr(processor.cv2, "VideoCapture", _Cap)
    monkeypatch.setattr(processor, "_run_ffmpeg", _fake_run)
    monkeypatch.setattr(processor, "_delogo_filter", lambda path, config: ("delogo=x=1:y=1:w=9:h=9", 120.0))
    return calls


def test_an_encode_killed_from_outside_still_gets_the_stamp_alone_retry(monkeypatch):
    """Regression: an OOM-killed ffmpeg (-9, as from SIGKILL) was taken for a
    cancellation — no stamp-only retry, nothing logged."""
    calls = _delogo_found(monkeypatch, [-9, 0])
    assert stamp_watermark_on_video("in.mp4", WatermarkConfig(), "out.mp4", remove=True) is True
    assert len(calls) == 2 and "delogo" not in " ".join(calls[1])


def test_a_cancelled_encode_isnt_retried(monkeypatch):
    import threading

    calls = _delogo_found(monkeypatch, [-9, 0])
    cancel = threading.Event()
    cancel.set()
    assert stamp_watermark_on_video("in.mp4", WatermarkConfig(), "out.mp4", cancel, remove=True) is False
    assert len(calls) == 1


def test_a_failed_stamp_still_removes_the_donors_watermark(monkeypatch):
    """Regression: with remove + stamp on, a stamp that failed sent the video
    with the donor's watermark — removal ran only inside the stamp's encode."""
    removed = []

    async def _stamp(src, config, out, remove=False):
        return False

    async def _remove(src, config, out):
        removed.append(src)
        return True

    monkeypatch.setattr(wf, "async_stamp_watermark_on_video", _stamp)
    monkeypatch.setattr(wf, "async_remove_watermark_from_video", _remove)
    f = wf.WatermarkRemovalFilter(remove_watermark=True)
    msg = _encode_video_message(3)
    media = run(f._process_video(msg, f._config, msg.media.document))
    assert removed and media.file == "HANDLE"


def test_video_info_reads_the_files_own_size_and_length(tmp_path):
    path = tmp_path / "v.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=10:duration=2", str(path)],
        check=True,
    )
    assert run(processor.async_video_info(str(path))) == (64, 48, pytest.approx(2, abs=0.2))


def test_video_info_of_an_unreadable_file_is_none(tmp_path):
    path = tmp_path / "v.mp4"
    path.write_bytes(b"not a video")
    assert run(processor.async_video_info(str(path))) is None
