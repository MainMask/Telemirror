"""A protected video over the upload limit of an account without Premium used
to be skipped, its text with it: it's cut into parts (real ffmpeg here), sent
as one album: its first message carries the text, all are the post's copy."""

import asyncio
import logging
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from telethon import errors, events
from telethon.tl import types

from telemirror import mirroring, past
from telemirror.directions import DirectionConfig, PastModeConfig
from telemirror.messagefilters import restrictsavingfilter as rsf
from telemirror.messagefilters._media import UPLOAD_LIMIT_BYTES, MediaDownloadError, VideoCutError
from telemirror.messagefilters.base import FilterAction
from telemirror.messagefilters.messagefilters import FooterFilter
from telemirror.misc.videosplit import VideoPart, _duration, split_video
from telemirror.storage import InMemoryDatabase, MirrorMessage
from tests.conftest import make_message, run

_needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed",
)


def _packets(path, stream):
    """The stream's packets' hashes: the content, whatever file it's in."""
    out = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:{stream}:0", "-c", "copy",
         "-f", "framemd5", "-"], capture_output=True, check=True, text=True,
    ).stdout
    # stream, dts, pts, duration, size, hash[, side data]
    return [line.split(",")[5].strip() for line in out.splitlines() if line and line[0] != "#"]


@pytest.fixture(scope="module")
def video(tmp_path_factory):
    path = tmp_path_factory.mktemp("video") / "source.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=40",
         "-f", "lavfi", "-i", "sine=d=40", "-c:v", "libx264", "-preset", "ultrafast", "-g", "25",
         "-c:a", "aac", str(path)], check=True,
    )
    return path


@_needs_ffmpeg
@pytest.mark.parametrize("share, parts", [(0.7, 2), (0.4, 3), (0.25, 5)])
def test_cut_into_as_few_parts_as_it_takes(video, tmp_path, share, parts):
    limit = int(video.stat().st_size * share)
    got = split_video(str(video), str(tmp_path), limit)

    assert len(got) == parts
    assert all(p.path.stat().st_size <= limit for p in got)
    assert sum(p.duration for p in got) == pytest.approx(_duration(str(video)), abs=0.2)
    for stream in ("v", "a"):  # nothing lost, repeated or re-encoded
        assert [h for p in got for h in _packets(p.path, stream)] == _packets(video, stream)


@_needs_ffmpeg
def test_one_more_part_when_the_bitrate_is_uneven(tmp_path):
    """Equal in time isn't equal in size: a still half, then a busy one."""
    path, out = tmp_path / "uneven.mp4", tmp_path / "out"
    out.mkdir()
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=320x240:r=25:d=20",
         "-f", "lavfi", "-i", "testsrc2=s=320x240:r=25:d=20", "-filter_complex", "[0][1]concat",
         "-c:v", "libx264", "-preset", "ultrafast", "-g", "25", str(path)], check=True,
    )
    limit = int(path.stat().st_size * 0.7)
    got = split_video(str(path), str(out), limit)
    assert len(got) > 2
    assert all(p.path.stat().st_size <= limit for p in got)
    assert [h for p in got for h in _packets(p.path, "v")] == _packets(path, "v")


class _Chat:
    noforwards = True


class _Client:
    def __init__(self, premium=False):
        self.premium, self.uploads = premium, []

    async def get_me(self):
        return types.User(id=1, premium=self.premium)

    async def download_media(self, message, file):
        return file

    async def upload_file(self, path, file_name=None):
        self.uploads.append(file_name)
        return types.InputFileBig(id=len(self.uploads), parts=1, name=file_name)


def _post(client, size=UPLOAD_LIMIT_BYTES + 1, grouped_id=None, video=True):
    attributes = [types.DocumentAttributeFilename("lesson.mp4")]
    if video:
        attributes.append(types.DocumentAttributeVideo(duration=0, w=640, h=360))
    message = make_message("text", media=types.MessageMediaDocument(document=types.Document(
        id=7, access_hash=1, file_reference=b"", date=None, mime_type="video/mp4",
        size=size, dc_id=1, attributes=attributes,
    )))
    message.grouped_id = grouped_id
    message._chat, message._client = _Chat(), client
    return message


