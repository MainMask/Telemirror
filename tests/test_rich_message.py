"""Rich posts (``Message.rich_message``, ``telemirror.richmessage``): copied as
one with Telegram Premium, as a regular post without (RICH_MESSAGE_UNSUPPORTED);
seen by the skip filters and the dedup; their links rewritten, at the first
send and by the history's link pass. Samples: three real posts (tests/fixtures/rich)."""

import asyncio
import dataclasses
import logging
from pathlib import Path

import pytest
from telethon import errors, events, utils
from telethon.extensions import BinaryReader
from telethon.tl import functions, types

import telemirror.mirroring as mirroring
from telemirror import past
from telemirror._patch import sending
from telemirror.dedup import fingerprint
from telemirror.directions import DirectionConfig
from telemirror.messagefilters.messagefilters import FooterFilter
from telemirror.messagefilters import (
    EmptyMessageFilter,
    FilterAction,
    ForwardFormatFilter,
    FilterResult,
    KeywordReplaceFilter,
    MessageFilter,
    SkipWithKeywordsFilter,
    SkipWithUrlFilter,
    StripFooterFilter,
    UrlMessageFilter,
)
from telemirror.mirroring import EventProcessor
from telemirror.misc.links import private_message_link
from telemirror.richmessage import (
    TEXT_LIMIT, flat_parts, flatten, links_of, media_key, text_edits, text_of, text_parts, to_input, urls_of, walk,
)
from telemirror.storage import InMemoryDatabase, MirrorMessage
from tests.conftest import run

FIXTURES = Path(__file__).parent / "fixtures" / "rich"
SOURCE = -1002307710800
TARGET = -1004334663547
FALLBACK = "https://t.me/fallback"
UNSUPPORTED = errors.BadRequestError(None, "RICH_MESSAGE_UNSUPPORTED")


def sample(name: str) -> types.Message:
    """olimp_75836: 87 blocks, 5 photos, 6 tables, custom emoji, links;
    bazza_4350: one paragraph of 7922 characters; gift_podarki_7377: a photo,
    a paragraph ending in three link buttons («pills»: OTC, VPN, Звёзды)."""
    return BinaryReader((FIXTURES / f"{name}.tl").read_bytes()).tgread_object()


def _cfg(filters=None, **kw):
    return DirectionConfig(
        disable_delete=False, disable_edit=False, filters=filters or EmptyMessageFilter(),
        fallback_link_url=FALLBACK, **kw,
    )


def _processor(db, client=None, filters=None):
    return EventProcessor(
        chat_mapping={SOURCE: {TARGET: [_cfg(filters)]}},
        database=db, client=client or _Client(), logger=logging.getLogger("test.rich"),
    )


class _Client:
    """Telegram for the processor: UploadMedia gives a new photo per upload,
    edits and copies (`copies`: mirror id → Message) are kept."""

    def __init__(self, copies=None):
        self.requests: list = []
        self.copies = copies or {}
        self.fetched: list = []

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, functions.messages.UploadMediaRequest):
            return types.MessageMediaPhoto(photo=_photo(9000 + len(self.requests)))
        return None

    async def get_messages(self, chat, ids):
        self.fetched.append(ids)
        if isinstance(ids, list):
            return [self.copies.get(i) for i in ids]
        return self.copies.get(ids)

    async def edit_message(self, entity, message, text=None, formatting_entities=None, **kw):
        self.requests.append(("edit", message, text, formatting_entities))


def _photo(photo_id):
    return types.Photo(id=photo_id, access_hash=1, file_reference=b"r", date=None, sizes=[], dc_id=2)


class _Stamp(MessageFilter):
    """A re-uploading filter (as WatermarkRemovalFilter's stamp): a photo
    becomes an upload handle."""

    async def _process_message(self, message, event_type):
        if isinstance(message.media, types.MessageMediaPhoto):
            message.media = types.InputFile(id=message.media.photo.id, parts=1, name="p.jpg", md5_checksum="")
        return FilterResult(FilterAction.CONTINUE, message)


class _Sent:
    """`mirroring.send_message`: a rich post refused (no Premium) or kept, a
    regular part kept; each gets ids from 100 on."""

    def __init__(self, premium: bool):
        self.premium = premium
        self.calls: list = []
        self.replies: list = []  # each regular part's reply_to
        self.ids = 100

    async def __call__(self, client, entity, message, formatting_entities=None, file=None, **kw):
        assert isinstance(message, types.Message) or kw["link_preview"] is False  # none in a rich post
        if isinstance(message, types.Message) and message.rich_message is not None:
            if not self.premium:
                raise UNSUPPORTED
            self.calls.append(("rich", message.rich_message))
            return self._msg()
        self.calls.append((message, formatting_entities, file))
        self.replies.append(kw.get("reply_to"))
        return [self._msg() for _ in file] if isinstance(file, list) else self._msg()

    def _msg(self):
        self.ids += 1
        return types.Message(id=self.ids, peer_id=types.PeerChannel(1), message="")


# --- the post itself -------------------------------------------------------

def test_to_input_keeps_blocks_and_photos():
    olimp = sample("olimp_75836")
    blocks = len(olimp.rich_message.blocks)
    photo_ids = {b.photo_id for b in walk(olimp.rich_message.blocks) if isinstance(b, types.PageBlockPhoto)}

    sent = to_input(olimp.rich_message)

    assert len(sent.blocks) == blocks
    assert sum(isinstance(b, types.PageBlockTable) for b in sent.blocks) == 6
    assert {p.id for p in sent.photos} == photo_ids and len(sent.photos) == 5
    assert all(isinstance(p, types.InputPhoto) for p in sent.photos)
    assert to_input(sample("bazza_4350").rich_message).blocks[0].text is not None


@pytest.mark.parametrize("auto", [
    types.TextMention, types.TextHashtag, types.TextCashtag, types.TextBotCommand, types.TextAutoUrl,
    types.TextAutoEmail, types.TextAutoPhone, types.TextBankCard, types.TextTonAddress,
])
def test_to_input_sends_what_telegram_marks_itself_as_its_text(auto):
    marked = auto(text=types.TextPlain("x"))
    rich = _rich(
        types.PageBlockParagraph(text=marked),
        types.PageBlockParagraph(text=types.TextConcat(texts=[types.TextPlain("a "), marked])),
    )

    alone, among = to_input(rich).blocks

    assert alone.text == types.TextPlain("x")
    assert among.text.texts == [types.TextPlain("a "), types.TextPlain("x")]


def test_to_input_sends_a_posts_hashtag_as_its_text():
    """bazza_4350, refused with its TextHashtag: RICH_MESSAGE_RICH_TEXT_INVALID."""
    rich = sample("bazza_4350").rich_message
    text = flatten(rich)[0]

    to_input(rich)

    assert not [n for n in walk(rich.blocks) if isinstance(n, types.TextHashtag)]
    assert flatten(rich)[0] == text


