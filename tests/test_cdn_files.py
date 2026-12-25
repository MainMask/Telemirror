"""Files Telegram serves from a CDN, and connections to another data center:
neither may hang a replay. Telethon's handshake with a CDN never gets an
answer and has no time limit (2026-12-15: a sticker stopped a replay for hours)."""

import asyncio
import contextlib
import logging
from time import monotonic

import pytest
from telethon import TelegramClient, errors, events
from telethon.client import users
from telethon.tl import functions, types

from telemirror import past
from telemirror.messagefilters import DocumentFilenameFilter, RestrictSavingContentBypassFilter
from telemirror.messagefilters.base import FilterAction
from telemirror.messagefilters._media import CdnFileError, download_media_with_retry
from telemirror.misc import telegram_client
from telemirror.misc.telegram_client import CdnRedirectError, build_telegram_client, is_collapsed_server_error
from tests.conftest import make_message, run

LOG = logging.getLogger("test.cdn")
SET = types.InputStickerSetID(id=5, access_hash=6)


def _client():
    return build_telegram_client("", 12345, "hash", connection_retries=1, retry_delay=0)


def test_a_cdn_redirect_fails_at_once():
    async def go():
        client = _client()

        async def call(sender, request, *a, **kw):
            return types.upload.FileCdnRedirect(
                dc_id=203, file_token=b"t", encryption_key=b"k" * 32, encryption_iv=b"i" * 16, file_hashes=[])

        client._call = call
        location = types.InputDocumentFileLocation(id=1, access_hash=2, file_reference=b"", thumb_size="")
        await asyncio.wait_for(client._download_file(location, bytes), 2)

    with pytest.raises(CdnRedirectError):
        run(go())


class _Sender:
    """MTProtoSender whose handshake takes `handshake` seconds."""

    made: list = []
    handshake = 60.0

    def __init__(self, auth_key, *, loggers):
        self.closed = False
        self.made.append(self)

    async def connect(self, connection):
        await asyncio.sleep(self.handshake)

    async def send(self, request):
        pass

    async def disconnect(self):
        self.closed = True


@pytest.fixture
def senders(monkeypatch):
    monkeypatch.setattr(telegram_client, "_DC_CONNECT_TIMEOUT_SEC", 0.1)
    monkeypatch.setattr(telegram_client, "MTProtoSender", _Sender)
    monkeypatch.setattr(_Sender, "made", [])
    return _Sender


def _dc_client():
    client = _client()

    async def dc(dc_id, cdn=False):
        return types.DcOption(id=dc_id, ip_address="127.0.0.1", port=1)

    async def answer(sender, request, *a, **kw):
        return types.auth.ExportedAuthorization(id=1, bytes=b"")

    client._get_dc, client._real_call = dc, answer
    return client


def test_a_silent_data_center_times_out_and_is_hung_up(senders, monkeypatch):
    with pytest.raises(asyncio.TimeoutError) as e:
        run(asyncio.wait_for(_dc_client()._borrow_exported_sender(4), 2))
    assert "data center 4" in str(e.value)
    assert [s.closed for s in senders.made] == [True]


def test_waiting_for_another_data_centers_turn_isnt_its_silence(senders, monkeypatch):
    monkeypatch.setattr(senders, "handshake", 0.07)  # two in turn are over the limit, each is within it
    monkeypatch.setattr(TelegramClient, "_call", lambda self, *a, **kw: self._real_call(*a, **kw))

    async def go():
        client = _dc_client()
        return await asyncio.gather(client._borrow_exported_sender(4), client._borrow_exported_sender(2))

    run(go())
    assert [s.closed for s in senders.made] == [False, False]


class _Refusing:
    """A connection on which Telegram answers every request with ``error``."""

    def __init__(self, error):
        self.error, self.asked = error, 0

    def send(self, request, ordered=False):
        self.asked += 1
        answer = asyncio.get_running_loop().create_future()
        answer.set_exception(self.error)
        return answer


@pytest.mark.parametrize("error, name", [
    (errors.FloodWaitError(request=None, capture=7), "FloodWaitError"),
    (errors.SlowModeWaitError(request=None, capture=7), "SlowModeWaitError"),
    (errors.RpcCallFailError(request=None), "RpcCallFailError"),
    (errors.TimedOutError(request=None, message="Timeout"), "TimedOutError"),
])
def test_a_request_given_up_on_says_what_telegram_answered(monkeypatch, error, name):
    """Still the ValueError the retries know, no longer without the reason."""
    async def no_wait(_):
        pass

    async def go():
        client, sender = _client(), _Refusing(error)
        monkeypatch.setattr(users.asyncio, "sleep", no_wait)
        with pytest.raises(ValueError) as e:
            await client._call(sender, functions.help.GetConfigRequest())
        return e.value, sender.asked

    raised, asked = run(go())
    assert is_collapsed_server_error(raised) and name in str(raised)
    assert asked == 6


@pytest.mark.parametrize("error", [
    errors.FloodWaitError(request=None, capture=301), errors.SlowModeWaitError(request=None, capture=301),
    errors.FileReferenceExpiredError(request=None)])
def test_a_long_flood_and_other_errors_are_raised_as_they_are(error):
    async def go():
        await _client()._call(_Refusing(error), functions.help.GetConfigRequest())

    with pytest.raises(type(error)):
        run(go())