@pytest.fixture
def three_parts(monkeypatch, tmp_path):
    async def split(path, out_dir, limit):
        assert limit == UPLOAD_LIMIT_BYTES
        return [VideoPart(tmp_path / f"{i}.mp4", 10.0 + i) for i in range(3)]

    monkeypatch.setattr(rsf, "async_split_video", split)


def _filter(message, event=events.NewMessage.Event):
    return run(rsf.RestrictSavingContentBypassFilter().process(message, event))


def test_big_video_becomes_its_parts(three_parts):
    client = _Client()
    action, post = _filter(_post(client))

    assert action is FilterAction.CONTINUE
    assert client.uploads == ["lesson_1.mp4", "lesson_2.mp4", "lesson_3.mp4"]
    assert [m.file.name for m in post.media] == client.uploads
    videos = [m.attributes[0] for m in post.media]
    assert [(v.duration, v.w, v.h) for v in videos] == [(10.0, 640, 360), (11.0, 640, 360), (12.0, 640, 360)]
    assert post.message == "text"


def test_premium_account_sends_it_whole(three_parts):
    client = _Client(premium=True)
    action, post = _filter(_post(client))
    assert action is FilterAction.CONTINUE
    assert client.uploads == ["lesson.mp4"]
    assert isinstance(post.media, types.InputMediaUploadedDocument)


def test_video_within_the_limit_stays_whole(three_parts):
    client = _Client()
    assert _filter(_post(client, size=UPLOAD_LIMIT_BYTES)).action is FilterAction.CONTINUE
    assert client.uploads == ["lesson.mp4"]


@pytest.mark.parametrize("post, event", [
    ({"grouped_id": 5}, events.NewMessage.Event),
    ({"video": False}, events.NewMessage.Event),
    ({}, events.MessageEdited.Event),
])
def test_what_cannot_be_parts_is_skipped_as_before(three_parts, post, event):
    client = _Client()
    assert _filter(_post(client, **post), event).action is FilterAction.DISCARD
    assert client.uploads == []


@pytest.mark.parametrize("post, event", [
    ({"grouped_id": 5}, events.NewMessage.Event),
    ({}, events.MessageEdited.Event),
])
def test_parts_of_a_post_a_moment_ago_dont_get_into_an_album_or_an_edit(three_parts, post, event):
    """The cache gave them by the document's id: the album's send failed on a
    list in it, the edit lost its text."""
    bypass, client = rsf.RestrictSavingContentBypassFilter(), _Client()
    run(bypass.process(_post(client), events.NewMessage.Event))
    assert run(bypass.process(_post(client, **post), event)).action is FilterAction.DISCARD
    again = run(bypass.process(_post(client), events.NewMessage.Event))  # another target: no second upload
    assert len(again.entity.media) == 3 and len(client.uploads) == 3


def test_a_footer_goes_to_a_big_video_without_text(three_parts):
    post = _filter(_post(_Client())).entity
    post.message = ""
    assert run(FooterFilter("our channel").process(post, events.NewMessage.Event)).entity.message == "our channel"


def test_big_videos_are_cut_one_at_a_time(three_parts):
    """Each counts on the disk's free space: two at once could fill it."""
    class Slow(_Client):
        now = most = 0

        async def download_media(self, message, file):
            self.now += 1
            self.most = max(self.most, self.now)
            await asyncio.sleep(0.01)
            self.now -= 1
            return file

    async def two(client):
        bypass, posts = rsf.RestrictSavingContentBypassFilter(), [_post(client), _post(client)]
        posts[1].media.document.id = 8
        await asyncio.gather(*(bypass.process(p, events.NewMessage.Event) for p in posts))

    client = Slow()
    run(two(client))
    assert client.most == 1 and len(client.uploads) == 6


def test_an_edit_during_the_upload_doesnt_get_the_parts(three_parts):
    async def both():
        bypass, client = rsf.RestrictSavingContentBypassFilter(), _Client()
        return await asyncio.gather(
            bypass.process(_post(client), events.NewMessage.Event),
            bypass.process(_post(client), events.MessageEdited.Event),
        )

    new, edit = run(both())
    assert len(new.entity.media) == 3 and edit.action is FilterAction.DISCARD


