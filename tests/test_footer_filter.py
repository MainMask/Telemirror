"""``footer:`` (FooterFilter): the footer after a post's text, apart by an empty
line; alone on a post without text (not on a sticker, a poll…); on an album's item with text, else its first."""

import pytest
from telethon import events
from telethon.tl import types

from telemirror.messagefilters.messagefilters import FooterFilter
from tests.conftest import entity_text, make_message, run

FOOTER = FooterFilter("🤝 [OTC](https://t.me/otc) | ⭐️ [Звёзды](https://t.me/stars)")


def _links(message):
    return [(entity_text(message, e), e.url) for e in message.entities if isinstance(e, types.MessageEntityTextUrl)]


def test_after_the_text():
    message = make_message("**пост**", entities=[types.MessageEntityBold(offset=2, length=4)])
    message.message = "**пост**"

    _, out = run(FOOTER.process(message, events.NewMessage.Event))

    assert out.message == "**пост**\n\n🤝 OTC | ⭐️ Звёзды"
    assert entity_text(out, out.entities[0]) == "пост"  # its own entity untouched
    assert _links(out) == [("OTC", "https://t.me/otc"), ("Звёзды", "https://t.me/stars")]


def test_alone_on_a_post_without_text():
    _, out = run(FOOTER.process(make_message("", media=types.MessageMediaPhoto()), events.NewMessage.Event))

    assert out.message == "🤝 OTC | ⭐️ Звёзды"
    assert _links(out) == [("OTC", "https://t.me/otc"), ("Звёзды", "https://t.me/stars")]


def _document(*attributes):
    return types.MessageMediaDocument(document=types.Document(
        id=1, access_hash=1, file_reference=b"", date=None, mime_type="", size=1, dc_id=2,
        attributes=list(attributes)))


@pytest.mark.parametrize("media", [
    _document(types.DocumentAttributeSticker(alt="🙂", stickerset=types.InputStickerSetEmpty())),
    _document(types.DocumentAttributeVideo(duration=1, w=1, h=1, round_message=True)),
    types.MessageMediaPoll(
        poll=types.Poll(id=1, question=types.TextWithEntities("?", []), answers=[], hash=0),
        results=types.PollResults()),
    types.MessageMediaDice(value=1, emoticon="🎲"),
])
def test_none_on_media_without_a_caption(media):
    _, out = run(FOOTER.process(make_message("", media=media), events.NewMessage.Event))

    assert out.message == ""


def test_alone_on_an_edit_that_keeps_the_copys_media():
    """An edit took the caption off: the copy's media is kept (none in the edit)."""
    _, out = run(FOOTER.process(make_message("", media=None), events.MessageEdited.Event))

    assert out.message == "🤝 OTC | ⭐️ Звёзды"


def test_alone_on_a_video_without_text():
    media = _document(types.DocumentAttributeVideo(duration=1, w=1, h=1))

    _, out = run(FOOTER.process(make_message("", media=media), events.NewMessage.Event))

    assert out.message == "🤝 OTC | ⭐️ Звёзды"


@pytest.mark.parametrize("texts, with_footer", [(["", "подпись", ""], 1), (["", "", ""], 0)])
def test_on_an_albums_item_with_text_else_its_first(texts, with_footer):
    album = [make_message(t, media=types.MessageMediaPhoto()) for t in texts]

    _, out = run(FOOTER.process(album, events.Album.Event))

    assert [m.message.endswith("⭐️ Звёзды") for m in out] == [i == with_footer for i in range(3)]


def test_braces_are_refused():
    with pytest.raises(ValueError, match="aren't allowed"):
        FooterFilter("{message_text}")


def test_an_edit_of_a_sticker_gives_it_no_footer():
    """Its copy's media is dropped for the edit: the footer would take it for a caption one's."""
    import logging

    from telemirror.directions import DirectionConfig
    from telemirror.mirroring import EventProcessor
    from telemirror.storage import InMemoryDatabase, MirrorMessage

    class _Client:
        edits: list = []

        async def edit_message(self, **kw):
            self.edits.append(kw)

    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(100, -1001, 500, -1002)]))
    client = _Client()
    proc = EventProcessor(
        chat_mapping={-1001: {-1002: [DirectionConfig(disable_delete=False, disable_edit=False,
                                                      filters=FooterFilter("🤝 [OTC](https://t.me/otc)"))]}},
        database=db, client=client, logger=logging.getLogger("test.footer"),
    )
    sticker = types.Message(id=100, peer_id=types.PeerChannel(1001), message="", media=types.MessageMediaDocument(
        document=_document(types.DocumentAttributeSticker(alt="", stickerset=types.InputStickerSetEmpty()))))

    run(proc.edit_message(-1001, sticker, "link"))

    assert client.edits == []


_STICKER = types.DocumentAttributeSticker(alt="🙂", stickerset=types.InputStickerSetEmpty())


@pytest.mark.parametrize("media, footer", [
    (types.InputFile(id=1, parts=1, name="photo.jpg", md5_checksum=""), True),
    (types.InputFileBig(id=1, parts=1, name="photo.jpg"), True),
    (types.InputMediaUploadedDocument(
        file=types.InputFile(id=1, parts=1, name="v.mp4", md5_checksum=""), mime_type="video/mp4",
        attributes=[types.DocumentAttributeVideo(duration=1, w=1, h=1)]), True),
    (types.InputMediaUploadedDocument(
        file=types.InputFile(id=1, parts=1, name="s.webp", md5_checksum=""), mime_type="image/webp",
        attributes=[_STICKER]), False),
])
def test_on_media_a_reuploading_filter_left(media, footer):
    """WatermarkRemovalFilter, RestrictSavingContentBypassFilter… run before it: their upload handle."""
    _, out = run(FOOTER.process(make_message("", media=media), events.NewMessage.Event))

    assert (out.message == "🤝 OTC | ⭐️ Звёзды") is footer
