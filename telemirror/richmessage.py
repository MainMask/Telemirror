"""Telegram rich messages (``Message.rich_message``): a post built of blocks —
headings, paragraphs, photos, tables — with empty ``message`` and ``media``.

Telegram lets only a Premium account post one (``rich_message_posting =
premium``, else RICH_MESSAGE_UNSUPPORTED): the mirror sends a rich copy when
it can (`to_input`) and a regular post otherwise (`flatten`, `flat_parts`)."""

from functools import partial
from typing import Awaitable, Callable, Iterator, List, Optional, Tuple

from telethon import utils
from telethon.tl import types
from telethon.tl.tlobject import TLObject

from telemirror.hints import EventMessage

# A regular message's text limit, and the most entities Telegram keeps in one.
TEXT_LIMIT = 4096
MAX_ENTITIES = 100
# The most media of one album.
ALBUM_LIMIT = 10

# Ids a block or a text keeps of the post's own photos/documents.
_MEDIA_ID_FIELDS = ("photo_id", "video_id", "audio_id", "document_id", "poster_photo_id")

# Texts Telegram marks itself: sent back so, the post is refused
# (RICH_MESSAGE_RICH_TEXT_INVALID); sent as their text, it marks them again.
_AUTO_TEXTS = (
    types.TextMention, types.TextHashtag, types.TextCashtag, types.TextBotCommand, types.TextAutoUrl,
    types.TextAutoEmail, types.TextAutoPhone, types.TextBankCard, types.TextTonAddress,
)


def walk(obj) -> Iterator[TLObject]:
    """Every TL object in `obj` (an object or a list of them), depth first."""
    if isinstance(obj, list):
        for item in obj:
            yield from walk(item)
    elif isinstance(obj, TLObject):
        yield obj
        for value in obj.__dict__.values():
            yield from walk(value)


def _url_slots(blocks) -> Iterator[Tuple[TLObject, str]]:
    """(object, attribute) of each link of the blocks, in order: a
    ``TextUrl``'s url, a link button's («pill», ``TextButton``; a button
    row's ``PageButton``) and a bare link's (``TextAutoUrl``) own text."""
    for node in walk(blocks):
        if isinstance(node, types.TextUrl):
            yield node, "url"
        elif _is_link_button(node):
            yield node.type, "url"
        elif isinstance(node, types.TextAutoUrl) and isinstance(node.text, types.TextPlain):
            yield node.text, "text"


def urls_of(blocks) -> List[str]:
    return [getattr(node, attr) for node, attr in _url_slots(blocks)]


def replace_urls(blocks, urls: List[str]) -> None:
    """The blocks' links (`urls_of`), in place, by `urls` of the same length."""
    for (node, attr), url in zip(list(_url_slots(blocks)), urls, strict=True):
        setattr(node, attr, url)


async def rewrite_urls(blocks, rewrite: Callable[[str], Awaitable[Optional[str]]]) -> None:
    """Each link of the blocks, in place, by ``rewrite(url)`` (None — kept)."""
    for node, attr in list(_url_slots(blocks)):
        new = await rewrite(getattr(node, attr))
        if new is not None:
            setattr(node, attr, new)


def map_texts(blocks, change: Callable[[TLObject], Optional[TLObject]]) -> None:
    """Each text (RichText) of the blocks, in place, by ``change(text)``
    (None — kept). A text it gives isn't changed again, its own texts are."""
    for node in walk(blocks):
        for key, value in node.__dict__.items():
            if isinstance(value, _RICH_TEXT):
                new = change(value)
                if new is not None:
                    setattr(node, key, new)
            elif isinstance(value, list):
                value[:] = [(change(v) or v) if isinstance(v, _RICH_TEXT) else v for v in value]


def text_of(message: EventMessage) -> str:
    """The post's text: a rich post's own (`flatten`) when it has one."""
    rich = getattr(message, "rich_message", None)
    if not message.message and rich is not None:
        return flatten(rich)[0]
    return message.message or ""


