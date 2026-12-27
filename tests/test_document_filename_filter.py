"""DocumentFilenameFilter._rename is a pure string transform — test it directly."""

import pytest
from telethon import errors, events
from telethon.tl import types

from telemirror.messagefilters import MediaDownloadError
from telemirror.messagefilters.base import FilterAction
from telemirror.messagefilters.documentfilenamefilter import DocumentFilenameFilter
from tests.conftest import make_message, run


def test_suffix_applied_and_remove_substring_stripped():
    f = DocumentFilenameFilter(suffix="Movie", remove=["ADS"])
    assert f._rename("Movies Pack [ADS].mkv") == "Movies Pack - Movie.mkv"


def test_already_suffixed_is_idempotent():
    f = DocumentFilenameFilter(suffix="Movie")
    assert f._rename("X - Movie.mkv") == "X - Movie.mkv"


def test_stem_equal_to_bare_suffix_is_left_alone():
    f = DocumentFilenameFilter(suffix="Movie")
    assert f._rename("Movie.pdf") == "Movie.pdf"


def test_remove_strips_bracket_wrapping_and_one_separator():
    f = DocumentFilenameFilter(remove=["draft"])
    assert f._rename("report [draft].pdf") == "report.pdf"
    # fragment + one trailing separator is removed
    assert f._rename("report_draft_final.pdf") == "report_final.pdf"


def test_no_suffix_no_remove_is_noop():
    f = DocumentFilenameFilter()
    assert f._rename("whatever.zip") == "whatever.zip"


def test_suffix_boundary_with_remove_cruft_still_cleans_on_first_pass():
    """A source filename whose stem happens to already look "suffixed" (ends
    with " - {suffix}") must still get its `remove`-list cleanup applied on a
    genuine first pass — the idempotency guard only skips re-appending the
    suffix, not the cleanup."""
    f = DocumentFilenameFilter(suffix="Repost", remove=["WATERMARK"])
    result = f._rename("SomeFile WATERMARK - Repost.pdf")
    assert "WATERMARK" not in result
    assert result.endswith("Repost.pdf")


def test_remove_and_suffix_together_stay_idempotent_on_second_pass():
    f = DocumentFilenameFilter(suffix="Repost", remove=["WATERMARK"])
    once = f._rename("Movie WATERMARK.mkv")
    twice = f._rename(once)
    assert once == twice == "Movie - Repost.mkv"


def test_remove_entry_matching_the_suffix_text_does_not_lose_the_suffix():
    """`remove` overlapping `suffix` (e.g. both configured as the same word)
    must not let the cleanup strip the suffix marker out from under a stale
    idempotency check — the suffix is always re-appended after cleanup, so
    the result is stable across repeated passes instead of oscillating."""
    f = DocumentFilenameFilter(suffix="Repost", remove=["Repost"])
    once = f._rename("Movie - Repost.mkv")
    twice = f._rename(once)
    assert once == twice == "Movie - Repost.mkv"


def _doc_message(client):
    media = types.MessageMediaDocument(
        document=types.Document(
            id=5, access_hash=0, file_reference=b"", date=None,
            mime_type="application/pdf", size=1024, dc_id=1,
            attributes=[types.DocumentAttributeFilename(file_name="lecture.pdf")],
        )
    )
    msg = make_message(media=media, channel_id=1000)
    msg._client = client
    return msg


class _WorkingClient:
    def __init__(self):
        self.download_calls = 0

    async def download_media(self, message, file):
        self.download_calls += 1
        with open(file, "wb") as f:
            f.write(b"data")

    async def upload_file(self, path, file_name=None):
        return "uploaded-handle"


