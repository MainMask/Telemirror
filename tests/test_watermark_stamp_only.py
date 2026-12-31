"""WatermarkRemovalFilter global toggles: remove_watermark (detection/inpainting)
and stamp_watermark (own watermark) can each be turned off; an optional `channels`
list narrows which sources are processed."""

from datetime import datetime, timezone

import pytest
from telethon import events
from telethon.tl import types

import telemirror.messagefilters.watermarkfilter as wf
from telemirror.messagefilters import DocumentFilenameFilter, MediaDownloadError
from tests.conftest import make_message, run

CHAT_ID = -1000000001000  # == chat_id of make_message(channel_id=1000)


class _Client:
    def __init__(self):
        self.uploaded = None
        self.downloaded = 0

    async def download_media(self, message, file):
        self.downloaded += 1
        return b"rawphoto"

    async def upload_file(self, data, file_name=None):
        self.uploaded = data
        return "HANDLE"


def _photo_message(client):
    media = types.MessageMediaPhoto(
        photo=types.Photo(
            id=99, access_hash=1, file_reference=b"x",
            date=datetime.now(timezone.utc), sizes=[], dc_id=1,
        )
    )
    msg = make_message(media=media, channel_id=1000)
    msg._client = client
    return msg


def _video_message(client):
    media = types.MessageMediaDocument(
        document=types.Document(
            id=77, access_hash=0, file_reference=b"", date=None,
            mime_type="video/mp4", size=1024, dc_id=1,
            attributes=[types.DocumentAttributeVideo(duration=1, w=2, h=2)],
        )
    )
    msg = make_message(media=media, channel_id=1000)
    msg._client = client
    return msg


def _spies(monkeypatch, remove_result=None):
    calls = {"remove": 0, "stamp": 0}

    async def _remove(*a, **k):
        calls["remove"] += 1
        return remove_result

    async def _stamp(data, config, remove=False):
        calls["remove"] += remove  # removal runs inside the stamp step
        calls["stamp"] += 1
        return b"stamped"

    monkeypatch.setattr(wf, "async_remove_watermark_from_image", _remove)
    monkeypatch.setattr(wf, "async_stamp_watermark_on_image", _stamp)
    return calls


def _video_spies(monkeypatch, removed=False):
    calls = {"remove": 0, "stamp": 0}

    async def _remove(src, config, out):
        calls["remove"] += 1
        return removed

    async def _stamp(src, config, out, remove=False):
        calls["remove"] += remove  # delogo runs inside the stamp's encode
        calls["stamp"] += 1
        return True

    monkeypatch.setattr(wf, "async_remove_watermark_from_video", _remove)
    monkeypatch.setattr(wf, "async_stamp_watermark_on_video", _stamp)
    return calls


def _run(flags, message, **kw):
    f = wf.WatermarkRemovalFilter(**flags, **kw)
    return run(f._process_message(message, events.NewMessage.Event))


# ── remove_watermark toggle ──────────────────────────────────────────────────

def test_stamp_only_skips_detection(monkeypatch):
    calls = _spies(monkeypatch)
    client = _Client()
    _, res = _run({"remove_watermark": False}, _photo_message(client))
    assert calls == {"remove": 0, "stamp": 1}
    assert client.uploaded == b"stamped"
    assert res.media == "HANDLE"


def test_default_runs_detection(monkeypatch):
    calls = _spies(monkeypatch)
    _run({}, _photo_message(_Client()))
    assert calls == {"remove": 1, "stamp": 1}


def test_video_stamp_only_skips_detection(monkeypatch):
    calls = _video_spies(monkeypatch)
    _, res = _run({"remove_watermark": False}, _video_message(_Client()))
    assert calls == {"remove": 0, "stamp": 1}
    assert isinstance(res.media, types.InputMediaUploadedDocument)
    assert res.media.file == "HANDLE"