def test_flatten_makes_a_regular_post():
    olimp = sample("olimp_75836")
    text, entities = flatten(olimp.rich_message)
    surrogate = utils.add_surrogate(text)

    def covered(e):
        return utils.del_surrogate(surrogate[e.offset:e.offset + e.length])

    assert text.startswith("ЗИМНЯЯ КАПСУЛА ЕБЫРЯ ПРИВАТКИ\n")
    assert covered(entities[0]) == "ЗИМНЯЯ КАПСУЛА ЕБЫРЯ ПРИВАТКИ"
    assert isinstance(entities[0], types.MessageEntityBold)
    assert "Верхняя одежда | Бежевый пуховик BAON" in text  # a table's row
    assert "1️⃣ ОБУВЬ" in text  # a custom emoji: its emoji (no Premium)
    assert not any(isinstance(e, types.MessageEntityCustomEmoji) for e in entities)
    urls = [e for e in entities if isinstance(e, types.MessageEntityTextUrl)]
    assert len(urls) == 12 and covered(urls[0]) == "Трекинговые ботинки The North Face"
    assert all(e.offset + e.length <= len(surrogate) for e in entities)


def test_text_parts_take_the_entities_in_order():
    """split_text counts entities by position: a header's (at 0, but last) too."""
    text = "HEAD\n" + "\n".join("b" * 40 for _ in range(130))
    entities = [types.MessageEntityBold(5 + i * 41, 40) for i in range(120)]
    entities.insert(99, types.MessageEntityItalic(0, 4))
    parts = text_parts(text, entities)
    assert all(len(e) <= 100 for _, e in parts) and len(parts[0][0]) > 100


def test_flat_parts_cut_the_text_and_put_photos_in_an_album():
    chunks, albums = flat_parts(_flat(sample("bazza_4350")))
    assert albums == [] and len(chunks) > 1
    assert all(len(utils.add_surrogate(t)) <= TEXT_LIMIT for t, _ in chunks)
    assert chunks[-1][0].endswith("#ИзПисемАрсенаБлизким")

    chunks, albums = flat_parts(_flat(sample("olimp_75836")))
    assert [len(a) for a in albums] == [5] and len(chunks) == 2


def _rich(*blocks, photos=(), documents=()):
    return types.RichMessage(blocks=list(blocks), photos=list(photos), documents=list(documents))


@pytest.mark.parametrize("quote", [types.PageBlockBlockquote, types.PageBlockPullquote])
@pytest.mark.parametrize("caption, text", [(types.TextEmpty(), "цитата"), (types.TextPlain("автор"), "цитата\nавтор")])
def test_a_quote_with_its_caption(quote, caption, text):
    """A quote's caption is RichText, not a PageCaption."""
    assert flatten(_rich(quote(text=types.TextPlain("цитата"), caption=caption)))[0] == text
    blocks = types.PageBlockBlockquoteBlocks(blocks=[types.PageBlockParagraph(types.TextPlain("цитата"))],
                                             caption=caption)
    assert flatten(_rich(blocks))[0] == text


def test_pills_stay_apart():
    def pill(emoji, word):
        return types.TextConcat([types.TextCustomEmoji(document_id=1, alt=emoji), types.TextPlain(f" {word}")])

    text = types.TextConcat([types.TextPlain("Пост\n\n"), pill("🤝", "OTC"), pill("🔧", "VPN"), pill("⭐️", "Звёзды")])
    assert flatten(_rich(types.PageBlockParagraph(text=text)))[0] == "Пост\n\n🤝 OTC | 🔧 VPN | ⭐️ Звёзды"


PILL_URLS = ["https://t.me/Trade_Gifts_Chat", "https://t.me/ScroogeVPNRobot", "https://t.me/Stars_Scrooge_Bot"]


def test_nested_texts_arent_pills():
    text = types.TextConcat([
        types.TextConcat([types.TextPlain("Hello "), types.TextBold(types.TextPlain("world"))]),
        types.TextConcat([types.TextPlain(" and more")]),
    ])
    assert flatten(_rich(types.PageBlockParagraph(text=text)))[0] == "Hello world and more"


def test_an_edit_of_the_style_alone_reaches_a_regular_copy():
    post = _flat(_post_with_links("https://x.y"))
    (text, entities), = flat_parts(post)[0]
    # as Telegram keeps it: a bare link it found itself, a trailing space stripped
    found = types.MessageEntityUrl(0, 1)
    same = types.Message(id=1, peer_id=types.PeerChannel(1), message=text + " ", entities=[*entities, found])
    assert text_edits(post, [same]) == []

    post.entities = [*post.entities, types.MessageEntityBold(0, 4)]
    (edit,) = text_edits(post, [same])
    assert edit[0] is same


def test_pill_buttons_keep_their_links():
    gift = sample("gift_podarki_7377")
    assert urls_of(gift.rich_message.blocks) == PILL_URLS

    text, entities = flatten(gift.rich_message)  # without Premium: words with links
    assert text.endswith("🍷\n\n🤝 OTC | 🔧 VPN | ⭐️ Звёзды")
    surrogate = utils.add_surrogate(text)
    links = [(utils.del_surrogate(surrogate[e.offset:e.offset + e.length]), e.url)
             for e in entities if isinstance(e, types.MessageEntityTextUrl)]
    assert links == list(zip(["🤝 OTC", "🔧 VPN", "⭐️ Звёзды"], PILL_URLS, strict=True))

    buttons = [n for n in walk(to_input(gift.rich_message).blocks) if isinstance(n, types.TextButton)]
    assert [b.type.url for b in buttons] == PILL_URLS  # with Premium: buttons as they are

    action, _ = run(SkipWithUrlFilter({"t.me/ScroogeVPNRobot"}).process(gift, events.NewMessage.Event))
    assert action is FilterAction.DISCARD


def test_a_button_but_a_link_one_is_sent_as_its_text():
    callback = types.TextButton(types.TextPlain("Жми"), types.InlineButtonTypeCallback(b"x"))
    link = types.TextButton(types.TextPlain("Сайт"), types.InlineButtonTypeUrl("https://x.y"))
    sent = to_input(_rich(types.PageBlockParagraph(text=types.TextConcat([callback, link]))))
    assert sent.blocks[0].text.texts == [types.TextPlain("Жми"), link]
    assert flatten(_rich(types.PageBlockParagraph(text=callback)))[0] == "Жми"


def test_albums_hold_one_kind():
    def doc(doc_id, attribute):
        return types.Document(id=doc_id, access_hash=1, file_reference=b"r", date=None, mime_type="x",
                              size=1, dc_id=2, attributes=[attribute])

    video = doc(2, types.DocumentAttributeVideo(duration=1, w=1, h=1))
    audio = doc(3, types.DocumentAttributeAudio(duration=1))
    file = doc(4, types.DocumentAttributeFilename("a.pdf"))
    photos = [_photo(i) for i in range(10, 21)]  # 11: two albums

    post = types.Message(id=1, peer_id=types.PeerChannel(1), message="",
                         rich_message=_rich(photos=photos, documents=[video, audio, file]))
    _, albums = flat_parts(post)

    assert [[f.id for f in a] for a in albums] == [
        list(range(10, 20)), [20, 2], [3], [4],
    ]


