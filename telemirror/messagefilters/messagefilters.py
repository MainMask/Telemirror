import copy
import re
from typing import Optional, Set, Tuple, Type, Union

from telethon import events, types, utils

from ..hints import EventAlbumMessage, EventEntity, EventLike, EventMessage
from ..misc.lrucache import LRUCache
from ..misc.urlmatcher import UrlMatcher, normalize_url
from ..richmessage import cut_blocks, flatten, flatten_text, links_of, map_texts, media_ids, paragraphs, text_of, walk
from ..mixins import (
    ChannelName,
    MappedChannelName,
    MessageLink,
    UpdateEntitiesParams,
)
from .base import FilterAction, FilterResult, MessageFilter


def _compile_keyword(keyword: str) -> re.Pattern[str]:
    """Compile one keyword rule: ``r'...'`` is a raw regex, anything else is a
    whole-word literal match — no letter or digit right before or after it.
    (Not a regex word boundary: it needs a word character on one side, so a
    keyword like ``@name`` never matched after a space or at the start.) Raises ``ValueError`` (not a bare
    ``re.error``) on a broken pattern so config mistakes fail fast with context."""
    if keyword.startswith("r'"):
        src = keyword.removeprefix("r'").removesuffix("'")
    else:
        src = rf"(?<!\w){re.escape(keyword)}(?!\w)"
    if not src or src == r"(?<!\w)(?!\w)":
        # matches between any two non-letters: an erratic rule, not a keyword
        raise ValueError(f"empty keyword {keyword!r}")
    try:
        return re.compile(src, flags=re.IGNORECASE)
    except re.error as e:
        raise ValueError(f"invalid keyword pattern {keyword!r}: {e}") from e


def _utf16_len(text: str) -> int:
    """Length in UTF-16 code units — Telegram's entity offsets count them."""
    return len(text) + sum(1 for ch in text if ord(ch) > 0xFFFF)


class EmptyMessageFilter(MessageFilter):
    """Do nothing with message"""

    async def process(
        self, entity: EventEntity, event_type: Type[EventLike]
    ) -> FilterResult[EventEntity]:
        return FilterResult(FilterAction.CONTINUE, entity)

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        raise NotImplementedError


class SkipAllFilter(MessageFilter):
    """Skips all messages"""

    async def process(
        self, entity: EventEntity, event_type: Type[EventLike]
    ) -> FilterResult[EventEntity]:
        return FilterResult(FilterAction.DISCARD, entity)

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        raise NotImplementedError


class SkipUrlFilter(MessageFilter):
    """Skip messages with URLs

    Args:
        skip_mention (`bool`, optional):
            Enable skipping text mentions (@channel). Defaults to True.
    """

    def __init__(self: "SkipUrlFilter", skip_mention: bool = True) -> None:
        self._skip_mention = skip_mention

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        if isinstance(message.media, types.MessageMediaWebPage):
            return FilterResult(FilterAction.DISCARD, message)

        for entity in message.entities or []:
            if isinstance(
                entity, (types.MessageEntityUrl, types.MessageEntityTextUrl)
            ) or (
                isinstance(
                    entity, (types.MessageEntityMention, types.MessageEntityMentionName)
                )
                and self._skip_mention
            ):
                return FilterResult(FilterAction.DISCARD, message)

        if any(self._skip_mention or not link.startswith("@") for link in links_of(message)):
            return FilterResult(FilterAction.DISCARD, message)

        return FilterResult(FilterAction.CONTINUE, message)


