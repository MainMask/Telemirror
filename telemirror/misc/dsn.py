"""The Postgres connection URL from ``DB_*`` credentials — shared by
``telemirror.config``, ``telemirror.selfcheck`` and ``telemirror.backup`` (the
last two must not import the whole config)."""

from typing import Callable, Optional
from urllib.parse import quote

DB_PROTOCOL: str = "postgres"


def build_dsn(user: Optional[str], password: Optional[str], host: str, name: Optional[str]) -> str:
    """Assemble a libpq connection URL, percent-encoding the credentials so a
    password containing ``@ : / # ?`` doesn't corrupt/redirect the DSN."""
    return (
        f"{DB_PROTOCOL}://{quote(user or '', safe='')}:"
        f"{quote(password or '', safe='')}@{host}/{name}"
    )


def env_dsn(env: Callable) -> Optional[str]:
    """The database from ``.env`` (``env`` is decouple's config): ``DATABASE_URL``, else
    built from ``DB_*``; None when neither ``DATABASE_URL`` nor ``DB_HOST`` is set. Set but
    empty counts as set (libpq's defaults, the local socket)."""
    url = env("DATABASE_URL", default=None)
    if url is not None:
        return url
    host = env("DB_HOST", default=None)
    if host is None:
        return None
    return build_dsn(env("DB_USER", default=None), env("DB_PASS", default=None), host, env("DB_NAME", default=None))