def links_of(message: EventMessage) -> List[str]:
    """A rich post's links and @mentions (empty for a regular one)."""
    rich = getattr(message, "rich_message", None)
    if rich is None:
        return []
    mentions = [_plain(n.text) for n in walk(rich.blocks) if isinstance(n, types.TextMention)]
    return urls_of(rich.blocks) + mentions


def media_ids(message: EventMessage) -> List[int]:
    rich = getattr(message, "rich_message", None)
    if rich is None:
        return []
    return [m.id for m in [*rich.photos, *rich.documents]]


def media_key(message: EventMessage) -> Optional[int]:
    """One id for a rich post's photos and documents, that changes with any of
    them (its copy's ``MirrorMessage.source_media_id``; an int's hash, so a
    tuple's, is the same in every process). None: it has none."""
    ids = media_ids(message)
    return hash(tuple(ids)) if ids else None


def media_of(rich: types.RichMessage) -> List[types.TypeMessageMedia]:
    """The post's photos and documents as a message's media (one each)."""
    return [
        *(types.MessageMediaPhoto(photo=p) for p in rich.photos),
        *(types.MessageMediaDocument(document=d) for d in rich.documents),
    ]


def set_media(rich: types.RichMessage, files: List[TLObject]) -> None:
    """`rich`'s photos and documents, in place, by `files` (Photo/Document,
    in `media_of`'s order): their ids in the blocks too."""
    old = [*rich.photos, *rich.documents]
    new_id = {o.id: n.id for o, n in zip(old, files, strict=True)}
    for node in walk(rich.blocks):
        for field in _MEDIA_ID_FIELDS:
            value = getattr(node, field, None)
            if value in new_id and not isinstance(node, types.TextCustomEmoji):
                setattr(node, field, new_id[value])
    rich.photos = [f for f in files if isinstance(f, types.Photo)]
    rich.documents = [f for f in files if isinstance(f, types.Document)]


def to_input(rich: types.RichMessage) -> types.InputRichMessage:
    """What `rich` is sent as. A mention by user id (``TextMentionName``) becomes
    its text: it would need the user's access hash (``users``); so does a
    text Telegram marks itself (`_AUTO_TEXTS`) and a button but a link one
    (a bot's callback… an account can't send). A button row's such button is
    left out, a row of none but such buttons too."""
    rich.blocks[:] = [b for b in rich.blocks if not _dropped(b)]
    for node in walk(rich.blocks):
        for key, value in node.__dict__.items():
            if _unsendable(value):
                setattr(node, key, value.text)
            elif isinstance(value, list):
                value[:] = [v.text if _unsendable(v) else v for v in value if not _dropped(v)]
    return types.InputRichMessage(
        blocks=rich.blocks,
        rtl=rich.rtl,
        photos=[utils.get_input_photo(p) for p in rich.photos],
        documents=[utils.get_input_document(d) for d in rich.documents],
    )


def _is_link_button(node) -> bool:
    return isinstance(node, (types.TextButton, types.PageButton)) and isinstance(node.type, types.InlineButtonTypeUrl)


def _unsendable(value) -> bool:
    return isinstance(value, (types.TextMentionName, *_AUTO_TEXTS)) or (
        isinstance(value, types.TextButton) and not _is_link_button(value))


def _dropped(value) -> bool:
    if isinstance(value, types.PageButton):
        return not _is_link_button(value)
    return isinstance(value, types.PageBlockButtonRow) and not any(map(_is_link_button, value.buttons))


def _plain(text) -> str:
    return flatten_text(text)[0]


def _utf16_len(text: str) -> int:
    return len(utils.add_surrogate(text))


