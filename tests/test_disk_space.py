"""No room on the disk for a file used to lose its post without a word: the
re-upload failed, the post was skipped, the replay's checkpoint went past it.
Now a full disk makes the replay wait for room, and a video too big for what's
free is skipped with a notice — the other posts go on."""

import asyncio
import errno
import logging
from types import SimpleNamespace

import pytest
from telethon import events
from telethon.tl import types

from telemirror import past
from telemirror.directions import DirectionConfig, PastModeConfig
from telemirror.messagefilters import EmptyMessageFilter, MediaDownloadError, _media
from telemirror.messagefilters import restrictsavingfilter as rsf
from telemirror.messagefilters import watermarkfilter as wf
from telemirror.messagefilters._media import (
    UPLOAD_LIMIT_BYTES,
    CdnFileError,
    DiskSpaceError,
    FileNotServedError,
    VideoCutError,
)
from telemirror.messagefilters.base import FilterAction
from telemirror.misc import videosplit
from telemirror.storage import InMemoryDatabase
from tests.conftest import make_message, run

GB = 10**9
SOURCE, TARGET = -1001000000000, -1002000000001
LOG = logging.getLogger("test.disk")


class _Client:
    def __init__(self, error=None):
        self.error, self.downloads = error, 0

    async def get_me(self):
        return types.User(id=1, premium=False)

    async def download_media(self, message, file):
        self.downloads += 1
        if self.error:
            raise self.error
        return file

    async def upload_file(self, path, file_name=None):
        return types.InputFileBig(id=1, parts=1, name=file_name)


def _post(client, size):
    message = make_message("text", media=types.MessageMediaDocument(document=types.Document(
        id=7, access_hash=1, file_reference=b"", date=None, mime_type="video/mp4", size=size, dc_id=1,
        attributes=[types.DocumentAttributeVideo(duration=9, w=640, h=360)],
    )))
    message._chat, message._client = SimpleNamespace(noforwards=True), client
    return message


def _filter(client, size):
    return run(rsf.RestrictSavingContentBypassFilter().process(_post(client, size), events.NewMessage.Event))


@pytest.fixture
def disk(monkeypatch):
    """``free``: the answers of the next looks at the disk, the last one stays."""
    state = SimpleNamespace(free=[19 * GB], slept=0)

    def usage(_path):
        return SimpleNamespace(free=state.free.pop(0) if len(state.free) > 1 else state.free[0])

    async def sleep(seconds):
        state.slept += seconds

    async def split(path, out_dir, limit):
        return []

    monkeypatch.setattr(_media, "_disk_waits", {})
    monkeypatch.setattr(_media.shutil, "disk_usage", usage)
    monkeypatch.setattr(_media.asyncio, "sleep", sleep)
    monkeypatch.setattr(_media.time, "monotonic", lambda: state.slept)
    monkeypatch.setattr(rsf, "async_split_video", split)
    return state


@pytest.mark.parametrize("size, free, full", [
    (100, 2.9 * GB, True),                 # the disk is full: not even a small file
    (4.2 * GB, 9 * GB, False),             # to cut a video takes twice its size
    (4.2 * GB, 9.4 * GB, None),
    (UPLOAD_LIMIT_BYTES, 3 * GB, None),    # any ordinary file fits a disk that isn't full
])
def test_room_is_looked_for_before_the_download(disk, strict_media, size, free, full):
    disk.free, client = [free], _Client()
    if full is None:
        assert _filter(client, int(size)).action is FilterAction.CONTINUE
        return
    with pytest.raises(DiskSpaceError) as error:
        _filter(client, int(size))
    assert error.value.full is full
    assert client.downloads == 0


def test_live_waits_for_room(disk):
    disk.free = [GB, GB, 19 * GB]
    assert _filter(_Client(), GB).action is FilterAction.CONTINUE
    assert disk.slept == 120


def test_live_gives_the_post_up_after_half_an_hour_and_says_which(disk, caplog):
    disk.free = [GB]
    assert _filter(_Client(), GB).action is FilterAction.DISCARD
    assert disk.slept == 1800
    assert "t.me/c/1000/1: the disk is full" in caplog.records[-1].getMessage()


def test_live_gives_a_post_half_an_hour_not_each_target_and_filter(disk):
    disk.free = [GB]
    for _ in range(3):
        assert _filter(_Client(), GB).action is FilterAction.DISCARD
    assert disk.slept == 1800


