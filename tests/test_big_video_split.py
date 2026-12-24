"""A protected video over the upload limit of an account without Premium used
to be skipped, its text with it: it's cut into parts (real ffmpeg here), sent
as one album: its first message carries the text, all are the post's copy."""

import asyncio
import logging
import shutil
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest
from telethon import errors, events
from telethon.tl import functions, types

from telemirror import mirroring, past
from telemirror.directions import DirectionConfig, PastModeConfig
from telemirror.messagefilters import restrictsavingfilter as rsf
from telemirror.messagefilters._media import UPLOAD_LIMIT_BYTES, MediaDownloadError, VideoCutError
from telemirror.messagefilters.base import FilterAction
from telemirror.messagefilters.messagefilters import FooterFilter
from telemirror.misc.videosplit import VideoPart, _duration, split_video
from telemirror.storage import InMemoryDatabase, MirrorMessage
from tests.conftest import entity_text, make_message, run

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


@pytest.mark.parametrize("video", [True, False])
def test_an_edit_with_a_too_big_file_is_skipped_as_before(three_parts, video):
    client = _Client()
    assert _filter(_post(client, video=video), events.MessageEdited.Event).action is FilterAction.DISCARD
    assert client.uploads == []


def test_parts_of_a_post_a_moment_ago_dont_get_into_an_album_or_an_edit(three_parts):
    """The cache gave them by the document's id: the album's send failed on a
    list in it, the edit lost its text."""
    bypass, client = rsf.RestrictSavingContentBypassFilter(), _Client()
    run(bypass.process(_post(client), events.NewMessage.Event))
    assert run(bypass.process(_post(client), events.MessageEdited.Event)).action is FilterAction.DISCARD
    full = _album(client, *[("", 0)] * 9) + [_post(client, grouped_id=5)]
    album = run(bypass.process(full, events.Album.Event)).entity
    assert len(album) == 9 and album[0].message == f"text\n\n{VIDEO_NOTE}"
    del client.uploads[3:]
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


def _rich_media(client, **post):
    """A rich post's media as `EventProcessor._filter` gives it to the filters:
    ungrouped messages after the post's own."""
    return [make_message("text"), _post(client, **post)]


def test_a_rich_posts_video_becomes_its_parts(three_parts):
    client = _Client()
    action, post = _filter(_rich_media(client))
    assert action is FilterAction.CONTINUE
    assert [m.file.name for m in post[1].media] == ["lesson_1.mp4", "lesson_2.mp4", "lesson_3.mp4"]


def test_a_rich_posts_edit_doesnt_get_parts(three_parts):
    """Nor those cut a moment ago, kept for the next target."""
    bypass, client, event = rsf.RestrictSavingContentBypassFilter(), _Client(), events.MessageEdited.Event
    assert run(bypass.process(_rich_media(client), event)).action is FilterAction.DISCARD
    assert client.uploads == []
    run(bypass.process(_rich_media(client), events.NewMessage.Event))
    assert run(bypass.process(_rich_media(client), event)).action is FilterAction.DISCARD


class _RichClient(_Client):
    """UploadMedia gives a new photo or document; `sent` — the target's messages."""

    def __init__(self, premium=False):
        super().__init__(premium)
        self.sent, self.rich, self.edits, self.deleted, self.media = {}, [], [], [], 0

    async def __call__(self, request):
        assert isinstance(request, functions.messages.UploadMediaRequest)
        self.media += 1
        if isinstance(request.media, types.InputMediaUploadedPhoto):
            return types.MessageMediaPhoto(photo=_photo(9000 + self.media))
        return types.MessageMediaDocument(document=types.Document(
            id=9000 + self.media, access_hash=1, file_reference=b"", date=None, mime_type="video/mp4",
            size=1, dc_id=1, attributes=request.media.attributes,
        ))

    async def send_message(self, _client, entity, message, file=None, **kw):
        if isinstance(message, types.Message):
            self.rich.append(message.rich_message)
            if not self.premium:
                raise errors.BadRequestError(None, "RICH_MESSAGE_UNSUPPORTED")
            return _sent(500)
        files = file if isinstance(file, list) else [file]
        sent = []
        for i, f in enumerate(files):
            sent.append(_sent(100 + len(self.sent), message if i == 0 else ""))
            self.sent[sent[-1].id] = (f, sent[-1])
        return sent if isinstance(file, list) else sent[0]

    async def get_messages(self, entity, ids):
        found = [self.sent[i][1] if i in self.sent else None for i in (ids if isinstance(ids, list) else [ids])]
        return found if isinstance(ids, list) else found[0]

    async def edit_message(self, entity, message, text=None, **kw):
        self.edits.append((message, text))

    async def delete_messages(self, entity, message_ids):
        self.deleted += message_ids