class _Flat:
    """Text and entities (UTF-16 offsets), built left to right."""

    def __init__(self) -> None:
        self.parts: List[str] = []
        self.length = 0
        self.entities: List[types.TypeMessageEntity] = []

    def add(self, text: str) -> None:
        self.parts.append(text)
        self.length += _utf16_len(text)

    def styled(self, make: Callable[[int, int], types.TypeMessageEntity], fill: Callable[[], None]) -> None:
        start = self.length
        fill()
        if self.length > start:
            entity = make(start, self.length - start)
            if entity not in self.entities:  # bold in a heading (bold already)
                self.entities.append(entity)

    def text(self, text) -> None:
        if text is None or isinstance(text, types.TextEmpty):
            return
        if isinstance(text, types.TextPlain):
            self.add(text.text)
        elif isinstance(text, types.TextConcat):
            for i, t in enumerate(text.texts):
                if i and _is_pill(t) and _is_pill(text.texts[i - 1]):
                    self.add(" | ")  # «pills» (emoji + word each) a client draws apart
                self.text(t)
        elif isinstance(text, types.TextCustomEmoji):
            self.add(text.alt)  # a custom emoji needs Premium
        elif isinstance(text, types.TextMath):
            self.add(text.source)
        elif isinstance(text, types.TextWithEntities):
            start = self.length
            self.add(text.text)
            for e in text.entities:
                kwargs = e.to_dict()
                del kwargs["_"]
                kwargs["offset"] += start
                self.entities.append(type(e)(**kwargs))
        elif isinstance(text, types.TextUrl):
            self.styled(lambda o, n: types.MessageEntityTextUrl(o, n, url=text.url), lambda: self.text(text.text))
        elif _is_link_button(text):
            url = text.type.url
            self.styled(lambda o, n: types.MessageEntityTextUrl(o, n, url=url), lambda: self.text(text.text))
        elif type(text) in _TEXT_ENTITY:
            self.styled(_TEXT_ENTITY[type(text)], lambda: self.text(text.text))
        elif isinstance(getattr(text, "text", None), TLObject):
            self.text(text.text)  # a style a regular message hasn't: its text (anchor, marked, date…)

    def block(self, block) -> None:
        """One block; its own lines (a list's items, a table's rows) apart by
        line breaks."""
        if isinstance(block, _HEADINGS):
            self.styled(types.MessageEntityBold, lambda: self.text(block.text))
        elif isinstance(block, (types.PageBlockParagraph, types.PageBlockFooter, types.PageBlockThinking)):
            self.text(block.text)
        elif isinstance(block, types.PageBlockPreformatted):
            self.styled(lambda o, n: types.MessageEntityPre(o, n, language=block.language or ""),
                        lambda: self.text(block.text))
        elif isinstance(block, (types.PageBlockBlockquote, types.PageBlockPullquote)):
            self.styled(types.MessageEntityBlockquote, lambda: self.text(block.text))
            self.caption(block.caption)
        elif isinstance(block, types.PageBlockBlockquoteBlocks):
            self.styled(types.MessageEntityBlockquote, lambda: self.blocks(block.blocks))
            self.caption(block.caption)
        elif isinstance(block, (types.PageBlockList, types.PageBlockOrderedList)):
            ordered = isinstance(block, types.PageBlockOrderedList)
            # Numbered as HTML's <ol>: from `start`, a reversed one's down (from
            # its length by default); an item's `value` its own number, the next ones' after it.
            step = -1 if ordered and block.reversed else 1
            n = len(block.items) if step < 0 else 1
            if ordered and block.start is not None:
                n = block.start
            for i, item in enumerate(block.items):
                if i:
                    self.add("\n")
                if ordered:
                    n = item.value if item.value is not None else n
                    self.add(f"{item.num or n}. ")
                    n += step
                else:
                    self.add("• ")
                if hasattr(item, "blocks"):
                    self.blocks(item.blocks)
                else:
                    self.text(item.text)
        elif isinstance(block, types.PageBlockTable):
            self.table(block)
        elif isinstance(block, types.PageBlockDetails):
            self.styled(types.MessageEntityBold, lambda: self.text(block.title))
            self.add("\n")
            self.blocks(block.blocks)
        elif isinstance(block, types.PageBlockDivider):
            self.add("———")
        elif isinstance(block, types.PageBlockMath):
            self.add(block.source)
        elif isinstance(block, (types.PageBlockCollage, types.PageBlockSlideshow, types.PageBlockEmbedPost)):
            self.blocks(block.items if hasattr(block, "items") else block.blocks)
            self.caption(block.caption)
        elif isinstance(block, types.PageBlockCover):
            self.block(block.cover)
        elif isinstance(block, types.PageBlockButtonRow):
            for i, button in enumerate(block.buttons):
                if i:
                    self.add(" | ")  # as «pills»
                self.text(button)
        elif isinstance(getattr(block, "caption", None), types.PageCaption):
            self.caption(block.caption, first=True)  # a photo, video, map…: its caption

    def caption(self, caption, first: bool = False) -> None:
        """A PageCaption (its text and credit), or a quote's caption (RichText)."""
        parts = (caption.text, caption.credit) if isinstance(caption, types.PageCaption) else (caption,)
        for part in parts:
            if _plain(part):
                if not first:
                    self.add("\n")
                self.text(part)
                first = False

    def table(self, table: types.PageBlockTable) -> None:
        lines = 0
        if _plain(table.title):
            self.styled(types.MessageEntityBold, lambda: self.text(table.title))
            lines += 1
        for row in table.rows:
            if lines:
                self.add("\n")
            lines += 1
            for i, cell in enumerate(row.cells):
                if i:
                    self.add(" | ")
                if cell.header:
                    self.styled(types.MessageEntityBold, partial(self.text, cell.text))
                else:
                    self.text(cell.text)

    def blocks(self, blocks, starts: Optional[list] = None) -> None:
        """Blocks one per line. One with nothing to show (a photo without a
        caption, an anchor) takes no line; an empty paragraph does (a gap).
        `starts`: each block's line's offset (None — none) appended to it."""
        first = True
        for block in blocks:
            sub = _Flat()
            sub.block(block)
            if not sub.length and not isinstance(block, (types.PageBlockParagraph, types.PageBlockDivider)):
                if starts is not None:
                    starts.append(None)
                continue
            if not first:
                self.add("\n")
            first = False
            if starts is not None:
                starts.append(self.length)
            for e in sub.entities:
                e.offset += self.length
            self.entities.extend(sub.entities)
            self.parts.extend(sub.parts)
            self.length += sub.length


