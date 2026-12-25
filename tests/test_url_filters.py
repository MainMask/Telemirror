"""Sign-off coverage for the URL-oriented filters (SkipUrlFilter,
SkipWithUrlFilter, UrlMessageFilter redaction) — matching logic that runs on
every message and depends on the previously-fixed UrlMatcher."""

import pytest
from telethon import events, utils
from telethon.tl import types

from telemirror.messagefilters.base import FilterAction
from telemirror.messagefilters.messagefilters import (
    SkipUrlFilter,
    SkipWithUrlFilter,
    UrlMessageFilter,
)
from telemirror.misc.urlmatcher import normalize_url
from tests.conftest import make_message, run


def _process(f, message):
    return run(f._process_message(message, events.NewMessage.Event))


def test_skip_url_filter_discards_on_bare_url_entity():
    msg = make_message(
        "see example.com", entities=[types.MessageEntityUrl(offset=4, length=11)]
    )
    action, _ = _process(SkipUrlFilter(), msg)
    assert action is FilterAction.DISCARD


def test_skip_url_filter_keeps_plain_text():
    action, _ = _process(SkipUrlFilter(), make_message("no links here"))
    assert action is FilterAction.CONTINUE


def test_skip_url_filter_mention_toggle():
    msg = make_message("hi @chan", entities=[types.MessageEntityMention(offset=3, length=5)])
    assert _process(SkipUrlFilter(skip_mention=True), msg)[0] is FilterAction.DISCARD
    assert _process(SkipUrlFilter(skip_mention=False), msg)[0] is FilterAction.CONTINUE


def test_skip_with_url_filter_prefix_match_on_text_url():
    msg = make_message(
        "click", entities=[types.MessageEntityTextUrl(
            offset=0, length=5, url="https://t.me/spam/42"
        )]
    )
    assert _process(SkipWithUrlFilter({"t.me/spam"}), msg)[0] is FilterAction.DISCARD
    assert _process(SkipWithUrlFilter({"t.me/other"}), msg)[0] is FilterAction.CONTINUE


def test_skip_with_url_filter_matches_mention_from_direct_tme_entry():
    msg = make_message("hi @spam", entities=[types.MessageEntityMention(offset=3, length=5)])
    assert _process(SkipWithUrlFilter({"t.me/spam"}), msg)[0] is FilterAction.DISCARD


def test_url_message_filter_redacts_blacklisted_bare_url():
    msg = make_message(
        "go t.me/bad now", entities=[types.MessageEntityUrl(offset=3, length=8)]
    )
    _, res = _process(UrlMessageFilter(blacklist={"t.me"}), msg)
    assert res.message == "go *** now"


def test_url_message_filter_mention_true_does_not_mangle_plain_hyperlinks():
    """`filter_mention=True` is documented as filtering @-mentions
    (MessageEntityMention); it must not also swallow every ordinary inline
    hyperlink (MessageEntityTextUrl) just because `_match_mention` returns the
    bare bool unconditionally for that entity kind too. A non-matching
    blacklist isolates this from the separate (pre-existing, correct)
    "drop a blacklisted TextUrl's link" branch — an *empty* blacklist means
    "everything is blacklisted" by `UrlMatcher.match()`'s own contract, which
    would confound the assertion."""
    msg = make_message(
        "Read the full report here",
        entities=[
            types.MessageEntityTextUrl(
                offset=9, length=11, url="https://legit-news.example.com/report"
            )
        ],
    )
    f = UrlMessageFilter(blacklist={"other-domain.example"}, filter_mention=True)
    _, res = _process(f, msg)
    assert res.message == "Read the full report here"
    assert len(res.entities) == 1