def _photo(photo_id):
    return types.Photo(id=photo_id, access_hash=1, file_reference=b"r", date=None, sizes=[], dc_id=2)


def _rich_post(client, text="text", videos=(7,)):
    post = make_message("")
    post.id, post._chat, post._client = 1, _Chat(), client
    documents = []
    for video_id in videos:
        document = _post(client).media.document
        document.id = video_id
        documents.append(document)
    post.rich_message = types.RichMessage(
        blocks=[
            types.PageBlockParagraph(text=types.TextPlain(text)),
            types.PageBlockPhoto(photo_id=5, caption=_no_caption()),
            *(types.PageBlockVideo(video_id=v, caption=_no_caption()) for v in videos),
        ],
        photos=[_photo(5)], documents=documents,
    )
    return post


def _no_caption():
    return types.PageCaption(text=types.TextEmpty(), credit=types.TextEmpty())


def _rich_processor(client, monkeypatch):
    target = _Target(monkeypatch, client)
    monkeypatch.setattr(mirroring, "send_message", client.send_message)
    return target.db, target.proc


def _names(files):
    return ["photo" if isinstance(f, types.Photo) else f.attributes[1].file_name for f in files]


@pytest.mark.parametrize("text, texts", [("text", 0), ("x" * 1500, 1)])  # the album's caption, a message apart
def test_a_rich_post_with_a_big_video_goes_whole_without_premium(three_parts, monkeypatch, text, texts):
    client = _RichClient()
    db, proc = _rich_processor(client, monkeypatch)
    post = _rich_post(client, text)
    run(proc.new_message(SOURCE, post, "link"))

    album = [f for f, _ in client.sent.values() if f is not None]
    assert _names(album) == ["photo", "lesson_1.mp4", "lesson_2.mp4", "lesson_3.mp4"]
    assert [m.message for _, m in client.sent.values() if m.message] == [text]
    assert client.rich == []  # known to be refused: a cut means no Premium
    rows = sorted(r.mirror_id for r in run(db.get_messages(1, SOURCE)))
    assert rows == list(client.sent) and len(rows) == 4 + texts
    assert [d.id for d in post.rich_message.documents] == [7]  # the source's own untouched


def test_a_cut_rich_post_is_edited_and_deleted_whole(three_parts, monkeypatch):
    client = _RichClient()
    db, proc = _rich_processor(client, monkeypatch)
    run(proc.new_message(SOURCE, _rich_post(client), "link"))
    uploads = list(client.uploads)

    run(proc.edit_message(SOURCE, _rich_post(client, "new text"), "link"))
    assert client.edits == [(100, "new text")]
    assert client.uploads == uploads  # the video isn't cut again

    run(proc.delete_message(SOURCE, [1]))
    assert sorted(client.deleted) == [100, 101, 102, 103]
    assert run(db.get_messages(1, SOURCE)) == []


def test_with_premium_a_rich_posts_big_video_stays_whole(three_parts, monkeypatch):
    client = _RichClient(premium=True)
    _, proc = _rich_processor(client, monkeypatch)
    run(proc.new_message(SOURCE, _rich_post(client), "link"))

    (rich,) = client.rich
    assert client.uploads == ["photo.jpg", "lesson.mp4"]
    assert [b.video_id for b in rich.blocks[2:]] == [d.id for d in rich.documents]
    assert client.sent == {}


def test_a_rich_posts_two_big_videos_keep_their_order(three_parts, monkeypatch):
    client = _RichClient()
    _, proc = _rich_processor(client, monkeypatch)
    run(proc.new_message(SOURCE, _rich_post(client, videos=(7, 8)), "link"))

    album = [f for f, _ in client.sent.values()]
    assert _names(album) == ["photo"] + ["lesson_1.mp4", "lesson_2.mp4", "lesson_3.mp4"] * 2
    assert [f.id for f in album] == sorted(f.id for f in album)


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


# What can't be cut (another file, an album's video): the post goes without it, with a note.

NOTE = "📎 Файл (2,0 ГБ) не удалось перенести: он слишком большой."
VIDEO_NOTE = "📎 Видео (2,0 ГБ) не удалось перенести: оно слишком большое."