def test_process_message_skips_reupload_on_repeat_target_via_cache(monkeypatch):
    """A second _process_message call for the same media (simulating a second
    fan-out target reusing the already re-uploaded file) must short-circuit
    via the top-level ReuploadCache lookup before ever invoking the decorated
    `_reupload` coroutine, instead of paying for the rename/size-check
    pre-work again on every target and relying solely on `@cached_reupload`'s
    own internal caching."""
    f = DocumentFilenameFilter(suffix="@CitadelClan")
    client = _WorkingClient()

    calls = []
    orig_reupload = f._reupload

    async def spy(*a, **kw):
        calls.append(1)
        return await orig_reupload(*a, **kw)

    monkeypatch.setattr(f, "_reupload", spy)

    run(f._process_message(_doc_message(client), events.NewMessage.Event))
    run(f._process_message(_doc_message(client), events.NewMessage.Event))

    assert client.download_calls == 1
    assert len(calls) == 1


class _MDEClient:
    async def download_media(self, message, file):
        raise MediaDownloadError("t.me/c/1/2: exhausted")


def test_media_download_error_propagates_when_strict(strict_media):
    """past_mode: a download that outlived its retries propagates so the replay
    wrapper retries — not swallowed into mirroring the old name."""
    f = DocumentFilenameFilter(suffix="@CitadelClan")
    with pytest.raises(MediaDownloadError):
        run(f._process_message(_doc_message(_MDEClient()), events.NewMessage.Event))


def test_media_download_error_mirrors_original_when_not_strict():
    """Live mirror: the document goes out under its original name rather than
    being dropped."""
    f = DocumentFilenameFilter(suffix="@CitadelClan")
    msg = _doc_message(_MDEClient())
    action, result = run(f._process_message(msg, events.NewMessage.Event))
    assert action is FilterAction.CONTINUE
    assert result.media is msg.media  # untouched original


class _FloodClient:
    async def download_media(self, message, file):
        raise errors.FloodWaitError(request=None)


def test_flood_during_rename_reupload_propagates():
    """A >threshold FloodWait during the rename re-upload must reach past_mode's
    retry wrapper instead of being swallowed and sent under the old name."""
    f = DocumentFilenameFilter(suffix="@CitadelClan")
    with pytest.raises(errors.FloodWaitError):
        run(f._process_message(_doc_message(_FloodClient()), events.NewMessage.Event))


# ── media-like documents pass through (Pass 21) ─────────────────────────────
# The class docstring promises voice notes, stickers and GIFs pass through.
# Telegram does attach a DocumentAttributeFilename to some of them (e.g.
# "sticker.webp"), so the filter must decide by kind, not by the filename's
# presence — otherwise every sticker was downloaded and re-uploaded renamed.

_MEDIA_LIKE = {
    "sticker": [
        types.DocumentAttributeSticker(alt="😀", stickerset=types.InputStickerSetEmpty()),
        types.DocumentAttributeFilename(file_name="sticker.webp"),
    ],
    "voice": [
        types.DocumentAttributeAudio(duration=3, voice=True),
        types.DocumentAttributeFilename(file_name="voice.ogg"),
    ],
    "round": [
        types.DocumentAttributeVideo(duration=3, w=240, h=240, round_message=True),
        types.DocumentAttributeFilename(file_name="round.mp4"),
    ],
    "gif": [
        types.DocumentAttributeVideo(duration=3, w=480, h=270),
        types.DocumentAttributeAnimated(),
        types.DocumentAttributeFilename(file_name="animation.mp4"),
    ],
}


@pytest.mark.parametrize("kind", sorted(_MEDIA_LIKE))
def test_media_like_documents_pass_through_untouched(kind):
    client = _WorkingClient()
    msg = _doc_message(client)
    msg.media.document.attributes = list(_MEDIA_LIKE[kind])
    original = msg.media

    action, res = run(
        DocumentFilenameFilter(suffix="@CitadelClan")._process_message(
            msg, events.NewMessage.Event
        )
    )
    assert action is FilterAction.CONTINUE
    assert res.media is original
    assert client.download_calls == 0


