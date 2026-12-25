"""Panel config writes: comments survive, refusals leave the file untouched,
and every candidate is validated by telemirror.config itself."""

import datetime
from pathlib import Path

import pytest
import yaml

from bot import configedit as ce
from bot import configparse as cp
from bot import configstore as cs
from bot import filtercatalog as fc
from bot import settings, texts
from telemirror.misc.jsession import TDESKTOP_APP, save_jsession
from telemirror.projects import Project
from tests.conftest import run

EXAMPLE = Path(__file__).resolve().parent.parent / ".configs" / "mirror.config.yml-example"

PYYAML_STYLE = """\
# generated header — must survive
disable_edit: true
directions:
- from:
  - -1001234567890
  to:
  - -1009876543210
  past_mode:
    full_history: true
- from:
  - '-1001111111111#1'
  to:
  - '-1002222222222#5'
"""


def _project(tmp_path, text):
    path = tmp_path / "mirror.config.yml"
    path.write_text(text, encoding="utf-8")
    session = tmp_path / "s.jsession"
    if not session.exists():
        me = type("Me", (), {"first_name": "T", "last_name": None, "id": 1, "phone": "7", "username": None})
        save_jsession(str(session), "1AAAA", me, TDESKTOP_APP)
    return Project("t", "Тест", "🧪", str(session), str(path), 8123)


async def _ok(_project, _text):
    return None


def _store(validator=_ok):
    return cs.ConfigStore(validator=validator)


# ── input validation ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw, ref",
    [
        ("-1001234567890", "-1001234567890"),
        ("  -1001234567890#4 ", "-1001234567890#4"),
        ("−1001234567890", "-1001234567890"),  # unicode minus from a phone keyboard
    ],
)
def test_normalize_chat_ref_accepts(raw, ref):
    assert cp.normalize_chat_ref(raw) == ref


@pytest.mark.parametrize(
    "raw",
    ["", "abc", "1001234567890", "-1234567890", "-100123", "-1001234567890#0",
     "-1001234567890#", "-1001234567890#x", "@channel", "-1001234567890#4#5"],
)
def test_normalize_chat_ref_rejects(raw):
    with pytest.raises(cp.ConfigError) as e:
        cp.normalize_chat_ref(raw)
    assert e.value.code == "bad_ref"


def test_parse_chat_refs_dedups_and_splits():
    assert cp.parse_chat_refs("-1001111111111, -1002222222222#3\n-1001111111111") == [
        "-1001111111111",
        "-1002222222222#3",
    ]
    with pytest.raises(cp.ConfigError):
        cp.parse_chat_refs(" , ")


# ── mutations ───────────────────────────────────────────────────────────────


def test_add_direction_round_trip_keeps_comments_and_sets(tmp_path):
    project = _project(tmp_path, EXAMPLE.read_text(encoding="utf-8"))
    before = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))

    def mutate(data):
        ce.add_direction(data, ["-1005555555555"], ["-1006666666666#2", "-1007777777777"], "copy", True)

    run(_store().update(project, mutate))

    text = project.config_path.read_text(encoding="utf-8")
    after = yaml.safe_load(text)
    assert after["directions"][:-1] == before["directions"]
    assert after["directions"][-1] == {
        "from": [-1005555555555],
        "to": ["-1006666666666#2", -1007777777777],
        "past_mode": {"full_history": True, "send_delay": 1.0},  # the project's one replay pause
    }
    assert after["filters"] == before["filters"]  # !!set values intact
    assert "# (Optional) Admin broadcast channel" in text  # comments survive
    assert "#   ? t.me/c/        # prefix" in text
    assert project.config_path.with_suffix(".yml.bak").read_text(encoding="utf-8") == EXAMPLE.read_text(
        encoding="utf-8"
    )


def test_pyyaml_style_file_keeps_its_indentation(tmp_path):
    project = _project(tmp_path, PYYAML_STYLE)
    snap = cs.load(project)
    fp = ce.fingerprint(ce.directions(snap.data)[0])
    run(_store().update(project, lambda d: ce.set_direction_value(d, 0, fp, "send_delay", 1.5)))
    text = project.config_path.read_text(encoding="utf-8")
    assert text.startswith("# generated header — must survive\n")
    assert "- from:\n  - -1001234567890\n" in text  # indentless lists kept
    data = yaml.safe_load(text)
    assert data["directions"][0]["send_delay"] == 1.5
    assert data["directions"][1]["from"] == ["-1001111111111#1"]


def test_delete_and_toggle_global(tmp_path):
    project = _project(tmp_path, PYYAML_STYLE)
    fp = ce.fingerprint(ce.directions(cs.load(project).data)[0])
    run(_store().update(project, lambda d: ce.delete_direction(d, 0, fp)))
    run(_store().update(project, lambda d: ce.toggle_global(d, "disable_edit")))
    run(_store().update(project, lambda d: ce.toggle_global(d, "mode")))
    data = yaml.safe_load(project.config_path.read_text(encoding="utf-8"))
    assert len(data["directions"]) == 1
    assert data["disable_edit"] is False
    assert data["mode"] == "forward"


def test_stale_fingerprint_refused(tmp_path):
    project = _project(tmp_path, PYYAML_STYLE)
    with pytest.raises(cp.ConfigError) as e:
        run(_store().update(project, lambda d: ce.delete_direction(d, 0, "deadbeef")))
    assert e.value.code == "stale"
    assert project.config_path.read_text(encoding="utf-8") == PYYAML_STYLE
    assert not project.config_path.with_suffix(".yml.bak").exists()