def _file(client, message_id=1, text="", size=UPLOAD_LIMIT_BYTES + 1):
    message = _post(client, size=size, video=False)
    message.id, message.message, message.media.document.id = message_id, text, 70 + message_id
    return message


@pytest.mark.parametrize("text, expected", [("text", f"text\n\n{NOTE}"), ("", NOTE)])
def test_a_post_goes_without_its_too_big_file(text, expected):
    client = _Client()
    action, post = _filter(_file(client, text=text))
    assert action is FilterAction.CONTINUE
    assert (post.message, post.media, client.uploads) == (expected, None, [])


def test_with_premium_a_big_file_goes_as_it_is():
    client = _Client(premium=True)
    post = _filter(_file(client, text="text")).entity
    assert post.message == "text" and isinstance(post.media, types.InputMediaUploadedDocument)


def _album(client, *items):
    """(text, too big) of each."""
    album = [
        _file(client, i, text, UPLOAD_LIMIT_BYTES + big) for i, (text, big) in enumerate(items, start=1)
    ]
    for m in album:
        m.grouped_id = 5
    return album


@pytest.mark.parametrize("items, ids, texts", [
    # the note goes to the item with the text, else to the first
    ([("", 0), ("", 1), ("text", 0)], [1, 3], ["", f"text\n\n{NOTE}"]),
    ([("", 1), ("", 0), ("", 0)], [2, 3], [NOTE, ""]),
    # the text of the one left out isn't lost
    ([("", 0), ("", 0), ("text", 1)], [1, 2], [f"text\n\n{NOTE}", ""]),
    ([("one", 0), ("two", 1)], [1], [f"one\n\ntwo\n\n{NOTE}"]),
    ([("one", 1), ("two", 1)], [1], [f"one\n\n{NOTE}\n\ntwo\n\n{NOTE}"]),
])
def test_an_album_goes_without_its_too_big_files(items, ids, texts):
    action, album = _filter(_album(_Client(), *items), events.Album.Event)
    assert action is FilterAction.CONTINUE
    assert ([m.id for m in album], [m.message for m in album]) == (ids, texts)


def _video_album(client, count=3, videos=(2,), size=UPLOAD_LIMIT_BYTES + 1, text="text"):
    """`count` small files, but for the big `videos` (by their places)."""
    album = _album(client, *[(text if i in videos else "", 0) for i in range(1, count + 1)])
    for i in videos:
        album[i - 1].media = _post(client, size=size).media
        album[i - 1].media.document.id = i
    return album


@pytest.fixture
def on_too_big():
    async def tell(link):
        tell.told.append(link)

    tell.told = []
    return tell


def test_an_albums_big_video_becomes_its_parts_in_its_place(three_parts, monkeypatch, on_too_big):
    target = _Target(monkeypatch, on_too_big=on_too_big)
    for _ in range(2):  # a retry: not sent again
        run(target.proc.new_album(SOURCE, _video_album(target.client), "link"))
    assert target.sent == [(["", "text", "", "", ""], 5)]
    assert target.names == ["lesson.mp4", "lesson_1.mp4", "lesson_2.mp4", "lesson_3.mp4", "lesson.mp4"]
    assert target.rows(1, 2, 3) == [(1, 100), (2, 101), (2, 102), (2, 103), (3, 104)]
    assert on_too_big.told == []


def test_an_albums_cut_video_is_edited_and_deleted_whole(three_parts, monkeypatch):
    target = _Target(monkeypatch, _Album())
    run(target.proc.new_album(SOURCE, _video_album(target.client), "link"))
    edited = _video_album(target.client, text="new text")[1]
    uploads = len(target.client.uploads)
    run(target.proc.edit_message(SOURCE, edited, "link"))
    assert target.client.edits == [(101, "new text", None)]
    assert len(target.client.uploads) == uploads
    run(target.proc.delete_message(SOURCE, [2]))
    assert sorted(target.client.deleted) == [101, 102, 103]
    assert target.rows(1, 2, 3) == [(1, 100), (3, 104)]


