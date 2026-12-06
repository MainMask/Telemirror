"""
Telegram login: saves the session as sessions/<phone>.jsession — then pick it
as a project's account in the panel (👤 Аккаунт), or set SESSION_FILE in .env.

    python -m telemirror.login                # sign in by phone (Telegram Desktop fingerprint)
    python -m telemirror.login --import PATH  # an account already signed in elsewhere: a tdata
                                              # folder or its ZIP, a .session (its .json next to
                                              # it is read too) or a ZIP of those
"""

import argparse
import asyncio
import functools
import getpass
import importlib
import sys
from pathlib import Path

from telemirror.misc import session_import
from telemirror.misc.jsession import TDESKTOP_APP, save_jsession
from telemirror.misc.telegram_client import new_tdesktop_client
from telemirror.projects import REPO_DIR, SESSIONS_DIR


def sign_in() -> str:
    importlib.import_module("telethon.sync")  # patches Telethon for sync calls: only here

    client = new_tdesktop_client()

    # Entering the block runs start(): prompts for phone, code and (if enabled)
    # the 2FA password; the password is never stored.
    with client:
        me = client.get_me()
        relpath = f"sessions/{me.phone}.jsession"
        backup = save_jsession(str(REPO_DIR / relpath), client.session.save(), me, TDESKTOP_APP)

    if backup:
        print(f"Previous session kept as: {backup} (still active until terminated in Telegram settings)")
    return relpath


def import_account(source: Path) -> str:
    """The one account in ``source`` (a folder, a ZIP or a .session), checked and saved."""
    suffix = source.suffix.lower()
    if source.is_dir():
        run = functools.partial(session_import.import_folder, str(source), SESSIONS_DIR)
    elif suffix in (".zip", ".session"):
        paths = [source, source.with_suffix(".json")] if suffix == ".session" else [source]
        files = {p.name: p.read_bytes() for p in paths if p.exists()}
        run = functools.partial(session_import.import_files, files, SESSIONS_DIR)
    else:
        raise session_import.SessionImportError("нужна папка, ZIP или файл .session")
    passcode = None
    while True:
        try:
            saved = asyncio.run(run(passcode))
            return str(saved.relative_to(REPO_DIR))
        except session_import.NeedPasscode as e:
            passcode = getpass.getpass(f"{e}. Telegram Desktop passcode: ")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m telemirror.login",
                                     description="Save a Telegram account as sessions/<phone>.jsession")
    parser.add_argument("--import", dest="source", type=Path, metavar="PATH",
                        help="tdata folder or ZIP, .session (+ .json), or a ZIP of those")
    args = parser.parse_args()
    if args.source is None:
        relpath = sign_in()
    else:
        try:
            relpath = import_account(args.source)
        except session_import.SessionImportError as e:
            sys.exit(f"Import failed: {e}")
    print(f"Session saved: {relpath}")
    print(f"Add to .env:   SESSION_FILE={relpath}")


if __name__ == "__main__":
    main()