def test_a_dropped_connection_at_the_premium_check_is_retried_by_the_replay(three_parts, strict_media):
    class Client(_Client):
        async def get_me(self):
            raise ConnectionError("drop")

    with pytest.raises(MediaDownloadError):
        _filter(_post(Client()))


@pytest.mark.parametrize("failure", [RuntimeError("ffmpeg split failed"), FileNotFoundError("ffprobe")])
def test_a_video_that_cannot_be_cut_is_told_to_the_replay(three_parts, monkeypatch, strict_media, failure):
    """Logged only, the post was lost from the history without a word."""
    async def fail(*args):
        raise failure

    monkeypatch.setattr(rsf, "async_split_video", fail)
    with pytest.raises(VideoCutError) as error:
        _filter(_post(_Client()))
    assert error.value.message_id == 1


def test_limit_is_what_telegram_takes():
    """4000 parts of 512 KiB, not 2 GiB: a file between them failed at the upload."""
    assert UPLOAD_LIMIT_BYTES == 2_097_152_000


SOURCE, TARGET = -1001000000000, -1002000000001


class _Album(_Client):
    """Telegram: what the target holds (an album's messages), edits and deletes."""

    def __init__(self):
        super().__init__()
        self.albums, self.texts, self.edits, self.deleted = [], [], [], []

    async def edit_message(self, entity, message, text=None, file=None, **kw):
        self.edits.append((message, text, file))

    async def delete_messages(self, entity, message_ids):
        self.deleted += message_ids

    async def get_messages(self, entity, ids):
        if entity == TARGET:
            return [_sent(i, "old" if i == 100 else "") for i in ids]
        return [self.source]


def _sent(message_id, text=""):
    m = make_message(text, media=types.MessageMediaDocument(document=types.DocumentEmpty(id=1)))
    m.id = message_id
    return m


@pytest.fixture
def mirrored(three_parts, monkeypatch):
    """The post sent in three parts: messages 100–102 of the target."""
    client, db = _Album(), run(InMemoryDatabase())

    async def send_message(_client, entity, message, reply_to=None, **kw):
        if isinstance(message, str):
            client.texts.append((message, reply_to))
            return _sent(200)
        if len(message.message) > 1024:
            raise errors.MediaCaptionTooLongError(None)
        client.albums.append((message.message, len(message.media)))
        return [_sent(100 + i) for i in range(len(message.media))]

    monkeypatch.setattr(mirroring, "send_message", send_message)
    cfg = DirectionConfig(
        disable_delete=False, disable_edit=False, filters=rsf.RestrictSavingContentBypassFilter(),
        past_mode=PastModeConfig(full_history=True, send_delay=0),
    )
    proc = mirroring.EventProcessor(
        chat_mapping={SOURCE: {TARGET: [cfg]}}, database=db, client=client, logger=logging.getLogger("test.split"),
    )

    def post(text="text", doc_id=7):
        message = _post(client)
        message.message, message.media.document.id = text, doc_id
        return message

    return SimpleNamespace(client=client, db=db, proc=proc, cfg=cfg, post=post)


def _rows(m):
    return sorted(r.mirror_id for r in run(m.db.get_messages(1, SOURCE)))


def test_every_part_is_tracked_and_not_sent_again(mirrored):
    for _ in range(2):  # a retry, an update come twice
        run(mirrored.proc.new_message(SOURCE, mirrored.post(), "link"))
    assert mirrored.client.albums == [("text", 3)]
    assert _rows(mirrored) == [100, 101, 102]


def test_every_part_is_deleted_with_the_source(mirrored):
    run(mirrored.proc.new_message(SOURCE, mirrored.post(), "link"))
    run(mirrored.proc.delete_message(SOURCE, [1]))
    assert sorted(mirrored.client.deleted) == [100, 101, 102]
    assert _rows(mirrored) == []


@pytest.mark.parametrize("doc_id", [7, 8])  # the same video, another one
def test_an_edit_changes_the_first_parts_text_only(mirrored, doc_id):
    run(mirrored.proc.new_message(SOURCE, mirrored.post(), "link"))
    run(mirrored.proc.edit_message(SOURCE, mirrored.post("new text", doc_id), "link"))
    assert mirrored.client.edits == [(100, "new text", None)]


