import asyncio
import functools
import io
import json
import logging
import math
import os
import random
import subprocess
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import cv2
import numpy as np
from PIL import Image

_DEFAULT_TEMPLATE = str(Path(__file__).parent / "reference_watermark.png")
_DEFAULT_STAMP = str(Path(__file__).parent / "my_watermark.png")

_X264_PRESETS = frozenset((
    "ultrafast", "superfast", "veryfast", "faster", "fast",
    "medium", "slow", "slower", "veryslow", "placebo",
))

logger = logging.getLogger(__name__)

# libx264 (yuv420p) rejects an odd frame width/height; cropping the stray
# edge pixel keeps every re-encode valid without resampling (a no-op on an
# even frame).
_EVEN_CROP = "crop=trunc(iw/2)*2:trunc(ih/2)*2"

# The upload keeps the source's `supports_streaming` attribute, and an MP4 only
# streams with its index (moov) ahead of the media data; ffmpeg writes it last
# by default. Costs a second pass over the output: +0.8 s on average for a
# 300 MB file on the 1-vCPU host (5 runs, +0.1…1.2 s).
_FASTSTART = ("-movflags", "+faststart")

_template_cache: dict[str, Optional[np.ndarray]] = {}
_stamp_cache: dict[str, "Image.Image"] = {}
_lama: Optional[object] = None
_lama_lock = threading.Lock()
# Photos are processed one at a time process-wide: LaMa holds its model and
# the host has one core — a burst of photos must queue, not pile up threads.
_photo_jobs = asyncio.Semaphore(1)
_FFMPEG_POLL_SEC = 0.5


def _run_ffmpeg(cmd: list, timeout: float, cancel: Optional[threading.Event] = None) -> tuple[int, bytes]:
    """Run ffmpeg to completion: (return code, stderr). Killed past ``timeout``
    (``subprocess.TimeoutExpired``, as before) or once ``cancel`` is set — the
    coroutine waiting for it was cancelled: no orphan encode keeps the core busy
    and writes into files that are about to be deleted."""
    deadline = time.monotonic() + timeout
    # `with`: closes the stderr pipe and waits for the process, however it ends
    with subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as proc:
        try:
            while True:
                try:
                    _, err = proc.communicate(timeout=_FFMPEG_POLL_SEC)
                    return proc.returncode, err
                except subprocess.TimeoutExpired:
                    if cancel is not None and cancel.is_set():
                        return -9, b"cancelled"
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(cmd, timeout) from None
        finally:
            if proc.poll() is None:
                proc.kill()


async def _ffmpeg_job(function, *args):
    """``function(*args, cancel=…)`` in a thread; a cancellation stops its
    ffmpeg and waits for it to exit before propagating."""
    cancel = threading.Event()
    future = asyncio.get_running_loop().run_in_executor(None, functools.partial(function, *args, cancel=cancel))
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        cancel.set()
        with suppress(Exception):
            await future
        raise


def _load_stamp(path: str) -> "Image.Image":
    """Decoded RGBA stamp image, cached by path (callers only .resize()/read it)."""
    if path not in _stamp_cache:
        _stamp_cache[path] = Image.open(path).convert("RGBA")
    return _stamp_cache[path]