class UrlMessageFilter(UpdateEntitiesParams, MessageFilter):
    """URLs message filter

    Args:
        placeholder (`str`, optional):
            URLs and mentions placeholder. Defaults to '***'.

        blacklist (`Set[str]`, optional):
            URLs blacklist -- remove only these URLs (a channel's: its posts' too).
            Defaults to empty set (removes all URLs).

        whitelist (`Set[str]`, optional):
            URLs whitelist -- remove all URLs except these.
            Will be applied after the `blacklist`. Defaults to empty set.

        filter_mention (`Union[bool, Set[str]]`, optional):
            Filter text mentions (e.g. @channel, @nickname).
            Defaults to False.

        filter_by_id_mention (`bool`, optional):
            Filter all mentions without nicknames (by user id).
            Defaults to False.

        hidden_link (`str`, optional):
            Where a filtered URL hidden under a word leads instead.
            Defaults to None (the link is removed, the word stays).

        hidden_link_rules (`dict[str, str]`, optional):
            The same by words, `keyword -> URL` (an empty one: removed), before
            `hidden_link`; the first match wins. Searched in the word and what
            stands before it in its line, up to another such link (a rich
            post's: in the word alone).

        hidden_link_max (`int`, optional):
            A post with more of such links (a table of contents) has them
            removed. Defaults to 0 (no limit).
    """

    mutates_content = True

    def __init__(
        self: "UrlMessageFilter",
        placeholder: str = "***",
        blacklist: Optional[Set[str]] = None,
        whitelist: Optional[Set[str]] = None,
        filter_mention: Union[bool, Set[str]] = False,
        filter_by_id_mention: bool = False,
        hidden_link: Optional[str] = None,
        hidden_link_rules: Optional[dict[str, str]] = None,
        hidden_link_max: int = 0,
    ) -> None:
        self._placeholder = utils.add_surrogate(placeholder)
        self._placeholder_len = len(self._placeholder)

        self._url_matcher = UrlMatcher(blacklist or set(), whitelist or set())

        self._filter_mention = None
        self._mention_blacklist = None
        if isinstance(filter_mention, bool):
            self._filter_mention = filter_mention
        else:
            self._mention_blacklist = filter_mention

        self._filter_by_id_mention = filter_by_id_mention

        for url in (hidden_link, *(v or None for v in (hidden_link_rules or {}).values())):
            if url is not None and not re.fullmatch(r"(?:https?|tg)://\S+", url):
                raise ValueError(f"hidden_link must be a link (https://…), got {url!r}")
        self._hidden_link = hidden_link
        self._hidden_link_rules = [(_compile_keyword(k), v) for k, v in (hidden_link_rules or {}).items()]
        self._hidden_link_max = hidden_link_max

    def _is_hidden_link(self, word: str, url: str) -> bool:
        """A filtered URL under a word, not under a sign, nothing or a mention
        the placeholder replaces."""
        if self._mention_blacklist is not None and self._match_mention(word):
            return False
        return any(ch.isalnum() for ch in word) and self._url_matcher.match(url)

    def _hidden_link_for(self, line: str) -> Optional[str]:
        """Where the hidden link that ends `line` leads now (None: it's removed)."""
        for pattern, url in self._hidden_link_rules:
            if pattern.search(line):
                return url or None
        return self._hidden_link

    def _hidden_targets(self, text: str, entities: list[types.TypeMessageEntity]) -> dict[int, str]:
        """`id` of a hidden link's entity -> where it leads now (none: it's removed).
        `text` with surrogates. Touching entities of one URL are one link: Telegram
        cuts it where a part of its words has another style."""
        links: list[tuple[int, list[types.MessageEntityTextUrl]]] = []  # (end, its entities)
        for e in entities:
            if not isinstance(e, types.MessageEntityTextUrl):
                continue
            pieces = links.pop()[1] if links and links[-1][0] == e.offset and links[-1][1][0].url == e.url else []
            links.append((e.offset + e.length, [*pieces, e]))
        links = [
            (end, pieces) for end, pieces in links
            if self._is_hidden_link(utils.del_surrogate(text[pieces[0].offset : end]), pieces[0].url)
        ]
        if self._hidden_link_max and len(links) > self._hidden_link_max:
            return {}
        targets = {}
        before = 0  # the end of the link before: its word isn't the next one's
        for end, pieces in links:
            start = pieces[0].offset
            line = text[before:start].rpartition("\n")[2] + text[start:end]
            if url := self._hidden_link_for(utils.del_surrogate(line)):
                targets.update((id(e), url) for e in pieces)
            before = end
        return targets

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        if message.rich_message is not None:  # its copy as one: its blocks alike
            self._process_rich(message.rich_message)
        filtered_text = utils.add_surrogate(message.message or "")
        filtered_entities = list[types.TypeMessageEntity]()
        targets = self._hidden_targets(filtered_text, message.entities or [])

        for entity in message.entities or []:
            drop_entity = False
            update_pos = False

            entity_text = filtered_text[entity.offset : entity.offset + entity.length]
            if (
                isinstance(entity, types.MessageEntityUrl)
                and self._url_matcher.match(entity_text)
            ) or (
                isinstance(entity, types.MessageEntityMention)
                and self._match_mention(entity_text)
            ) or (
                isinstance(entity, types.MessageEntityTextUrl)
                and self._mention_blacklist is not None
                and self._match_mention(entity_text)
            ):
                filtered_text = (
                    filtered_text[: entity.offset]
                    + self._placeholder
                    + filtered_text[entity.offset + entity.length :]
                )
                entity_len_diff = self._placeholder_len - entity.length
                update_pos = True
                drop_entity = True
            elif (
                self._filter_by_id_mention
                and isinstance(entity, types.MessageEntityMentionName)
            ) or (
                isinstance(entity, types.MessageEntityTextUrl)
                and self._url_matcher.match(entity.url)
            ):
                if id(entity) in targets:
                    entity.url = targets[id(entity)]
                else:
                    drop_entity = True

            if update_pos is True:
                self.update_entities_params(
                    message.entities,
                    entity.offset,
                    entity.offset + entity.length,
                    entity_len_diff,
                )

            if drop_entity is False:
                filtered_entities.append(entity)

        # Double check for URLs in text
        offset_error = 0
        for start, end in self._url_matcher.search(filtered_text):
            actual_start = start + offset_error
            actual_end = end + offset_error

            filtered_text = (
                filtered_text[:actual_start]
                + self._placeholder
                + filtered_text[actual_end:]
            )

            diff = self._placeholder_len - (end - start)
            offset_error += diff

            self.update_entities_params(
                filtered_entities, actual_start, actual_end, diff
            )

        # Filter link preview
        if (
            isinstance(message.media, types.MessageMediaWebPage)
            and isinstance(message.media.webpage, types.WebPage)
            and self._url_matcher.match(message.media.webpage.url)
        ):
            message.media = None

        # a link whose word was a filtered URL, with an empty placeholder: nothing left of it
        message.entities = [e for e in filtered_entities if e.length > 0]
        message.message = utils.del_surrogate(filtered_text)

        return FilterResult(FilterAction.CONTINUE, message)

    def _process_rich(self, rich: types.RichMessage) -> None:
        """`rich`'s blocks as a text's entities above: a link or a mention by
        the placeholder, a link of a text (a button's too) dropped or led to
        ours (not a button's), its text kept; a URL in a plain text by the placeholder. A button row's
        button of such a link is left out."""
        placeholder = utils.del_surrogate(self._placeholder)
        hidden = sum(
            isinstance(n, types.TextUrl) and self._is_hidden_link(flatten_text(n)[0], n.url) for n in walk(rich.blocks)
        )
        contents = self._hidden_link_max and hidden > self._hidden_link_max

        def change(text):
            plain = flatten_text(text)[0]
            if (
                (isinstance(text, types.TextAutoUrl) and self._url_matcher.match(plain))
                or (isinstance(text, types.TextMention) and self._match_mention(plain))
                or (isinstance(text, types.TextUrl) and self._mention_blacklist is not None
                    and self._match_mention(plain))
            ):
                return types.TextPlain(placeholder)
            if isinstance(text, types.TextUrl) and not contents and self._is_hidden_link(plain, text.url):
                url = self._hidden_link_for(plain)
                return types.TextUrl(text.text, url, 0) if url else text.text
            if (
                (self._filter_by_id_mention and isinstance(text, types.TextMentionName))
                or (isinstance(text, types.TextUrl) and self._url_matcher.match(text.url))
                or (isinstance(text, types.TextButton) and isinstance(text.type, types.InlineButtonTypeUrl)
                    and self._url_matcher.match(text.type.url))
            ):
                return text.text
            if isinstance(text, types.TextPlain):
                surrogate = utils.add_surrogate(text.text)
                spans = self._url_matcher.search(surrogate)
                for start, end in reversed(spans):
                    surrogate = surrogate[:start] + self._placeholder + surrogate[end:]
                return types.TextPlain(utils.del_surrogate(surrogate)) if spans else None
            return None

        map_texts(rich.blocks, change)
        for row in walk(rich.blocks):
            if isinstance(row, types.PageBlockButtonRow):
                row.buttons = [b for b in row.buttons if not (
                    isinstance(b.type, types.InlineButtonTypeUrl) and self._url_matcher.match(b.type.url))]

    def _match_mention(self, mention: str) -> bool:
        if self._filter_mention is not None:
            return self._filter_mention

        if self._mention_blacklist and mention not in self._mention_blacklist:
            return False

        return True