def test_a_gif_a_sticker_a_round_video_a_voice_note_go_alone():
    def doc(doc_id, *attributes):
        return types.Document(id=doc_id, access_hash=1, file_reference=b"r", date=None, mime_type="x",
                              size=1, dc_id=2, attributes=list(attributes))

    video = types.DocumentAttributeVideo(duration=1, w=1, h=1)
    gif = doc(2, video, types.DocumentAttributeAnimated())
    sticker = doc(3, types.DocumentAttributeSticker(alt="", stickerset=types.InputStickerSetEmpty()))
    round_video = doc(4, types.DocumentAttributeVideo(duration=1, w=1, h=1, round_message=True))
    voices = [doc(i, types.DocumentAttributeAudio(duration=1, voice=True)) for i in (6, 7)]
    post = types.Message(id=1, peer_id=types.PeerChannel(1), message="",
                         rich_message=_rich(photos=[_photo(10), _photo(11)],
                                            documents=[gif, sticker, round_video, doc(5, video), *voices]))

    assert [[f.id for f in a] for a in flat_parts(post)[1]] == [[10, 11, 5], [2], [3], [4], [6], [7]]


def test_a_text_the_filters_emptied_isnt_brought_back():
    post = _flat(sample("bazza_4350"))
    post.message, post.entities = "", []
    assert flat_parts(post)[0] == []


def test_a_button_row():
    callback = types.PageButton(types.TextPlain("Жми"), types.InlineButtonTypeCallback(b"x"))
    link = types.PageButton(types.TextPlain("Сайт"), types.InlineButtonTypeUrl("https://x.y"))
    rich = _rich(types.PageBlockParagraph(text=types.TextPlain("Пост")),
                 types.PageBlockButtonRow(buttons=[callback, link]),
                 types.PageBlockButtonRow(buttons=[callback]))

    assert urls_of(rich.blocks) == ["https://x.y"]
    text, entities = flatten(rich)  # without Premium: words, the link one with its link
    assert text == "Пост\nЖми | Сайт\nЖми"
    assert [e.url for e in entities if isinstance(e, types.MessageEntityTextUrl)] == ["https://x.y"]

    sent = to_input(rich)  # with Premium: the link buttons alone, a row of none left out
    assert len(sent.blocks) == 2 and sent.blocks[1].buttons == [link]


def test_skip_filters_see_a_rich_post():
    bazza, olimp = sample("bazza_4350"), sample("olimp_75836")
    assert "гендзюцу" in text_of(bazza)
    action, _ = run(SkipWithKeywordsFilter({"гендзюцу"}).process(bazza, events.NewMessage.Event))
    assert action is FilterAction.DISCARD
    action, _ = run(SkipWithKeywordsFilter({"стопслово"}).process(bazza, events.NewMessage.Event))
    assert action is FilterAction.CONTINUE

    assert "@rodos2311" in links_of(olimp)
    for blacklist in ({"www.lamoda.ru"}, {"t.me/rodos2311"}):
        action, _ = run(SkipWithUrlFilter(blacklist).process(olimp, events.NewMessage.Event))
        assert action is FilterAction.DISCARD, blacklist
    action, _ = run(SkipWithUrlFilter({"t.me/other"}).process(olimp, events.NewMessage.Event))
    assert action is FilterAction.CONTINUE


def test_copy_and_fingerprint():
    olimp = sample("olimp_75836")
    copy = _processor(None).copy_message(olimp)
    copy.rich_message.blocks.clear()
    assert len(olimp.rich_message.blocks) == 87

    assert fingerprint([sample("bazza_4350")]) is not None
    assert fingerprint([olimp]) != fingerprint([sample("bazza_4350")])


def test_send_message_sends_the_rich_post():
    class Client:
        async def get_input_entity(self, entity):
            return types.InputPeerChannel(1, 1)

        async def __call__(self, request):
            self.request = request
            return None

        def _get_response_message(self, request, result, entity):
            return "sent"

    client = Client()
    assert run(sending.send_message(client, TARGET, sample("bazza_4350"))) == "sent"
    assert client.request.message == "" and client.request.entities is None
    assert isinstance(client.request.rich_message, types.InputRichMessage)


# --- the mirror ------------------------------------------------------------

def test_with_premium_a_rich_copy_with_the_filtered_photos(monkeypatch):
    sent = _Sent(premium=True)
    monkeypatch.setattr(mirroring, "send_message", sent)
    db = run(InMemoryDatabase())
    client = _Client()
    olimp = sample("olimp_75836")
    old = [p.id for p in olimp.rich_message.photos]

    run(_processor(db, client, _Stamp()).new_message(SOURCE, olimp, "link"))

    (kind, rich), = sent.calls
    assert kind == "rich"
    new = [p.id for p in rich.photos]
    assert len(new) == 5 and not set(new) & set(old)  # each re-uploaded (UploadMedia)
    in_blocks = [b.photo_id for b in walk(rich.blocks) if isinstance(b, types.PageBlockPhoto)]
    assert set(in_blocks) == set(new)
    assert len([r for r in client.requests if isinstance(r, functions.messages.UploadMediaRequest)]) == 5
    assert [p.id for p in olimp.rich_message.photos] == old  # the source's own untouched
    (row,) = run(db.get_messages(olimp.id, SOURCE))
    assert row.source_media_id == media_key(olimp)


@pytest.mark.parametrize("recorded, uploads", [(True, 0), (False, 5)])
def test_an_edit_keeps_the_rich_copys_photos_while_the_posts_are_the_same(recorded, uploads):
    """As a regular post's caption-only edit: its photos aren't stamped and
    uploaded again. A copy with none recorded (sent before) gets them once."""
    db = run(InMemoryDatabase())
    olimp = sample("olimp_75836")
    kept = [_photo(9000 + i) for i in range(5)]
    copy = types.Message(id=500, peer_id=types.PeerChannel(1), message="",
                         rich_message=types.RichMessage(blocks=[], photos=kept, documents=[]))
    run(db.insert_batch([MirrorMessage(olimp.id, SOURCE, 500, TARGET,
                                       source_media_id=media_key(olimp) if recorded else None)]))
    client = _Client({500: copy})

    run(_processor(db, client, _Stamp()).edit_message(SOURCE, olimp, "link"))

    assert len([r for r in client.requests if isinstance(r, functions.messages.UploadMediaRequest)]) == uploads
    (edit,) = [r for r in client.requests if isinstance(r, functions.messages.EditMessageRequest)]
    assert ([p.id for p in edit.rich_message.photos] == [p.id for p in kept]) is recorded
    (row,) = run(db.get_messages(olimp.id, SOURCE))
    assert row.source_media_id == media_key(olimp)


@pytest.mark.parametrize("name, sends, rows", [
    ("bazza_4350", ["text", "text", "text"], 3),
    ("olimp_75836", ["album", "text", "text"], 5 + 2),
])
def test_without_premium_a_regular_post(monkeypatch, name, sends, rows):
    sent = _Sent(premium=False)
    monkeypatch.setattr(mirroring, "send_message", sent)
    db = run(InMemoryDatabase())
    post = sample(name)

    run(_processor(db).new_message(SOURCE, post, "link"))

    assert ["album" if isinstance(f, list) else "text" for _, _, f in sent.calls] == sends
    texts = [t for t, _, f in sent.calls if t]
    assert "\n".join(texts).replace("\n", "") == flatten(post.rich_message)[0].replace("\n", "")
    assert len(run(db.get_messages(post.id, SOURCE))) == rows


