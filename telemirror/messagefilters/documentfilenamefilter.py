import logging
import os
import re
from typing import Optional, Type

from telethon.tl import types

from ..hints import EventLike, EventMessage
from ..misc.links import private_message_link
from ._media import (
    UPLOAD_LIMIT_BYTES,
    ReuploadCache,
    cached_media_result,
    cached_reupload,
    downloaded_tempfile,
    filename_of,
    reupload_errors,
)
from .base import FilterAction, FilterResult, MessageFilter

logger = logging.getLogger(__name__)


# Videos the chat shows in a player, without the file name; an .mkv or .avi is
# shown as a file.
_PLAYED_IN_CHAT = ("video/mp4", "video/quicktime")


def _is_media_like(attributes) -> bool:
    """Stickers, voice notes, round videos and GIFs: media the user sees no
    file name for in the chat, only once saved. Telegram still attaches a
    ``DocumentAttributeFilename`` to some of them (e.g. ``sticker.webp``), so
    this decides by kind, not by whether a filename is present."""
    return any(
        isinstance(a, (types.DocumentAttributeSticker, types.DocumentAttributeAnimated))
        or (isinstance(a, types.DocumentAttributeAudio) and a.voice)
        or (isinstance(a, types.DocumentAttributeVideo) and a.round_message)
        for a in attributes
    )