class ForwardFormatFilter(ChannelName, MessageLink, UpdateEntitiesParams, MessageFilter):
    """Filter that adds a forwarding formatting (markdown supported):

    Example:
    ```
    {message_text}

    Forwarded from [{channel_name}]({message_link})
    ```

    Args:
        format (str): Forward header format,
        where `{channel_name}`, `{message_link}`, `{sender_title}`, `{sender_username}`
        and `{message_text}` are placeholders to actual incoming message values.
    """

    mutates_content = True

    MESSAGE_PLACEHOLDER: str = "{message_text}"
    CHANNEL_NAME_PLACEHOLDER: str = "{channel_name}"
    MESSAGE_LINK_PLACEHOLDER: str = "{message_link}"
    SENDER_TITLE_PLACEHOLDER: str = "{sender_title}"
    SENDER_USERNAME_PLACEHOLDER: str = "{sender_username}"

    DEFAULT_FORMAT: str = (
        "{message_text}\n\nForwarded from [{channel_name}]({message_link})"
    )

    def __init__(self, format: str = DEFAULT_FORMAT) -> None:
        self._format = format

        if self.MESSAGE_PLACEHOLDER not in format:
            # Without it `_process_message` finds offset -1, drops the original
            # body and shifts header entities by a bogus diff.
            raise ValueError(
                f"ForwardFormatFilter: format must contain "
                f"{self.MESSAGE_PLACEHOLDER}: {format!r}"
            )

        try:
            probe = self._format.format(
                channel_name="", message_link="", sender_title="",
                sender_username="", message_text=self.MESSAGE_PLACEHOLDER,
            )
            probe.format(message_text="")
        except (KeyError, IndexError, ValueError) as e:
            raise ValueError(
                f"ForwardFormatFilter: invalid format string {self._format!r}: {e}"
            ) from e

        self._request_channel_name = (
            ForwardFormatFilter.CHANNEL_NAME_PLACEHOLDER in format
        )
        self._request_message_link = (
            ForwardFormatFilter.MESSAGE_LINK_PLACEHOLDER in format
        )
        self._request_sender_title = (
            ForwardFormatFilter.SENDER_TITLE_PLACEHOLDER in format
        )
        self._request_sender_username = (
            ForwardFormatFilter.SENDER_USERNAME_PLACEHOLDER in format
        )

        from telethon.extensions import markdown as md_parser

        self._parser = md_parser
        # _carries_header's answers by (chat, id, edit_date): an edit runs this
        # (one per direction, shared by its targets) once per mirror — one
        # lookup per edit, not one per target.
        self._header_cache: LRUCache[tuple, bool] = LRUCache(capacity=64)

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        # Skip format editing for empty album's items — except the one that
        # got the header when the album was sent (an edit would erase it)
        if (
            event_type is events.MessageEdited.Event
            and message.grouped_id
            and not message.message
            and not await self._carries_header(message)
        ):
            return FilterResult(FilterAction.CONTINUE, message)

        message_link = (
            self.message_link(message) or "" if self._request_message_link else ""
        )
        channel_name = (
            self.channel_name(message) or "" if self._request_channel_name else ""
        )

        sender_title: str = ""
        sender_username: str = ""

        if self._request_sender_title or self._request_sender_username:
            sender: Optional[
                Union[types.User, types.Channel]
            ] = await message.get_sender()

            if sender:
                if self._request_sender_title:
                    sender_title = utils.get_display_name(sender) or ""

                if self._request_sender_username:
                    sender_username = sender.username or ""

        # Fill all placeholders, except {message_text}
        pre_formatted_message = self._format.format(
            channel_name=channel_name,
            message_link=message_link,
            sender_title=sender_title,
            sender_username=sender_username,
            message_text=self.MESSAGE_PLACEHOLDER,
        )
        pre_formatted_text, pre_formatted_entities = self._parser.parse(
            pre_formatted_message
        )
        if message.rich_message is not None:  # its copy as one: paragraphs around its blocks
            head, tail = self._around(pre_formatted_text, pre_formatted_entities)
            message.rich_message.blocks = [*head, *message.rich_message.blocks, *tail]

        # In UTF-16 units, like every Telegram entity offset: an astral emoji
        # (e.g. 🚀) before the placeholder is 2 units, not 1 code point.
        message_offset = _utf16_len(
            pre_formatted_text[: pre_formatted_text.find(self.MESSAGE_PLACEHOLDER)]
        )

        if message.entities and message_offset > 0:
            # Move message entities to start of message placeholder
            for entity in message.entities:
                entity.offset += message_offset

        if pre_formatted_entities:
            # Update entities position after message placeholder
            message_placeholder_length_diff = (
                # Telegram offsets are calculated with surrogates
                _utf16_len(message.message or "")
                - len(self.MESSAGE_PLACEHOLDER)
            )

            # Shift entities after the placeholder and resize the ones that
            # contain it (e.g. `**{message_text}**`) to the substituted body.
            self.update_entities_params(
                pre_formatted_entities,
                message_offset,
                message_offset + len(self.MESSAGE_PLACEHOLDER),
                message_placeholder_length_diff,
            )

            if message.entities:
                message.entities.extend(pre_formatted_entities)
            else:
                message.entities = pre_formatted_entities

        # `.replace`, not a second `.format()`: a channel/sender name that itself
        # contains `{`/`}` would make `str.format` raise KeyError here.
        message.message = pre_formatted_text.replace(
            self.MESSAGE_PLACEHOLDER, message.message or ""
        )

        return FilterResult(FilterAction.CONTINUE, message)

    def _around(self, text: str, entities: list) -> Tuple[list, list]:
        """The formatted `text` (with entities) before and after its message
        placeholder, as a rich post's paragraphs. An entity around the
        placeholder (``**{message_text}**``) is kept on its parts alone."""
        s = utils.add_surrogate(text)
        start = s.find(self.MESSAGE_PLACEHOLDER)
        end = start + len(self.MESSAGE_PLACEHOLDER)

        def part(a: int, b: int) -> list:
            cut = []
            for e in entities:
                lo, hi = max(e.offset, a), min(e.offset + e.length, b)
                if lo < hi:
                    e = copy.copy(e)
                    e.offset, e.length = lo - a, hi - lo
                    cut.append(e)
            return paragraphs(utils.del_surrogate(s[a:b]), cut)

        return part(0, start), part(end, len(s))

    async def _carries_header(self, message: EventMessage) -> bool:
        """Whether this empty album item got the header at send time: the
        album's first item when no item has text (``_process_album``). One
        request for the items around it (an album is at most 10); False when
        it can't tell — the item is then left as it is."""
        client = getattr(message, "_client", None)
        if client is None:
            return False
        key = (message.chat_id, message.id, message.edit_date)
        if key in self._header_cache:
            return self._header_cache[key]
        try:
            around = await client.get_messages(
                # ids start at 1: the first posts of a channel have no 9 before them
                message.chat_id, ids=list(range(max(1, message.id - 9), message.id + 10))
            )
        except Exception:  # noqa: BLE001 - a best-effort guess, never fatal to the edit
            return False
        album = [m for m in around if m is not None and m.grouped_id == message.grouped_id]
        carries = (bool(album) and not any(m.message for m in album)
                   and min(m.id for m in album) == message.id)
        self._header_cache[key] = carries
        return carries

    async def _process_album(
        self, album: EventAlbumMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventAlbumMessage]:
        # Process first message with non-empty text or first message
        message_idx, message_album = next(
            ((idx, message) for idx, message in enumerate(album) if message.message),
            (0, album[0]),
        )

        filter_action, album[message_idx] = await self._process_message(
            message_album, event_type
        )

        return FilterResult(filter_action, album)