def test_files_at_once_dont_count_on_the_same_room(disk, monkeypatch):
    """Posts are mirrored in parallel: each saw the same free space, together
    they filled the disk."""
    disk.free, log, real_sleep = [9.5 * GB], [], asyncio.sleep

    async def sleep(seconds):
        disk.slept += seconds
        await real_sleep(0)

    class Client(_Client):
        async def download_media(self, message, file):
            log.append(f"start {message.media.document.id}")
            for _ in range(50):  # longer than a full disk is waited out
                await real_sleep(0)
            log.append(f"end {message.media.document.id}")
            return file

    monkeypatch.setattr(_media.asyncio, "sleep", sleep)

    async def both():
        bypass, posts = rsf.RestrictSavingContentBypassFilter(), [_post(Client(), int(s * GB)) for s in (4.2, 1.9)]
        posts[1].media.document.id = 8
        return await asyncio.gather(*(bypass.process(p, events.NewMessage.Event) for p in posts))

    assert [r.action for r in run(both())] == [FilterAction.CONTINUE] * 2
    assert log == ["start 7", "end 7", "start 8", "end 8"]
    assert _media._disk_taken == {}


def test_live_big_videos_wait_for_room_together(disk, monkeypatch):
    """In turn, each for its own half an hour, they held the next ones' up."""
    held = []

    async def sleep(seconds):
        disk.slept += seconds
        held.append(rsf._big_videos.locked())

    monkeypatch.setattr(_media.asyncio, "sleep", sleep)
    disk.free = [GB, GB, 19 * GB]
    _filter(_Client(), UPLOAD_LIMIT_BYTES + 1)
    assert held == [False, False]


def test_a_disk_filled_during_the_download_is_retried(disk, strict_media):
    with pytest.raises(DiskSpaceError) as error:
        _filter(_Client(OSError(errno.ENOSPC, "No space left on device")), GB)
    assert error.value.message_id == 1 and error.value.full is None


@pytest.mark.parametrize("error", [
    ConnectionError("drop"), ValueError("Request was unsuccessful 6 time(s)"),
    RuntimeError("Failed to upload file part 1485."),  # Telethon's, for a part answered with False
])
def test_an_upload_telegram_didnt_take_is_retried_by_the_replay(disk, strict_media, error):
    """As a download: the post was skipped for good, its failure only logged."""
    class Client(_Client):
        async def upload_file(self, path, file_name=None):
            raise error

    with pytest.raises(MediaDownloadError, match="upload failed"):
        _filter(Client(), GB)


def test_a_part_telegram_didnt_take_sends_the_original_if_it_can_go(disk, strict_media, monkeypatch):
    """Not the whole post lost after the replay's retries, for our stamp."""
    class Client(_Client):
        async def upload_file(self, path, file_name=None):
            raise RuntimeError("Failed to upload file part 1485.")

    async def stamped(*args, **kwargs):
        return True

    monkeypatch.setattr(wf, "async_stamp_watermark_on_video", stamped)
    post = _post(Client(), GB)
    post.media.document.attributes = [types.DocumentAttributeVideo(duration=5, w=10, h=10)]
    media = post.media
    action, post = run(wf.WatermarkRemovalFilter(remove_watermark=False).process(post, events.NewMessage.Event))
    assert action is FilterAction.CONTINUE and post.media is media


def test_another_error_of_the_upload_is_not_retried(disk, strict_media):
    class Client(_Client):
        async def upload_file(self, path, file_name=None):
            raise RuntimeError("a bug")

    action, _ = _filter(Client(), GB)
    assert action is FilterAction.DISCARD


def test_a_disk_filled_during_the_cut_is_told_apart(monkeypatch, tmp_path):
    (tmp_path / "v.mp4").write_bytes(b"x" * 100)
    (tmp_path / "out").mkdir()
    monkeypatch.setattr(videosplit, "_duration", lambda path: 10.0)
    monkeypatch.setattr(videosplit, "_run_ffmpeg", lambda *a: (228, b"av_write: No space left on device"))
    with pytest.raises(OSError) as error:
        videosplit.split_video(str(tmp_path / "v.mp4"), str(tmp_path / "out"), 60)
    assert error.value.errno == errno.ENOSPC