_HEADINGS = (
    types.PageBlockTitle, types.PageBlockSubtitle, types.PageBlockHeader, types.PageBlockSubheader,
    types.PageBlockKicker, types.PageBlockHeading1, types.PageBlockHeading2, types.PageBlockHeading3,
    types.PageBlockHeading4, types.PageBlockHeading5, types.PageBlockHeading6,
)
# A block of text alone (a row of link buttons too): one a tail (`cut_blocks`) may take.
_TEXT_BLOCKS = (
    types.PageBlockParagraph, types.PageBlockFooter, types.PageBlockDivider,
    types.PageBlockBlockquote, types.PageBlockPullquote, types.PageBlockButtonRow, *_HEADINGS,
)
# Every kind of text (RichText) of a block (`map_texts`).
_RICH_TEXT = types.TypeRichText.__args__


def _is_pill(text) -> bool:
    """A «pill»: a link button (``TextButton``) or, as an older layer gets it,
    its text alone: a custom emoji and a word. Not any other text of texts."""
    return isinstance(text, types.TextButton) or (
        isinstance(text, types.TextConcat) and bool(text.texts) and isinstance(text.texts[0], types.TextCustomEmoji))

_TEXT_ENTITY: dict = {
    types.TextBold: types.MessageEntityBold,
    types.TextItalic: types.MessageEntityItalic,
    types.TextUnderline: types.MessageEntityUnderline,
    types.TextStrike: types.MessageEntityStrike,
    types.TextFixed: types.MessageEntityCode,
    types.TextSpoiler: types.MessageEntitySpoiler,
    types.TextMention: types.MessageEntityMention,
    types.TextHashtag: types.MessageEntityHashtag,
    types.TextCashtag: types.MessageEntityCashtag,
    types.TextBotCommand: types.MessageEntityBotCommand,
    types.TextAutoUrl: types.MessageEntityUrl,
    types.TextAutoEmail: types.MessageEntityEmail,
    types.TextAutoPhone: types.MessageEntityPhone,
    types.TextBankCard: types.MessageEntityBankCard,
}