class MappedNameForwardFormat(MappedChannelName, ForwardFormatFilter):
    """Filter that adds a forwarding formatting (markdown supported)
    with mapped channel name:

    Example:
    ```
    {message_text}

    Forwarded from [{channel_name}]({message_link})
    ```

    Args:
        mapped (dict[int, str]): Mapped channel names: CHANNEL_ID -> CHANNEL_NAME

        format (str): Forward header format,
        where `{channel_name}`, `{message_link}` and `{message_text}`
        are placeholders to actual incoming message values.
    """

    def __init__(self, mapped: dict[int, str], format: str) -> None:
        MappedChannelName.__init__(self, mapped)
        ForwardFormatFilter.__init__(self, format)


class FooterFilter(ForwardFormatFilter):
    """A footer (markdown) under every post: after its text, apart by an empty
    line; alone on a post without one (a photo without a caption), but on
    media that takes none (a sticker, a round video, a poll, dice…); a rich
    post's (``telemirror.richmessage``) also as paragraphs after its blocks. Built from
    the config's ``footer:`` (``telemirror.config``), the last of the filters.

    Args:
        text (str): The footer, e.g. ``🤝 [OTC](https://t.me/otc)``; without
            ``{`` and ``}`` (ForwardFormatFilter's placeholders).
    """

    def __init__(self, text: str) -> None:
        if "{" in text or "}" in text:
            raise ValueError(f"footer: {{ and }} aren't allowed in it, got {text!r}")
        super().__init__(self.MESSAGE_PLACEHOLDER + "\n\n" + text)
        self._alone = ForwardFormatFilter(self.MESSAGE_PLACEHOLDER + text)

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        if not message.message:
            if message.rich_message is None and not takes_caption(message.media):
                return FilterResult(FilterAction.CONTINUE, message)
            return await self._alone._process_message(message, event_type)
        return await super()._process_message(message, event_type)