def test_a_long_text_replies_to_the_first_part(mirrored):
    text = "x" * 1500
    run(mirrored.proc.new_message(SOURCE, mirrored.post(text), "link"))
    assert mirrored.client.albums == [("", 3)]
    assert mirrored.client.texts == [(text, 100)]
    assert _rows(mirrored) == [100, 101, 102]


def test_the_link_pass_fixes_the_first_parts_text_only(mirrored):
    run(mirrored.proc.new_message(SOURCE, mirrored.post(), "link"))
    run(mirrored.db.insert_batch([MirrorMessage(5, SOURCE, 500, TARGET)]))
    url = "https://t.me/c/1000000000/5"
    mirrored.client.source = mirrored.post(url)
    mirrored.client.source.entities = [types.MessageEntityUrl(0, len(url))]
    run(past._edit_links_pass(
        mirrored.client, mirrored.db, {(SOURCE, TARGET): [mirrored.cfg]}, logging.getLogger("test.split"),
        chat_mapping={SOURCE: {TARGET: [mirrored.cfg]}},
    ))
    assert mirrored.client.edits == [(100, "https://t.me/c/2000000001/500", None)]


@pytest.mark.parametrize("text", ["text", "x" * 1500])
def test_a_part_telegram_didnt_map_leaves_the_rest_tracked(mirrored, monkeypatch, text):
    send = mirroring.send_message

    async def unmapped(_client, entity, message, **kw):
        sent = await send(_client, entity, message, **kw)
        return [None, *sent[1:]] if isinstance(sent, list) else sent

    monkeypatch.setattr(mirroring, "send_message", unmapped)
    run(mirrored.proc.new_message(SOURCE, mirrored.post(text), "link"))
    assert _rows(mirrored) == [101, 102]
    assert mirrored.client.texts == ([(text, 101)] if len(text) > 1024 else [])


def test_old_rows_are_still_copies_of_their_own():
    """Without ``source_media_id`` they may be of two directions: both edited."""
    rows = [MirrorMessage(1, SOURCE, i, TARGET) for i in (10, 11)]
    assert [mirroring.EventProcessor._copy_parts(r, rows) for r in rows] == [[10], [11]]


def test_a_rich_posts_video_isnt_cut(three_parts):
    """`EventProcessor._filter` gives its media as a list of ungrouped messages;
    its blocks take one document each: the parts failed the post once uploaded."""
    client = _Client()
    post = [make_message("text"), _post(client)]
    result = run(rsf.RestrictSavingContentBypassFilter().process(post, events.NewMessage.Event))
    assert result.action is FilterAction.DISCARD
    assert client.uploads == []


def test_a_video_that_cannot_be_cut_is_downloaded_once(three_parts, monkeypatch, strict_media):
    """Not for each target of the post again."""
    class Client(_Client):
        downloads = 0

        async def download_media(self, message, file):
            self.downloads += 1
            return file

    async def fail(*args):
        raise RuntimeError("ffmpeg split failed")

    monkeypatch.setattr(rsf, "async_split_video", fail)
    bypass, client = rsf.RestrictSavingContentBypassFilter(), Client()
    for _ in range(3):
        with pytest.raises(VideoCutError):
            run(bypass.process(_post(client), events.NewMessage.Event))
    assert client.downloads == 1


def test_parts_with_a_stale_reference_are_sent_again_not_the_source(mirrored, monkeypatch):
    """The source's own video took their place: protected, Telegram refuses it."""
    sent, send = [], mirroring.send_message

    async def stale_once(client, entity, message, **kw):
        sent.append(type(message.media))
        if len(sent) == 1:
            raise errors.FileReferenceExpiredError(None)
        return await send(client, entity, message, **kw)

    monkeypatch.setattr(mirroring, "send_message", stale_once)
    mirrored.client.source = mirrored.post()
    run(mirrored.proc.new_message(SOURCE, mirrored.post(), "link"))
    assert sent == [list, list]
    assert _rows(mirrored) == [100, 101, 102]
