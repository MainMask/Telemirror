"""setup_mirrors' steps 4 and 5 against a fake account: a plain supergroup
(«<id>#1» directions, no topics) and a forum donor whose recipient isn't a
forum must not make them ask a non-forum for its topics (CHANNEL_FORUM_MISSING)."""

from types import SimpleNamespace

import yaml

from telemirror.tasks import setup_mirrors as sm
from tests.conftest import run

DONOR_ID, RECIP_ID = -1001111, -1002222
DONOR_TITLE, RECIP_TITLE = "CRYPTO ANGEL 🏴‍☠️ DÈ SKLAD", "CRYPTO ANGEL ⚜️ Цитадель"


def _entity(chat_id, title, forum):
    return SimpleNamespace(chat_id=chat_id, title=title, broadcast=False, megagroup=True, forum=forum)


class _Client:
    def __init__(self, donor_forum, recip_forum):
        self.entities = {DONOR_ID: _entity(DONOR_ID, DONOR_TITLE, donor_forum),
                         RECIP_ID: _entity(RECIP_ID, RECIP_TITLE, recip_forum)}
        self.calls = []

    async def get_entity(self, chat_id):
        return self.entities[chat_id]

    async def get_dialogs(self):
        return [SimpleNamespace(title=e.title, entity=e) for e in self.entities.values()]

    async def __call__(self, request):
        self.calls.append(request)
        raise AssertionError(f"unexpected {type(request).__name__}")


def _wire(monkeypatch, tmp_path, directions=None):
    config = tmp_path / "mirror.config.yml"
    if directions is not None:
        config.write_text(yaml.safe_dump({"directions": directions}), encoding="utf-8")
    monkeypatch.setattr(sm, "CONFIG_PATH", config)
    monkeypatch.setattr(sm, "COURSES_CONFIG_PATH", tmp_path / "courses.yml")
    monkeypatch.setattr(sm, "full_id", lambda e: e.chat_id)

    async def no_sleep(*_a):
        pass

    monkeypatch.setattr(sm.asyncio, "sleep", no_sleep)
    return config


def test_final_verify_checks_a_plain_supergroup_by_its_title(monkeypatch, tmp_path, capsys):
    _wire(monkeypatch, tmp_path, [{"from": [f"{DONOR_ID}#1"], "to": [f"{RECIP_ID}#1"]}])
    client = _Client(donor_forum=False, recip_forum=False)
    run(sm.step_final_verify(client))
    assert client.calls == []  # no GetForumTopicsRequest
    assert f"OK: '{DONOR_TITLE}' → '{RECIP_TITLE}'" in capsys.readouterr().out


def test_build_config_skips_a_forum_donor_whose_recipient_isnt_one(monkeypatch, tmp_path, capsys):
    client = _Client(donor_forum=True, recip_forum=False)
    config = _wire(monkeypatch, tmp_path)
    run(sm.step_build_config(client))
    assert client.calls == []
    assert "recipient is not a forum" in capsys.readouterr().out
    assert not config.exists() or not yaml.safe_load(config.read_text()).get("directions")


def test_build_config_counts_a_plain_supergroup_as_one(monkeypatch, tmp_path, capsys):
    """Its «<id>#1» direction was counted as a forum topic in the summary."""
    client = _Client(donor_forum=False, recip_forum=False)
    config = _wire(monkeypatch, tmp_path)
    run(sm.step_build_config(client))
    assert yaml.safe_load(config.read_text())["directions"][0]["from"] == [f"{DONOR_ID}#1"]
    assert "live: 0 channel(s) + 1 supergroup(s) + 0 topic(s)" in capsys.readouterr().out