def test_without_premium_only_the_first_part_is_the_reply(monkeypatch):
    sent = _Sent(premium=False)
    monkeypatch.setattr(mirroring, "send_message", sent)
    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(3, SOURCE, 300, TARGET)]))
    bazza = sample("bazza_4350")
    bazza.reply_to = types.MessageReplyHeader(reply_to_msg_id=3)

    run(_processor(db).new_message(SOURCE, bazza, "link"))

    assert sent.replies == [300, None, None]


FOOTER = ForwardFormatFilter("{message_text}\n\n🤝 [OTC](https://t.me/otc) | ⭐️ [Звёзды](https://t.me/stars)")


def test_without_premium_the_footer_ends_the_post(monkeypatch):
    sent = _Sent(premium=False)
    monkeypatch.setattr(mirroring, "send_message", sent)
    db = run(InMemoryDatabase())

    run(_processor(db, filters=FOOTER).new_message(SOURCE, sample("bazza_4350"), "link"))

    texts = [(t, e) for t, e, _ in sent.calls]
    assert texts[0][0].startswith("Я хочу разочаровать вас.")
    last, entities = texts[-1]
    assert last.endswith("🤝 OTC | ⭐️ Звёзды")
    assert [e.url for e in entities if isinstance(e, types.MessageEntityTextUrl)] == [
        "https://t.me/otc", "https://t.me/stars",
    ]


OWN_FOOTER = FooterFilter("🤝 [OTC](https://t.me/otc) | ⭐️ [Звёзды](https://t.me/stars)")


def test_with_premium_the_footer_ends_the_rich_copy(monkeypatch):
    sent = _Sent(premium=True)
    monkeypatch.setattr(mirroring, "send_message", sent)
    bazza = sample("bazza_4350")
    blocks = len(bazza.rich_message.blocks)

    run(_processor(run(InMemoryDatabase()), filters=OWN_FOOTER).new_message(SOURCE, bazza, "link"))

    (_, rich), = sent.calls
    assert len(rich.blocks) == blocks + 1 and isinstance(rich.blocks[-1], types.PageBlockParagraph)
    assert urls_of(rich.blocks[-1:]) == ["https://t.me/otc", "https://t.me/stars"]
    assert flatten(types.RichMessage(blocks=rich.blocks[-1:], photos=[], documents=[]))[0] == "🤝 OTC | ⭐️ Звёзды"
    assert len(bazza.rich_message.blocks) == blocks  # the source's own untouched


def _filtered(filters, *blocks, photos=()):
    """A rich post through `filters` as `EventProcessor._filter` gives it
    them: its text flattened first. (the post, its blocks' text)."""
    post = _flat(types.Message(id=7, peer_id=utils.get_peer(SOURCE), message="",
                               rich_message=_rich(*blocks, photos=photos)))
    action, post = run(filters.process(post, events.NewMessage.Event))
    assert action is FilterAction.CONTINUE
    return post, flatten(post.rich_message)[0]


def _para(*texts):
    return types.PageBlockParagraph(text=texts[0] if len(texts) == 1 else types.TextConcat(list(texts)))


def test_with_premium_text_filters_change_the_rich_copy(monkeypatch):
    sent = _Sent(premium=True)
    monkeypatch.setattr(mirroring, "send_message", sent)
    bazza = sample("bazza_4350")

    run(_processor(run(InMemoryDatabase()), filters=KeywordReplaceFilter({"гендзюцу": "иллюзия"}))
        .new_message(SOURCE, bazza, "link"))

    (_, rich), = sent.calls
    text = flatten(types.RichMessage(blocks=rich.blocks, photos=[], documents=[]))[0]
    assert "иллюзия" in text and "гендзюцу" not in text
    assert "гендзюцу" in text_of(bazza)  # the source's own untouched


def test_keyword_replace_in_the_blocks():
    post, text = _filtered(
        KeywordReplaceFilter({"купить": "приобрести"}),
        types.PageBlockHeader(text=types.TextPlain("Купить сейчас")),
        _para(types.TextPlain("Где "), types.TextBold(types.TextPlain("купить")), types.TextPlain("?")),
    )
    assert text == post.message == "Приобрести сейчас\nГде приобрести?"
    assert isinstance(post.rich_message.blocks[1].text.texts[1], types.TextBold)  # its style kept


def test_url_filter_in_the_blocks():
    bad = types.PageButton(types.TextPlain("Спам"), types.InlineButtonTypeUrl("https://spam.io/x"))
    good = types.PageButton(types.TextPlain("Сайт"), types.InlineButtonTypeUrl("https://ok.io"))
    post, text = _filtered(
        UrlMessageFilter(blacklist={"spam.io"}, filter_mention={"@spammer"}),
        _para(types.TextPlain("Тут "), types.TextAutoUrl(types.TextPlain("https://spam.io/a")),
              types.TextPlain(" и spam.io/b, "), types.TextUrl(types.TextPlain("ссылка"), "https://spam.io/c", 0),
              types.TextPlain(", "), types.TextUrl(types.TextPlain("наша"), "https://ok.io", 0),
              types.TextPlain(" "), types.TextMention(types.TextPlain("@spammer"))),
        types.PageBlockButtonRow(buttons=[bad, good]),
    )
    assert text.split("\n")[0] == post.message.split("\n")[0] == "Тут *** и ***, ссылка, наша ***"
    assert urls_of(post.rich_message.blocks) == ["https://ok.io", "https://ok.io"]
    assert post.rich_message.blocks[1].buttons == [good]


def test_hidden_link_in_the_blocks():
    def link(text, url="https://spam.io/c"):
        return types.TextUrl(types.TextPlain(text), url, 0)

    args = {"blacklist": {"spam.io"}, "hidden_link": "https://t.me/ours",
            "hidden_link_rules": {"support": "https://t.me/help"}, "hidden_link_max": 2}
    bad = types.PageButton(types.TextPlain("Спам"), types.InlineButtonTypeUrl("https://spam.io/x"))
    post, text = _filtered(
        UrlMessageFilter(**args),
        _para(link("chat"), types.TextPlain(" "), link("support"), link("."), link("site", "https://ok.io")),
        types.PageBlockButtonRow(buttons=[bad]),
    )
    assert text.split("\n")[0] == "chat support.site"
    assert urls_of(post.rich_message.blocks) == ["https://t.me/ours", "https://t.me/help", "https://ok.io"]
    post, _ = _filtered(UrlMessageFilter(**args), _para(link("a"), link("b"), link("c")))
    assert urls_of(post.rich_message.blocks) == []


def test_forward_format_around_the_blocks():
    post, text = _filtered(
        ForwardFormatFilter("**Из канала**\n{message_text}\n\n[Источник](https://t.me/src)"),
        _para(types.TextPlain("Пост")),
    )
    assert text == "Из канала\nПост\nИсточник"
    head, _, tail = post.rich_message.blocks
    assert isinstance(head.text, types.TextBold) and urls_of([tail]) == ["https://t.me/src"]