class DocumentFilenameFilter(MessageFilter):
    """Rewrites the filename of mirrored documents.

    Appends ``suffix`` and removes unwanted substrings (case-insensitive);
    an audio file's title gets the same treatment, its performer only loses
    the substrings.
    Only documents that carry a ``DocumentAttributeFilename`` are affected;
    photos have none. Voice notes, round videos and GIFs only lose the
    substrings, one without them passes through; stickers always do.

    Place after `RestrictSavingContentBypassFilter`: for a `noforwards` source
    that filter already re-uploads the file, so this one only patches the
    filename attribute in place. For a plain reference document it downloads
    and re-uploads the file with the new name (once per file, cached across a
    broadcast fan-out).

    Args:
        suffix (str): text appended as ``{name} - {suffix}``, to the audio
            title too.
        remove (list[str]): substrings stripped from the filename and the
            audio title/performer.
        suffix_videos (bool): False — an MP4/MOV video isn't downloaded and uploaded
            again just for the suffix (its name isn't seen in the chat): it
            passes through unless its name has a substring to remove.
    """

    mutates_content = True
    consumes_media = True

    def __init__(
        self, suffix: str = "", remove: Optional[list[str]] = None, suffix_videos: bool = True
    ) -> None:
        self._suffix = suffix
        self._suffix_videos = suffix_videos
        self._remove_regex = None
        if remove:
            alternation = "|".join(
                re.escape(s) for s in sorted(remove, key=len, reverse=True)
            )
            # the fragment itself plus any bracket wrapping and one adjacent
            # separator, so removing it doesn't leave "[] " or "__" behind
            self._remove_regex = re.compile(
                rf"[\[({{]?\s*(?:{alternation})\s*[\])}}]?[ _-]?",
                flags=re.IGNORECASE,
            )

        self._cache = ReuploadCache()

    def _rename(self, name: str, media_like: bool = False) -> str:
        stem, ext = os.path.splitext(name)
        if media_like:
            if self._remove_regex is None or not self._remove_regex.search(stem):
                return name
            stem = self._remove_regex.sub("", stem).strip(" _-") or self._suffix
            return f"{stem}{ext}"
        return f"{self._rename_stem(stem)}{ext}"

    def _rename_stem(self, stem: str) -> str:
        # Idempotency: strip a suffix marker left by a previous pass (e.g.
        # cache hit, or reprocessing after RestrictSavingContentBypassFilter)
        # *before* `remove`-list cleanup runs, then re-append it
        # unconditionally below — rather than gating the append on an
        # "already suffixed?" flag computed before cleanup, which a `remove`
        # entry overlapping the suffix text could invalidate (stripping the
        # suffix out from under a flag that still thinks it's there).
        if self._suffix:
            if stem == self._suffix:
                stem = ""
            elif stem.endswith(f" - {self._suffix}"):
                stem = stem[: -len(f" - {self._suffix}")]

        if self._remove_regex is not None:
            stem = self._remove_regex.sub("", stem).strip(" _-")

        if self._suffix:
            stem = f"{stem} - {self._suffix}" if stem else self._suffix

        return stem

    def _patched(self, attributes) -> list:
        """The attributes with the new file name and a clean audio title."""
        patched = []
        media_like = _is_media_like(attributes)
        for a in attributes:
            if isinstance(a, types.DocumentAttributeFilename):
                a = types.DocumentAttributeFilename(self._rename(a.file_name, media_like))
            elif isinstance(a, types.DocumentAttributeAudio):
                performer = a.performer
                if performer and self._remove_regex:
                    performer = self._remove_regex.sub("", performer).strip(" _-")
                a = types.DocumentAttributeAudio(
                    a.duration,
                    a.voice,
                    self._rename_stem(a.title) if a.title else None,
                    performer or None,
                    a.waveform,
                )
            patched.append(a)
        return patched

    def _has_removable(self, doc: types.Document) -> bool:
        """The file name or the audio title/performer has a substring to remove."""
        names = [filename_of(doc)]
        for a in doc.attributes:
            if isinstance(a, types.DocumentAttributeAudio):
                names += [a.title, a.performer]
        return self._remove_regex is not None and any(n and self._remove_regex.search(n) for n in names)

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        media = message.media

        # Already re-uploaded upstream (e.g. RestrictSavingContentBypassFilter):
        # patch the filename attribute in place, no download.
        if isinstance(media, types.InputMediaUploadedDocument):
            media.attributes = self._patched(media.attributes)
            return FilterResult(FilterAction.CONTINUE, message)

        if not isinstance(media, types.MessageMediaDocument) or not isinstance(
            media.document, types.Document
        ):
            return FilterResult(FilterAction.CONTINUE, message)

        doc = media.document
        old_name = filename_of(doc)
        if old_name is None or any(
            isinstance(a, types.DocumentAttributeSticker) for a in doc.attributes
        ):
            return FilterResult(FilterAction.CONTINUE, message)

        new_name = self._rename(old_name, _is_media_like(doc.attributes))
        if new_name == old_name or (
            not self._suffix_videos
            and doc.mime_type in _PLAYED_IN_CHAT
            and any(isinstance(a, types.DocumentAttributeVideo) for a in doc.attributes)
            and self._rename(old_name, media_like=True) == old_name  # nothing to remove
        ):
            return FilterResult(FilterAction.CONTINUE, message)

        result = cached_media_result(self._cache, message)
        if result is not None:
            return result

        if doc.size > UPLOAD_LIMIT_BYTES:
            logger.info(
                "DocumentFilenameFilter: skipping rename of %.2f GB file (chat_id=%s) — "
                "exceeds the ~2GB upload limit for accounts without Telegram Premium",
                doc.size / 1024**3,
                message.chat_id,
            )
            return FilterResult(FilterAction.CONTINUE, message)

        uploaded = await self._reupload(
            message, new_name, doc, self._patched(doc.attributes)
        )
        if uploaded is not None:
            message.media = uploaded

        return FilterResult(FilterAction.CONTINUE, message)

    @cached_reupload()
    @reupload_errors(
        fallback=None,
        media_error_fmt="DocumentFilenameFilter: download failed, mirroring original name (%s)",
        exception_fmt="DocumentFilenameFilter: rename failed (%s), sending original",
        log_arg=lambda message: private_message_link(message.chat_id, message.id),
    )
    async def _reupload(self, message, new_name, doc, attributes):
        async with downloaded_tempfile(
            message, suffix=os.path.splitext(new_name)[1], original_goes=not self._has_removable(doc)
        ) as tmp_path:
            handle = await message._client.upload_file(
                tmp_path, file_name=new_name
            )
        return types.InputMediaUploadedDocument(
            file=handle, mime_type=doc.mime_type, attributes=attributes
        )