@pytest.mark.parametrize("count, videos, size, sent, cut", [
    (8, (2,), 1, 10, 1),       # 7 others + 3 parts: just fits
    (9, (2,), 1, 8, 1),        # 11: seen only once it's cut
    (10, (2,), 1, 9, 0),       # no room for even two: not downloaded in vain
    (9, (2,), UPLOAD_LIMIT_BYTES + 1, 8, 0),  # three at least, room for two
    (7, (1, 2), 1, 8, 2),      # the first takes the room, the second is left out
])
def test_parts_past_an_albums_ten_are_left_out(
    three_parts, monkeypatch, on_too_big, count, videos, size, sent, cut,
):
    target = _Target(monkeypatch, on_too_big=on_too_big)
    album = _video_album(target.client, count, videos, UPLOAD_LIMIT_BYTES + size)
    run(target.proc.new_album(SOURCE, album, "link"))
    ((captions, files),) = target.sent
    assert files == sent
    left_out = sum(VIDEO_NOTE.split(" (")[0] in c for c in captions)
    assert (left_out, on_too_big.told) == ((0, []) if sent == 10 else (1, ["link"]))
    assert sum("_1.mp4" in name for name in target.client.uploads) == cut


def test_with_premium_an_albums_big_video_stays_whole(three_parts, monkeypatch):
    target = _Target(monkeypatch, _Client(premium=True))
    run(target.proc.new_album(SOURCE, _video_album(target.client), "link"))
    assert target.sent == [(["", "text", ""], 3)]


def test_an_albums_cut_video_is_uploaded_once_for_every_target(three_parts):
    bypass, client = rsf.RestrictSavingContentBypassFilter(), _Client()
    for _ in range(2):
        album = run(bypass.process(_video_album(client), events.Album.Event)).entity
        assert [m.id for m in album] == [1, 2, 2, 2, 3]
    assert len(client.uploads) == 5


def test_a_cut_albums_long_caption_answers_the_first_part(three_parts, monkeypatch):
    target = _Target(monkeypatch)
    run(target.proc.new_album(SOURCE, _video_album(target.client, text="x" * 1500), "link"))
    assert target.sent == [([""] * 5, 5), ("x" * 1500, 0)]
    assert target.replies == [101]


def test_the_styles_of_a_moved_text_stay_on_its_words():
    album = _album(_Client(), ("🪞 one", 0), ("two", 1))
    source = album[1].entities = [types.MessageEntityBold(0, 3)]
    (post,) = _filter(album, events.Album.Event).entity
    (bold,) = post.entities
    assert entity_text(post, bold) == "two"
    assert source[0].offset == 0  # the source's own untouched


class _Target:
    """The target's messages: `sent` — (text, files) of each send."""

    def __init__(self, monkeypatch, client=None, **processor):
        self.sent, self.client, self.db = [], client or _Client(), run(InMemoryDatabase())
        self.names, self.replies = [], []
        monkeypatch.setattr(mirroring, "send_message", self.send_message)
        monkeypatch.setattr(mirroring, "send_file", self.send_file)
        cfg = DirectionConfig(
            disable_delete=False, disable_edit=False, filters=rsf.RestrictSavingContentBypassFilter(),
        )
        self.proc = mirroring.EventProcessor(
            chat_mapping={SOURCE: {TARGET: [cfg]}}, database=self.db, client=self.client,
            logger=logging.getLogger("test.split"), **processor,
        )

    async def send_message(self, _client, entity, message, file=None, **kw):
        media = message.media if isinstance(message, types.Message) else file
        if isinstance(message, str):
            self.replies.append(kw["reply_to"])
        self.sent.append((getattr(message, "message", message), 0 if media is None else 1))
        return _sent(100 * len(self.sent))

    async def send_file(self, _client, entity, file, caption, **kw):
        if any(mirroring.caption_too_long(c) for c in caption):
            raise errors.MediaCaptionTooLongError(None)
        self.sent.append((list(caption), len(file)))
        self.names = [f.file.name for f in file]
        return [_sent(100 * len(self.sent) + i) for i in range(len(file))]

    def rows(self, *ids):
        return [(r.original_id, r.mirror_id) for i in ids for r in run(self.db.get_messages(i, SOURCE))]


def test_a_post_without_its_file_is_sent_once_and_told(monkeypatch, caplog):
    target = _Target(monkeypatch)
    with caplog.at_level(logging.WARNING, "test.split"):
        for _ in range(2):
            run(target.proc.new_message(SOURCE, _file(target.client, text="text"), "the-link"))
    assert target.sent == [(f"text\n\n{NOTE}", 0)]
    assert target.rows(1) == [(1, 100)]
    (notice,) = caplog.messages  # the live mirror's warnings are the admins' notices
    assert "the-link" in notice