@pytest.mark.parametrize("blocks, photos, kept", [
    # the tail's paragraphs go, a separator above them too
    ([_para(types.TextPlain("Пост")), types.PageBlockDivider(), _para(types.TextPlain("Подпишись @channel"))],
     (), 1),
    # a paragraph holding more than the tail stays whole
    ([_para(types.TextPlain("Пост\nПодпишись @channel"))], (), 1),
    # nothing but the tail: stays, unless the post has photos
    ([_para(types.TextPlain("Подпишись @channel"))], (), 1),
    ([types.PageBlockPhoto(photo_id=10, caption=types.PageCaption(types.TextEmpty(), types.TextEmpty())),
      _para(types.TextPlain("Подпишись @channel"))], (_photo(10),), 1),
    # a row of link buttons ending it is the tail's too (a line without a link above it isn't: as a text's)
    ([_para(types.TextPlain("Пост")), _para(types.TextPlain("Подпишись:")),
      types.PageBlockButtonRow(buttons=[
          types.PageButton(types.TextPlain("Промо"), types.InlineButtonTypeUrl("https://t.me/promo"))])], (), 2),
])
def test_strip_footer_cuts_the_last_paragraphs(blocks, photos, kept):
    post, _ = _filtered(StripFooterFilter(), *blocks, photos=photos)
    assert post.rich_message.blocks == blocks[:kept]


def _long_post(text):
    return types.Message(id=8, peer_id=utils.get_peer(SOURCE), message=text, entities=[])


def test_a_text_the_footer_takes_over_the_limit_goes_in_parts(monkeypatch):
    sent = _Sent(premium=False)
    monkeypatch.setattr(mirroring, "send_message", sent)
    db = run(InMemoryDatabase())

    run(_processor(db, filters=OWN_FOOTER).new_message(SOURCE, _long_post("x\n" * 2040), "link"))

    (first, _, _), (second, entities, _) = sent.calls
    assert len(first.message) <= TEXT_LIMIT and second.endswith("🤝 OTC | ⭐️ Звёзды")
    assert [e.url for e in entities] == ["https://t.me/otc", "https://t.me/stars"]
    assert sent.replies == [None, None]
    assert [m.mirror_id for m in run(db.get_messages(8, SOURCE))] == [101]  # the first part's, as a caption's tail


def test_an_edit_over_the_limit_edits_the_first_part():
    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(8, SOURCE, 800, TARGET)]))
    client = _Client({800: types.Message(id=800, peer_id=types.PeerChannel(1), message="old")})

    run(_processor(db, client, OWN_FOOTER).edit_message(SOURCE, _long_post("x\n" * 2040), "link"))

    ((_, copy_id, text, _),) = client.requests
    assert copy_id == 800 and len(text) <= TEXT_LIMIT and not text.endswith("Звёзды")


def test_a_skipped_rich_post_isnt_sent(monkeypatch):
    sent = _Sent(premium=True)
    monkeypatch.setattr(mirroring, "send_message", sent)
    db = run(InMemoryDatabase())

    run(_processor(db, filters=SkipWithKeywordsFilter({"гендзюцу"})).new_message(SOURCE, sample("bazza_4350"), "l"))

    assert sent.calls == []


def test_edit_of_a_rich_copy_and_of_a_regular_one():
    db = run(InMemoryDatabase())
    bazza = sample("bazza_4350")
    run(db.insert_batch([
        MirrorMessage(bazza.id, SOURCE, 500, TARGET),
        MirrorMessage(bazza.id, SOURCE, 501, TARGET, mirror_topic_id=9),  # a regular copy of three parts
        MirrorMessage(bazza.id, SOURCE, 502, TARGET, mirror_topic_id=9),
        MirrorMessage(bazza.id, SOURCE, 503, TARGET, mirror_topic_id=9),
    ]))
    rich_copy = types.Message(id=500, peer_id=types.PeerChannel(1), message="", rich_message=bazza.rich_message)
    client = _Client({500: rich_copy, **{
        i: types.Message(id=i, peer_id=types.PeerChannel(1), message="part") for i in (501, 502, 503)
    }})

    run(_processor(db, client).edit_message(SOURCE, bazza, "link"))

    (edit,) = [r for r in client.requests if isinstance(r, functions.messages.EditMessageRequest)]
    assert edit.id == 500 and isinstance(edit.rich_message, types.InputRichMessage)
    # the regular copy: each of its parts made the post's text
    chunks = flat_parts(_flat(bazza))[0]
    assert [(i, t) for _, i, t, _ in (r for r in client.requests if isinstance(r, tuple))] == [
        (i, t) for i, (t, _) in zip((501, 502, 503), chunks, strict=True)
    ]
    assert client.fetched == [500, 501, [501, 502, 503]]  # a look at each copy, then the regular one's parts


def _flat(post):
    post = EventProcessor(chat_mapping={}, database=None, client=None,
                          logger=logging.getLogger("test.rich")).copy_message(post)
    post.message, post.entities = flatten(post.rich_message)
    return post


def test_a_regular_copy_of_other_parts_isnt_edited():
    db = run(InMemoryDatabase())
    bazza = sample("bazza_4350")
    run(db.insert_batch([MirrorMessage(bazza.id, SOURCE, i, TARGET) for i in (501, 502)]))
    client = _Client({i: types.Message(id=i, peer_id=types.PeerChannel(1), message="part") for i in (501, 502)})

    run(_processor(db, client).edit_message(SOURCE, bazza, "link"))

    assert client.requests == []  # 2 parts, the post has 3 now


def test_a_text_that_outgrows_the_caption_leaves_that_part(caplog):
    db = run(InMemoryDatabase())
    post = _post_with_links("https://x.y")
    run(db.insert_batch([MirrorMessage(post.id, SOURCE, i, TARGET) for i in (501, 502)]))
    client = _Client({
        501: types.Message(id=501, peer_id=types.PeerChannel(1), message="старая подпись"),
        502: types.Message(id=502, peer_id=types.PeerChannel(1), message="старая подпись"),
    })
    post.rich_message.blocks = [_para(types.TextPlain("x" * 4000)), _para(types.TextPlain("y" * 100))]

    async def edit_message(entity, message, **kw):
        if message == 501:
            raise errors.MediaCaptionTooLongError(None)
        client.requests.append(("edit", message, kw["text"], kw["formatting_entities"]))

    client.edit_message = edit_message
    with caplog.at_level(logging.WARNING, logger="test.rich"):
        run(_processor(db, client).edit_message(SOURCE, post, "link"))

    assert [r[1] for r in client.requests] == [502] and "no longer fits" in caplog.text


def test_a_gone_copy_is_said_gone(caplog):
    db = run(InMemoryDatabase())
    bazza = sample("bazza_4350")
    run(db.insert_batch([MirrorMessage(bazza.id, SOURCE, 501, TARGET)]))
    client = _Client()

    with caplog.at_level(logging.INFO, logger="test.rich"):
        run(_processor(db, client).edit_message(SOURCE, bazza, "link"))

    assert client.requests == [] and "is gone" in caplog.text


def _post_with_links(*urls):
    blocks = [types.PageBlockParagraph(text=types.TextUrl(text=types.TextPlain(f"link {i}"), url=u, webpage_id=0))
              for i, u in enumerate(urls)]
    return types.Message(
        id=7, peer_id=utils.get_peer(SOURCE), message="",
        rich_message=types.RichMessage(blocks=blocks, photos=[], documents=[]),
    )