def test_video_default_runs_detection(monkeypatch):
    calls = _video_spies(monkeypatch)
    _run({}, _video_message(_Client()))
    assert calls == {"remove": 1, "stamp": 1}


def test_gif_keeps_animated_attribute_after_stamping(monkeypatch):
    """Telegram "GIFs" are soundless .mp4 documents carrying both
    DocumentAttributeVideo and DocumentAttributeAnimated. A bare re-upload
    handle has no metadata of its own, and Telethon's own attribute
    inference never adds DocumentAttributeAnimated — so without explicitly
    re-declaring it, a mirrored GIF would be re-sent as a plain video."""
    calls = _video_spies(monkeypatch)
    msg = _video_message(_Client())
    msg.media.document.attributes = [
        types.DocumentAttributeVideo(duration=3, w=480, h=270),
        types.DocumentAttributeAnimated(),
    ]
    _, res = _run({}, msg)
    assert calls == {"remove": 1, "stamp": 1}
    assert isinstance(res.media, types.InputMediaUploadedDocument)
    assert res.media.mime_type == "video/mp4"
    assert any(
        isinstance(a, types.DocumentAttributeAnimated) for a in res.media.attributes
    )


def test_long_video_forwarded_without_watermark(monkeypatch):
    calls = _video_spies(monkeypatch)
    msg = _video_message(_Client())
    msg.media.document.attributes = [
        types.DocumentAttributeVideo(duration=600, w=2, h=2)
    ]
    _, res = _run({}, msg)  # default limit is 300s
    assert calls == {"remove": 0, "stamp": 0}
    assert isinstance(res.media, types.MessageMediaDocument)  # unchanged


def test_costly_video_forwarded_without_watermark(monkeypatch):
    calls = _video_spies(monkeypatch)
    msg = _video_message(_Client())
    # 200s 4K → predicted re-encode ≈ 4 * 200 / 0.73 ≈ 1096s, over the 180s budget
    msg.media.document.attributes = [
        types.DocumentAttributeVideo(duration=200, w=3840, h=2160)
    ]
    _, res = _run({}, msg)
    assert calls == {"remove": 0, "stamp": 0}
    assert isinstance(res.media, types.MessageMediaDocument)  # unchanged


class _MDEClient(_Client):
    async def download_media(self, message, file):
        raise MediaDownloadError("t.me/c/1/2: exhausted")


def test_media_download_error_propagates_when_strict(monkeypatch, strict_media):
    calls = _video_spies(monkeypatch)
    with pytest.raises(MediaDownloadError):
        _run({"remove_watermark": False}, _video_message(_MDEClient()))
    assert calls == {"remove": 0, "stamp": 0}


def test_media_download_error_mirrors_original_when_not_strict(monkeypatch):
    calls = _video_spies(monkeypatch)
    _, res = _run({"remove_watermark": False}, _video_message(_MDEClient()))
    assert calls == {"remove": 0, "stamp": 0}
    assert isinstance(res.media, types.MessageMediaDocument)  # original, un-watermarked


def test_cheap_hd_video_still_stamped(monkeypatch):
    calls = _video_spies(monkeypatch)
    msg = _video_message(_Client())
    # 60s 720p → predicted re-encode ≈ 0.44 * 60 / 0.73 ≈ 37s, under the budget
    msg.media.document.attributes = [
        types.DocumentAttributeVideo(duration=60, w=1280, h=720)
    ]
    _, res = _run({"remove_watermark": False}, msg)
    assert calls == {"remove": 0, "stamp": 1}
    assert isinstance(res.media, types.InputMediaUploadedDocument)
    assert res.media.file == "HANDLE"


class _UploadClient(_Client):
    async def upload_file(self, data, file_name=None):
        self.uploaded, self.file_name = data, file_name
        return "HANDLE"


