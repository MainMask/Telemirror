from telemirror.misc.urlmatcher import UrlMatcher


def test_empty_matcher_matches_any_url():
    m = UrlMatcher()
    assert m.match("https://example.com") is True


def test_blacklist_host_match():
    m = UrlMatcher(blacklist={"t.me"})
    assert m.match("https://t.me") is True
    assert m.match("http://t.me/channel") is True
    assert m.match("https://example.com") is False


def test_blacklist_full_url_match():
    m = UrlMatcher(blacklist={"t.me/joinchat"})
    assert m.match("https://t.me/joinchat") is True
    assert m.match("https://t.me/other") is False


def test_whitelist_overrides_blacklist():
    m = UrlMatcher(blacklist={"t.me"}, whitelist={"t.me/c/"})
    assert m.match("https://t.me/c/123/45") is False  # whitelisted prefix
    assert m.match("https://t.me/spam") is True


def test_whitelist_prefix_needs_path_boundary():
    m = UrlMatcher(blacklist={"t.me"}, whitelist={"t.me/chan"})
    assert m.match("https://t.me/chan") is False       # exact
    assert m.match("https://t.me/chan/42") is False    # path child
    assert m.match("https://t.me/chanfake/9") is True  # not whitelisted


def test_search_matches_long_tld():
    m = UrlMatcher(blacklist={"promo.company"})
    text = "join promo.company/deal now"
    assert [text[s:e] for s, e in m.search(text)] == ["promo.company/deal"]


def test_case_insensitive():
    m = UrlMatcher(blacklist={"T.ME"})
    assert m.match("https://t.me/x") is True


def test_search_returns_spans():
    m = UrlMatcher(blacklist={"bad.com"})
    text = "see bad.com and good.com"
    spans = m.search(text)
    assert [text[s:e] for s, e in spans] == ["bad.com"]


def test_match_none_is_false():
    assert UrlMatcher(blacklist={"t.me"}).match(None) is False


def test_default_matchers_are_independent():
    a = UrlMatcher()
    b = UrlMatcher()
    a._blacklist.add("t.me")
    assert b._blacklist == set()


def test_a_url_with_another_inside():
    """A redirect, a tracking link: its own address is the one checked."""
    m = UrlMatcher(blacklist={"site.io", "t.me/bad"})
    for url in ("site.io/?u=https://x.io", "site.io/r/https://x.io", "site.io/#https://x.io", "t.me/bad?u=https://x.io"):
        assert m.match(url) and m.match(f"https://{url}") and UrlMatcher().match(url), url
    assert not m.match("https://ok.io/?u=https://site.io")


def test_a_web_preview_entry_without_a_name_isnt_all_of_telegram():
    for entry in ("t.me/s/", "https://t.me/s", "telegram.me/s/"):
        assert not UrlMatcher(blacklist={entry}).match("https://t.me/any")
        assert UrlMatcher(whitelist={entry}).match("https://t.me/any")
    assert UrlMatcher(blacklist={"t.me/s/bad"}).match("https://t.me/bad/5")