def test_a_pill_to_a_copied_post_is_rewritten():
    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(5, SOURCE, 500, TARGET)]))
    pill = types.TextButton(types.TextPlain("Пост"), types.InlineButtonTypeUrl(private_message_link(SOURCE, 5)))
    post = types.Message(id=7, peer_id=utils.get_peer(SOURCE), message="",
                         rich_message=_rich(types.PageBlockParagraph(text=pill)))

    run(_processor(db)._rewrite_links(post, SOURCE, TARGET, FALLBACK, {}))

    assert pill.type.url == private_message_link(TARGET, 500)


def test_links_of_a_rich_post_are_rewritten():
    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(5, SOURCE, 500, TARGET)]))
    post = _post_with_links(private_message_link(SOURCE, 5), private_message_link(SOURCE, 6))

    run(_processor(db)._rewrite_links(post, SOURCE, TARGET, FALLBACK, {}))

    assert urls_of(post.rich_message.blocks) == [private_message_link(TARGET, 500), FALLBACK]


def _link_pass(db, client, post, filters=None):
    proc = _processor(db, client, filters)
    mirrors = run(db.get_messages(post.id, SOURCE))
    return run(past._fix_rich_links(
        client, proc, logging.getLogger("test.rich"), "[EditPass]", SOURCE, TARGET, post,
        mirrors, [_cfg(filters)], {}, None, 0,
    ))


def test_link_pass_fixes_a_rich_copy():
    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(5, SOURCE, 500, TARGET), MirrorMessage(7, SOURCE, 700, TARGET)]))
    post = _post_with_links(private_message_link(SOURCE, 5))
    copy = _post_with_links(FALLBACK)  # sent before post 5 was copied
    copy.id = 700
    client = _Client({700: copy})

    assert _link_pass(db, client, post) == (1, True)
    (edit,) = client.requests
    assert urls_of(edit.rich_message.blocks) == [private_message_link(TARGET, 500)]

    client.requests.clear()
    assert _link_pass(db, client, post) == (0, True)  # now right: left as is


@pytest.mark.parametrize("filters", [
    FOOTER,
    ForwardFormatFilter("[Источник](https://t.me/src)\n{message_text}"),  # links before the post's
    UrlMessageFilter(blacklist={"example.com"}),  # the post's link cut
])
def test_link_pass_leaves_a_copy_whose_links_it_doesnt_rewrite(filters):
    """As a regular post's: a copy made before the filters changed keeps it off."""
    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(7, SOURCE, 700, TARGET)]))
    post = _post_with_links("https://example.com")
    client = _Client({700: types.Message(id=700, peer_id=types.PeerChannel(1), message="link 0")})

    assert _link_pass(db, client, post, filters) == (0, True)
    assert client.requests == [] and client.fetched == []


def test_link_pass_fixes_a_rich_copy_with_the_footer():
    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(5, SOURCE, 500, TARGET), MirrorMessage(7, SOURCE, 700, TARGET)]))
    post = _post_with_links(private_message_link(SOURCE, 5))
    copy = _post_with_links(FALLBACK)
    copy.id = 700
    _, copy = run(OWN_FOOTER.process(copy, events.NewMessage.Event))
    client = _Client({700: copy})

    assert _link_pass(db, client, post, OWN_FOOTER) == (1, True)
    (edit,) = client.requests
    assert urls_of(edit.rich_message.blocks) == [
        private_message_link(TARGET, 500), "https://t.me/otc", "https://t.me/stars",
    ]


def test_link_pass_fixes_only_the_regular_copys_part_that_differs():
    db = run(InMemoryDatabase())
    long_text = "x" * 4090
    post = _post_with_links(private_message_link(SOURCE, 5))
    post.rich_message.blocks.insert(0, types.PageBlockParagraph(text=types.TextPlain(long_text)))
    run(db.insert_batch([
        MirrorMessage(5, SOURCE, 500, TARGET), MirrorMessage(7, SOURCE, 700, TARGET),
        MirrorMessage(7, SOURCE, 701, TARGET),
    ]))
    stale = _processor(db).copy_message(post)
    stale.rich_message.blocks[1].text.url = FALLBACK
    (first, first_e), (second, second_e) = flat_parts(_flat(stale))[0]
    client = _Client({
        700: types.Message(id=700, peer_id=types.PeerChannel(1), message=first, entities=first_e),
        701: types.Message(id=701, peer_id=types.PeerChannel(1), message=second, entities=second_e),
    })

    assert _link_pass(db, client, post) == (1, True)
    ((_, copy_id, _, entities),) = client.requests
    assert copy_id == 701 and entities[0].url == private_message_link(TARGET, 500)


def test_link_pass_keeps_the_footer_of_a_regular_copy():
    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(5, SOURCE, 500, TARGET), MirrorMessage(7, SOURCE, 700, TARGET)]))
    post = _post_with_links(private_message_link(SOURCE, 5))
    stale = _processor(db).copy_message(post)
    stale.rich_message.blocks[0].text.url = FALLBACK
    stale.message, stale.entities = flatten(stale.rich_message)
    _, stale = run(FOOTER.process(stale, events.NewMessage.Event))
    (text, entities), = flat_parts(stale)[0]
    client = _Client({700: types.Message(id=700, peer_id=types.PeerChannel(1), message=text, entities=entities)})

    assert _link_pass(db, client, post, FOOTER) == (1, True)
    ((_, copy_id, text, entities),) = client.requests
    assert copy_id == 700 and text.endswith("🤝 OTC | ⭐️ Звёзды")
    urls = [e.url for e in entities if isinstance(e, types.MessageEntityTextUrl)]
    assert urls[0] == private_message_link(TARGET, 500)


def test_a_copy_telegram_wont_give_skips_only_that_copy():
    db = run(InMemoryDatabase())
    bazza = sample("bazza_4350")
    run(db.insert_batch([
        MirrorMessage(bazza.id, SOURCE, 500, TARGET),
        MirrorMessage(bazza.id, SOURCE, 600, TARGET, mirror_topic_id=9),
    ]))

    class Gone(_Client):
        async def get_messages(self, chat, ids):
            if ids == 500:
                raise errors.ChannelPrivateError(None)
            return await super().get_messages(chat, ids)

    client = Gone({600: types.Message(id=600, peer_id=types.PeerChannel(1), message="",
                                      rich_message=bazza.rich_message)})

    run(_processor(db, client).edit_message(SOURCE, bazza, "link"))

    (edit,) = [r for r in client.requests if isinstance(r, functions.messages.EditMessageRequest)]
    assert edit.id == 600


def test_no_look_at_a_copy_when_edits_are_off():
    db = run(InMemoryDatabase())
    bazza = sample("bazza_4350")
    run(db.insert_batch([MirrorMessage(bazza.id, SOURCE, 500, TARGET)]))
    client = _Client()
    proc = EventProcessor(
        chat_mapping={SOURCE: {TARGET: [dataclasses.replace(_cfg(), disable_edit=True)]}},
        database=db, client=client, logger=logging.getLogger("test.rich"),
    )

    run(proc.edit_message(SOURCE, bazza, "link"))

    assert client.fetched == []


class _Broken(MessageFilter):
    async def _process_message(self, message, event_type):
        raise RuntimeError("boom")


def test_link_pass_goes_on_past_a_filter_that_fails():
    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(5, SOURCE, 500, TARGET), MirrorMessage(7, SOURCE, 700, TARGET)]))
    copy = _post_with_links(FALLBACK)
    copy.id = 700

    assert _link_pass(db, _Client({700: copy}), _post_with_links(private_message_link(SOURCE, 5)),
                      _Broken()) == (0, True)


