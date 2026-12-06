"""telemirror.backup: what the archive holds, how pg_dump gets the password, what is sent."""

import io
import zipfile
from datetime import date

import pytest

from telemirror import backup
from tests.conftest import run


def _tree(root):
    (root / "projects" / "live").mkdir(parents=True)
    (root / "projects" / "live" / "project.yml").write_text("name: x\n")
    (root / "sessions").mkdir()
    (root / "sessions" / "7999.jsession").write_text("{}")
    (root / "sessions" / "7999.jsession.lock").write_text("")
    (root / ".configs").mkdir()
    (root / ".configs" / "mirror.config.yml").write_text("directions: []\n")
    (root / ".env").write_text("PANEL_BOT_TOKEN=secret\n")


def test_the_archive_holds_the_dump_and_the_folders_not_env_nor_locks(tmp_path):
    _tree(tmp_path)
    data, written, skipped = backup.build(str(tmp_path), b"-- dump")
    names = set(zipfile.ZipFile(io.BytesIO(data)).namelist())
    assert names == {"database.sql", "projects/live/project.yml", "sessions/7999.jsession",
                     ".configs/mirror.config.yml"}
    assert (written, skipped) == (4, 0)
    assert zipfile.ZipFile(io.BytesIO(data)).read("database.sql") == b"-- dump"


def test_pg_dump_gets_the_credentials_through_its_environment(monkeypatch):
    seen = {}

    def fake_run(argv, env, **kw):
        seen.update(argv=argv, env=env)
        return type("R", (), {"returncode": 0, "stdout": b"SQL", "stderr": b""})()

    monkeypatch.setattr(backup.subprocess, "run", fake_run)
    assert backup.dump("postgres://tm:p%40ss@localhost:5433/telemirror") == b"SQL"
    assert seen["env"]["PGPASSWORD"] == "p@ss" and seen["env"]["PGUSER"] == "tm"
    assert seen["env"]["PGHOST"] == "localhost" and seen["env"]["PGPORT"] == "5433"
    assert seen["env"]["PGDATABASE"] == "telemirror"
    assert not any("p@ss" in arg or "p%40ss" in arg for arg in seen["argv"])  # never in the process list


def test_a_failed_pg_dump_raises_with_its_words(monkeypatch):
    monkeypatch.setattr(backup.subprocess, "run", lambda argv, env, **kw: type(
        "R", (), {"returncode": 1, "stdout": b"", "stderr": b"connection refused"})())
    with pytest.raises(RuntimeError, match="connection refused"):
        backup.dump("postgres://tm:x@localhost/telemirror")


class _Notifier:
    def __init__(self):
        self.texts, self.documents = [], []

    async def send(self, body):
        self.texts.append(body)
        return True

    async def send_document(self, filename, data, caption):
        self.documents.append((filename, data, caption))
        return True


def test_the_archive_is_sent_to_the_admins(tmp_path, monkeypatch):
    _tree(tmp_path)
    monkeypatch.setattr(backup, "database_dsn", lambda: "postgres://tm:x@localhost/telemirror")
    monkeypatch.setattr(backup, "dump", lambda dsn: b"-- dump")
    notifier = _Notifier()
    assert run(backup.run(notifier, str(tmp_path), date(2026, 12, 6))) is True
    (filename, data, caption), = notifier.documents
    assert filename == "telemirror_backup_2026-12-06.zip"
    assert "database.sql" in zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert caption.startswith("💾 Бэкап за 06.12.2026") and "файлов 4" in caption and notifier.texts == []


def test_without_a_database_it_says_so_and_too_big_it_is_told_not_sent(tmp_path, monkeypatch):
    _tree(tmp_path)
    monkeypatch.setattr(backup, "database_dsn", lambda: None)  # USE_MEMORY_DB
    notifier = _Notifier()
    run(backup.run(notifier, str(tmp_path), date(2026, 12, 6)))
    assert "без базы (USE_MEMORY_DB)" in notifier.documents[0][2]

    monkeypatch.setattr(backup, "TELEGRAM_UPLOAD_LIMIT", 10)
    notifier = _Notifier()
    run(backup.run(notifier, str(tmp_path), date(2026, 12, 6)))
    assert notifier.documents == [] and "больше лимита Telegram" in notifier.texts[0]