@pytest.mark.parametrize(
    "sources, targets, code",
    [
        (["-1001234567890"], ["-1009876543210"], "duplicate"),
        (["-1001234567890"], ["-1001234567890#3"], "self_loop"),
    ],
)
def test_add_direction_refusals(tmp_path, sources, targets, code):
    project = _project(tmp_path, PYYAML_STYLE)
    with pytest.raises(cp.ConfigError) as e:
        run(_store().update(project, lambda d: ce.add_direction(d, sources, targets, "copy", False)))
    assert e.value.code == code
    assert project.config_path.read_text(encoding="utf-8") == PYYAML_STYLE


def test_validator_failure_leaves_file_untouched(tmp_path):
    project = _project(tmp_path, PYYAML_STYLE)

    async def reject(_project, _text):
        return "ValueError: nope"

    with pytest.raises(cp.ConfigError) as e:
        run(_store(reject).update(project, lambda d: ce.toggle_global(d, "mode")))
    assert (e.value.code, e.value.detail) == ("invalid", "ValueError: nope")
    assert project.config_path.read_text(encoding="utf-8") == PYYAML_STYLE


def test_manual_edit_during_write_refused(tmp_path):
    project = _project(tmp_path, PYYAML_STYLE)

    async def edit_meanwhile(_project, _text):
        project.config_path.write_text(PYYAML_STYLE + "# hand edit\n", encoding="utf-8")
        return None

    with pytest.raises(cp.ConfigError) as e:
        run(_store(edit_meanwhile).update(project, lambda d: ce.toggle_global(d, "mode")))
    assert e.value.code == "changed_on_disk"
    assert project.config_path.read_text(encoding="utf-8").endswith("# hand edit\n")


def test_read_only_when_the_file_is_missing(tmp_path):
    project = _project(tmp_path, PYYAML_STYLE)
    project.config_path.unlink()
    with pytest.raises(cp.ConfigError) as e:
        run(_store().update(project, lambda d: ce.toggle_global(d, "mode")))
    assert e.value.code == "read_only"


def test_a_broken_file_is_refused_not_crashed_on(tmp_path):
    """Every write path (the filter editor's buttons too) gets the refusal."""
    project = _project(tmp_path, PYYAML_STYLE)
    project.config_path.write_text("directions: [\n", encoding="utf-8")
    with pytest.raises(cp.ConfigError) as e:
        run(_store().update(project, lambda d: ce.toggle_global(d, "mode")))
    assert e.value.code == "broken"
    assert project.config_path.read_text(encoding="utf-8") == "directions: [\n"


def test_a_file_only_ruamel_reads_is_refused_not_crashed_on(tmp_path):
    """Regression: a tag PyYAML's safe loader refuses (ruamel keeps it) escaped
    the round-trip check as a raw error — the ⏳ message stayed, no ⬅️."""
    project = _project(tmp_path, PYYAML_STYLE)
    text = "directions: !!python/tuple [1, 2]\n"
    project.config_path.write_text(text, encoding="utf-8")
    with pytest.raises(cp.ConfigError) as e:
        run(_store().update(project, lambda d: ce.toggle_global(d, "mode")))
    assert e.value.code == "broken"
    assert project.config_path.read_text(encoding="utf-8") == text


def test_fingerprint_is_stable_and_content_sensitive():
    a = {"from": [-1001], "to": [-1002], "filters": [{"SkipWithKeywordsFilter": {"keywords": {"b", "a"}}}]}
    b = {"from": [-1001], "to": [-1002], "filters": [{"SkipWithKeywordsFilter": {"keywords": {"a", "b"}}}]}
    assert ce.fingerprint(a) == ce.fingerprint(b)
    assert ce.fingerprint(a) != ce.fingerprint({**a, "mode": "forward"})
    assert len(ce.fingerprint(a)) == 8


# ── the real validator: telemirror.config in a subprocess ───────────────────────────


def test_validate_with_config_py(tmp_path):
    project = _project(tmp_path, "")
    ok = "directions:\n  - from: [-1001234567890]\n    to: [-1009876543210]\n"
    bad = (
        "filters:\n  - UrlMessageFilter:\n      blacklist: !!set\n        ? t.me\n"
        "mode: forward\n" + ok
    )
    assert run(cs.validate(project, ok)) is None
    error = run(cs.validate(project, bad))
    assert error is not None and "mode 'forward'" in error


def test_example_config_validates(tmp_path):
    project = _project(tmp_path, "")
    assert run(cs.validate(project, EXAMPLE.read_text(encoding="utf-8"))) is None


# ── direction / global edits ────────────────────────────────────────────────

WITH_FILTERS = """\
# comment
filters:
  - SkipWithKeywordsFilter:
      keywords: !!set
        ? stop   # keep me
        ? "123"
  - UrlMessageFilter:
      blacklist: !!set
        ? t.me
  - ForwardFormatFilter:
      format: "{message_text}"
directions:
  - from: [-1001111111111]
    to: [-1002222222222]
    filters:
      - AllowWithKeywordsFilter:
          keywords: [a, b]
  - from: [-1003333333333]
    to: [-1004444444444]
    past_mode:
      last_n: 5
      send_delay: 2.0
"""


def _fp(project, i):
    return ce.fingerprint(ce.directions(cs.load(project).data)[i])


