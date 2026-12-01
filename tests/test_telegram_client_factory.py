"""Phase 4 DRY cleanup: the live mirror (telemirror.live) and telemirror.past's _run built
almost identical TelegramClient instances (differing only in connection_retries/
retry_delay) — build_telegram_client is the shared factory both now call."""

from telemirror.misc.telegram_client import build_telegram_client


def test_has_no_parse_mode():
    client = build_telegram_client(
        "", 12345, "api_hash", connection_retries=5, retry_delay=1
    )
    # Telethon defaults to markdown; raw text must never be parsed as such.
    assert client.parse_mode is None


def test_forwards_flood_sleep_threshold_and_retry_policy():
    client = build_telegram_client(
        "", 12345, "api_hash", connection_retries=1000, retry_delay=5
    )
    assert client.flood_sleep_threshold == 300
    assert client._connection_retries == 1000
    assert client._retry_delay == 5


def test_different_callers_can_use_different_retry_policies():
    live = build_telegram_client(
        "", 12345, "hash", connection_retries=1000, retry_delay=5
    )
    operator_script = build_telegram_client(
        "", 12345, "hash", connection_retries=20, retry_delay=3
    )
    assert live._connection_retries == 1000
    assert operator_script._connection_retries == 20


def test_jsession_lang_pack_and_system_lang_code_reach_init_connection():
    client = build_telegram_client(
        "", 2040, "hash", lang_pack="tdesktop", system_lang_code="cs",
        connection_retries=5, retry_delay=1,
    )
    assert client._init_request.lang_pack == "tdesktop"
    assert client._init_request.system_lang_code == "cs"


def test_without_jsession_lang_values_telethon_defaults_stay():
    client = build_telegram_client(
        "", 12345, "hash", connection_retries=5, retry_delay=1
    )
    assert client._init_request.lang_pack == ""
    assert client._init_request.system_lang_code == "en"