@dataclass(frozen=True)
class WatermarkConfig:
    template_path: str = _DEFAULT_TEMPLATE
    match_threshold: float = 0.31
    scale_min: float = 0.2
    scale_max: float = 1.0
    scale_steps: int = 80
    inpaint_dilate_px: int = 6
    remove_watermark: bool = True
    stamp_watermark: bool = True
    stamp_watermark_path: str = _DEFAULT_STAMP
    stamp_opacity: float = 0.55
    stamp_scale: float = 0.35
    # Videos longer than this are forwarded as-is (no re-encode, no stamp).
    # 0 disables the limit. libx264 params for the ones that are stamped:
    stamp_video_max_duration_s: float = 300.0
    stamp_video_preset: str = "veryfast"
    stamp_video_crf: int = 18
    # A video whose predicted re-encode (estimate_stamp_encode_s) exceeds this
    # wall-clock budget is forwarded as-is too. 0 disables the check.
    stamp_video_max_encode_s: float = 180.0
    # x264 encode throughput (preset above) relative to realtime at 1080p on the
    # target host. Measured on a 1 vCPU EPYC box, veryfast/crf18 → ~0.73.
    stamp_video_encode_realtime_ratio: float = 0.73
    # How many videos may be re-encoded (ffmpeg) at once, process-wide. On a
    # 1 vCPU host concurrent encodes don't run faster, they only multiply
    # peak RSS — a burst of videos could otherwise push the whole process
    # over the systemd MemoryMax cgroup limit.
    max_concurrent_video_encodes: int = 1

    def __post_init__(self) -> None:
        # YAML values arrive as strings; coerce so they never reach an ffmpeg
        # filtergraph or a numpy call verbatim.
        for field in ("match_threshold", "scale_min", "scale_max",
                      "stamp_opacity", "stamp_scale", "stamp_video_max_duration_s",
                      "stamp_video_max_encode_s", "stamp_video_encode_realtime_ratio"):
            object.__setattr__(self, field, float(getattr(self, field)))
        for field in ("scale_steps", "inpaint_dilate_px", "stamp_video_crf",
                      "max_concurrent_video_encodes"):
            object.__setattr__(self, field, int(getattr(self, field)))
        for field in ("remove_watermark", "stamp_watermark"):
            value = getattr(self, field)
            if isinstance(value, str):
                object.__setattr__(
                    self, field,
                    value.strip().lower() not in ("", "0", "false", "no"),
                )
        # 0 would make every `async with semaphore:` block forever (nothing
        # would ever hold a permit to release) — a silent, permanent hang of
        # the whole watermark pipeline instead of a crash systemd could see.
        if self.max_concurrent_video_encodes < 1:
            raise ValueError(
                f"max_concurrent_video_encodes={self.max_concurrent_video_encodes} "
                f"must be >= 1"
            )
        # A typo'd preset would otherwise fail every single video at ffmpeg time.
        if self.stamp_video_preset not in _X264_PRESETS:
            raise ValueError(
                f"stamp_video_preset={self.stamp_video_preset!r} is not an x264 "
                f"preset ({', '.join(sorted(_X264_PRESETS))})"
            )


def _gradient_magnitude(gray: np.ndarray) -> np.ndarray:
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    enhanced = clahe.apply(gray)
    sx = cv2.Sobel(enhanced, cv2.CV_32F, 1, 0, ksize=3)
    sy = cv2.Sobel(enhanced, cv2.CV_32F, 0, 1, ksize=3)
    mag = np.sqrt(sx ** 2 + sy ** 2)
    return cv2.normalize(mag, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)  # type: ignore[call-overload]  # cv2 stubs don't cover dst=None


def _load_template(path: str) -> Optional[np.ndarray]:
    """The template's gradient features (what detection matches against)."""
    if path not in _template_cache:
        raw = cv2.imread(path, cv2.IMREAD_UNCHANGED)
        if raw is None:
            if path == _DEFAULT_TEMPLATE:
                # No bundled reference watermark: treat detection as a no-op so
                # stamping still runs. An explicit template_path that's missing
                # is a config typo and still raises.
                logger.warning(
                    "Default watermark template %s is missing — detection/removal "
                    "disabled (stamping unaffected). Set a per-channel template_path "
                    "or remove_watermark: false to silence this.",
                    path,
                )
                _template_cache[path] = None
                return None
            raise FileNotFoundError(f"Watermark template not found: {path}")
        bgr = raw[:, :, :3] if raw.ndim == 3 and raw.shape[2] == 4 else raw  # alpha dropped
        _template_cache[path] = _gradient_magnitude(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))
    return _template_cache[path]


