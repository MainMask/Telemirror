"""A file Telegram won't give (2026-12-27: a photo stopped a replay for 2 h 44 min
and was lost): from an open source its original goes by reference after the
first round of attempts, instead of the whole post being skipped."""

from datetime import datetime, timedelta, timezone
from time import time

import pytest
from telethon import events
from telethon.tl import types

from telemirror.messagefilters import (
    CompositeMessageFilter,
    DocumentFilenameFilter,
    MediaDownloadError,
    RestrictSavingContentBypassFilter,
    WatermarkRemovalFilter,
    _media,
)
from tests.conftest import make_message, run

ROUND = len(_media._DOWNLOAD_RETRY_DELAYS) + 1
NOT_SERVED = ValueError("Request was unsuccessful 6 time(s), the last: FloodWaitError")


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    async def instant(_delay):
        pass

    monkeypatch.setattr(_media.asyncio, "sleep", instant)
    monkeypatch.setattr(_media, "_not_served", {})
    monkeypatch.setattr(_media, "_refused_post", None)


class _Client:
    """Fails with `errors` in turn, the last one from then on."""

    def __init__(self, *errors):
        self.errors, self.calls = list(errors or [NOT_SERVED]), 0

    async def download_media(self, message, file):
        self.calls += 1
        raise self.errors.pop(0) if len(self.errors) > 1 else self.errors[0]


class _Chat:
    def __init__(self, noforwards):
        self.noforwards = noforwards


def _post(client, media, protected=False):
    msg = make_message(media=media)
    msg._client, msg._chat = client, _Chat(protected)
    return msg


def _photo(photo_id=7):
    return types.MessageMediaPhoto(photo=types.Photo(
        id=photo_id, access_hash=0, file_reference=b"", date=None, sizes=[], dc_id=2))


def _file(*attributes):
    return types.MessageMediaDocument(document=types.Document(
        id=8, access_hash=0, file_reference=b"", date=None, mime_type="application/pdf", size=10, dc_id=2,
        attributes=list(attributes)))


def _name(name):
    return types.DocumentAttributeFilename(file_name=name)


def _stamp():
    return WatermarkRemovalFilter(remove_watermark=False, stamp_watermark=True)


def _chain():
    return CompositeMessageFilter([
        _stamp(), RestrictSavingContentBypassFilter(), DocumentFilenameFilter(suffix="@me", remove=["@donor"])])


def _run(chain, post):
    return run(chain.process(post, events.NewMessage.Event))


@pytest.mark.parametrize("media", [_photo(), _file(_name("a.pdf"))])
def test_an_open_sources_original_goes_after_one_round(strict_media, media):
    client = _Client()
    _, post = _run(_chain(), _post(client, media))
    assert post.media is media
    assert client.calls == ROUND


def test_the_next_filter_and_target_try_the_file_once(strict_media):
    """Not another 20 minutes each: a video both stamped and renamed, then the second target."""
    client = _Client()
    video = _file(types.DocumentAttributeVideo(duration=5, w=10, h=10), _name("a.mp4"))
    chain = _chain()
    _run(chain, _post(client, video))
    assert client.calls == ROUND + 1
    _, post = _run(chain, _post(client, video))
    assert client.calls == ROUND + 3
    assert post.media is video


def test_an_album_takes_one_round_not_one_for_each_file(strict_media):
    client, chain = _Client(), _stamp()
    album = [_post(client, _photo(i)) for i in range(1, 11)]
    for i, item in enumerate(album, 1):
        item.id, item.grouped_id = i, 55
    _, sent = run(chain.process(album, events.Album.Event))
    assert client.calls == ROUND + 9
    assert [m.media.photo.id for m in sent] == list(range(1, 11))


def test_the_file_is_remembered_for_a_day(strict_media, monkeypatch):
    client, chain = _Client(), _stamp()
    _run(chain, _post(client, _photo()))
    later = time() + 25 * 3600
    monkeypatch.setattr(_media.time, "time", lambda: later)
    _run(chain, _post(client, _photo()))
    assert client.calls == 2 * ROUND


def test_a_remembered_file_still_waits_out_the_network(strict_media):
    """One attempt is for Telegram's refusal, not for a dropped connection."""
    chain = _stamp()
    _run(chain, _post(_Client(), _photo()))

    client = _Client(ConnectionError("down"))
    with pytest.raises(MediaDownloadError):
        _run(chain, _post(client, _photo()))
    assert client.calls == ROUND


def test_a_protected_source_is_still_retried_in_full(strict_media):
    client = _Client()
    for rounds in (1, 2):
        with pytest.raises(MediaDownloadError):
            _run(_chain(), _post(client, _photo(), protected=True))
        assert client.calls == ROUND * rounds