def test_url_message_filter_keeps_whitelisted_url():
    msg = make_message(
        "go example.com now", entities=[types.MessageEntityUrl(offset=3, length=11)]
    )
    _, res = _process(
        UrlMessageFilter(blacklist=set(), whitelist={"example.com"}), msg
    )
    assert res.message == "go example.com now"


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://telegram.me/godolympbot", FilterAction.DISCARD),
        ("telegram.dog/GodOlympBot", FilterAction.DISCARD),
        ("https://www.t.me/godolympbot?start=1", FilterAction.DISCARD),
        ("tg://resolve?domain=godolympbot&start=x", FilterAction.DISCARD),
        ("TG://resolve?domain=GodOlympBot", FilterAction.DISCARD),
        ("https://telegram.me/godolympbotX", FilterAction.CONTINUE),
        ("tg://resolve?domain=other", FilterAction.CONTINUE),
        ("https://nottelegram.me/godolympbot", FilterAction.CONTINUE),
    ],
)
def test_skip_with_url_filter_matches_telegram_link_aliases(url, expected):
    """telegram.me / telegram.dog / www.t.me and tg://resolve deep links reach
    the same chat as t.me — a hidden link in any of these forms must not slip
    past a t.me/… blacklist entry."""
    msg = make_message("click", entities=[types.MessageEntityTextUrl(0, 5, url)])
    assert _process(SkipWithUrlFilter({"t.me/godolympbot"}), msg)[0] is expected


@pytest.mark.parametrize(
    "url, expected",
    [
        ("tg://resolve?start=x&domain=godolympbot", FilterAction.DISCARD),
        ("tg://resolve?domain=godolympbot#frag", FilterAction.DISCARD),
        ("https://t.me/s/openfrm", FilterAction.DISCARD),
        ("https://t.me/s/openfrm/123", FilterAction.DISCARD),
        ("https://openfrm.t.me", FilterAction.DISCARD),
        ("https://openfrm.t.me/123", FilterAction.DISCARD),
        ("https://t.me/iv?url=x&rhash=y", FilterAction.CONTINUE),
        ("https://x.nott.me/openfrm", FilterAction.CONTINUE),
        ("https://openfrmx.t.me", FilterAction.CONTINUE),
        ("tg://resolve?start=x", FilterAction.CONTINUE),
        ("https://t.me/s/other", FilterAction.CONTINUE),
    ],
)
def test_skip_with_url_filter_folds_all_chat_link_forms(url, expected):
    """Every link form that opens the same chat as t.me/<name> — tg://resolve
    with parameters in any order or a fragment, the t.me/s/ web preview, and
    the <name>.t.me subdomain — must hit a t.me/<name> blacklist entry."""
    msg = make_message("click", entities=[types.MessageEntityTextUrl(0, 5, url)])
    f = SkipWithUrlFilter({"t.me/godolympbot", "t.me/openfrm"})
    assert _process(f, msg)[0] is expected


def _chat_link_forms(name, tail):
    forms = [
        f"t.me/{name}{tail}",
        f"https://t.me/{name}{tail}",
        f"HTTP://www.t.me/{name}{tail}",
        f"telegram.me/{name}{tail}",
        f"https://telegram.dog/{name}{tail}",
        f"https://t.me/s/{name}{tail}",
        f"https://{name}.t.me{tail}",
    ]
    if tail in ("", "#x"):
        forms.append(f"tg://resolve?domain={name}{tail}")
    return forms


@pytest.mark.parametrize(
    "tail", ["", "/", "/42", "/42/", "?start=1", "/7?single", "#x", "/42#x", "?start=1#x"]
)
@pytest.mark.parametrize("name", ["godolympbot", "bot_2x"])
def test_skip_with_url_filter_every_form_normalizes_like_t_me(name, tail):
    """Property check over every link form that opens the same chat: each must
    normalize exactly like t.me/<name> with the same tail (query or fragment
    directly after a subdomain host included), normalization must be
    idempotent, and a blacklist entry written in an alias form must still
    match every form without catching a longer name."""
    normalize = normalize_url
    canon = normalize(f"t.me/{name}{tail}")
    f = SkipWithUrlFilter({f"telegram.me/{name}"})
    for url in _chat_link_forms(name, tail):
        assert normalize(url) == canon, url
        assert normalize(normalize(url)) == normalize(url), url
        assert f._matches(url), url
    assert not f._matches(f"https://t.me/{name}x")