def takes_caption(media) -> bool:
    """A photo or a file (a video, a voice note…), but a sticker or a round video.
    The media as a re-uploading filter left it too (WatermarkRemovalFilter…: a
    photo an upload handle, a document an uploaded one), or a rich post's
    photo or document (``telemirror.richmessage``).
    None: an edit's, whose copy keeps its media (`EventProcessor.edit_message`).
    A list: a big video's parts (RestrictSavingContentBypassFilter)."""
    if isinstance(media, list):
        media = media[0]
    if isinstance(media, types.MessageMediaDocument):
        media = media.document
        if not isinstance(media, types.Document):
            return False
    if media is None or isinstance(media, (
        types.MessageMediaPhoto, types.Photo, types.InputFile, types.InputFileBig, types.InputMediaUploadedPhoto,
    )):
        return True
    return isinstance(media, (types.Document, types.InputMediaUploadedDocument)) and not any(
        isinstance(a, types.DocumentAttributeSticker)
        or (isinstance(a, types.DocumentAttributeVideo) and a.round_message)
        for a in media.attributes
    )


class KeywordReplaceFilter(UpdateEntitiesParams, MessageFilter):
    """Filter that maps keywords. A post without media whose text the rules cut
    to nothing is skipped.

    Args:
        keywords (dict[str, str]): Keywords map
    """

    mutates_content = True

    def __init__(self, keywords: dict[str, str]) -> None:
        # (compiled pattern, replacement, is_regex) — applied to the plain text,
        # not Telethon's surrogate form: there `.` or `[🔥]` could match half of
        # an emoji and leave a broken string behind.
        self._rules: list[tuple[re.Pattern[str], str, bool]] = []
        for k, v in keywords.items():
            pattern = _compile_keyword(k)
            is_regex = k.startswith("r'")
            if not is_regex:  # a plain keyword's replacement is inserted as is
                self._rules.append((pattern, v, False))
                continue
            try:
                # `Pattern.sub` validates the replacement template (group
                # references included) up front, even against an empty
                # string with no match — same fail-fast-at-load-time
                # contract as `_compile_keyword` for the pattern itself,
                # instead of a bare `re.error` the first time a real message
                # happens to match.
                pattern.sub(v, "")
            except re.error as e:
                raise ValueError(
                    f"invalid replacement {v!r} for keyword pattern {k!r}: {e}"
                ) from e
            self._rules.append((pattern, v, True))  # a regex: keeps configured casing

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        if message.rich_message is not None:  # its copy as one: each text of its blocks
            for node in walk(message.rich_message.blocks):
                if isinstance(node, (types.TextPlain, types.TextWithEntities)):
                    for regex, replacement, is_regex in self._rules:
                        node.text = self._apply_rule(
                            regex, replacement, is_regex, node.text, getattr(node, "entities", [])
                        )
        if not message.message:
            return FilterResult(FilterAction.CONTINUE, message)

        filtered_text = message.message
        filtered_entities = message.entities or []

        for regex, replacement, is_regex in self._rules:
            filtered_text = self._apply_rule(
                regex, replacement, is_regex, filtered_text, filtered_entities
            )

        # a text cut whole leaves its link or style with no length
        message.entities = [e for e in filtered_entities if e.length > 0]
        message.message = filtered_text

        no_media = message.media is None or isinstance(message.media, types.MessageMediaWebPage)
        if not filtered_text.strip() and no_media and message.rich_message is None:
            return FilterResult(FilterAction.DISCARD, message)  # nothing left to send
        return FilterResult(FilterAction.CONTINUE, message)

    def _apply_rule(
        self,
        regex: re.Pattern[str],
        replacement: str,
        is_regex: bool,
        text: str,
        entities: list[types.TypeMessageEntity],
    ) -> str:
        # `text` and `entities` share one coordinate space per rule, so the
        # running error starts at zero for every rule.
        offset_error = 0

        def repl(match: re.Match[str]) -> str:
            nonlocal offset_error
            # `\1` / `\g<0>` only in a regex rule's replacement: a plain
            # keyword's is literal text (a backslash in it stays a backslash).
            result = match.expand(replacement) if is_regex else replacement

            # Case-transfer only for plain word keywords; an explicit `r'...'`
            # replacement keeps its configured casing.
            if not is_regex:
                full_match = match.group()
                if full_match.islower():
                    result = result.lower()
                elif full_match.istitle():
                    result = result.title()
                elif full_match.isupper():
                    result = result.upper()

            # Entities count UTF-16 units (an emoji outside the BMP is two),
            # the match counts characters. Shift by the final string's length:
            # case transfer can change it (e.g. "ß".upper() == "SS").
            match_start = _utf16_len(text[: match.start()])
            match_end = match_start + _utf16_len(match.group())
            diff = _utf16_len(result) - (match_end - match_start)
            self.update_entities_params(
                entities,
                match_start + offset_error,
                match_end + offset_error,
                diff,
            )
            offset_error += diff
            return result

        return regex.sub(repl, text)