@pytest.mark.parametrize("items, sent, rows", [
    # the first left out: its row leads the comments and links to the album, and it isn't sent again
    ([("", 1), ("text", 0), ("", 0)], ([f"text\n\n{NOTE}", ""], 2), [(1, 100), (2, 100), (3, 101)]),
    ([("", 1), ("text", 0)], (f"text\n\n{NOTE}", 1), [(1, 100), (2, 100)]),  # one left: an ordinary post
    ([("", 1), ("", 1)], (f"{NOTE}\n\n{NOTE}", 0), [(1, 100), (2, 100)]),  # none left: the note alone
    ([("text", 1)], (f"text\n\n{NOTE}", 0), [(1, 100)]),  # an album of one
])
def test_an_album_without_its_files_is_sent_once(monkeypatch, items, sent, rows):
    target = _Target(monkeypatch)
    for _ in range(2):
        run(target.proc.new_album(SOURCE, _album(target.client, *items), "link"))
    assert target.sent == [sent]
    assert target.rows(1, 2, 3) == rows


def test_a_rich_post_goes_without_its_too_big_file(monkeypatch):
    client = _RichClient()
    db, proc = _rich_processor(client, monkeypatch)
    post = _rich_post(client)
    post.rich_message.documents = [_file(client).media.document]
    post.rich_message.blocks[2] = types.PageBlockVideo(video_id=71, caption=_no_caption())
    run(proc.new_message(SOURCE, post, "link"))

    assert [(type(f), m.message) for f, m in client.sent.values()] == [(types.Photo, f"text\n\n{NOTE}")]
    assert client.rich == []  # known to be refused: no Premium
    assert [d.id for d in post.rich_message.documents] == [71]  # the source's own untouched


def test_the_replay_tells_the_admins_itself(monkeypatch, on_too_big):
    """Its warnings go to the journal only."""
    target = _Target(monkeypatch, on_too_big=on_too_big)
    run(target.proc.new_message(SOURCE, _file(target.client), "link"))
    run(target.proc.new_message(SOURCE, _file(target.client, 2, size=1), "small"))
    assert on_too_big.told == ["link"]


def test_not_sent_is_not_told_as_sent_without_its_file(monkeypatch, on_too_big):
    async def refused(*args, **kw):
        raise errors.ChatWriteForbiddenError(None)

    target = _Target(monkeypatch, on_too_big=on_too_big)
    monkeypatch.setattr(mirroring, "send_message", refused)
    run(target.proc.new_message(SOURCE, _file(target.client), "link"))
    assert on_too_big.told == []


@pytest.mark.parametrize("unit", ["past", "live"])
def test_the_replays_notice(monkeypatch, unit):
    sent = []

    class Notifier:
        async def send(self, body):
            sent.append(body)
            return True

    def from_env(cls, key=None, kind="live"):
        sent.append((key, kind))
        return Notifier()

    monkeypatch.setattr(past.BotNotifier, "from_env", classmethod(from_env))
    run(past._notify_too_big(unit, logging.getLogger("test.split"), "project", "https://t.me/c/1/7"))
    assert sent[0] == ("project", unit)
    assert "https://t.me/c/1/7" in sent[1] and "без файла" in sent[1]


# A post sent without its file: its edits, deletion, comments, links.


def _sent_album(target, *items):
    run(target.proc.new_album(SOURCE, _album(target.client, *items), "link"))


def test_an_album_isnt_sent_again_where_another_channel_has_its_first(monkeypatch):
    target = _Target(monkeypatch)
    run(target.db.insert_batch([MirrorMessage(1, SOURCE, 900, TARGET - 1)]))
    for _ in range(2):
        _sent_album(target, ("", 1), ("text", 0), ("", 0))
    assert len(target.sent) == 1


def test_a_left_out_item_deleted_doesnt_delete_anothers_copy(monkeypatch):
    target = _Target(monkeypatch, _Album())
    _sent_album(target, ("", 1), ("text", 0), ("", 0))
    run(target.proc.delete_message(SOURCE, [1]))
    assert target.client.deleted == []
    run(target.proc.delete_message(SOURCE, [1, 2, 3]))
    assert sorted(target.client.deleted) == [100, 101]
    assert target.rows(1, 2, 3) == []