def test_a_reply_to_a_post_copied_in_parts_goes_to_its_first_part(monkeypatch):
    """A rich post without Premium: every part is its row, the first stands for it."""
    sent = _Sent(premium=False)
    monkeypatch.setattr(mirroring, "send_message", sent)
    db = run(InMemoryDatabase())
    proc = _processor(db)
    olimp = sample("olimp_75836")
    run(proc.new_message(SOURCE, olimp, "link"))
    reply = types.Message(id=olimp.id + 1, peer_id=utils.get_peer(SOURCE), message="ответ",
                          reply_to=types.MessageReplyHeader(reply_to_msg_id=olimp.id))
    sent.replies.clear()

    run(proc.new_message(SOURCE, reply, "link"))

    assert sent.replies == [101]


@pytest.mark.parametrize("attribute", [
    types.DocumentAttributeSticker(alt="", stickerset=types.InputStickerSetEmpty()),
    types.DocumentAttributeVideo(duration=1, w=1, h=1, round_message=True),
])
def test_without_premium_a_sticker_or_a_round_video_takes_no_caption(monkeypatch, attribute):
    sent = _Sent(premium=False)
    monkeypatch.setattr(mirroring, "send_message", sent)
    sticker = types.Document(id=3, access_hash=1, file_reference=b"r", date=None, mime_type="x",
                             size=1, dc_id=2, attributes=[attribute])
    post = types.Message(id=9, peer_id=utils.get_peer(SOURCE), message="",
                         rich_message=_rich(_para(types.TextPlain("текст")), documents=[sticker]))

    run(_processor(run(InMemoryDatabase())).new_message(SOURCE, post, "link"))

    assert [(t, f) for t, _, f in sent.calls] == [("", sticker), ("текст", None)]


@pytest.mark.parametrize("block, numbers", [
    ({}, ["1", "2", "3"]),
    ({"start": 5}, ["5", "6", "7"]),
    ({"reversed": True}, ["3", "2", "1"]),
    ({"reversed": True, "start": 10}, ["10", "9", "8"]),
    ({"values": [None, 7, None]}, ["1", "7", "8"]),
    ({"nums": ["a", "b", "c"]}, ["a", "b", "c"]),
])
def test_an_ordered_lists_numbers(block, numbers):
    values, nums = block.pop("values", [None] * 3), block.pop("nums", [None] * 3)
    items = [types.PageListOrderedItemText(text=types.TextPlain(w), value=v, num=n)
             for w, v, n in zip(["а", "б", "в"], values, nums, strict=True)]
    text = flatten(_rich(types.PageBlockOrderedList(items=items, **block)))[0]

    assert text == "\n".join(f"{n}. {w}" for n, w in zip(numbers, ["а", "б", "в"], strict=True))


def test_without_premium_the_rich_post_is_tried_once(monkeypatch):
    """Refused once: the next targets and posts get a regular post straight."""
    sent = _Sent(premium=False)
    tried = []

    async def send(client, entity, message, **kw):
        if isinstance(message, types.Message) and message.rich_message is not None:
            tried.append(entity)
        return await sent(client, entity, message, **kw)

    monkeypatch.setattr(mirroring, "send_message", send)
    db = run(InMemoryDatabase())
    processor = EventProcessor(
        chat_mapping={SOURCE: {TARGET: [_cfg()], TARGET - 1: [_cfg()]}},
        database=db, client=_Client(), logger=logging.getLogger("test.rich"),
    )

    run(processor.new_message(SOURCE, sample("bazza_4350"), "link"))
    bazza = sample("bazza_4350")
    bazza.id += 1
    run(processor.new_message(SOURCE, bazza, "link"))

    assert len(tried) == 1
    assert len(sent.calls) == 2 * 2 * 3  # 2 posts × 2 targets × 3 parts


def test_with_premium_a_rich_post_telegram_refuses_goes_as_a_regular_one(monkeypatch):
    """Another RICH_MESSAGE_* refusal (Premium on): that post goes regular, the
    next rich post is tried as rich again."""
    sent = _Sent(premium=True)
    tried = []

    async def send(client, entity, message, **kw):
        if isinstance(message, types.Message) and message.rich_message is not None:
            tried.append(message.id)
            if len(tried) == 1:
                raise errors.BadRequestError(None, "RICH_MESSAGE_RICH_TEXT_INVALID")
        return await sent(client, entity, message, **kw)

    monkeypatch.setattr(mirroring, "send_message", send)
    db = run(InMemoryDatabase())
    processor = _processor(db)
    bazza = sample("bazza_4350")

    run(processor.new_message(SOURCE, bazza, "link"))
    following = sample("bazza_4350")
    following.id += 1
    run(processor.new_message(SOURCE, following, "link"))

    assert ["rich" if t == "rich" else "text" for t, *_ in sent.calls] == ["text", "text", "text", "rich"]
    assert len(run(db.get_messages(bazza.id, SOURCE))) == 3
    assert tried == [bazza.id, following.id]


def test_text_parts_keep_to_the_entities_limit_in_a_short_rich_text():
    """Telegram drops a message's entities past its 100th: a footer's links last.
    A regular post's short text is sent whole (its edits take it whole)."""
    text = "\n".join("b" * 10 for _ in range(120))
    entities = [types.MessageEntityBold(i * 11, 10) for i in range(120)]

    parts = text_parts(text, entities, split_styles=True)

    assert len(parts) == 2 and all(len(e) <= 100 for _, e in parts)
    assert sum(len(e) for _, e in parts) == 120
    assert text_parts(text, entities) == [(text, entities)]


class _Deleting(_Client):
    def __init__(self, fails: bool = False):
        super().__init__()
        self.deleted: list = []
        self.fails = fails

    async def delete_messages(self, chat, ids):
        if self.fails:
            raise ConnectionError("Cannot send requests while disconnected")
        self.deleted.append((chat, ids))


def _second_album_fails(monkeypatch, error, client, db=None):
    """A rich post of 12 photos sent without Premium, its second album failing
    with `error` once: (the albums tried, the db, the post, the sends, the
    error it raised)."""
    sent = _Sent(premium=False)
    albums, fails = [], [error]

    async def send(client, entity, message, file=None, **kw):
        if isinstance(file, list):
            albums.append(file)
            if len(albums) == 2 and fails:
                raise fails.pop()
        return await sent(client, entity, message, file=file, **kw)

    monkeypatch.setattr(mirroring, "send_message", send)
    db = db or run(InMemoryDatabase())
    post = types.Message(id=9, peer_id=utils.get_peer(SOURCE), message="",
                         rich_message=_rich(_para(types.TextPlain("текст")),
                                            photos=[_photo(i) for i in range(12)]))
    raised = None
    try:
        run(_processor(db, client).new_message(SOURCE, post, "link"))
    except asyncio.CancelledError as e:
        raised = e
    return albums, db, post, sent, raised