def _run_detection(
    image_bgr: np.ndarray,
    config: WatermarkConfig,
) -> tuple[float, float, Optional[tuple[int, int, int, int]]]:
    """Returns (score, scale, bbox) where bbox is None if score < match_threshold."""
    tmpl_feat = _load_template(config.template_path)
    if tmpl_feat is None:
        return 0.0, 0.0, None
    img_gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    img_feat = _gradient_magnitude(img_gray)
    img_h, img_w = img_feat.shape
    tmpl_h, tmpl_w = tmpl_feat.shape

    min_scale_30pct = 0.30 * img_w / tmpl_w
    effective_min = max(config.scale_min, min_scale_30pct)
    scales = np.logspace(
        math.log10(effective_min),
        math.log10(config.scale_max),
        config.scale_steps,
    )

    best_val = -1.0
    best_scale = 0.0
    best_x = best_y = best_w = best_h = 0

    for s in scales:
        new_w = int(tmpl_w * s)
        new_h = int(tmpl_h * s)
        if new_w < 1 or new_h < 1 or new_w > img_w or new_h > img_h:
            continue
        resized = cv2.resize(tmpl_feat, (new_w, new_h))
        result = cv2.matchTemplate(img_feat, resized, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)
        if max_val > best_val:
            best_val = max_val
            best_scale = s
            best_x, best_y = max_loc
            best_w, best_h = new_w, new_h

    bbox = (best_x, best_y, best_w, best_h) if best_val >= config.match_threshold else None
    return best_val, best_scale, bbox


def _detect_watermark(
    image_bgr: np.ndarray,
    config: WatermarkConfig,
) -> Optional[tuple[int, int, int, int]]:
    _, _, bbox = _run_detection(image_bgr, config)
    return bbox


def _get_lama():
    global _lama
    if _lama is None:
        with _lama_lock:
            if _lama is None:
                from simple_lama_inpainting import SimpleLama
                os.environ.setdefault("LAMA_DEVICE", "cpu")
                _lama = SimpleLama()
    return _lama


def _inpaint(image_bytes: bytes, config: WatermarkConfig) -> Optional["Image.Image"]:
    """The photo (RGB) with the detected watermark inpainted; None when there's
    none, or it can't be removed."""
    arr = np.frombuffer(image_bytes, np.uint8)
    image = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if image is None:
        return None

    bbox = _detect_watermark(image, config)
    if bbox is None:
        return None

    x, y, w, h = bbox
    mask = np.zeros(image.shape[:2], dtype=np.uint8)
    mask[y : y + h, x : x + w] = 255

    d = config.inpaint_dilate_px
    if d > 0:
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (d * 2 + 1, d * 2 + 1))
        mask = cv2.dilate(mask, kernel)

    image_pil = Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
    mask_pil = Image.fromarray(mask)

    try:
        # SimpleLama pads its input to a multiple of 8 (mirrored edges) and gives
        # the padded result back: cut to the photo's own size.
        return _get_lama()(image_pil, mask_pil).crop((0, 0, image_pil.width, image_pil.height))
    except ModuleNotFoundError:
        logger.warning("LaMa unavailable (torch not installed) — skipping inpainting")
        return None


def remove_watermark_from_image(
    image_bytes: bytes,
    config: WatermarkConfig,
) -> Optional[bytes]:
    result_pil = _inpaint(image_bytes, config)
    if result_pil is None:
        return None
    result_bgr = cv2.cvtColor(np.array(result_pil), cv2.COLOR_RGB2BGR)
    ok, buf = cv2.imencode(".jpg", result_bgr, [cv2.IMWRITE_JPEG_QUALITY, 92])
    if not ok:
        return None
    return buf.tobytes()


