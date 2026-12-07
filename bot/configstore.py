"""Read and safely rewrite a project's mirror YAML.

Every write goes: round-trip load (ruamel — comments, key order, ``!!set`` kept)
→ mutation (``configedit``) → dump → semantic self-check against PyYAML (the
loader telemirror.config uses) → validation by importing ``telemirror.config``
in a subprocess against the candidate, exactly the way the service would load
it → ``.bak`` → atomic replace, refused if the file changed on disk meanwhile
(a manual edit).
"""

import asyncio
import difflib
import hashlib
import io
import os
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import yaml as pyyaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.util import load_yaml_guess_indent

from bot import settings
from bot.configparse import ConfigError
from telemirror.projects import REPO_DIR, Project, atomic_write_text, sharing_session


@dataclass(frozen=True)
class Snapshot:
    text: str
    sha: str
    mtime: float
    data: Any  # ruamel CommentedMap
    yaml: YAML  # the instance that loaded `data`, set up to dump it back


# ── reading ─────────────────────────────────────────────────────────────────


def _load_rt(text: str) -> tuple[YAML, Any]:
    """Round-trip load ``text`` in one parse; returns the loaded data and a
    YAML instance that dumps it in the file's own indentation style
    (indentless PyYAML dumps vs. the example's indented lists)."""
    y = YAML()
    y.preserve_quotes = True
    y.width = 4096  # never re-wrap long format strings
    try:
        data, indent, block_seq_indent = load_yaml_guess_indent(text, yaml=y)
    except Exception:  # noqa: BLE001 - empty / odd file: fall back to defaults
        data, indent, block_seq_indent = y.load(text), 2, 0
    indent = indent or 2
    offset = block_seq_indent or 0
    y.indent(mapping=max(indent - offset, 2) if offset else indent, sequence=indent, offset=offset)
    return y, data


def _dump(y: YAML, data: Any) -> str:
    buf = io.StringIO()
    y.dump(data, buf)
    return buf.getvalue()


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load(project: Project) -> Snapshot:
    path = project.config_path
    text = path.read_text(encoding="utf-8")
    y, data = _load_rt(text)
    if data is None:
        data = CommentedMap()
    return Snapshot(text=text, sha=sha(text), mtime=path.stat().st_mtime, data=data, yaml=y)


# ── writing ─────────────────────────────────────────────────────────────────


async def validate(project: Project, text: str) -> Optional[str]:
    """Load ``text`` through ``telemirror.config`` in a subprocess, the way the
    project's service would (TELEMIRROR_PROJECT: its session, the candidate as
    its config). Returns the error's last line, or None if valid."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("BOT_TOKEN", "PYTHONPATH", "TELEMIRROR_PROJECT")
    }
    env["PYTHONPATH"] = str(REPO_DIR)
    with tempfile.TemporaryDirectory(prefix="telemirror-bot-") as tmp:
        candidate = Path(tmp) / "mirror.config.yml"
        candidate.write_text(text, encoding="utf-8")
        (Path(tmp) / project.key).mkdir()
        (Path(tmp) / project.key / "project.yml").write_text(pyyaml.safe_dump({
            "name": project.name, "session": str(project.session_path),
            "config": str(candidate), "port": project.port,
        }, allow_unicode=True), encoding="utf-8")
        env["TELEMIRROR_PROJECT"] = project.key
        env["TELEMIRROR_PROJECTS_DIR"] = tmp
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import telemirror.config",
            cwd=tmp,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await asyncio.wait_for(
                proc.communicate(), settings.VALIDATE_TIMEOUT_SEC
            )
        except asyncio.TimeoutError:
            return "timeout"
        finally:
            if proc.returncode is None:  # timed out, or the panel is stopping
                proc.kill()
                await proc.wait()
    if proc.returncode == 0:
        return None
    lines = [ln for ln in err.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    return lines[-1] if lines else f"exit code {proc.returncode}"


Validator = Callable[[Project, str], Any]  # async (project, text) -> Optional[str]


def _pairs(text: str) -> set:
    """(source chat, target chat) of a config's directions — topics aside."""
    data = pyyaml.safe_load(text) or {}
    return {
        (int(str(src).split("#", 1)[0]), int(str(dst).split("#", 1)[0]))
        for d in data.get("directions") or [] if isinstance(d, dict)
        for src in d.get("from") or [] for dst in d.get("to") or []
    }