# A message entity's rich style back (`paragraphs`): those wrapping their text alone.
_ENTITY_STYLE: dict = {
    types.MessageEntityBold: types.TextBold,
    types.MessageEntityItalic: types.TextItalic,
    types.MessageEntityUnderline: types.TextUnderline,
    types.MessageEntityStrike: types.TextStrike,
    types.MessageEntityCode: types.TextFixed,
    types.MessageEntityPre: types.TextFixed,
    types.MessageEntitySpoiler: types.TextSpoiler,
}


def paragraphs(text: str, entities: List[types.TypeMessageEntity]) -> List[types.PageBlockParagraph]:
    """A text with entities (a footer's parsed markdown) as a rich post's
    paragraphs, one a line: bold, italic… as its styles, links as ``TextUrl``;
    other entities' text plain."""
    s = utils.add_surrogate(text)
    out = []
    start = 0
    for line in s.split("\n"):
        end = start + len(line)
        cuts = sorted({start, end, *(
            min(max(p, start), end) for e in entities for p in (e.offset, e.offset + e.length))})
        pieces: list = []
        for a, b in zip(cuts, cuts[1:], strict=False):
            if a == b:
                continue
            node: types.TypeRichText = types.TextPlain(utils.del_surrogate(s[a:b]))
            # innermost first: an entity starting later (or as early, shorter) is inside
            for e in sorted(entities, key=lambda e: (e.offset, -e.length), reverse=True):
                if not (e.offset <= a and b <= e.offset + e.length):
                    continue
                if isinstance(e, types.MessageEntityTextUrl):
                    node = types.TextUrl(node, e.url, webpage_id=0)
                elif type(e) in _ENTITY_STYLE:
                    node = _ENTITY_STYLE[type(e)](node)
            pieces.append(node)
        if pieces:
            out.append(types.PageBlockParagraph(pieces[0] if len(pieces) == 1 else types.TextConcat(pieces)))
        start = end + 1
    return out


def flatten_text(text) -> Tuple[str, List[types.TypeMessageEntity]]:
    flat = _Flat()
    flat.text(text)
    return "".join(flat.parts), flat.entities


def flatten(rich: types.RichMessage) -> Tuple[str, List[types.TypeMessageEntity]]:
    """`rich` as a regular message's text and entities: headings in bold,
    a table's rows as ``cell | cell``, a list's items as ``• item``, a custom
    emoji as its emoji, the photos' captions in their place."""
    flat = _Flat()
    flat.blocks(rich.blocks)
    text = "".join(flat.parts)
    stripped = text.rstrip()
    end = _utf16_len(stripped)
    entities = [e for e in flat.entities if e.offset < end]
    for e in entities:
        e.length = min(e.length, end - e.offset)
    return stripped, entities


def cut_blocks(rich: types.RichMessage, cut: int) -> None:
    """`rich`'s last blocks of text alone (paragraphs, headings, dividers…)
    whose line starts at `cut` or after (a UTF-16 offset in its `flatten`'s
    text), in place: a tail `StripFooterFilter` cuts. One that starts before
    stays whole; so does any other (a photo…), and the blocks before it."""
    starts: list = []
    _Flat().blocks(rich.blocks, starts)
    end = len(rich.blocks)
    while end and isinstance(rich.blocks[end - 1], _TEXT_BLOCKS) and (starts[end - 1] is None
                                                                       or starts[end - 1] >= cut):
        end -= 1
    del rich.blocks[end:]


def text_parts(
    text: str, entities, *, split_styles: bool = False
) -> List[Tuple[str, List[types.TypeMessageEntity]]]:
    """``text`` in messages Telegram takes: one if it fits TEXT_LIMIT (as
    is), else parts of up to TEXT_LIMIT / MAX_ENTITIES each, at line breaks.
    `split_styles`: past MAX_ENTITIES too (Telegram drops the rest) — a rich
    post's text (`flat_parts`); a regular one's is sent whole, as its edits
    take it (its first part)."""
    if len(utils.add_surrogate(text or "")) <= TEXT_LIMIT and (
        not split_styles or len(entities or []) <= MAX_ENTITIES
    ):
        return [(text, entities)]
    # split_text takes them in order (its 100th is the 100th by offset): a header's, an outer style's come after
    entities = sorted(entities or [], key=lambda e: e.offset)
    return list(utils.split_text(text, entities, limit=TEXT_LIMIT, max_entities=MAX_ENTITIES))