@pytest.mark.parametrize("kind", sorted(_MEDIA_LIKE))
def test_media_like_already_uploaded_documents_keep_their_name(kind):
    """Same rule for the in-place patch of an upstream re-upload
    (RestrictSavingContentBypassFilter's InputMediaUploadedDocument)."""
    attrs = [
        types.DocumentAttributeFilename(file_name=a.file_name)
        if isinstance(a, types.DocumentAttributeFilename) else a
        for a in _MEDIA_LIKE[kind]
    ]
    msg = make_message(
        media=types.InputMediaUploadedDocument(
            file="h", mime_type="x/y", attributes=attrs
        )
    )
    before = [getattr(a, "file_name", None) for a in attrs]
    run(DocumentFilenameFilter(suffix="@CitadelClan")._process_message(
        msg, events.NewMessage.Event
    ))
    assert [getattr(a, "file_name", None) for a in msg.media.attributes] == before


@pytest.mark.parametrize("uploaded", [False, True])
@pytest.mark.parametrize("name, expected", [
    ("@src _record.ogg", "record.ogg"), ("@src.ogg", "@me.ogg"),
])
@pytest.mark.parametrize("kind", ["voice", "round", "gif"])
def test_media_like_name_only_loses_the_fragment(kind, name, expected, uploaded):
    """A saved voice note or GIF shows its name: the source's mark goes, no
    suffix comes, and it stays a voice note or a GIF."""
    *rest, _ = _MEDIA_LIKE[kind]
    attrs = [*rest, types.DocumentAttributeFilename(file_name=name)]
    client = _WorkingClient()
    msg = _doc_message(client)
    if uploaded:
        msg.media = types.InputMediaUploadedDocument(file="h", mime_type="x/y", attributes=attrs)
    else:
        msg.media.document.attributes = attrs
    _, res = run(DocumentFilenameFilter(suffix="@me", remove=["@src"])._process_message(
        msg, events.NewMessage.Event
    ))
    assert isinstance(res.media, types.InputMediaUploadedDocument)
    assert [a.to_dict() for a in res.media.attributes[:-1]] == [a.to_dict() for a in rest]
    assert res.media.attributes[-1].file_name == expected
    assert client.download_calls == (0 if uploaded else 1)


def test_media_like_name_without_the_fragment_is_not_uploaded_again():
    client = _WorkingClient()
    msg = _doc_message(client)
    msg.media.document.attributes = [
        types.DocumentAttributeAudio(duration=3, voice=True),
        types.DocumentAttributeFilename(file_name="_voice-.ogg"),
    ]
    original = msg.media
    _, res = run(DocumentFilenameFilter(suffix="@me", remove=["@src"])._process_message(
        msg, events.NewMessage.Event
    ))
    assert res.media is original and client.download_calls == 0


def test_sticker_keeps_its_name_and_its_set():
    client = _WorkingClient()
    msg = _doc_message(client)
    msg.media.document.attributes = [
        _MEDIA_LIKE["sticker"][0], types.DocumentAttributeFilename(file_name="@src.webp"),
    ]
    original = msg.media
    _, res = run(DocumentFilenameFilter(suffix="@me", remove=["@src"])._process_message(
        msg, events.NewMessage.Event
    ))
    assert res.media is original and client.download_calls == 0


def test_regular_document_is_still_renamed():
    client = _WorkingClient()
    _, res = run(
        DocumentFilenameFilter(suffix="@CitadelClan")._process_message(
            _doc_message(client), events.NewMessage.Event
        )
    )
    assert isinstance(res.media, types.InputMediaUploadedDocument)
    names = [a.file_name for a in res.media.attributes
             if isinstance(a, types.DocumentAttributeFilename)]
    assert names == ["lecture - @CitadelClan.pdf"]