def shared_pair(project: Project, text: str, old_text: str = "") -> Optional[str]:
    """A (source, target) pair ``text`` copies that another project on the same
    session copies too ("source → target · project"), None if none: their
    mirrors run in one process (``telemirror.live``), which leaves such a pair
    out. Only the pairs ``old_text`` (the config so far) hasn't: one shared
    already stays fixable bit by bit. A config that doesn't read is skipped —
    its own save refuses it."""
    try:
        before = _pairs(old_text)
    except Exception:  # noqa: BLE001 - a hand-broken config so far: every pair is new
        before = set()
    mine = _pairs(text) - before
    for other in sharing_session(project):
        try:
            both = mine & _pairs(other.config_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - missing / hand-broken
            continue
        if both:
            source, target = sorted(both)[0]
            return f"{source} → {target} · {other.icon} {other.name}"
    return None


def backup_path(project: Project) -> Path:
    return project.config_path.with_suffix(project.config_path.suffix + ".bak")


@dataclass(frozen=True)
class BackupInfo:
    mtime: float
    directions: Optional[int]  # None: the .bak doesn't parse


def backup_info(project: Project) -> Optional[BackupInfo]:
    path = backup_path(project)
    if not path.exists():
        return None
    try:
        data = pyyaml.safe_load(path.read_text(encoding="utf-8")) or {}
        count: Optional[int] = len(data.get("directions") or [])
    except Exception:  # noqa: BLE001 - shown as "unknown", restore will validate
        count = None
    return BackupInfo(path.stat().st_mtime, count)




class ConfigStore:
    def __init__(self, validator: Optional[Validator] = None) -> None:
        self._validate = validator or validate
        self._lock = asyncio.Lock()

    async def _write(self, project: Project, expected_sha: str, old_text: str, new_text: str) -> None:
        """Validate ``new_text`` and swap it in; ``old_text`` becomes the .bak.
        Caller holds the lock."""
        error = await self._validate(project, new_text)
        if error:
            raise ConfigError("invalid", error)
        if pair := shared_pair(project, new_text, old_text):
            raise ConfigError("shared_pair", pair)
        path = project.config_path
        if sha(path.read_text(encoding="utf-8")) != expected_sha:
            raise ConfigError("changed_on_disk")
        backup_path(project).write_text(old_text, encoding="utf-8")
        atomic_write_text(path, new_text)

    async def update(self, project: Project, mutate: Callable[[Any], object]) -> None:
        """Apply ``mutate`` to a fresh load of the file and write it back.
        Raises ConfigError on refusal; the file is then left untouched."""
        if not project.config_path.exists():
            raise ConfigError("read_only")
        async with self._lock:
            try:
                snap = load(project)
            except Exception as e:  # noqa: BLE001 - a hand-broken YAML: refuse, don't crash the handler
                raise ConfigError("broken", f"{type(e).__name__}: {e}") from None
            y = snap.yaml
            # The round-trip dump of the *untouched* document must mean the
            # same thing to PyYAML; otherwise this file uses something ruamel
            # can't rewrite faithfully — refuse instead of corrupting it.
            try:
                same = pyyaml.safe_load(_dump(y, snap.data)) == pyyaml.safe_load(snap.text)
            except pyyaml.YAMLError as e:  # e.g. a tag ruamel keeps, the mirror's loader refuses
                raise ConfigError("broken", f"{type(e).__name__}: {e}") from None
            if not same:
                raise ConfigError("roundtrip")
            mutate(snap.data)
            await self._write(project, snap.sha, snap.text, _dump(y, snap.data))

    async def replace_text(self, project: Project, text: str, expected_sha: Optional[str] = None) -> None:
        """Replace the whole file (an uploaded config). The current content
        becomes the .bak. ``expected_sha``: refuse if the file changed since."""
        if not project.config_path.exists():
            raise ConfigError("read_only")
        check_yaml(text)
        async with self._lock:
            current = project.config_path.read_text(encoding="utf-8")
            if expected_sha is not None and sha(current) != expected_sha:
                raise ConfigError("changed_on_disk")
            await self._write(project, sha(current), current, text)

    async def restore_backup(self, project: Project) -> None:
        """Swap the file with its .bak (so a rollback is itself undoable)."""
        path = backup_path(project)
        if not path.exists():
            raise ConfigError("no_backup")
        await self.replace_text(project, path.read_text(encoding="utf-8"))


def text_diff(old: str, new: str, limit: int = 1500) -> tuple[str, bool]:
    """Unified diff of two config texts (1 line of context), capped at
    ``limit`` chars. Returns (diff, truncated); an empty diff = identical."""
    lines = difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=1)
    body = "\n".join(ln for ln in lines if not ln.startswith(("---", "+++")))
    return (body[:limit], True) if len(body) > limit else (body, False)


def check_yaml(text: str) -> None:
    """Cheap shape check before the (slow) telemirror.config validation."""
    if len(text.encode("utf-8")) > settings.CONFIG_MAX_BYTES:
        raise ConfigError("too_big", f"{settings.CONFIG_MAX_BYTES // 1024} KB")
    try:
        data = pyyaml.safe_load(text)
    except pyyaml.YAMLError as e:
        raise ConfigError("bad_yaml", str(e).splitlines()[0]) from None
    if not isinstance(data, dict) or not isinstance(data.get("directions"), list):
        raise ConfigError("bad_yaml", "no directions list")