def test_a_protected_sources_refused_file_is_told_from_an_outage(strict_media):
    """The replay skips the first after one more round; refused the next post too, it's
    Telegram that is down: that one is retried in full."""
    first, second = _post(_Client(), _photo(1), protected=True), _post(_Client(), _photo(2), protected=True)
    second.id = 2
    with pytest.raises(_media.FileNotServedError):
        _run(_chain(), first)
    for _ in range(2):
        with pytest.raises(MediaDownloadError) as e:
            _run(_chain(), second)
        assert not isinstance(e.value, _media.FileNotServedError)


@pytest.mark.parametrize("protect", ["message", "unknown chat"])
def test_a_post_not_known_to_be_open_is_still_retried(strict_media, protect):
    post = _post(_Client(), _photo())
    if protect == "message":
        post.noforwards = True
    else:
        post._chat = None
    with pytest.raises(MediaDownloadError):
        _run(_stamp(), post)


@pytest.mark.parametrize("attributes", [
    [_name("a @donor.pdf")],
    [_name("a.mp3"), types.DocumentAttributeAudio(duration=3, title="@donor talk")],
    [_name("a.mp3"), types.DocumentAttributeAudio(duration=3, performer="@donor")],
])
def test_a_file_with_the_sources_mark_doesnt_go_as_it_is(strict_media, attributes):
    client = _Client()
    for rounds in (1, 2):
        with pytest.raises(MediaDownloadError) as e:
            _run(_chain(), _post(client, _file(*attributes)))
        assert e.value.message_id == 1
        assert client.calls == ROUND * rounds


def test_a_lost_network_isnt_the_files_fault(strict_media):
    with pytest.raises(MediaDownloadError):
        _run(_stamp(), _post(_Client(ConnectionError("down")), _photo()))


def test_a_round_mostly_without_network_isnt_the_files_fault(strict_media):
    client = _Client(*[ConnectionError("down")] * (ROUND - 1), NOT_SERVED)
    with pytest.raises(MediaDownloadError):
        _run(_stamp(), _post(client, _photo()))
    assert client.calls == ROUND
    assert not _media._not_served


@pytest.mark.parametrize("media", [
    _photo(), _file(types.DocumentAttributeVideo(duration=5, w=10, h=10), _name("a.mp4")),
])
def test_the_original_doesnt_go_with_the_watermark_to_remove(strict_media, media):
    client = _Client()
    for rounds in (1, 2):
        with pytest.raises(MediaDownloadError):
            _run(WatermarkRemovalFilter(remove_watermark=True, stamp_watermark=True), _post(client, media))
        assert client.calls == ROUND * rounds


def test_a_marked_file_of_an_album_gets_a_round_of_its_own(strict_media):
    """The file before it, without the mark, was refused first."""
    tried = []

    class Counting(_Client):
        async def download_media(self, message, file):
            tried.append(message.id)
            return await super().download_media(message, file)

    client, chain = Counting(), _chain()
    for _ in range(2):
        album = [_post(client, _file(_name("a.pdf"))), _post(client, _file(_name("b @donor.pdf")))]
        for i, item in enumerate(album, 1):
            item.id, item.grouped_id = i, 55
        with pytest.raises(MediaDownloadError):
            run(chain.process(album, events.Album.Event))
    assert (tried.count(1), tried.count(2)) == (ROUND + 1, ROUND * 2)


def _next_post(client, post_id):
    post = _post(client, _photo(post_id))
    post.id = post_id
    return post


def test_files_refused_post_after_post_are_an_outage(strict_media):
    """Retried as before, not sent without the stamp one after another."""
    chain = _stamp()
    _run(chain, _next_post(_Client(), 1))
    for post_id in (2, 2, 3):
        client = _Client()
        with pytest.raises(MediaDownloadError):
            _run(chain, _next_post(client, post_id))
        assert client.calls == ROUND


def test_a_file_given_in_between_ends_the_outage(strict_media):
    class Giving(_Client):
        async def download_media(self, message, file):
            return b"jpg"

    chain = _stamp()
    _run(chain, _next_post(_Client(), 1))
    run(_media.download_media_with_retry(_next_post(Giving(), 2), file=bytes))
    post = _next_post(_Client(), 3)
    assert _run(chain, post)[1].media is post.media


def test_a_post_edited_since_gets_a_whole_round(strict_media):
    """Its file may be another one."""
    client, chain = _Client(), _stamp()
    _run(chain, _post(client, _photo()))
    edited = _post(client, _photo(99))
    edited.edit_date = datetime.now(timezone.utc) + timedelta(seconds=5)
    _run(chain, edited)
    assert client.calls == 2 * ROUND