@pytest.mark.parametrize("url, cut", [
    ("https://t.me/bad", True),
    ("https://t.me/bad/5", True),  # a channel's post
    ("t.me/BAD/5/7?single", True),
    ("https://t.me/bad/", True),
    ("https://t.me/badly", False),
    ("https://t.me/badly/5", False),
    ("https://t.me/ok/5", False),
    ("https://site.io/page/5", False),
    ("https://site.io/shop/item", True),
])
def test_url_message_filter_blacklist_covers_a_channels_posts(url, cut):
    f = UrlMessageFilter(placeholder="***", blacklist={"t.me/bad", "site.io/shop/"})
    _, res = _process(f, make_message("word", entities=[types.MessageEntityTextUrl(0, 4, url)]))
    assert (not res.entities) is cut
    _, res = _process(f, make_message(f"go {url} now", entities=[types.MessageEntityUrl(3, len(url))]))
    assert res.message == ("go *** now" if cut else f"go {url} now")


def test_url_message_filter_whitelists_a_post_of_a_blacklisted_channel():
    f = UrlMessageFilter(blacklist={"t.me/bad"}, whitelist={"t.me/bad/5"})
    for url, kept in (("https://t.me/bad/5", 1), ("https://t.me/bad/6", 0)):
        _, res = _process(f, make_message("word", entities=[types.MessageEntityTextUrl(0, 4, url)]))
        assert len(res.entities) == kept


# ── a hidden link (a word's) leads to ours ──────────────────────────────────
OURS, HELP, BOT = "https://t.me/ours", "https://t.me/help", "https://t.me/our_bot"


def _hidden(text, *words, url="https://t.me/bad", **args):
    """`text` with each of `words` a hidden link to `url`, filtered: the text and
    where each word leads now (None — no link)."""
    ents = []
    for word in words:
        start = len(utils.add_surrogate(text[: text.index(word)]))
        ents.append(types.MessageEntityTextUrl(start, len(utils.add_surrogate(word)), url))
    _, res = _process(UrlMessageFilter(blacklist={"t.me/bad"}, **args), make_message(text, entities=ents))
    left = {e.offset: e.url for e in res.entities if isinstance(e, types.MessageEntityTextUrl)}
    assert res.message == text
    return [left.get(e.offset) for e in ents]


def test_hidden_link_is_cut_by_default():
    assert _hidden("our chat", "chat") == [None]


def test_hidden_link_leads_to_ours_and_keeps_its_place():
    msg = make_message("🔱 Наш Чат", entities=[
        types.MessageEntityBold(3, 7), types.MessageEntityTextUrl(3, 7, "https://t.me/bad"),
    ])
    _, res = _process(UrlMessageFilter(blacklist={"t.me/bad"}, hidden_link=OURS), msg)
    assert res.message == "🔱 Наш Чат"
    assert [e.to_dict() for e in res.entities] == [
        types.MessageEntityBold(3, 7).to_dict(), types.MessageEntityTextUrl(3, 7, OURS).to_dict(),
    ]


def test_hidden_link_after_a_replaced_bare_url_keeps_its_place():
    msg = make_message("t.me/bad here", entities=[
        types.MessageEntityUrl(0, 8), types.MessageEntityTextUrl(9, 4, "https://t.me/bad"),
    ])
    f = UrlMessageFilter(placeholder=OURS, blacklist={"t.me/bad"}, hidden_link=OURS, hidden_link_rules={"here": HELP})
    _, res = _process(f, msg)
    assert res.message == f"{OURS} here"
    assert [(e.offset, e.length, e.url) for e in res.entities] == [(len(OURS) + 1, 4, HELP)]


