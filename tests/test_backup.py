"""telemirror.backup: what the archive holds, how pg_dump gets the password, what is sent."""

import io
import os
import zipfile
from datetime import date

import pytest

from telemirror import backup
from telemirror.misc.dsn import env_dsn
from tests.conftest import run


def _tree(root):
    (root / "projects" / "live").mkdir(parents=True)
    (root / "projects" / "live" / "project.yml").write_text("name: x\n")
    (root / "sessions").mkdir()
    (root / "sessions" / "7999.jsession").write_text("{}")
    (root / "sessions" / "7999.jsession.lock").write_text("")
    (root / ".configs").mkdir()
    (root / ".configs" / "mirror.config.yml").write_text("directions: []\n")
    (root / ".env").write_text("BOT_TOKEN=secret\n")


def test_the_archive_holds_the_dump_and_the_folders_not_env_nor_locks(tmp_path):
    _tree(tmp_path)
    data, written, skipped = backup.build(str(tmp_path), b"-- dump")
    names = set(zipfile.ZipFile(io.BytesIO(data)).namelist())
    assert names == {"database.sql", "projects/live/project.yml", "sessions/7999.jsession",
                     ".configs/mirror.config.yml"}
    assert (written, skipped) == (4, 0)
    assert zipfile.ZipFile(io.BytesIO(data)).read("database.sql") == b"-- dump"


def test_pg_dump_gets_the_whole_dsn_and_the_password_through_its_environment(monkeypatch):
    seen = {}

    def fake_run(argv, env, **kw):
        seen.update(argv=argv, env=env)
        return type("R", (), {"returncode": 0, "stdout": b"SQL", "stderr": b""})()

    monkeypatch.setattr(backup.subprocess, "run", fake_run)
    assert backup.dump("postgres://tm:p%40ss@localhost:5433/telemirror?sslmode=require") == b"SQL"
    assert seen["env"]["PGPASSWORD"] == "p@ss"
    assert seen["argv"][-1] == "--dbname=user=tm dbname=telemirror host=localhost port=5433 sslmode=require"
    assert not any("p@ss" in arg or "p%40ss" in arg for arg in seen["argv"])  # never in the process list


def test_a_failed_pg_dump_raises_with_its_words(monkeypatch):
    monkeypatch.setattr(backup.subprocess, "run", lambda argv, env, **kw: type(
        "R", (), {"returncode": 1, "stdout": b"", "stderr": b"pg_dump: error: connection refused\n"})())
    with pytest.raises(RuntimeError) as raised:
        backup.dump("postgres://tm:x@localhost/telemirror")
    assert str(raised.value) == "pg_dump: error: connection refused"  # its own prefix, not doubled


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


def test_a_file_dated_before_1980_goes_in_all_the_same(tmp_path):
    _tree(tmp_path)
    os.utime(tmp_path / "sessions" / "7999.jsession", (0, 0))
    data, written, skipped = backup.build(str(tmp_path), None)
    assert "sessions/7999.jsession" in zipfile.ZipFile(io.BytesIO(data)).namelist() and skipped == 0


def test_without_database_url_or_db_host_it_says_so(monkeypatch):
    env = {"USE_MEMORY_DB": False}
    monkeypatch.setattr(backup, "_env", lambda key, default=None, cast=None: env.get(key, default))
    with pytest.raises(RuntimeError, match="DATABASE_URL or DB_HOST"):
        backup.database_dsn()


def test_a_failed_dump_still_sends_the_rest_and_says_why(tmp_path, monkeypatch):
    _tree(tmp_path)
    monkeypatch.setattr(backup, "database_dsn", lambda: "postgres://tm:x@localhost/telemirror")

    def fail(dsn):
        raise RuntimeError("pg_dump: connection refused\nis the server running?")

    monkeypatch.setattr(backup, "dump", fail)
    notifier = _Notifier()
    assert run(backup.run(notifier, str(tmp_path), date(2026, 12, 6))) is True
    (_, data, caption), = notifier.documents
    assert "database.sql" not in zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert "sessions/7999.jsession" in zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert "без базы (pg_dump: connection refused)" in caption


@pytest.mark.parametrize("error, why", [
    (backup.subprocess.TimeoutExpired(["pg_dump", "--dbname=host=db user=tm"], 300), "pg_dump: нет ответа за 300 с"),
    (backup.psycopg.ProgrammingError('missing "=" after "not"'), 'missing "=" after "not"'),
    (ValueError("Invalid truth value: maybe"), "Invalid truth value: maybe"),
])
def test_whatever_the_database_does_the_rest_is_sent(tmp_path, monkeypatch, error, why):
    _tree(tmp_path)

    def fail():
        raise error

    monkeypatch.setattr(backup, "database_dsn", fail)
    notifier = _Notifier()
    assert run(backup.run(notifier, str(tmp_path), date(2026, 12, 6))) is True
    caption = notifier.documents[0][2]
    assert f"без базы ({why})" in caption and "--dbname" not in caption


def test_an_empty_db_host_is_the_local_socket():
    env = {"DB_HOST": "", "DB_USER": "tm", "DB_PASS": "p", "DB_NAME": "telemirror"}
    assert env_dsn(lambda key, default=None: env.get(key, default)) == "postgres://tm:p@/telemirror"
    assert env_dsn(lambda key, default=None: default) is None


def test_an_empty_database_url_is_libpqs_defaults():
    assert env_dsn(lambda key, default=None: {"DATABASE_URL": ""}.get(key, default)) == ""