def _delogo_filter(video_path: str, config: WatermarkConfig) -> tuple[Optional[str], float]:
    """(``delogo=…`` over the watermark detected on a sample frame 10% in — None
    when there's none, or it's at the very edge; the clip's duration)."""
    cap = cv2.VideoCapture(video_path)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
    if total > 0:
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(total * 0.1))
    ok, frame = cap.read()
    cap.release()

    duration = total / fps if fps > 0 else 0.0
    if not ok or frame is None:
        logger.warning("Could not read sample frame from video: %s", video_path)
        return None, duration

    bbox = _detect_watermark(frame, config)
    if bbox is None:
        return None, duration

    fh, fw = frame.shape[:2]
    d = config.inpaint_dilate_px
    x, y, w, h = bbox
    x = max(1, x - d)
    y = max(1, y - d)
    w = min(fw - x - 1, w + 2 * d)
    h = min(fh - y - 1, h + 2 * d)
    if w <= 0 or h <= 0:  # a detection at the very edge: delogo needs a box inside the frame
        logger.info("watermark box %s is outside the %dx%d frame — left as is", bbox, fw, fh)
        return None, duration
    return f"delogo=x={x}:y={y}:w={w}:h={h}", duration


def remove_watermark_from_video(
    video_path: str,
    config: WatermarkConfig,
    output_path: str,
    cancel: Optional[threading.Event] = None,
) -> bool:
    delogo, duration = _delogo_filter(video_path, config)
    if delogo is None:
        return False
    cmd = [
        "ffmpeg", "-y", "-i", video_path, "-vf", f"{delogo},{_EVEN_CROP}", "-c:a", "copy",
        *_FASTSTART, output_path,
    ]
    code, err = _run_ffmpeg(cmd, _ffmpeg_timeout(duration), cancel)
    if code != 0:
        logger.error("ffmpeg delogo failed (code %d): %s", code, err.decode(errors="replace"))
        return False
    return True


async def async_remove_watermark_from_image(
    image_bytes: bytes,
    config: WatermarkConfig,
) -> Optional[bytes]:
    async with _photo_jobs:
        return await asyncio.get_running_loop().run_in_executor(None, remove_watermark_from_image, image_bytes, config)


async def async_remove_watermark_from_video(
    video_path: str,
    config: WatermarkConfig,
    output_path: str,
) -> bool:
    return await _ffmpeg_job(remove_watermark_from_video, video_path, config, output_path)


def stamp_watermark_on_image(
    image_bytes: bytes,
    config: WatermarkConfig,
    remove: bool = False,
) -> bytes:
    """Our stamp on the photo; ``remove``: the detected watermark inpainted
    first — one decode and one JPEG encode for both steps."""
    cleaned = _inpaint(image_bytes, config) if remove else None
    img = (cleaned if cleaned is not None else Image.open(io.BytesIO(image_bytes))).convert("RGBA")
    wm = _load_stamp(config.stamp_watermark_path)

    img_w, img_h = img.size
    wm_w = int(img_w * config.stamp_scale)
    wm_h = int(wm.height * wm_w / wm.width)
    wm = wm.resize((wm_w, wm_h), Image.Resampling.LANCZOS)

    a = wm.getchannel("A").point(lambda v: int(v * config.stamp_opacity))
    wm.putalpha(a)

    x = random.randint(10, max(10, img_w - wm_w - 10))
    y = random.randint(10, max(10, img_h - wm_h - 10))
    img.paste(wm, (x, y), wm)

    out = io.BytesIO()
    img.convert("RGB").save(out, format="JPEG", quality=92)
    return out.getvalue()


def estimate_stamp_encode_s(w: int, h: int, duration_s: float, ratio: float) -> float:
    """Rough wall-clock estimate for the libx264 re-encode in
    ``stamp_watermark_on_video``, scaled from a measured 1080p baseline (``ratio``
    = encoder throughput ÷ realtime at 1080p on the target host). Frame rate is
    assumed ~30fps — ``DocumentAttributeVideo`` carries none — so a 60fps clip is
    under-estimated ~2×."""
    if ratio <= 0 or w <= 0 or h <= 0 or duration_s <= 0:
        return 0.0
    return (w * h) / (1920 * 1080) * duration_s / ratio