def _unknown_length_message(client, monkeypatch, real, noforwards):
    """A video posted with a length of 0 s and a size of 1x1; `real`: the file's own."""
    probed = []

    async def _info(path):
        probed.append(path)
        return real

    monkeypatch.setattr(wf, "async_video_info", _info)
    msg = _video_message(client)
    msg.media.document.attributes = [
        types.DocumentAttributeVideo(duration=0, w=1, h=1),
        types.DocumentAttributeFilename("lesson.mov"),
    ]
    msg.media.document.mime_type = "video/quicktime"
    msg.noforwards = noforwards
    msg._chat = types.Channel(id=1000, title="t", photo=None, date=None, noforwards=noforwards)
    return msg, probed


@pytest.mark.parametrize("noforwards", [False, True])
def test_unknown_length_long_video_is_uploaded_unstamped(monkeypatch, noforwards):
    """The file is downloaded already, to measure it: not once more by a later filter."""
    calls = _video_spies(monkeypatch)
    client = _UploadClient()
    msg, probed = _unknown_length_message(client, monkeypatch, (1280, 720, 9848.0), noforwards)
    attributes = msg.media.document.attributes
    _, res = _run({}, msg)
    assert calls == {"remove": 0, "stamp": 0}
    assert client.downloaded == 1
    assert client.uploaded == probed[0]  # the downloaded file itself
    assert client.file_name == "lesson.mov"
    assert isinstance(res.media, types.InputMediaUploadedDocument)
    assert (res.media.file, res.media.mime_type) == ("HANDLE", "video/quicktime")
    assert res.media.attributes == attributes


def test_unknown_length_long_video_is_downloaded_once_for_all_targets_and_the_rename(monkeypatch):
    _video_spies(monkeypatch)
    client = _UploadClient()
    stamp, rename = wf.WatermarkRemovalFilter(), DocumentFilenameFilter(suffix="@Us")
    for _ in range(2):  # the filters run once per target, on a copy of the post
        msg, _ = _unknown_length_message(client, monkeypatch, (1280, 720, 9848.0), noforwards=False)
        _, res = run(stamp._process_message(msg, events.NewMessage.Event))
        _, res = run(rename._process_message(res, events.NewMessage.Event))
        name = next(a.file_name for a in res.media.attributes if isinstance(a, types.DocumentAttributeFilename))
        assert "@Us" in name and name.endswith(".mov")
    assert client.downloaded == 1


def test_unknown_length_costly_video_is_not_stamped(monkeypatch):
    calls = _video_spies(monkeypatch)
    msg, _ = _unknown_length_message(_UploadClient(), monkeypatch, (3840, 2160, 200.0), noforwards=False)
    _run({}, msg)
    assert calls == {"remove": 0, "stamp": 0}


@pytest.mark.parametrize("real", [(1280, 720, 60.0), None])  # None: the file doesn't tell either
def test_unknown_length_short_video_is_stamped(monkeypatch, real):
    calls = _video_spies(monkeypatch)
    msg, _ = _unknown_length_message(_UploadClient(), monkeypatch, real, noforwards=True)
    _, res = _run({"remove_watermark": False}, msg)
    assert calls == {"remove": 0, "stamp": 1}
    assert res.media.mime_type == "video/mp4"


def test_known_length_is_not_measured(monkeypatch):
    _video_spies(monkeypatch)
    msg, probed = _unknown_length_message(_UploadClient(), monkeypatch, (2, 2, 9848.0), noforwards=False)
    msg.media.document.attributes[0].duration = 3
    _, res = _run({}, msg)
    assert probed == []
    assert isinstance(res.media, types.InputMediaUploadedDocument)


# ── stamp_watermark toggle ───────────────────────────────────────────────────

def test_removal_only_skips_stamp(monkeypatch):
    calls = _spies(monkeypatch, remove_result=b"cleaned")
    client = _Client()
    _, res = _run({"stamp_watermark": False}, _photo_message(client))
    assert calls == {"remove": 1, "stamp": 0}
    assert client.uploaded == b"cleaned"
    assert res.media == "HANDLE"