@pytest.fixture
def replay(disk, monkeypatch):
    """`_replay_with_retry` over a pass raising ``errors`` in turn, then done."""
    notices = []

    class Notifier:
        async def send(self, text):
            notices.append(text)
            return True

    monkeypatch.setattr(past, "_disk_notice_at", None)
    monkeypatch.setattr(past, "monotonic", lambda: disk.slept)
    monkeypatch.setattr(past.BotNotifier, "from_env", classmethod(lambda cls, key=None, kind="live": Notifier()))

    def go(errors):
        db, left = run(InMemoryDatabase()), list(errors)

        async def replay_direction(*args, **kwargs):
            if left:
                raise left.pop(0)
            return 5

        monkeypatch.setattr(past, "_replay_direction", replay_direction)
        cfg = DirectionConfig(
            disable_delete=True, disable_edit=False, filters=EmptyMessageFilter(),
            past_mode=PastModeConfig(full_history=True),
        )
        assert run(past._replay_with_retry(object(), db, SOURCE, TARGET, [cfg], LOG)) == 5
        return notices, run(db.get_past_mode_checkpoint(SOURCE, TARGET))

    return go


def test_a_full_disk_pauses_the_replay_nothing_skipped(replay, disk):
    notices, checkpoint = replay([DiskSpaceError("full", message_id=77, full=True) for _ in range(50)])
    assert checkpoint is None  # the post is still ahead
    assert len(notices) == 1 and "на паузе" in notices[0] and "меньше 3 ГБ" in notices[0]
    assert disk.slept == 50 * 60


def test_the_pause_is_told_once_an_hour(replay):
    """Not per pair of a drip, nor after each post when free space hovers."""
    for minutes, told in ((50, 1), (10, 1), (1, 2)):  # a pair, the next one, the next: an hour gone
        assert len(replay([DiskSpaceError("full", message_id=7, full=True)] * minutes)[0]) == told


@pytest.mark.parametrize("error, tries, reason", [
    (DiskSpaceError("filled", message_id=77, full=None), 6, "не хватило места"),
    (VideoCutError("codec", message_id=77), 1, "разрезать его на части не удалось"),
    (CdnFileError("cdn", message_id=77), 1, "CDN"),
    (FileNotServedError("refused", message_id=77), 2, "Telegram так и не отдал"),
    (MediaDownloadError("timeout", message_id=77), 6, "Telegram так и не отдал"),
    (MediaDownloadError("wait 7 seconds", message_id=77), 6, "Причина: wait 7 seconds"),
])
def test_a_skipped_post_is_told_with_its_own_reason(replay, error, tries, reason):
    notices, checkpoint = replay([error] * tries)
    assert checkpoint == 77
    assert len(notices) == 1 and reason in notices[0]


def test_a_file_served_on_the_second_round_isnt_skipped(replay):
    """Telegram was down for less than an hour, not the file dead."""
    notices, checkpoint = replay([FileNotServedError("refused", message_id=77)])
    assert notices == [] and checkpoint is None


def test_the_second_round_of_a_refused_file_comes_an_hour_later(replay, disk):
    """An outage of an hour doesn't cost the post it began at."""
    replay([FileNotServedError("refused", message_id=77)])
    assert disk.slept == 3600


@pytest.mark.parametrize("other", [
    MediaDownloadError("the network", message_id=77), DiskSpaceError("filled", message_id=77, full=None),
])
def test_another_failure_doesnt_take_the_refused_files_second_round(replay, other):
    refused = FileNotServedError("refused", message_id=77)
    notices, checkpoint = replay([other, other, refused])
    assert notices == [] and checkpoint is None
    notices, checkpoint = replay([other, refused, other, refused])
    assert len(notices) == 1 and checkpoint == 77


def test_the_pause_is_told_again_while_it_lasts(replay):
    """Told at the first minute only, or never when the hour's notice was another pause's."""
    assert len(replay([DiskSpaceError("full", message_id=7, full=True)] * 150)[0]) == 3


def test_a_notice_that_didnt_go_is_sent_again(replay, monkeypatch):
    sent = []

    class Notifier:
        async def send(self, text):
            sent.append(text)
            return len(sent) > 2

    monkeypatch.setattr(past.BotNotifier, "from_env", classmethod(lambda cls, key=None, kind="live": Notifier()))
    replay([DiskSpaceError("full", message_id=7, full=True)] * 10)
    assert len(sent) == 3


def test_a_video_that_fits_a_little_later_isnt_skipped(replay):
    notices, checkpoint = replay([DiskSpaceError("big", message_id=77, full=False)] * 2)
    assert notices == [] and checkpoint is None


def test_a_video_too_big_for_the_disk_is_skipped_with_a_notice(replay, disk):
    notices, checkpoint = replay([DiskSpaceError("big", message_id=77, full=False)] * 6)
    assert checkpoint == 77
    assert len(notices) == 1 and "t.me/c/1000000000/77" in notices[0] and "не хватило места" in notices[0]
    assert disk.slept == 5 * 120
