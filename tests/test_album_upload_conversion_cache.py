"""_send_album: a re-uploaded album item (`InputMediaUploaded*`, the same
handle for every target of a fan-out) is converted by UploadMediaRequest once,
not once per target — and afresh after a FileReferenceExpiredError."""

import asyncio

import pytest
from telethon import errors, functions, types

from telemirror._patch import sending


class _Client:
    def __init__(self, expire_once=False):
        self.uploads = 0
        self.media = []
        self.expire_once = expire_once
        self.error = errors.FileReferenceExpiredError

    async def get_input_entity(self, entity):
        return types.InputPeerChannel(entity, 0)

    async def _file_to_media(self, file, **kw):
        return None, file, None

    def _get_response_message(self, random_ids, result, entity):
        return ["sent"] * len(random_ids)

    async def __call__(self, request):
        if isinstance(request, functions.messages.UploadMediaRequest):
            self.uploads += 1
            self.media.append(request.media)
            if isinstance(request.media, types.InputMediaUploadedDocument):
                return types.MessageMediaDocument(
                    document=types.Document(id=self.uploads, access_hash=0, file_reference=b"r", date=None,
                                            mime_type=request.media.mime_type, size=1, dc_id=1, attributes=[]))
            return types.MessageMediaPhoto(
                photo=types.Photo(id=self.uploads, access_hash=0, file_reference=b"r",
                                  date=None, sizes=[], dc_id=1))
        if self.expire_once:
            self.expire_once = False
            raise self.error(request)
        return object()


def _album():
    return [types.InputMediaUploadedPhoto(file=types.InputFile(id=i, parts=1, name="p.jpg", md5_checksum=""))
            for i in (101, 102)]


@pytest.fixture(autouse=True)
def _empty_cache(monkeypatch):
    monkeypatch.setattr(sending, "_uploaded_album_media", sending.LRUCache(capacity=64))


def test_targets_of_one_fan_out_share_the_conversion():
    client, files = _Client(), _album()
    for target in (1, 2, 3):
        asyncio.run(sending._send_album(client, target, files, caption=["", ""], formatting_entities=[[], []]))
    assert client.uploads == 2


def test_an_expired_reference_drops_the_conversion():
    client, files = _Client(), _album()
    asyncio.run(sending._send_album(client, 1, files, caption=["", ""], formatting_entities=[[], []]))
    client.expire_once = True
    with pytest.raises(errors.FileReferenceExpiredError):
        asyncio.run(sending._send_album(client, 2, files, caption=["", ""], formatting_entities=[[], []]))
    asyncio.run(sending._send_album(client, 2, files, caption=["", ""], formatting_entities=[[], []]))
    assert client.uploads == 4


def test_an_expired_album_item_is_a_file_reference_expired_error():
    """SendMultiMedia names the stale item (FILE_REFERENCE_<n>_EXPIRED), which
    Telethon leaves a plain BadRequestError: the conversion is dropped all the
    same, and the callers' refetch-and-retry gets FileReferenceExpiredError."""
    client, files = _Client(), _album()
    asyncio.run(sending._send_album(client, 1, files, caption=["", ""], formatting_entities=[[], []]))
    client.expire_once = True
    client.error = lambda request: errors.BadRequestError(request, "FILE_REFERENCE_1_EXPIRED")
    with pytest.raises(errors.FileReferenceExpiredError):
        asyncio.run(sending._send_album(client, 2, files, caption=["", ""], formatting_entities=[[], []]))
    asyncio.run(sending._send_album(client, 2, files, caption=["", ""], formatting_entities=[[], []]))
    assert client.uploads == 4


def test_another_bad_request_keeps_the_conversion():
    client, files = _Client(), _album()
    asyncio.run(sending._send_album(client, 1, files, caption=["", ""], formatting_entities=[[], []]))
    client.expire_once = True
    client.error = lambda request: errors.BadRequestError(request, "MEDIA_INVALID")
    with pytest.raises(errors.BadRequestError) as caught:
        asyncio.run(sending._send_album(client, 2, files, caption=["", ""], formatting_entities=[[], []]))
    assert not isinstance(caught.value, errors.FileReferenceExpiredError)
    assert client.uploads == 2


def test_a_reuploaded_silent_video_stays_a_video():
    """Without the flag Telegram makes it a GIF, which an album can't hold
    (MediaInvalidError: the whole album lost)."""
    client = _Client()
    files = [
        types.InputMediaUploadedDocument(
            file=types.InputFile(id=i, parts=1, name="f", md5_checksum=""), mime_type=mime, attributes=[])
        for i, mime in ((201, "video/mp4"), (202, "audio/mpeg"))
    ]
    asyncio.run(sending._send_album(client, 1, files, caption=["", ""], formatting_entities=[[], []]))
    assert [bool(m.nosound_video) for m in client.media] == [True, False]