_FOOTER_LINK = re.compile(r"t\.me/|telegram\.me/|https?://|www\.|@\w{4,}", re.IGNORECASE)
_FOOTER_ENTITIES = (
    types.MessageEntityUrl,
    types.MessageEntityTextUrl,
    types.MessageEntityMention,
    types.MessageEntityMentionName,
)
_FOOTER_LINE_MAX = 100  # characters: a longer line is content, not a signature


def _bare_url(url: str) -> str:
    """``https://www.T.me/x/`` → ``t.me/x``: to tell a preview's URL in a text."""
    url = url.strip().lower().removeprefix("https://").removeprefix("http://")
    return url.removeprefix("www.").rstrip("/")


class StripFooterFilter(MessageFilter):
    """Cut the source's promo tail («Подпишись на @channel») off a post: bottom
    up, at most ``max_lines`` short lines (≤ 100 characters) with a link or an
    @mention (a text link counts), with the separator lines (no letters or
    digits: ``➖➖➖``, ``👇``) and blank lines around them. Stops at the first
    other line. The link preview goes too when its link was in the tail. A post
    without media that would end up empty stays as it is.

    Args:
        max_lines (`int`, optional): Lines with links to cut, at most. Defaults to 3.
    """

    mutates_content = True

    def __init__(self, max_lines: int = 3) -> None:
        if int(max_lines) < 1:
            raise ValueError(f"StripFooterFilter: max_lines must be 1 or more, got {max_lines!r}")
        self._max_lines = int(max_lines)

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        if message.rich_message is not None:  # its copy as one: its last paragraphs
            self._process_rich(message.rich_message)
        if not message.message:
            return FilterResult(FilterAction.CONTINUE, message)
        text = utils.add_surrogate(message.message)  # the entities' UTF-16 coordinates
        entities = message.entities or []
        cut = self._cut(text, entities)
        keep = len(text[:cut].rstrip())
        no_media = (message.media is None or isinstance(message.media, types.MessageMediaWebPage)) and not (
            media_ids(message))  # a rich post's photos are its media
        if cut == len(text) or (keep == 0 and no_media):
            return FilterResult(FilterAction.CONTINUE, message)

        if isinstance(message.media, types.MessageMediaWebPage) and isinstance(
            message.media.webpage, types.WebPage
        ):
            tail = utils.del_surrogate(text[keep:]).lower()
            tail_urls = {
                e.url for e in entities
                if isinstance(e, types.MessageEntityTextUrl) and e.offset + e.length > keep
            }
            preview = _bare_url(message.media.webpage.url)
            mention = "@" + preview.removeprefix("t.me/") if preview.startswith("t.me/") else None
            if preview in tail or (mention and mention in tail) or any(_bare_url(u) == preview for u in tail_urls):
                message.media = None
        kept = []
        for e in entities:
            if e.offset >= keep:
                continue
            e.length = min(e.length, keep - e.offset)
            kept.append(e)
        message.entities = kept
        message.message = utils.del_surrogate(text[:keep])
        return FilterResult(FilterAction.CONTINUE, message)

    def _cut(self, text: str, entities: list) -> int:
        """Where `text`'s tail starts (`len(text)` — none): a surrogate text and
        its entities."""
        cut, links, pos = len(text), 0, len(text)
        while pos > 0 and links < self._max_lines:
            start = text.rfind("\n", 0, pos) + 1
            line = utils.del_surrogate(text[start:pos])
            has_link = bool(_FOOTER_LINK.search(line)) or any(
                isinstance(e, _FOOTER_ENTITIES) and e.offset < pos and e.offset + e.length > start
                for e in entities
            )
            if has_link and len(line.strip()) <= _FOOTER_LINE_MAX:
                links += 1
                cut = start
            elif any(ch.isalnum() for ch in line):
                break
            elif links and line.strip():  # a separator above a cut line goes with it
                cut = start
            pos = start - 1
        return cut

    def _process_rich(self, rich: types.RichMessage) -> None:
        """`rich`'s tail as a text's (`flatten`'s): its last paragraphs of it
        (`cut_blocks`; one that holds more than the tail stays whole). One of
        nothing but the tail and no photos stays as it is."""
        text, entities = flatten(rich)
        text = utils.add_surrogate(text)
        cut = self._cut(text, entities)
        if cut == len(text) or (len(text[:cut].rstrip()) == 0 and not (rich.photos or rich.documents)):
            return
        cut_blocks(rich, cut)