def _video_info(path: str) -> Optional[tuple[int, int, float]]:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height:format=duration", "-of", "json", path],
            capture_output=True, check=True, timeout=60,
        ).stdout
        info = json.loads(out)
        return info["streams"][0]["width"], info["streams"][0]["height"], float(info["format"]["duration"])
    except (OSError, subprocess.SubprocessError, ValueError, LookupError) as e:
        logger.warning("Could not read the video's size and length: %s (%s)", path, e)
        return None


async def async_video_info(path: str) -> Optional[tuple[int, int, float]]:
    """The file's own (width, height, seconds): the post's may be 1x1 and 0.
    None: the file doesn't tell."""
    return await asyncio.to_thread(_video_info, path)


def _ffmpeg_timeout(duration_s: float) -> float:
    """Time budget for a full re-encode: proportional to the clip length, with
    slack. 300s floor; 3h ceiling to cap a stuck ffmpeg."""
    return float(min(10800.0, max(300.0, duration_s * 4 + 120)))


def stamp_watermark_on_video(
    video_path: str,
    config: WatermarkConfig,
    output_path: str,
    cancel: Optional[threading.Event] = None,
    remove: bool = False,
) -> bool:
    """Our stamp on the video (libx264 at the configured preset/crf);
    ``remove``: the detected watermark delogo'd in the same encode — one pass,
    not two. If that encode fails, the video is stamped without delogo, as
    when removal itself fails."""
    cap = cv2.VideoCapture(video_path)
    fw = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    fh = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
    frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0
    cap.release()

    if fw == 0 or fh == 0:
        logger.warning("Could not read video dimensions: %s", video_path)
        return False

    duration = frames / fps if fps > 0 else 0.0

    wm_orig = _load_stamp(config.stamp_watermark_path)
    wm_w = int(fw * config.stamp_scale)
    wm_h = int(wm_orig.height * wm_w / wm_orig.width)

    x = random.randint(10, max(10, fw - wm_w - 10))
    y = random.randint(10, max(10, fh - wm_h - 10))

    delogo = _delogo_filter(video_path, config)[0] if remove else None
    # delogo'd then stamped in one encode; on failure, stamped alone
    for delogo_step in ([f"[0:v]{delogo}[v];", ""] if delogo else [""]):
        filter_complex = (
            f"{delogo_step}[1:v]scale={wm_w}:{wm_h},format=rgba,"
            f"colorchannelmixer=aa={config.stamp_opacity}[wm];"
            f"{'[v]' if delogo_step else '[0:v]'}[wm]overlay={x}:{y},{_EVEN_CROP}"
        )
        cmd = [
            "ffmpeg", "-y",
            "-i", video_path,
            "-i", config.stamp_watermark_path,
            "-filter_complex", filter_complex,
            "-c:v", "libx264",
            "-preset", config.stamp_video_preset,
            "-crf", str(config.stamp_video_crf),
            "-pix_fmt", "yuv420p",
            "-c:a", "copy",
            *_FASTSTART,
            output_path,
        ]
        code, err = _run_ffmpeg(cmd, _ffmpeg_timeout(duration), cancel)
        if code == 0:
            return True
        if cancel is not None and cancel.is_set():  # cancelled: no second encode
            return False
        logger.error("ffmpeg overlay failed (code %d): %s", code, err.decode(errors="replace"))
    return False


async def async_stamp_watermark_on_image(
    image_bytes: bytes,
    config: WatermarkConfig,
    remove: bool = False,
) -> bytes:
    async with _photo_jobs:
        return await asyncio.get_running_loop().run_in_executor(
            None, stamp_watermark_on_image, image_bytes, config, remove
        )


async def async_stamp_watermark_on_video(
    video_path: str,
    config: WatermarkConfig,
    output_path: str,
    remove: bool = False,
) -> bool:
    return await _ffmpeg_job(
        functools.partial(stamp_watermark_on_video, remove=remove), video_path, config, output_path
    )