@pytest.mark.parametrize("uploaded", [False, True])
def test_audio_title_is_renamed_like_the_file(uploaded):
    """A music file shows its title and performer in the player, not its name."""
    attrs = [
        types.DocumentAttributeAudio(duration=3, title="@src Talk 10", performer="@src"),
        types.DocumentAttributeFilename(file_name="@src talk.mp3"),
    ]
    msg = _doc_message(_WorkingClient())
    if uploaded:
        msg.media = types.InputMediaUploadedDocument(
            file="h", mime_type="audio/mpeg", attributes=attrs
        )
    else:
        msg.media.document.attributes = attrs
    _, res = run(DocumentFilenameFilter(suffix="@me", remove=["@src"])._process_message(
        msg, events.NewMessage.Event
    ))
    audio, name = res.media.attributes
    assert (audio.title, audio.performer, audio.duration) == ("Talk 10 - @me", None, 3)
    assert name.file_name == "talk - @me.mp3"


@pytest.mark.parametrize("title, expected", [
    ("Chapter 4. Politics", "Chapter 4. Politics - @me"),  # a dot is no extension
    ("Talk - @me", "Talk - @me"),
    ("@src", "@me"),
    (None, None),  # no title: the player shows the file name
])
def test_audio_title_edge_cases(title, expected):
    f = DocumentFilenameFilter(suffix="@me", remove=["@src"])
    (audio,) = f._patched([types.DocumentAttributeAudio(duration=3, title=title)])
    assert audio.title == expected


def _video_message(client, name, duration=900):
    msg = _doc_message(client)
    msg.media.document.mime_type = "video/mp4"
    msg.media.document.attributes = [
        types.DocumentAttributeVideo(duration=duration, w=1280, h=720),
        types.DocumentAttributeFilename(file_name=name),
    ]
    return msg


def test_video_is_not_uploaded_again_for_the_suffix_alone():
    f = DocumentFilenameFilter(suffix="@CitadelClan", remove=["@donor"], suffix_videos=False)
    client = _WorkingClient()
    msg = _video_message(client, "lesson.mp4")
    media = msg.media

    result = run(f._process_message(msg, events.NewMessage.Event))

    assert result[0] is FilterAction.CONTINUE
    assert client.download_calls == 0
    assert msg.media is media


@pytest.mark.parametrize("name, suffix_videos", [("lesson @donor.mp4", False), ("lesson.mp4", True)])
def test_video_is_still_renamed(name, suffix_videos):
    """With the donor's mark in the name — always; by default — any."""
    f = DocumentFilenameFilter(suffix="@CitadelClan", remove=["@donor"], suffix_videos=suffix_videos)
    client = _WorkingClient()
    msg = _video_message(client, name)

    run(f._process_message(msg, events.NewMessage.Event))

    assert client.download_calls == 1
    assert msg.media.attributes[-1].file_name == "lesson - @CitadelClan.mp4"


def test_without_suffix_videos_other_files_and_uploaded_videos_get_the_suffix():
    f = DocumentFilenameFilter(suffix="@CitadelClan", suffix_videos=False)
    client = _WorkingClient()
    pdf = _doc_message(client)
    video = _video_message(client, "lesson.mp4")
    video.media = types.InputMediaUploadedDocument(
        file="handle", mime_type="video/mp4", attributes=video.media.document.attributes
    )

    run(f._process_message(pdf, events.NewMessage.Event))
    run(f._process_message(video, events.NewMessage.Event))

    assert pdf.media.attributes[-1].file_name == "lecture - @CitadelClan.pdf"
    assert video.media.attributes[-1].file_name == "lesson - @CitadelClan.mp4"
    assert client.download_calls == 1


@pytest.mark.parametrize("mime, uploads", [("video/quicktime", 0), ("video/x-matroska", 1)])
def test_only_a_video_played_in_the_chat_goes_without_the_suffix(mime, uploads):
    """An .mkv is shown as a file, with its name."""
    client = _WorkingClient()
    msg = _video_message(client, "lesson.mkv")
    msg.media.document.mime_type = mime

    run(DocumentFilenameFilter(suffix="@me", suffix_videos=False)._process_message(msg, events.NewMessage.Event))

    assert client.download_calls == uploads