class SkipWithKeywordsFilter(MessageFilter):
    """Skips message if some keyword found

    Args:
        keywords (set[str]): Keywords set
    """

    def __init__(self, keywords: set[str]) -> None:
        if not keywords:
            # An empty set compiles to `re.compile("")`, which matches every
            # string — SkipWith would drop all messages, AllowWith would pass
            # all. That's a config typo, not a valid setup.
            raise ValueError(
                f"{type(self).__name__} requires a non-empty keywords set"
            )
        try:
            self._lookup_regex = re.compile(
                "|".join(_compile_keyword(k).pattern for k in keywords),
                flags=re.IGNORECASE,
            )
        except re.error as e:  # each compiles alone, not together (a group name used twice…)
            raise ValueError(f"keywords {sorted(keywords)!r} don't combine into one pattern: {e}") from e

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        return FilterResult(
            FilterAction.CONTINUE
            if self._lookup_regex.search(text_of(message)) is None
            else FilterAction.DISCARD,
            message,
        )


class AllowWithKeywordsFilter(SkipWithKeywordsFilter):
    """Allow message if some keyword found

    Args:
        keywords (set[str]): Keywords set
    """

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        return FilterResult(
            FilterAction.CONTINUE
            if self._lookup_regex.search(text_of(message)) is not None
            else FilterAction.DISCARD,
            message,
        )

    async def _process_album(
        self, album: EventAlbumMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventAlbumMessage]:
        """An album's caption is on one item, the rest have no text: it passes
        when any item has a keyword (not only when every one does)."""
        found = any(self._lookup_regex.search(text_of(m)) for m in album)
        return FilterResult(FilterAction.CONTINUE if found else FilterAction.DISCARD, album)