@pytest.mark.parametrize("text, word, expected", [
    ("🔱 write to support here", "here", HELP),  # the words before the link count
    ("pay in the bot", "bot", BOT),
    ("bot of support", "bot of support", HELP),  # the first rule that fits
    ("support\nthe book is here", "here", OURS),  # another line doesn't
    ("here, not in support", "here", OURS),  # nor what stands after the link
    ("the cryptobot", "cryptobot", None),  # an empty link: cut
])
def test_hidden_link_rules(text, word, expected):
    rules = {"r'crypto'": "", "support": HELP, "r'bot$'": BOT}
    assert _hidden(text, word, hidden_link=OURS, hidden_link_rules=rules) == [expected]


def test_hidden_link_rules_of_several_links_in_a_line():
    """Each by its own word and what stands since the link before it, not by that link's word."""
    rules = {"support": HELP, "bot": BOT}
    assert _hidden("support | chat", "support", "chat", hidden_link=OURS, hidden_link_rules=rules) == [HELP, OURS]
    assert _hidden("😀 support, bot: here", "support", "here", hidden_link_rules=rules) == [HELP, BOT]


def test_a_link_in_pieces_is_one():
    """Telegram cuts a link in several where a part of its words has another style."""
    args = {"hidden_link": OURS, "hidden_link_max": 1}
    rules = {"support": HELP}
    assert _hidden("support here", "support", " here", hidden_link=OURS, hidden_link_rules=rules) == [HELP] * 2
    assert _hidden("our chat!", "our", " chat", "!", **args) == [OURS] * 3
    assert _hidden("our, chat", "our", "chat", **args) == [None] * 2  # two links


def test_a_link_under_a_cut_mention_isnt_counted():
    """The placeholder takes its place: it's no hidden link, of a rich post neither."""
    args = {"blacklist": {"t.me/bad"}, "filter_mention": {"@spam"}, "hidden_link": OURS, "hidden_link_max": 1}
    bad = "https://t.me/bad"
    links = [types.MessageEntityTextUrl(0, 5, bad), types.MessageEntityTextUrl(6, 4, bad)]
    msg = make_message("@spam chat", entities=links)
    _, res = _process(UrlMessageFilter(**args), msg)
    assert res.message == "*** chat" and [(e.offset, e.url) for e in res.entities] == [(4, OURS)]

    words = [types.TextUrl(types.TextPlain(word), bad, 0) for word in ("@spam", "chat")]
    msg = make_message("")
    msg.rich_message = types.RichMessage([types.PageBlockParagraph(types.TextConcat(words))], [], [])
    _, res = _process(UrlMessageFilter(**args), msg)
    cut, led = res.rich_message.blocks[0].text.texts
    assert cut.text == "***" and led.url == OURS


def test_hidden_link_rules_see_the_posts_own_words():
    """Not the placeholder of a mention or a bare URL cut before the link."""
    msg = make_message("@sup here", entities=[
        types.MessageEntityMention(0, 4), types.MessageEntityTextUrl(5, 4, "https://t.me/bad"),
    ])
    args = {"filter_mention": True, "hidden_link": OURS, "hidden_link_rules": {"@sup": HELP}}
    _, res = _process(UrlMessageFilter(blacklist={"t.me/bad"}, **args), msg)
    assert res.message == "*** here" and [(e.offset, e.url) for e in res.entities] == [(4, HELP)]


def test_a_hidden_link_whose_word_is_cut_whole_is_left_out():
    msg = make_message("see t.me/bad x", entities=[types.MessageEntityTextUrl(4, 8, "https://t.me/bad")])
    _, res = _process(UrlMessageFilter(placeholder="", blacklist={"t.me/bad"}, hidden_link=OURS), msg)
    assert res.message == "see  x" and not res.entities


@pytest.mark.parametrize("entry", ["site.io/#/bad", "https://site.io#bad"])
def test_an_entry_with_a_fragment_isnt_the_whole_site(entry):
    msg = make_message("page", entities=[types.MessageEntityTextUrl(0, 4, "https://site.io/ok")])
    assert _process(SkipWithUrlFilter({entry}), msg)[0] is FilterAction.CONTINUE
    assert _process(UrlMessageFilter(blacklist={entry}), msg)[1].entities
    assert not _process(UrlMessageFilter(whitelist={entry}), msg)[1].entities