def test_removal_only_nothing_found_is_noop(monkeypatch):
    calls = _spies(monkeypatch, remove_result=None)
    client = _Client()
    _, res = _run({"stamp_watermark": False}, _photo_message(client))
    assert calls == {"remove": 1, "stamp": 0}
    assert client.uploaded is None
    assert isinstance(res.media, types.MessageMediaPhoto)  # unchanged


def test_video_removal_only_skips_stamp(monkeypatch):
    calls = _video_spies(monkeypatch, removed=True)
    _, res = _run({"stamp_watermark": False}, _video_message(_Client()))
    assert calls == {"remove": 1, "stamp": 0}
    assert isinstance(res.media, types.InputMediaUploadedDocument)
    assert res.media.file == "HANDLE"


# ── both off ─────────────────────────────────────────────────────────────────

def test_both_disabled_skips_download(monkeypatch):
    calls = _spies(monkeypatch)
    client = _Client()
    _, res = _run(
        {"remove_watermark": False, "stamp_watermark": False}, _photo_message(client)
    )
    assert calls == {"remove": 0, "stamp": 0}
    assert client.downloaded == 0
    assert isinstance(res.media, types.MessageMediaPhoto)  # unchanged


# ── channels narrowing ───────────────────────────────────────────────────────

def test_channels_list_limits_processing(monkeypatch):
    calls = _spies(monkeypatch)
    client = _Client()
    # message is from channel 1000 (CHAT_ID); filter only watches another id
    _, res = _run({}, _photo_message(client), channels=[-1009999999999])
    assert calls == {"remove": 0, "stamp": 0}
    assert client.downloaded == 0
    assert isinstance(res.media, types.MessageMediaPhoto)  # unchanged


def test_channels_list_includes_source(monkeypatch):
    calls = _spies(monkeypatch)
    _, res = _run({}, _photo_message(_Client()), channels=[CHAT_ID])
    assert calls == {"remove": 1, "stamp": 1}
    assert res.media == "HANDLE"


# ── stickers / container (Pass 21) ───────────────────────────────────────────

def test_video_sticker_is_not_stamped(monkeypatch):
    """A video sticker is a webm with alpha carrying DocumentAttributeVideo;
    re-encoding it to H.264 (no alpha) while still declaring it a
    `video/webm` sticker would break it — pass it through untouched."""
    calls = _video_spies(monkeypatch)
    msg = _video_message(_Client())
    msg.media.document.mime_type = "video/webm"
    msg.media.document.attributes = [
        types.DocumentAttributeVideo(duration=3, w=512, h=512),
        types.DocumentAttributeSticker(alt="😀", stickerset=types.InputStickerSetEmpty()),
        types.DocumentAttributeFilename(file_name="sticker.webm"),
    ]
    original = msg.media
    _, res = _run({}, msg)
    assert calls == {"remove": 0, "stamp": 0}
    assert res.media is original


def test_stamped_webm_is_declared_as_mp4(monkeypatch):
    """ffmpeg always writes the stamped video as MP4 (H.264) — the re-upload
    must say so instead of inheriting the source's webm/mkv container, and
    must not mutate the source document's own attributes."""
    _video_spies(monkeypatch)
    msg = _video_message(_Client())
    msg.media.document.mime_type = "video/webm"
    src_name = types.DocumentAttributeFilename(file_name="clip.final.webm")
    msg.media.document.attributes = [
        types.DocumentAttributeVideo(duration=3, w=640, h=360), src_name,
    ]
    _, res = _run({}, msg)
    assert res.media.mime_type == "video/mp4"
    names = [a.file_name for a in res.media.attributes
             if isinstance(a, types.DocumentAttributeFilename)]
    assert names == ["clip.final.mp4"]
    assert src_name.file_name == "clip.final.webm"