def test_only_answers_to_the_works_requests_are_progress(monkeypatch):
    """The watchdog's and telethon's own updates requests go on beside a hang."""
    async def answer(self, sender, request, *a, **kw):
        if isinstance(request, functions.upload.SaveBigFilePartRequest):
            raise ValueError("Request was unsuccessful 6 time(s)")

    monkeypatch.setattr(TelegramClient, "_call", answer)

    async def moved(request):
        client = _client()
        client.progress_at = 0
        with contextlib.suppress(ValueError):
            await client._call(None, request)
        return client.progress_at > 0

    assert run(moved(functions.upload.GetFileRequest(None, 0, 1)))
    assert not run(moved(functions.updates.GetStateRequest()))
    assert not run(moved(functions.upload.SaveBigFilePartRequest(1, 0, 1, b"")))


class _CdnClient:
    """Its downloads are all redirected to a CDN; `sticker_set` is what the set's request gives."""

    def __init__(self, sticker_set=None):
        self.sticker_set = sticker_set
        self.downloads = 0

    async def download_media(self, message, file):
        self.downloads += 1
        raise CdnRedirectError("CDN 203")

    async def __call__(self, request):
        assert isinstance(request, functions.messages.GetStickerSetRequest) and request.stickerset == SET
        if isinstance(self.sticker_set, Exception):
            raise self.sticker_set
        return self.sticker_set


class _NoForwards:
    noforwards = True


def _document(id=1, reference=b"message", sticker_set=SET):
    attributes = [types.DocumentAttributeFilename("sticker.webm")]
    if sticker_set is not None:
        attributes.append(types.DocumentAttributeSticker(alt="x", stickerset=sticker_set))
    return types.Document(id=id, access_hash=9, file_reference=reference, date=None, mime_type="video/webm",
                          size=10, dc_id=2, attributes=attributes)


def _set_of(*documents):
    return types.messages.StickerSet(set=None, packs=[], keywords=[], documents=list(documents))


def _message(client, document):
    msg = make_message(media=types.MessageMediaDocument(document=document))
    msg._chat = _NoForwards()
    msg._client = client
    return msg


def _filter(client, document):
    return run(RestrictSavingContentBypassFilter()._process_message(
        _message(client, document), events.NewMessage.Event))


def test_a_cdn_file_isnt_retried():
    client = _CdnClient()
    message = _message(client, _document())
    with pytest.raises(CdnFileError) as e:
        run(download_media_with_retry(message, file=bytes))
    assert client.downloads == 1 and e.value.message_id == message.id


def test_a_cdn_sticker_is_sent_from_its_set(strict_media):
    _, sent = _filter(_CdnClient(_set_of(_document(id=2), _document(reference=b"set"))), _document())
    assert sent.media == types.InputMediaDocument(
        id=types.InputDocument(id=1, access_hash=9, file_reference=b"set"))


@pytest.mark.parametrize("sticker_set, document", [
    (None, _document(sticker_set=None)),  # not a sticker
    (None, _document(sticker_set=types.InputStickerSetEmpty())),
    (_set_of(_document(id=2)), _document()),  # removed from its set
    (errors.StickersetInvalidError(request=None), _document()),
    (errors.BadRequestError(request=None, message="X"), _document()),
])
def test_another_cdn_file_is_told_to_the_replay(strict_media, sticker_set, document):
    with pytest.raises(CdnFileError):
        _filter(_CdnClient(sticker_set), document)


def test_an_unprotected_cdn_file_is_sent_as_it_is(strict_media):
    """It needs no download: only its new name is lost, not the post."""
    document = _document(sticker_set=None)
    document.attributes = [types.DocumentAttributeFilename("book.pdf")]
    action, sent = run(DocumentFilenameFilter(suffix="ours")._process_message(
        _message(_CdnClient(), document), events.NewMessage.Event))
    assert action is FilterAction.CONTINUE and sent.media.document is document


class _Notices(list):
    fails = 0

    async def send(self, text, markup=None):
        self.append(text)
        self.fails -= 1
        return self.fails < 0


@pytest.fixture
def notices(monkeypatch):
    sent = _Notices()
    monkeypatch.setattr(past.BotNotifier, "from_env", classmethod(lambda cls, key=None, kind="live": sent))
    return sent


def test_the_skipped_posts_notice_names_the_cdn(notices):
    run(past._notify_skipped(-1001, 7, "past", LOG, error=CdnFileError("cdn", message_id=7)))
    assert len(notices) == 1 and "CDN" in notices[0]


class _Working:
    def __init__(self):
        self.progress_at = monotonic()


def _watch(monkeypatch, answers, seconds=0.3):
    """The watch over a replay that Telegram answers at each of `answers` (seconds)."""
    monkeypatch.setattr(past, "_STUCK_AFTER", 0.1)
    monkeypatch.setattr(past, "_STUCK_CHECK_EVERY", 0.01)

    async def go():
        client = _Working()
        watch = asyncio.create_task(past._notify_stuck(client, LOG))
        at = 0
        for answer in answers:
            await asyncio.sleep(answer - at)
            client.progress_at = monotonic()
            at = answer
        await asyncio.sleep(seconds - at)
        assert not watch.done()
        watch.cancel()
        await asyncio.gather(watch, return_exceptions=True)

    run(go())


def test_a_stuck_replay_is_told_once(monkeypatch, notices):
    _watch(monkeypatch, [])
    assert len(notices) == 1 and "стоит на месте" in notices[0]


def test_a_replay_stuck_again_is_told_again(monkeypatch, notices):
    _watch(monkeypatch, [0.2], seconds=0.4)
    assert len(notices) == 2


def test_a_notice_that_didnt_go_is_sent_again(monkeypatch, notices, caplog):
    notices.fails = 2
    _watch(monkeypatch, [])
    assert len(notices) == 3 and "could not tell the admins" in caplog.text


def test_a_working_replay_isnt_called_stuck(monkeypatch, notices):
    _watch(monkeypatch, [n / 25 for n in range(1, 8)])
    assert notices == []