def flat_parts(message: EventMessage) -> Tuple[List[Tuple[str, List[types.TypeMessageEntity]]], List[list]]:
    """A rich post as regular messages: its text cut into messages (at most
    TEXT_LIMIT / MAX_ENTITIES each, at line breaks) and its photos and
    documents in albums: photos and videos together, audio apart, other
    files apart (Telegram mixes no other kinds in one album); a GIF, a
    sticker, a round video, a voice note each alone (none goes in an album). The text is
    the post's own as the filters left it (`EventProcessor._filter`: its
    `flatten`, a footer added…; empty — none)."""
    rich = message.rich_message
    text, entities = message.message, list(message.entities or [])
    chunks = text_parts(text, entities, split_styles=True) if text else []
    albums = []
    for kind in ("visual", "audio", "file"):  # an album holds one kind (photos and videos are one)
        files = [f for f in [*rich.photos, *rich.documents] if _album_kind(f) == kind]
        albums += [files[i:i + ALBUM_LIMIT] for i in range(0, len(files), ALBUM_LIMIT)]
    albums += [[f] for f in [*rich.photos, *rich.documents] if _album_kind(f) == "alone"]
    return chunks, albums


def text_edits(post: EventMessage, copy: List[types.Message]) -> Optional[List[Tuple[types.Message, str, list]]]:
    """A regular copy of a rich post (`flat_parts`; `copy`: its messages) made
    `post`'s (filtered, as at the send): (message, text, entities) of each of
    its texts that differs. None: its texts don't pair with the post's (more
    or fewer parts) — it's left as is. Its photos aren't compared; nor the
    entities Telegram finds in a text itself (a bare link, a mention…)."""
    chunks = flat_parts(post)[0]
    texts = [c for c in copy if c.message]
    if len(texts) != len(chunks):
        return None
    return [
        (c, text, entities) for c, (text, entities) in zip(texts, chunks, strict=True)
        if c.message.strip() != text.strip() or _styles(c.message, c.entities) != _styles(text, entities)
    ]


# Entities Telegram finds in a sent text itself: a copy may have them where the post hasn't.
_AUTO_ENTITIES = (
    types.MessageEntityUrl, types.MessageEntityMention, types.MessageEntityHashtag,
    types.MessageEntityCashtag, types.MessageEntityBotCommand, types.MessageEntityEmail,
    types.MessageEntityPhone, types.MessageEntityBankCard,
)


def _styles(text: str, entities) -> List[tuple]:
    """`text`'s styles and links, as Telegram keeps them: in its text without
    the spaces around it (it strips them), the ones it finds itself left out."""
    lead = _utf16_len(text) - _utf16_len(text.lstrip())
    end = _utf16_len(text.rstrip()) - lead
    styles = []
    for e in entities or []:
        start, stop = max(e.offset - lead, 0), min(e.offset + e.length - lead, end)
        if stop > start and not isinstance(e, _AUTO_ENTITIES):
            styles.append((type(e).__name__, start, stop, getattr(e, "url", None)))
    return sorted(styles)


def _album_kind(file) -> str:
    if isinstance(file, types.Photo):
        return "visual"
    attributes = getattr(file, "attributes", [])
    if any(isinstance(a, (types.DocumentAttributeAnimated, types.DocumentAttributeSticker))
           or (isinstance(a, types.DocumentAttributeVideo) and a.round_message)
           or (isinstance(a, types.DocumentAttributeAudio) and a.voice) for a in attributes):
        return "alone"
    if any(isinstance(a, types.DocumentAttributeVideo) for a in attributes):
        return "visual"
    if any(isinstance(a, types.DocumentAttributeAudio) for a in attributes):
        return "audio"
    return "file"