def test_a_fragment_doesnt_hide_a_link_from_the_ban():
    for entry in ("site.io/page", "site.io"):
        msg = make_message("page", entities=[types.MessageEntityTextUrl(0, 4, f"https://{entry}#x")])
        assert _process(SkipWithUrlFilter({entry}), msg)[0] is FilterAction.DISCARD
        assert not _process(UrlMessageFilter(blacklist={entry}), msg)[1].entities


def test_hidden_link_rules_alone_cut_the_rest():
    assert _hidden("support and chat", "support", hidden_link_rules={"support": HELP}) == [HELP]
    assert _hidden("our chat", "chat", hidden_link_rules={"support": HELP}) == [None]


@pytest.mark.parametrize("sign", [".", "«", "🕳"])
def test_hidden_link_of_a_sign_is_cut(sign):
    assert _hidden(f"chat {sign}", sign, hidden_link=OURS) == [None]


def test_a_list_of_hidden_links_is_cut():
    """More of them than `hidden_link_max` are a table of contents; signs don't count."""
    args = {"hidden_link": OURS, "hidden_link_max": 2}
    assert _hidden("one, two .", "one", "two", ".", **args) == [OURS, OURS, None]
    assert _hidden("one, two, three", "one", "two", "three", **args) == [None] * 3
    assert _hidden("one, two, three", "one", "two", "three", hidden_link=OURS) == [OURS] * 3


def test_hidden_link_leaves_other_links_alone():
    msg = make_message("site chat", entities=[
        types.MessageEntityTextUrl(0, 4, "https://ok.io"), types.MessageEntityTextUrl(5, 4, "https://t.me/bad"),
    ])
    _, res = _process(UrlMessageFilter(blacklist={"t.me/bad"}, hidden_link=OURS, hidden_link_max=1), msg)
    assert [e.url for e in res.entities] == ["https://ok.io", OURS]


@pytest.mark.parametrize("url", [
    "https://telegram.me/Bad", "telegram.dog/bad/5", "https://www.t.me/bad", "https://t.me/s/bad", "https://bad.t.me/5",
    "tg://resolve?domain=bad&post=5",
])
def test_url_message_filter_knows_every_form_of_a_chats_link(url):
    """One `t.me/…` entry covers them all, as in `SkipWithUrlFilter`; so does a whitelisted one."""
    assert _hidden("our chat", "chat", url=url, hidden_link=OURS) == [OURS]
    for args, text in (({"blacklist": {"t.me/bad"}}, "***"), ({"whitelist": {"t.me/bad"}}, url)):
        msg = make_message(url, entities=[types.MessageEntityUrl(0, len(url))])
        _, res = _process(UrlMessageFilter(**args), msg)
        assert res.message == text


@pytest.mark.parametrize("url", ["https://telegram.me/badly", "https://nottelegram.me/bad", "tg://resolve?domain=badly"])
def test_url_message_filter_leaves_other_chats_forms(url):
    assert _hidden("our chat", "chat", url=url, hidden_link=OURS) == [url]


@pytest.mark.parametrize("bad", ["@ours", "t.me/ours", "https://", "https://t.me/our chat", ""])
def test_a_hidden_link_that_isnt_a_link_fails_at_load(bad):
    with pytest.raises(ValueError, match="must be a link"):
        UrlMessageFilter(hidden_link=bad)
    if bad:  # a rule's empty one: the link is removed
        with pytest.raises(ValueError, match="must be a link"):
            UrlMessageFilter(hidden_link_rules={"support": bad})
    UrlMessageFilter(hidden_link="tg://resolve?domain=ours", hidden_link_rules={"support": ""})


def test_a_broken_hidden_link_rule_fails_at_load():
    with pytest.raises(ValueError, match="invalid keyword pattern"):
        UrlMessageFilter(hidden_link_rules={"r'('": OURS})