class SkipWithUrlFilter(MessageFilter):
    """Skip message if it contains a URL matching the blacklist.

    Checks MessageMediaWebPage (link preview URL), MessageEntityTextUrl (entity.url),
    MessageEntityUrl (bare URL text), and MessageEntityMention (@username).
    A rich post's links and @mentions (``richmessage.links_of``) alike.
    Matching is case-insensitive, scheme-independent, and prefix-based
    (e.g. blacklisting "t.me/channel" also blocks "t.me/channel/42").
    Every link form that opens the same chat — telegram.me / telegram.dog /
    www.t.me hosts, the <name>.t.me subdomain, the t.me/s/<name> web preview
    and tg://resolve?domain=… deep links (any parameter order) — is folded into
    the t.me/<name> form, so one t.me entry covers them all.

    Args:
        blacklist (Set[str]): URL prefixes to block.
    """

    def __init__(self, blacklist: Set[str]) -> None:
        self._blacklist = {normalize_url(u) for u in blacklist}
        # Extract usernames only from direct t.me/<username> entries (no sub-path)
        self._usernames = {
            b[len("t.me/"):]
            for b in self._blacklist
            if b.startswith("t.me/") and b.count("/") == 1
        }

    def _matches(self, url: str) -> bool:
        norm = normalize_url(url)
        return any(
            norm == b or norm.startswith((f"{b}/", f"{b}?", f"{b}#"))
            for b in self._blacklist
        )

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        if isinstance(message.media, types.MessageMediaWebPage):
            url = getattr(getattr(message.media, "webpage", None), "url", None)
            if url and self._matches(url):
                return FilterResult(FilterAction.DISCARD, message)
        surrogate = utils.add_surrogate(message.message or "")
        for entity in message.entities or []:
            if isinstance(entity, types.MessageEntityTextUrl):
                if self._matches(entity.url):
                    return FilterResult(FilterAction.DISCARD, message)
            elif isinstance(entity, types.MessageEntityUrl):
                url_text = utils.del_surrogate(
                    surrogate[entity.offset : entity.offset + entity.length]
                )
                if self._matches(url_text):
                    return FilterResult(FilterAction.DISCARD, message)
            elif isinstance(entity, types.MessageEntityMention) and self._usernames:
                mention = utils.del_surrogate(
                    surrogate[entity.offset : entity.offset + entity.length]
                )
                if mention.lstrip("@").lower() in self._usernames:
                    return FilterResult(FilterAction.DISCARD, message)
        for link in links_of(message):  # a rich post's
            if link.lstrip("@").lower() in self._usernames if link.startswith("@") else self._matches(link):
                return FilterResult(FilterAction.DISCARD, message)
        return FilterResult(FilterAction.CONTINUE, message)