def test_without_premium_photos_sent_in_part_are_deleted_and_the_target_fails(monkeypatch):
    """An album not sent: the one sent goes, nothing tracked — a retry sends the post whole."""
    client = _Deleting()
    albums, db, post, sent, _ = _second_album_fails(
        monkeypatch, errors.BadRequestError(None, "MEDIA_EMPTY"), client)

    assert [len(a) for a in albums] == [10, 2]
    assert client.deleted == [(TARGET, list(range(101, 111)))]
    assert run(db.get_messages(post.id, SOURCE)) == []
    assert len(sent.calls) == 1  # the first album, its caption the text: deleted; no text apart

    albums.clear()
    run(_processor(db, client).new_message(SOURCE, post, "link"))  # a retry: not taken for sent
    assert [len(a) for a in albums] == [10, 2]
    assert len(run(db.get_messages(post.id, SOURCE))) == 12


def test_without_premium_a_flood_on_the_second_album_is_waited_out(monkeypatch):
    """Waited out in place (a retry would hit it again at the same album): the post whole."""
    waits: list = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(mirroring.asyncio, "sleep", sleep)
    client = _Deleting()
    _, db, post, _, _ = _second_album_fails(monkeypatch, errors.FloodWaitError(None, capture=5), client)

    assert waits == [5] and client.deleted == []
    assert len(run(db.get_messages(post.id, SOURCE))) == 12


def test_without_premium_a_flood_longer_than_the_waits_left_is_raised_at_once(monkeypatch):
    """Not waited for in vain: the album sent goes, the flood propagates (a retry after it)."""
    waits: list = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(mirroring.asyncio, "sleep", sleep)
    client = _Deleting()
    with pytest.raises(errors.FloodWaitError):
        _second_album_fails(monkeypatch, errors.FloodWaitError(None, capture=3600), client)

    assert waits == []
    assert client.deleted == [(TARGET, list(range(101, 111)))]


def test_without_premium_a_flood_past_the_last_attempt_is_raised(monkeypatch):
    """A flood on every attempt (one of 0 s too): raised after the last, the
    album not skipped — the album sent goes."""
    sent = _Sent(premium=False)
    albums: list = []

    async def send(client, entity, message, file=None, **kw):
        if isinstance(file, list):
            albums.append(file)
            if len(albums) > 1:
                raise errors.FloodWaitError(None, capture=0)
        return await sent(client, entity, message, file=file, **kw)

    async def sleep(seconds):
        pass

    monkeypatch.setattr(mirroring, "send_message", send)
    monkeypatch.setattr(mirroring.asyncio, "sleep", sleep)
    db, client = run(InMemoryDatabase()), _Deleting()
    post = types.Message(id=9, peer_id=utils.get_peer(SOURCE), message="",
                         rich_message=_rich(_para(types.TextPlain("текст")),
                                            photos=[_photo(i) for i in range(12)]))

    with pytest.raises(errors.FloodWaitError):
        run(_processor(db, client).new_message(SOURCE, post, "link"))

    assert len(albums) == 1 + mirroring._TAIL_SEND_FLOOD_RETRY_LIMIT + 1
    assert client.deleted == [(TARGET, list(range(101, 111)))]
    assert run(db.get_messages(post.id, SOURCE)) == []


def test_without_premium_a_stop_on_the_second_album_deletes_the_first(monkeypatch):
    """The album sent goes, nothing tracked."""
    client = _Deleting()
    _, db, post, _, raised = _second_album_fails(monkeypatch, asyncio.CancelledError(), client)

    assert isinstance(raised, asyncio.CancelledError)
    assert client.deleted == [(TARGET, list(range(101, 111)))]
    assert run(db.get_messages(post.id, SOURCE)) == []


def test_without_premium_an_album_not_deleted_is_tracked(monkeypatch):
    """The mirror stops with the client off: the album sent stays — the post's
    copy, so a retry doesn't send it again."""
    _, db, post, _, _ = _second_album_fails(monkeypatch, asyncio.CancelledError(), _Deleting(fails=True))

    assert len(run(db.get_messages(post.id, SOURCE))) == 10


def test_without_premium_an_album_not_deleted_on_an_error_is_not_tracked(monkeypatch):
    """Not deleted, the mirror not stopping: left untracked — a retry sends the
    post whole, not taking its first album for all of it."""
    _, db, post, _, _ = _second_album_fails(
        monkeypatch, errors.BadRequestError(None, "MEDIA_EMPTY"), _Deleting(fails=True))

    assert run(db.get_messages(post.id, SOURCE)) == []


def test_without_premium_an_album_kept_on_a_stop_is_tracked_though_cancelled_again(monkeypatch):
    """Telethon cancels the task again as it stops, while the album sent is being
    tracked: the tracking still goes through."""
    sent = _Sent(premium=False)
    albums: list = []

    async def send(client, entity, message, file=None, **kw):
        if isinstance(file, list):
            albums.append(file)
            if len(albums) == 2:
                raise asyncio.CancelledError
        return await sent(client, entity, message, file=file, **kw)

    monkeypatch.setattr(mirroring, "send_message", send)
    db = run(InMemoryDatabase())
    insert = db.insert_batch
    post = types.Message(id=9, peer_id=utils.get_peer(SOURCE), message="",
                         rich_message=_rich(_para(types.TextPlain("текст")),
                                            photos=[_photo(i) for i in range(12)]))

    async def scenario():
        started, gate = asyncio.Event(), asyncio.Event()

        async def insert_batch(rows):
            started.set()
            await gate.wait()
            await insert(rows)

        monkeypatch.setattr(db, "insert_batch", insert_batch)
        task = asyncio.create_task(_processor(db, _Deleting(fails=True)).new_message(SOURCE, post, "link"))
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        gate.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(3):
            await asyncio.sleep(0)

    run(scenario())
    assert len(run(db.get_messages(post.id, SOURCE))) == 10


def test_without_premium_an_album_not_tracked_keeps_the_stop(monkeypatch):
    """Neither deleted nor tracked (the database closing too): the stop still
    propagates, not the database's error."""
    db = run(InMemoryDatabase())

    async def insert_batch(rows):
        raise RuntimeError("pool closed")

    monkeypatch.setattr(db, "insert_batch", insert_batch)
    *_, raised = _second_album_fails(monkeypatch, asyncio.CancelledError(), _Deleting(fails=True), db)

    assert isinstance(raised, asyncio.CancelledError)


def test_without_premium_a_none_in_an_album_sent_is_left_out(monkeypatch):
    """Telethon may give None for a message of an album sent: the rest still deleted."""
    sent = _Sent(premium=False)
    albums: list = []

    async def send(client, entity, message, file=None, **kw):
        if isinstance(file, list):
            albums.append(file)
            if len(albums) == 2:
                raise errors.BadRequestError(None, "MEDIA_EMPTY")
            return [None, *(await sent(client, entity, message, file=file, **kw))[1:]]
        return await sent(client, entity, message, file=file, **kw)

    monkeypatch.setattr(mirroring, "send_message", send)
    db, client = run(InMemoryDatabase()), _Deleting()
    post = types.Message(id=9, peer_id=utils.get_peer(SOURCE), message="",
                         rich_message=_rich(_para(types.TextPlain("текст")),
                                            photos=[_photo(i) for i in range(12)]))

    run(_processor(db, client).new_message(SOURCE, post, "link"))

    assert client.deleted == [(TARGET, list(range(102, 111)))]
    assert run(db.get_messages(post.id, SOURCE)) == []