@pytest.mark.parametrize("edited", [1, 2])  # the left out one, the one that took its text
def test_an_edit_doesnt_erase_the_note_nor_a_moved_text(monkeypatch, caplog, edited):
    target = _Target(monkeypatch, _Album())
    _sent_album(target, ("one", 1), ("two", 0), ("", 0))
    album = _album(target.client, ("one!", 1), ("two!", 0), ("", 0))
    caplog.clear()
    with caplog.at_level(logging.WARNING, "test.split"):
        run(target.proc.edit_message(SOURCE, album[edited - 1], "the-link"))
    assert target.client.edits == []
    (notice,) = caplog.messages  # the admins do it by hand
    assert "the-link" in notice


@pytest.mark.parametrize("text", ["text!", ""])  # an empty one Telegram refused
def test_an_edit_of_a_post_without_its_file_is_told(monkeypatch, caplog, text):
    target = _Target(monkeypatch, _Album())
    run(target.proc.new_message(SOURCE, _file(target.client, text=text), "link"))
    caplog.clear()
    with caplog.at_level(logging.WARNING, "test.split"):
        run(target.proc.edit_message(SOURCE, _file(target.client, text=text), "the-link"))
    assert target.client.edits == [] and len(caplog.messages) == 1


def test_an_edit_after_the_source_lifted_its_protection_keeps_the_note(monkeypatch):
    target = _Target(monkeypatch, _Album())
    _sent_album(target, ("one", 1), ("two", 0))
    edited = _album(target.client, ("one", 1), ("two!", 0))[1]
    edited._chat = SimpleNamespace(noforwards=False)
    run(target.proc.edit_message(SOURCE, edited, "link"))
    assert target.client.edits == []


def test_an_edit_doesnt_double_a_text_sent_apart_with_the_note(monkeypatch):
    """The note took the caption over the limit: the text is a reply, the
    copy's caption is empty — the edited text got in it."""
    target = _Target(monkeypatch, _Album())
    _sent_album(target, ("", 1), ("x" * 1000, 0), ("", 0))
    assert target.sent == [(["", ""], 2), (f"{'x' * 1000}\n\n{NOTE}", 0)]
    run(target.proc.edit_message(SOURCE, _album(target.client, ("", 1), ("y" * 1000, 0), ("", 0))[1], "link"))
    assert target.client.edits == []


def test_the_other_items_of_an_album_without_a_file_are_edited(monkeypatch):
    target = _Target(monkeypatch, _Album())
    _sent_album(target, ("", 1), ("two", 0), ("three", 0))
    edited = _album(target.client, ("", 1), ("two", 0), ("three!", 0))[2]
    run(target.proc.edit_message(SOURCE, edited, "link"))
    assert [e[:2] for e in target.client.edits] == [(101, "three!")]


def test_a_rich_post_without_its_file_keeps_the_note(monkeypatch, caplog):
    client = _RichClient()
    _, proc = _rich_processor(client, monkeypatch)

    def post(text):
        p = _rich_post(client, text)
        p.rich_message.documents = [_file(client).media.document]
        return p

    run(proc.new_message(SOURCE, post("text"), "link"))
    caplog.clear()
    with caplog.at_level(logging.WARNING, "test.split"):
        run(proc.edit_message(SOURCE, post("text!"), "link"))
    assert client.edits == [] and len(caplog.messages) == 1


@pytest.mark.parametrize("item", [1, 2])
def test_the_link_pass_keeps_the_note(monkeypatch, item):
    target = _Target(monkeypatch, _Album())
    url = "https://t.me/c/1000000000/5"
    texts = [(url if i == item else "", int(i == 1)) for i in (1, 2, 3)]
    _sent_album(target, *texts)
    run(target.db.insert_batch([MirrorMessage(5, SOURCE, 500, TARGET)]))
    sources = _album(target.client, *texts)
    sources[item - 1].entities = [types.MessageEntityUrl(0, len(url))]
    cfg = replace(
        target.proc._chat_mapping[SOURCE][TARGET][0], past_mode=PastModeConfig(full_history=True, send_delay=0),
    )

    async def get_messages(entity, ids):
        if entity == TARGET:
            return [_sent(i, "old") for i in ids]
        return [next((m for m in sources if m.id == i), None) for i in ids]

    target.client.get_messages = get_messages
    run(past._edit_links_pass(
        target.client, target.db, {(SOURCE, TARGET): [cfg]}, logging.getLogger("test.split"),
        chat_mapping={SOURCE: {TARGET: [cfg]}},
    ))
    assert target.client.edits == []