def test_set_direction_refs(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    fp = _fp(project, 0)
    run(_store().update(project, lambda d: ce.set_direction_refs(d, 0, fp, "to", ["-1005555555555#2"])))
    data = yaml.safe_load(project.config_path.read_text(encoding="utf-8"))
    assert data["directions"][0]["to"] == ["-1005555555555#2"]


def test_set_direction_refs_refuses_duplicate_of_other_direction(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    fp = _fp(project, 1)
    run(_store().update(project, lambda d: ce.set_direction_refs(d, 1, fp, "to", ["-1002222222222"])))
    with pytest.raises(cp.ConfigError) as e:
        run(_store().update(project,
                            lambda d: ce.set_direction_refs(d, 1, _fp(project, 1), "from", ["-1001111111111"])))
    assert e.value.code == "duplicate"
    # its own pair doesn't clash with itself
    run(_store().update(project, lambda d: ce.set_direction_refs(d, 0, _fp(project, 0), "to", ["-1002222222222"])))


def test_set_direction_values(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    run(_store().update(project,
                        lambda d: ce.set_direction_value(d, 1, _fp(project, 1), "past_mode", {"full_history": True})))
    run(_store().update(project, lambda d: ce.set_direction_value(d, 0, _fp(project, 0), "send_delay", 1.5)))
    data = yaml.safe_load(project.config_path.read_text(encoding="utf-8"))
    assert data["directions"][1]["past_mode"] == {"full_history": True, "send_delay": 2.0}  # replay delay kept
    assert data["directions"][0]["send_delay"] == 1.5
    run(_store().update(project, lambda d: ce.set_direction_value(d, 0, _fp(project, 0), "send_delay", None)))
    run(_store().update(project, lambda d: ce.set_direction_value(d, 1, _fp(project, 1), "past_mode", None)))
    data = yaml.safe_load(project.config_path.read_text(encoding="utf-8"))
    assert "send_delay" not in data["directions"][0] and "past_mode" not in data["directions"][1]


def test_set_global_values(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    run(_store().update(project, lambda d: ce.set_global_value(d, "broadcast_channel", -1009999999999)))
    run(_store().update(project,
                        lambda d: ce.set_global_value(d, "broadcast_targets", [-1001111111111, "-1002222222222#3"])))
    run(_store().update(project, lambda d: ce.set_global_value(d, "fallback_link_url", "https://t.me/x")))
    data = yaml.safe_load(project.config_path.read_text(encoding="utf-8"))
    assert data["broadcast_channel"] == -1009999999999
    assert data["broadcast_targets"] == [-1001111111111, "-1002222222222#3"]
    assert data["fallback_link_url"] == "https://t.me/x"
    run(_store().update(project, lambda d: ce.set_global_value(d, "broadcast_channel", None)))
    assert "broadcast_channel" not in yaml.safe_load(project.config_path.read_text(encoding="utf-8"))
    with pytest.raises(ValueError):
        ce.set_global_value({}, "api_hash", "x")


# ── filter items ────────────────────────────────────────────────────────────


def test_filter_items_add_remove_keep_types(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    data = cs.load(project).data
    entries = ce.filters_of(data, -1)
    lists = [[a.key for a in ce.filter_args(e) if a.kind in fc.LIST_KINDS] for e in entries]
    assert lists == [["keywords"], ["blacklist", "whitelist", "hidden_link_rules"], []]
    assert ce.filter_items(entries[0], "keywords") == ["123", "stop"]
    fp0, fp1 = ce.fingerprint(entries[0]), ce.fingerprint(entries[1])

    run(_store().update(project, lambda d: ce.add_filter_items(d, -1, 0, fp0, "keywords", ["new word", "456"])))
    run(_store().update(project, lambda d: ce.add_filter_items(d, -1, 1, fp1, "whitelist", ["t.me/c/"])))
    text = project.config_path.read_text(encoding="utf-8")
    assert "? stop   # keep me" in text
    loaded = yaml.safe_load(text)
    assert loaded["filters"][0]["SkipWithKeywordsFilter"]["keywords"] == {"stop", "123", "new word", "456"}
    assert loaded["filters"][1]["UrlMessageFilter"]["whitelist"] == {"t.me/c/"}

    entry = ce.filters_of(cs.load(project).data, -1)[0]
    items = ce.filter_items(entry, "keywords")
    n = items.index("123")
    removed = []
    def remove(d):
        removed.append(ce.remove_filter_item(d, -1, 0, ce.fingerprint(entry), "keywords", n))

    run(_store().update(project, remove))
    assert removed == ["123"]
    loaded = yaml.safe_load(project.config_path.read_text(encoding="utf-8"))
    assert "123" not in loaded["filters"][0]["SkipWithKeywordsFilter"]["keywords"]


def test_a_filters_last_required_value_isnt_removed(tmp_path):
    """Regression: removing it left an empty set the mirror's check refuses —
    shown as a raw «invalid» error instead of what to do."""
    project = _project(tmp_path, WITH_FILTERS)
    run(_store().update(project, lambda d: ce.add_filter(d, -1, "", "AllowWithKeywordsFilter", ["sale"])))
    n = [ce.filter_name(f) for f in ce.filters_of(cs.load(project).data, -1)].index("AllowWithKeywordsFilter")
    entry = ce.filters_of(cs.load(project).data, -1)[n]
    with pytest.raises(cp.ConfigError) as e:
        run(_store().update(project, lambda d: ce.remove_filter_item(d, -1, n, ce.fingerprint(entry), "keywords", 0)))
    assert e.value.code == "no_items" and "no_items" in texts.CONFIG_ERRORS
    assert _loaded(project)["filters"][n]["AllowWithKeywordsFilter"]["keywords"] == {"sale"}


def test_direction_filter_list_items(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    data = cs.load(project).data
    fp = ce.filter_fp(data, 0, ce.filters_of(data, 0)[0])
    run(_store().update(project, lambda d: ce.add_filter_items(d, 0, 0, fp, "keywords", ["c", "a"])))
    data = yaml.safe_load(project.config_path.read_text(encoding="utf-8"))
    assert data["directions"][0]["filters"][0]["AllowWithKeywordsFilter"]["keywords"] == ["a", "b", "c"]


def test_filter_edits_refuse_stale_or_uneditable(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    entries = ce.filters_of(cs.load(project).data, -1)
    with pytest.raises(cp.ConfigError) as e:
        run(_store().update(project, lambda d: ce.add_filter_items(d, -1, 0, "deadbeef", "keywords", ["x"])))
    assert e.value.code == "stale"
    with pytest.raises(cp.ConfigError) as e:
        run(_store().update(project,
                            lambda d: ce.add_filter_items(d, -1, 2, ce.fingerprint(entries[2]), "format", ["x"])))
    assert e.value.code == "bad_filter"


# ── whole filters ───────────────────────────────────────────────────────────


def _loaded(project):
    return yaml.safe_load(project.config_path.read_text(encoding="utf-8"))


def test_add_filter_puts_skip_filters_first_and_the_rest_last(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    run(_store().update(project, lambda d: ce.add_filter(d, -1, "", "SkipWithUrlFilter", ["t.me/spam"])))
    run(_store().update(project, lambda d: ce.add_filter(d, -1, "", "RestrictSavingContentBypassFilter")))
    names = [ce.filter_name(f) for f in _loaded(project)["filters"]]
    assert names == ["SkipWithKeywordsFilter", "SkipWithUrlFilter", "UrlMessageFilter", "ForwardFormatFilter",
                     "RestrictSavingContentBypassFilter"]
    assert _loaded(project)["filters"][1]["SkipWithUrlFilter"]["blacklist"] == {"t.me/spam"}
    assert "? stop   # keep me" in project.config_path.read_text(encoding="utf-8")


def test_add_filter_puts_strip_footer_right_after_skip_filters(tmp_path):
    """Before UrlMessageFilter hides the links it looks for and ForwardFormatFilter adds ours."""
    project = _project(tmp_path, WITH_FILTERS)
    run(_store().update(project, lambda d: ce.add_filter(d, -1, "", "StripFooterFilter")))
    run(_store().update(project, lambda d: ce.add_filter(d, -1, "", "SkipUrlFilter")))
    names = [ce.filter_name(f) for f in _loaded(project)["filters"]]
    assert names == ["SkipWithKeywordsFilter", "SkipUrlFilter", "StripFooterFilter", "UrlMessageFilter",
                     "ForwardFormatFilter"]


def test_add_filter_refuses_missing_required_and_unknown(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    for name, items in (("SkipWithKeywordsFilter", None), ("MappedNameForwardFormat", None), ("os", None)):
        with pytest.raises(cp.ConfigError):
            run(_store().update(project, lambda d, n=name, i=items: ce.add_filter(d, -1, "", n, i)))


def test_first_own_filter_of_a_direction_copies_the_projects(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    copied = []
    run(_store().update(project, lambda d: copied.append(ce.add_filter(d, 1, _fp(project, 1), "SkipUrlFilter"))))
    own = [ce.filter_name(f) for f in _loaded(project)["directions"][1]["filters"]]
    assert copied == [True]
    assert own == ["SkipWithKeywordsFilter", "SkipUrlFilter", "UrlMessageFilter", "ForwardFormatFilter"]
    with pytest.raises(cp.ConfigError) as e:  # the direction changed: its fingerprint is stale
        run(_store().update(project, lambda d: ce.add_filter(d, 1, "deadbeef", "SkipAllFilter")))
    assert e.value.code == "stale"


def test_delete_and_move_filters(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    entries = ce.filters_of(cs.load(project).data, -1)
    run(_store().update(project, lambda d: ce.move_filter(d, -1, 0, ce.fingerprint(entries[0]), 1)))
    names = [ce.filter_name(f) for f in _loaded(project)["filters"]]
    assert names[:2] == ["UrlMessageFilter", "SkipWithKeywordsFilter"]
    with pytest.raises(cp.ConfigError):  # past the end
        run(_store().update(project, lambda d: ce.move_filter(d, -1, 2, ce.fingerprint(entries[2]), 1)))
    data = cs.load(project).data
    own_fp = ce.filter_fp(data, 0, ce.filters_of(data, 0)[0])
    run(_store().update(project, lambda d: ce.delete_filter(d, 0, 0, own_fp)))
    assert "filters" not in _loaded(project)["directions"][0]  # the last own one: back to the project's


def test_scalar_args_turn_a_bare_entry_into_a_mapping(tmp_path):
    project = _project(tmp_path, "filters:\n  - SkipUrlFilter\ndirections: []\n")
    entry = ce.filters_of(cs.load(project).data, -1)[0]
    assert [(a.key, a.kind, a.default) for a in ce.filter_args(entry)] == [("skip_mention", "bool", True)]
    run(_store().update(project, lambda d: ce.set_filter_arg(d, -1, 0, ce.fingerprint(entry), "skip_mention", False)))
    assert _loaded(project)["filters"] == [{"SkipUrlFilter": {"skip_mention": False}}]
    entry = ce.filters_of(cs.load(project).data, -1)[0]
    run(_store().update(project, lambda d: ce.set_filter_arg(d, -1, 0, ce.fingerprint(entry), "skip_mention", None)))
    assert _loaded(project)["filters"] == [{"SkipUrlFilter": {}}]
    with pytest.raises(cp.ConfigError) as e:  # a list-like arg isn't set as a scalar
        run(_store().update(project, lambda d: ce.set_filter_arg(
            d, -1, 0, ce.fingerprint(ce.filters_of(d, -1)[0]), "keywords", "x")))
    assert e.value.code == "bad_filter"


def test_text_format_and_map_items(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    fmt = ce.filters_of(cs.load(project).data, -1)[2]
    run(_store().update(project,
                        lambda d: ce.set_filter_arg(d, -1, 2, ce.fingerprint(fmt), "format", "{message_text}\n— src")))
    assert _loaded(project)["filters"][2]["ForwardFormatFilter"]["format"] == "{message_text}\n— src"
    run(_store().update(project, lambda d: ce.add_filter(d, -1, "", "KeywordReplaceFilter", [("a", "b")])))
    n = [ce.filter_name(f) for f in ce.filters_of(cs.load(project).data, -1)].index("KeywordReplaceFilter")
    entry = ce.filters_of(cs.load(project).data, -1)[n]
    run(_store().update(project, lambda d: ce.add_filter_items(d, -1, n, ce.fingerprint(entry), "keywords",
                                                                cp.parse_items("map", "c => d\na => z"))))
    assert _loaded(project)["filters"][n]["KeywordReplaceFilter"]["keywords"] == {"a": "z", "c": "d"}
    entry = ce.filters_of(cs.load(project).data, -1)[n]
    assert ce.filter_items(entry, "keywords") == ["a => z", "c => d"]
    run(_store().update(project, lambda d: ce.remove_filter_item(d, -1, n, ce.fingerprint(entry), "keywords", 0)))
    assert _loaded(project)["filters"][n]["KeywordReplaceFilter"]["keywords"] == {"c": "d"}


def test_kinds_follow_the_value_in_the_file():
    entry = {"WatermarkRemovalFilter": {"channels": [-1001111111111], "stamp_opacity": 0.5, "x": None}}
    kinds = {a.key: a.kind for a in ce.filter_args(entry)}
    assert kinds["channels"] == "ids" and kinds["stamp_opacity"] == "number" and kinds["x"] == ""
    assert kinds["remove_watermark"] == "bool"  # not in the file: from the catalog


def test_watermark_catalog_covers_watermark_config():
    """Every WatermarkConfig field is editable from the panel, with its default."""
    from dataclasses import fields

    from telemirror.watermark.processor import WatermarkConfig

    catalog = {key: default for key, _, default in fc.FILTER_ARGS["WatermarkRemovalFilter"]}
    defaults = {f.name: f.default for f in fields(WatermarkConfig)}
    assert set(catalog) - {"channels"} == set(defaults)
    assert {k: v for k, v in catalog.items() if v is not None and k != "channels"} == {
        k: v for k, v in defaults.items() if k not in ("template_path", "stamp_watermark_path")}


def test_mention_names_replace_the_bool_and_back(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    entry = ce.filters_of(cs.load(project).data, -1)[1]  # UrlMessageFilter
    assert ce.bool_or_set(entry, "filter_mention") and not ce.bool_or_set(entry, "blacklist")
    run(_store().update(project, lambda d: ce.set_filter_arg(d, -1, 1, ce.fingerprint(entry), "filter_mention", True)))
    entry = ce.filters_of(cs.load(project).data, -1)[1]
    run(_store().update(project, lambda d: ce.add_filter_items(
        d, -1, 1, ce.fingerprint(entry), "filter_mention", ["@a", "@b"])))
    assert _loaded(project)["filters"][1]["UrlMessageFilter"]["filter_mention"] == {"@a", "@b"}
    for _ in range(2):
        entry = ce.filters_of(cs.load(project).data, -1)[1]
        assert {a.key: a.kind for a in ce.filter_args(entry)}["filter_mention"] == "set"
        fp = ce.fingerprint(entry)
        run(_store().update(project, lambda d, fp=fp: ce.remove_filter_item(d, -1, 1, fp, "filter_mention", 0)))
    assert "filter_mention" not in _loaded(project)["filters"][1]["UrlMessageFilter"]  # the default (false) again
    with pytest.raises(cp.ConfigError) as e:  # an ordinary bool doesn't take names
        run(_store().update(project, lambda d: ce.add_filter_items(
            d, -1, 1, ce.fingerprint(ce.filters_of(d, -1)[1]), "filter_by_id_mention", ["@a"])))
    assert e.value.code == "bad_filter"


def test_hidden_link_is_set_from_the_panel(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)

    def change(edit, *args):
        fp = ce.fingerprint(ce.filters_of(cs.load(project).data, -1)[1])  # UrlMessageFilter
        run(_store().update(project, lambda d: edit(d, -1, 1, fp, *args)))

    change(ce.set_filter_arg, "hidden_link", "https://t.me/ours")
    change(ce.set_filter_arg, "hidden_link_max", 4)
    change(ce.add_filter_items, "hidden_link_rules",
           cp.parse_items("map", "поддержка => https://t.me/help\nr'крипто' =>"))
    args = _loaded(project)["filters"][1]["UrlMessageFilter"]
    assert args["hidden_link"] == "https://t.me/ours" and args["hidden_link_max"] == 4
    assert list(args["hidden_link_rules"].items()) == [("поддержка", "https://t.me/help"), ("r'крипто'", "")]
    change(ce.add_filter_items, "hidden_link_rules", cp.parse_items("map", "бот => https://t.me/bot"))
    entry = ce.filters_of(cs.load(project).data, -1)[1]
    rules = ["поддержка => https://t.me/help", "r'крипто' => ", "бот => https://t.me/bot"]
    assert ce.filter_items(entry, "hidden_link_rules") == rules  # in the order they're tried
    change(ce.remove_filter_item, "hidden_link_rules", 2)
    assert list(_loaded(project)["filters"][1]["UrlMessageFilter"]["hidden_link_rules"]) == ["поддержка", "r'крипто'"]
    fp = ce.fingerprint(ce.filters_of(cs.load(project).data, -1)[1])
    with pytest.raises(cp.ConfigError) as e:  # the project's own check, before it's saved
        run(_store(cs.validate).update(project, lambda d: ce.set_filter_arg(d, -1, 1, fp, "hidden_link", "@ours")))
    assert e.value.code == "invalid" and "must be a link" in str(e.value.args)


def test_an_old_remove_button_after_the_rules_changed_order_is_stale(tmp_path):
    """The rules are numbered in the file's order: another order is another list."""
    project = _project(tmp_path, "filters:\n  - UrlMessageFilter:\n      hidden_link_rules: {a: '', b: ''}\n"
                                 "directions: []\n")
    fp = ce.fingerprint(ce.filters_of(cs.load(project).data, -1)[0])
    text = project.config_path.read_text(encoding="utf-8")
    project.config_path.write_text(text.replace("a: '', b: ''", "b: '', a: ''"), encoding="utf-8")
    with pytest.raises(cp.ConfigError) as e:
        run(_store().update(project, lambda d: ce.remove_filter_item(d, -1, 0, fp, "hidden_link_rules", 0)))
    assert e.value.code == "stale"


def test_item_parsers():
    assert cp.parse_items("ids", "-1001111111111, -1001111111111\n-1002222222222") == [-1001111111111, -1002222222222]
    assert cp.parse_items("map", "-1001111111111 => Канал", int_keys=True) == [(-1001111111111, "Канал")]
    assert cp.parse_number("0,5") == 0.5 and cp.parse_number("3") == 3
    for kind, raw in (("map", "no arrow"), ("map", " => x"), ("ids", "abc")):
        with pytest.raises(cp.ConfigError):
            cp.parse_items(kind, raw)
    for raw in ("x", "nan", "inf", "-inf"):
        with pytest.raises(cp.ConfigError):
            cp.parse_number(raw)


# ── a direction's link, the replay's pause ──────────────────────────────────


def test_direction_link_and_replay_delay(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    run(_store().update(project, lambda d: ce.set_direction_value(d, 0, _fp(project, 0), "fallback_link_url", "https://t.me/x")))
    assert _loaded(project)["directions"][0]["fallback_link_url"] == "https://t.me/x"
    assert ce.replay_delays(cs.load(project).data) == [2.0]
    run(_store().update(project, lambda d: ce.set_replay_delay(d, 3.5)))
    assert _loaded(project)["directions"][1]["past_mode"] == {"last_n": 5, "send_delay": 3.5}
    run(_store().update(project, lambda d: ce.set_replay_delay(d, None)))
    assert _loaded(project)["directions"][1]["past_mode"] == {"last_n": 5}
    (tmp_path / "e").mkdir()
    empty = _project(tmp_path / "e", "directions: []\n")
    with pytest.raises(cp.ConfigError) as e:
        run(_store().update(empty, lambda d: ce.set_replay_delay(d, 1.0)))
    assert e.value.code == "no_history"


def test_pace_parser():
    assert cp.parse_pace("5/45") == {"posts": 5, "minutes": 45}
    assert cp.parse_pace(" 3 за 60 минут ") == {"posts": 3, "minutes": 60}
    assert cp.parse_pace("2 7,5") == {"posts": 2, "minutes": 7.5}
    for raw in ("30с", "30 с", "30 сек", " 30 секунд ", "30s", "30 SEC"):
        assert cp.parse_pace(raw) == {"seconds": 30}
    for raw in ("5", "0/45", "101/45", "5/0", "5/1441", "a/b", "5/45/1", "0с", "86401с", "1,5с", "30 мин"):
        with pytest.raises(cp.ConfigError) as e:
            cp.parse_pace(raw)
        assert e.value.code == "bad_pace"


def test_one_pace_for_every_direction_with_a_history(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    run(_store().update(project, lambda d: ce.set_replay_pace(d, {"posts": 5, "minutes": 45})))
    dirs = _loaded(project)["directions"]
    assert "past_mode" not in dirs[0]  # no history: no pace either
    assert dirs[1]["past_mode"] == {"last_n": 5, "send_delay": 2.0, "drip": {"posts": 5, "minutes": 45}}
    assert ce.replay_paces(cs.load(project).data) == [{"posts": 5, "minutes": 45}]
    run(_store().update(project, lambda d: ce.set_history(d, {"full_history": True})))
    dirs = _loaded(project)["directions"]
    assert dirs[1]["past_mode"] == {"full_history": True, "send_delay": 2.0,
                                    "drip": {"posts": 5, "minutes": 45}}  # the pace kept
    assert {str(ce.history_of(d)) for d in ce.directions(cs.load(project).data)} == {"{'full_history': True}"}
    run(_store().update(project, lambda d: ce.set_replay_pace(d, None)))
    assert all("drip" not in d["past_mode"] for d in _loaded(project)["directions"])
    (tmp_path / "e").mkdir()
    empty = _project(tmp_path / "e", "directions: []\n")
    with pytest.raises(cp.ConfigError) as e:
        run(_store().update(empty, lambda d: ce.set_replay_pace(d, {"posts": 1, "minutes": 1})))
    assert e.value.code == "no_history"


def test_a_pace_is_each_directions_own_not_a_yaml_alias(tmp_path):
    """Regression: one map put in every direction was dumped as ``&id001`` /
    ``*id001`` — editing the first direction's pace by hand changed them all."""
    two = WITH_FILTERS.replace("    filters:\n      - AllowWithKeywordsFilter:\n          keywords: [a, b]\n",
                               "    past_mode:\n      last_n: 3\n")
    project = _project(tmp_path, two)
    run(_store().update(project, lambda d: ce.set_replay_pace(d, {"posts": 1, "minutes": 5})))
    text = project.config_path.read_text(encoding="utf-8")
    assert "&id" not in text and "*id" not in text
    assert [d["past_mode"]["drip"] for d in _loaded(project)["directions"]] == [{"posts": 1, "minutes": 5}] * 2


def test_a_new_direction_takes_the_projects_one_pace(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    run(_store().update(project, lambda d: ce.set_replay_pace(d, {"posts": 5, "minutes": 45})))
    run(_store().update(project, lambda d: ce.add_direction(d, ["-1005555555555"], ["-1006666666666"], "copy", True)))
    assert _loaded(project)["directions"][-1]["past_mode"] == {"full_history": True, "send_delay": 2.0,
                                                              "drip": {"posts": 5, "minutes": 45}}
    run(_store().update(project, lambda d: ce.add_direction(d, ["-1007777777777"], ["-1008888888888"], "copy", False)))
    assert "past_mode" not in _loaded(project)["directions"][-1]  # no history: no pace
    # paces differ (hand-written): none is guessed
    data = _loaded(project)
    data["directions"][1]["past_mode"]["drip"] = {"posts": 1, "minutes": 10}
    project.config_path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    run(_store().update(project, lambda d: ce.add_direction(d, ["-1009999999999"], ["-1001010101010"], "copy", True)))
    assert _loaded(project)["directions"][-1]["past_mode"] == {"full_history": True, "send_delay": 2.0}


def test_one_pace_written_in_another_key_order_is_still_one():
    """Regression: compared as text, a hand-written ``{minutes, posts}`` made
    the pace «разный» — a new direction got none, its history not dripped."""
    data = {"directions": [{"from": [1], "to": [2], "past_mode": {"full_history": True,
                                                                  "drip": {"posts": 5, "minutes": 45}}},
                           {"from": [3], "to": [4], "past_mode": {"full_history": True,
                                                                  "drip": {"minutes": 45, "posts": 5}}}]}
    ce.add_direction(data, ["-1005555555555"], ["-1006666666666"], "copy", True)
    assert data["directions"][-1]["past_mode"] == {"full_history": True, "drip": {"posts": 5, "minutes": 45}}


def test_a_direction_without_a_history_takes_the_projects_pace_with_one(tmp_path):
    """Regression: added with «ничего», then «Что копировать → всё» left it
    without the pace — copied at once, by the replay that stops the mirror."""
    project = _project(tmp_path, WITH_FILTERS)
    run(_store().update(project, lambda d: ce.set_replay_pace(d, {"posts": 5, "minutes": 45})))
    run(_store().update(project, lambda d: ce.set_history(d, {"full_history": True})))
    dirs = _loaded(project)["directions"]
    assert all(d["past_mode"]["drip"] == {"posts": 5, "minutes": 45} for d in dirs)
    assert all(d["past_mode"]["send_delay"] == 2.0 for d in dirs)  # and the pause: not «разная»
    assert "&" not in project.config_path.read_text()  # each its own map, not a YAML alias


def test_one_history_for_every_direction(tmp_path):
    project = _project(tmp_path, WITH_FILTERS)
    run(_store().update(project, lambda d: ce.set_history(d, {"full_history": True})))
    dirs = _loaded(project)["directions"]
    assert dirs[0]["past_mode"] == {"full_history": True, "send_delay": 2.0}  # the project's one pause
    assert dirs[1]["past_mode"] == {"full_history": True, "send_delay": 2.0}  # its pause kept
    assert {str(ce.history_of(d)) for d in ce.directions(cs.load(project).data)} == {"{'full_history': True}"}
    run(_store().update(project, lambda d: ce.set_history(d, None)))
    assert all("past_mode" not in d for d in _loaded(project)["directions"])
    (tmp_path / "e").mkdir()
    empty = _project(tmp_path / "e", "directions: []\n")
    with pytest.raises(cp.ConfigError) as e:
        run(_store().update(empty, lambda d: ce.set_history(d, {"full_history": True})))
    assert e.value.code == "no_directions"


# ── parsing ─────────────────────────────────────────────────────────────────


def test_a_refused_number_says_what_to_send_instead():
    from bot import texts
    for fn, raw, says in [(cp.parse_delay, "61", "от 0 до 60"), (cp.parse_hours, "721", "от 0 до 720"),
                          (cp.parse_last_n, "0", "от 1 до 1 000 000"), (cp.parse_number, "x", "например")]:
        with pytest.raises(cp.ConfigError) as e:
            fn(raw)
        assert says in texts.config_error(e.value.code, e.value.detail), (fn, e.value.code)


def test_dates_are_shown_in_moscow_time():
    from bot import texts
    assert texts.fmt_date("2024-01-31T00:00:00+03:00") == "31.01.2024"
    assert texts.fmt_date("2024-01-31T12:05:00+03:00") == "31.01.2024 12:05"
    assert texts.fmt_date(datetime.date(2024, 1, 31)) == "31.01.2024 03:00"  # hand-written: UTC to the mirror
    assert texts.fmt_ts(0) == "01.01 03:00"  # the epoch, in Moscow


def test_value_parsers():
    assert cp.parse_channel_id("-1001234567890") == -1001234567890
    assert cp.parse_delay("0,5") == 0.5
    assert cp.parse_last_n("100") == 100
    # Moscow time, kept as ISO with its offset (a bare one is UTC to Telethon)
    assert cp.parse_since(" 31.01.2024 ") == "2024-01-31T00:00:00+03:00"
    assert cp.parse_since("31.01.2024 12:05") == "2024-01-31T12:05:00+03:00"
    assert cp.parse_since("2024-01-31") == "2024-01-31T00:00:00+03:00"
    assert cp.parse_since("2024-01-31T12:00:00+00:00") == "2024-01-31T12:00:00+00:00"  # its own offset
    assert cp.parse_url("https://t.me/x") == "https://t.me/x"
    assert cp.parse_filter_items("a, b\n\n c \na, b") == ["a, b", "c"]
    for fn, raw in [
        (cp.parse_channel_id, "-1001234567890#3"), (cp.parse_delay, "61"), (cp.parse_delay, "x"),
        (cp.parse_last_n, "0"), (cp.parse_last_n, "-5"), (cp.parse_since, "31.13.2024"), (cp.parse_since, "31/01/2024"),
        (cp.parse_url, "t.me/x"), (cp.parse_url, "https://a b"), (cp.parse_filter_items, " \n "),
        (cp.parse_filter_items, "x" * 201),
    ]:
        with pytest.raises(cp.ConfigError):
            fn(raw)


# ── whole-file replace / rollback ───────────────────────────────────────────


def test_replace_text_and_rollback_swap(tmp_path):
    project = _project(tmp_path, PYYAML_STYLE)
    new = "directions:\n  - from: [-1007777777777]\n    to: [-1008888888888]\n"
    snap = cs.load(project)
    run(_store().replace_text(project, new, snap.sha))
    assert project.config_path.read_text(encoding="utf-8") == new
    assert cs.backup_info(project).directions == 2
    run(_store().restore_backup(project))  # back to the original…
    assert project.config_path.read_text(encoding="utf-8") == PYYAML_STYLE
    run(_store().restore_backup(project))  # …and the rollback itself is undoable
    assert project.config_path.read_text(encoding="utf-8") == new


def test_replace_text_refusals(tmp_path):
    project = _project(tmp_path, PYYAML_STYLE)
    for text, code in [
        ("key: [unclosed", "bad_yaml"),
        ("just: a mapping\n", "bad_yaml"),
        ("directions: []\n# " + "x" * (settings.CONFIG_MAX_BYTES + 1), "too_big"),
    ]:
        with pytest.raises(cp.ConfigError) as e:
            run(_store().replace_text(project, text))
        assert e.value.code == code
    with pytest.raises(cp.ConfigError) as e:
        run(_store().replace_text(project, "directions: []\n", expected_sha="0" * 64))
    assert e.value.code == "changed_on_disk"
    assert project.config_path.read_text(encoding="utf-8") == PYYAML_STYLE


def test_restore_without_backup(tmp_path):
    project = _project(tmp_path, PYYAML_STYLE)
    assert cs.backup_info(project) is None
    with pytest.raises(cp.ConfigError) as e:
        run(_store().restore_backup(project))
    assert e.value.code == "no_backup"


def test_text_diff():
    assert cs.text_diff("a\nb\n", "a\nb\n") == ("", False)
    diff, truncated = cs.text_diff("a\nb\nc\n", "a\nB\nc\n")
    assert "-b" in diff and "+B" in diff and not truncated
    diff, truncated = cs.text_diff("", "x\n" * 2000, limit=100)
    assert truncated and len(diff) == 100


def test_a_directions_filter_fingerprint_names_its_direction():
    """Two directions with the same filter: the first one deleted, an old
    button of its filter must not land on the second's (pass 26's deferred P3)."""
    f = {"SkipWithKeywordsFilter": {"keywords": ["x"]}}
    data = {"directions": [{"from": [-1001], "to": [-1002], "filters": [f]},
                           {"from": [-1003], "to": [-1004], "filters": [f]}]}
    old = ce.filter_fp(data, 0, f)
    del data["directions"][0]
    assert ce.filter_fp(data, 0, f) != old
    with pytest.raises(cp.ConfigError):
        ce.delete_filter(data, 0, 0, old)
    assert ce.filter_fp({"filters": [f]}, -1, f) == ce.fingerprint(f)
