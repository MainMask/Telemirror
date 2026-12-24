"""The settings a mirror process runs with: ``.env`` (account, database,
logging) and the mirror config YAML — the project's (``TELEMIRROR_PROJECT``,
set by ``telemirror@<key>.service``), else ``./.configs/mirror.config.yml``.
Everything is read at import time; a bad value fails the import.
"""

import inspect
import math
import os
from types import UnionType
from typing import Any, Dict, List, Literal, Optional, Union, cast, get_args, get_origin

import yaml
from decouple import AutoConfig

from telemirror.messagefilters import (
    CompositeMessageFilter,
    EmptyMessageFilter,
    MessageFilter,
    RestrictSavingContentBypassFilter,
    StripFooterFilter,
    WatermarkRemovalFilter,
)
from telemirror import messagefilters
from telemirror.messagefilters.messagefilters import FooterFilter
from telemirror.directions import DirectionConfig, PastModeConfig
from telemirror.misc.dsn import env_dsn
from telemirror.misc.jsession import load_jsession
from telemirror.projects import REPO_DIR, ProjectError, load_project

config = AutoConfig(search_path=str(REPO_DIR))


def _channel_id(value, name: str) -> Optional[int]:
    """Parse a channel-id env/YAML value; empty and ``"0"`` mean "unset"."""
    if value is None or str(value).strip() in ("", "0"):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"{name}: expected an integer channel id, got {value!r}"
        ) from None


_VALID_MODES = {"copy", "forward"}


def _validate_mode(value: object, context: str) -> Literal["copy", "forward"]:
    """Fail fast on a bad `mode` instead of letting it silently mix the
    `== "forward"`/`== "copy"` branches downstream in mirroring.py."""
    if not isinstance(value, str) or value not in _VALID_MODES:  # a list: unhashable
        raise ValueError(
            f"{context}: mode must be 'copy' or 'forward', got {value!r}"
        )
    return cast(Literal["copy", "forward"], value)


def _validate_dedup_hours(value, context: str) -> float:
    """A negative ``dedup_hours`` is truthy: the check would be on with a
    cutoff in the future, and every fingerprint pruned each hour; ``.nan`` /
    ``.inf`` would break every check (``int()`` of them)."""
    try:
        if isinstance(value, bool):  # «true» isn't a number of hours (float() takes it as 1)
            raise ValueError
        hours = float(value or 0)
    except (TypeError, ValueError):  # «24h»: the same error, with the direction
        hours = math.nan
    if not math.isfinite(hours) or hours < 0:
        raise ValueError(f"{context}: dedup_hours must be 0 or more, got {value!r}")
    return hours


def _validate_bool(value, key: str, context: str) -> bool:
    """A quoted ``"false"`` is a non-empty string — truthy, the opposite of
    what was written."""
    if not isinstance(value, bool):
        raise ValueError(f"{context}: {key} must be true or false, got {value!r}")
    return value


def _validate_number(value, key: str, context: str, minimum: float = 0, whole: bool = False,
                     above: bool = False):
    """A quoted ``"1"`` passed and failed only later, when the mirror used it.
    ``above``: ``minimum`` itself is refused too."""
    kinds = int if whole else (int, float)
    if isinstance(value, bool) or not isinstance(value, kinds) \
            or (isinstance(value, float) and not math.isfinite(value)) \
            or value < minimum or (above and value == minimum):
        kind = "a whole number" if whole else "a number"
        raise ValueError(f"{context}: {key} must be {kind} {'>' if above else '≥'} {minimum}, got {value!r}")
    return value


def _flat(filters: MessageFilter) -> list:
    return filters.filters if isinstance(filters, CompositeMessageFilter) else [filters]


def _validate_forward_filters(filters: MessageFilter, mode: str, context: str) -> None:
    """Fail fast on `mode: forward` combined with a filter that mutates
    content: `_do_send` forwards the pristine original for `mode: forward`,
    so a content-mutating filter's output (re-uploaded media, rewritten
    text/entities) would be computed and then silently discarded."""
    if mode != "forward":
        return
    flat = _flat(filters)
    offending = {type(f).__name__ for f in flat if f.mutates_content}
    if offending:
        raise ValueError(
            f"{context}: mode 'forward' can't carry filters that mutate content "
            f"({', '.join(sorted(offending))}) — forward_messages() always sends "
            f"the pristine original, so their output would be silently discarded "
            f"and the work wasted. Use mode: copy, or drop these filters here."
        )


def _validate_watermark_filter_order(
    filters: MessageFilter, source: int, context: str
) -> None:
    """WatermarkRemovalFilter can't watermark media an earlier filter already
    re-uploaded (no raw bytes left) — see watermarkfilter.py's runtime WARNING.
    Fail fast at load time if the YAML lists a re-uploading filter
    (RestrictSavingContentBypassFilter, DocumentFilenameFilter) before any
    WatermarkRemovalFilter, including between two channel-scoped instances —
    but only when that WatermarkRemovalFilter actually processes `source`
    (its `channels` scoping, see watermarkfilter.py): a direction with
    multiple `from:` sources reuses the same filter list for each of them,
    and a channel-scoped instance that never touches `source` is not a real
    hazard for it, regardless of ordering."""
    flat = _flat(filters)
    seen_consuming = None
    for f in flat:
        if f.consumes_media and seen_consuming is None:
            seen_consuming = type(f).__name__
        elif (
            isinstance(f, WatermarkRemovalFilter)
            and seen_consuming is not None
            and (f.channels is None or source in f.channels)
        ):
            raise ValueError(
                f"{context}: {seen_consuming} must not run before "
                f"WatermarkRemovalFilter — the watermark filter would silently "
                f"skip every image/video (no raw media left to process). "
                f"Reorder the filters."
            )


def _validate_strip_footer_order(filters: MessageFilter, context: str) -> None:
    """RestrictSavingContentBypassFilter ends the text of a post it sends
    without a too big file with a note: StripFooterFilter, cutting from the
    end, would stop at it and leave the source's promo tail."""
    kinds = [type(f) for f in _flat(filters)]
    if (RestrictSavingContentBypassFilter in kinds
            and StripFooterFilter in kinds[kinds.index(RestrictSavingContentBypassFilter):]):
        raise ValueError(
            f"{context}: StripFooterFilter must run before RestrictSavingContentBypassFilter — "
            f"it would leave the source's promo tail on a post sent without its file. Reorder the filters."
        )


def _parse_chat_topic(value) -> tuple:
    """Split a ``chat_id`` or ``chat_id#topic_id`` value into ``(chat_id, topic_id)``.

    YAML may already hand back a plain ``int`` for a bare id.
    """
    if isinstance(value, str) and "#" in value:
        chat_id, topic_id = value.split("#")
        return int(chat_id), int(topic_id)
    return int(value), None


# (Optional) path to a `<phone>.jsession` file written by telemirror.login. When set,
# the session AND the client fingerprint (API_ID, API_HASH, API_DEVICE_MODEL,
# API_SYSTEM_VERSION, API_APP_VERSION, lang pack) all come from the file and
# the env values below are ignored. A relative path is taken from the repo
# root (where .env is found), not the current directory.
SESSION_FILE: Optional[str] = config("SESSION_FILE", default=None)

# (Optional) run as project <key> (projects/<key>/project.yml; systemd's
# telemirror@<key>.service sets it): the project's session, mirror config and
# health port replace SESSION_FILE, ./.configs/mirror.config.yml and PORT.
TELEMIRROR_PROJECT: Optional[str] = config("TELEMIRROR_PROJECT", default=None)
_project = load_project(TELEMIRROR_PROJECT) if TELEMIRROR_PROJECT else None
if _project:
    SESSION_FILE = _project.session

# Only set from a .jsession file; Telethon defaults otherwise.
API_LANG_PACK: Optional[str] = None
API_SYSTEM_LANG_CODE: Optional[str] = None

if SESSION_FILE:
    SESSION_FILE = str(REPO_DIR / SESSION_FILE)
    _jsession = load_jsession(SESSION_FILE)
    _app = _jsession["application"]
    API_ID: str = _app["api_id"]
    API_HASH: str = _app["api_hash"]
    API_SYSTEM_VERSION: Optional[str] = _app.get("sdk")
    API_DEVICE_MODEL: Optional[str] = _app.get("device_name")
    API_APP_VERSION: Optional[str] = _app.get("app_version")
    API_LANG_PACK = _app.get("lang_pack")
    API_SYSTEM_LANG_CODE = _app.get("system_lang_code")
    SESSION_STRING: str = _jsession["auth_key"]
else:
    # telegram app id
    API_ID = config("API_ID")
    # telegram app hash
    API_HASH = config("API_HASH")

    # The next optional parameters can be set to prevent bans/logouts
    # (Optional) System version info for telegram client. You can set it to `4.16.30-vxCUSTOM` or any other
    # value if you believe it will help fix the bans. Default is `platform.uname().release`
    # See: https://github.com/LonamiWebs/Telethon/issues/4051
    API_SYSTEM_VERSION = config("API_SYSTEM_VERSION", default=None)
    # (Optional) Device model info for telegram client. Default is `platform.uname().machine`
    API_DEVICE_MODEL = config("API_DEVICE_MODEL", default=None)
    # (Optional) Application version info for telegram client. Default is `telethon.version.__version__`
    API_APP_VERSION = config("API_APP_VERSION", default=None)

    # auth session string: the `auth_key` of a .jsession file
    SESSION_STRING = config("SESSION_STRING")

USE_MEMORY_DB: bool = config("USE_MEMORY_DB", default=False, cast=bool)

# postgres: a connection string, or the credentials it is built from
DB_URL: Optional[str] = None if USE_MEMORY_DB else env_dsn(config)

if not USE_MEMORY_DB and DB_URL is None:
    raise Exception(
        "The database configuration is incorrect. "
        "Please provide valid DATABASE_URL (or DB_HOST, DB_NAME, DB_USER, DB_PASS) "
        "or set USE_MEMORY_DB to True to use in-memory database."
    )

LOG_LEVEL: str = config("LOG_LEVEL", default="INFO").upper()

# Application local host, defaults to 0.0.0.0
HOST: str = config("HOST", default="0.0.0.0")
# Application local port, defaults to 8000
PORT: int = _project.port if _project else config("PORT", default=8000, cast=int)

###############Channel mirroring config#################

YAML_CONFIG_FILE = str(_project.config_path if _project else REPO_DIR / ".configs" / "mirror.config.yml")
if not os.path.exists(YAML_CONFIG_FILE):
    if _project:
        raise ProjectError(f"project {_project.key!r}: mirror config {YAML_CONFIG_FILE} not found")
    raise FileNotFoundError(
        f"mirror config {YAML_CONFIG_FILE} not found — create it from "
        ".configs/mirror.config.yml-example or run as a project (TELEMIRROR_PROJECT)"
    )

# source and target chats mapping
CHAT_MAPPING: Dict[int, Dict[int, List[DirectionConfig]]] = {}

_bc = config("BROADCAST_CHANNEL", default=None)
BROADCAST_CHANNEL: Optional[int] = _channel_id(_bc, "BROADCAST_CHANNEL")

_bc_targets_str: Optional[str] = config("BROADCAST_TARGETS", default=None)
BROADCAST_TARGETS: Optional[List[str]] = (
    [s.strip() for s in _bc_targets_str.split(",") if s.strip()]
    if _bc_targets_str
    else None
)

_LIVE_SEND_DELAY: float = config("SEND_DELAY", default=0.5, cast=float)


# Every key the mirror reads. Anything else — a typo, or a key the mirror was
# never taught — is refused instead of silently ignored.
_TOP_KEYS = {
    "directions", "filters", "mode", "disable_delete", "disable_edit",
    "fallback_link_url", "dedup_hours", "broadcast_channel", "broadcast_targets", "footer",
}
_DIRECTION_KEYS = {
    "from", "to", "filters", "mode", "disable_delete", "disable_edit",
    "past_mode", "send_delay", "fallback_link_url", "dedup_hours", "footer",
    "comments_of",
}
_PAST_MODE_KEYS = {"send_delay", "since_date", "last_n", "full_history", "drip"}


def _check_keys(section: dict, known: set, context: str) -> None:
    unknown = sorted(map(str, set(section) - known))
    if unknown:
        raise ValueError(
            f"{context}: unknown key(s) {', '.join(unknown)} — known: {', '.join(sorted(known))}"
        )


with open(YAML_CONFIG_FILE, encoding="utf8") as _file:
    yaml_config = yaml.safe_load(_file) or {}
if not isinstance(yaml_config, dict) or not isinstance(yaml_config.get("directions"), list):
    raise ValueError(
        f"{YAML_CONFIG_FILE}: expected a mapping with a 'directions:' list "
        "(`directions: []` when there are none yet)"
    )
_check_keys(yaml_config, _TOP_KEYS, str(YAML_CONFIG_FILE))

if "broadcast_channel" in yaml_config:
    BROADCAST_CHANNEL = _channel_id(
        yaml_config["broadcast_channel"], "broadcast_channel"
    )

if "broadcast_targets" in yaml_config:
    _raw_bt = yaml_config["broadcast_targets"]
    if not isinstance(_raw_bt, list):
        raise ValueError(
            f"broadcast_targets: expected a list, got {type(_raw_bt).__name__!r}"
        )
    BROADCAST_TARGETS = [str(t) for t in _raw_bt]


def build_filters(
    filter_config: Optional[dict], default: MessageFilter
) -> MessageFilter:
    if not filter_config:
        return default

    filters: List[MessageFilter] = []
    for entry in filter_config:
        if isinstance(entry, dict) and len(entry) != 1:
            # a mis-indented next filter lands in the same entry: don't drop it silently
            raise ValueError(
                f"filters: one filter per list item, got {', '.join(map(str, entry)) or 'none'} in one"
            )
        filter_name, filter_args = (
            list(entry.items())[0] if isinstance(entry, dict) else (entry, {})
        )
        filter_class = getattr(messagefilters, filter_name)
        _check_filter_args(filter_name, filter_class, filter_args or {})
        filters.append(filter_class(**filter_args))

    return CompositeMessageFilter(filters) if (len(filters) > 1) else filters[0]


def _fits(annotation, value) -> bool:
    """Whether a YAML value fits a filter arg's declared type: any list for a
    set/list, an int for a float. ``Any``, no type or a type of its own: not checked."""
    if annotation in (inspect.Parameter.empty, Any):
        return True
    origin = get_origin(annotation)
    if origin in (Union, UnionType):  # Optional[...], bool | set
        return any(_fits(a, value) for a in get_args(annotation))
    base = origin or annotation
    if base is type(None):
        return value is None
    if base in (set, list, tuple, frozenset):
        return isinstance(value, (list, set, tuple))
    if base is dict:
        return isinstance(value, dict)
    if base is bool:
        return isinstance(value, bool)
    if base in (int, float):
        return not isinstance(value, bool) and isinstance(value, int if base is int else (int, float))
    if base is str:
        return isinstance(value, str)
    return True


def _check_filter_args(name: str, filter_class: type, args: dict) -> None:
    """A string where a list is expected became a set of its letters, a quoted
    «"false"» a truthy switch, a number where text is expected failed only on
    the first post."""
    params = inspect.signature(filter_class).parameters
    for arg, value in args.items():
        if isinstance(value, float) and not math.isfinite(value):  # YAML's .nan / .inf
            raise ValueError(f"filters: {name}.{arg} must be a finite number, got {value!r}")
        if arg in params and not _fits(params[arg].annotation, value):
            hint = params[arg].annotation
            hint = hint.__name__ if isinstance(hint, type) else str(hint).replace("typing.", "")
            raise ValueError(f"filters: {name}.{arg} must be {hint}, got {value!r}")


def _validate_link(value, context: str) -> Optional[str]:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{context}: fallback_link_url must be a link, got {value!r}")
    return value


def build_past_mode(pm: Optional[dict], context: str = "") -> Optional[PastModeConfig]:
    if not pm:
        return None
    context = f"{context}: past_mode" if context else "past_mode"
    if not isinstance(pm, dict):
        raise ValueError(f"{context}: expected a mapping (full_history / last_n / since_date …), got {pm!r}")
    _check_keys(pm, _PAST_MODE_KEYS, context)
    last_n = pm.get("last_n")
    return PastModeConfig(
        send_delay=_validate_number(pm.get("send_delay", 0.5), "send_delay", context),
        since_date=pm.get("since_date"),
        last_n=None if last_n is None else _validate_number(last_n, "last_n", context, 1, whole=True),
        full_history=_validate_bool(pm.get("full_history", False), "full_history", context),
        drip_interval=_drip_interval(pm.get("drip"), context),
    )


def _drip_interval(drip, context: str = "past_mode") -> Optional[float]:
    """``past_mode.drip: {posts: N, minutes: M}`` or ``{seconds: S}`` → seconds between posts."""
    if drip is None:
        return None
    if isinstance(drip, dict) and set(drip) == {"seconds"}:
        return _validate_number(drip["seconds"], "seconds", f"{context}.drip", above=True)
    if not isinstance(drip, dict) or set(drip) != {"posts", "minutes"}:
        raise ValueError(f"{context}.drip: expected {{posts: N, minutes: M}} or {{seconds: S}}, got {drip!r}")
    posts = _validate_number(drip["posts"], "posts", f"{context}.drip", minimum=1, whole=True)
    minutes = _validate_number(drip["minutes"], "minutes", f"{context}.drip", above=True)
    return minutes * 60 / posts


default_filters = build_filters(
    yaml_config.get("filters", None), EmptyMessageFilter()
)


def with_footer(filters: MessageFilter, footer: Any, context: str) -> MessageFilter:
    """``footer:`` (a direction's own, else the project's; "" — none): a
    FooterFilter after every filter, the common ones staying common."""
    if footer is None or footer == "":
        return filters
    if not isinstance(footer, str):
        raise ValueError(f"{context}: footer must be text, got {footer!r}")
    return CompositeMessageFilter(
        [*(f for f in _flat(filters) if not isinstance(f, EmptyMessageFilter)), FooterFilter(footer)]
    )


for direction in yaml_config["directions"]:
    if not isinstance(direction, dict):
        raise ValueError(f"{YAML_CONFIG_FILE}: a direction is a mapping with from: and to:, got {direction!r}")
    _check_keys(direction, _DIRECTION_KEYS, f"direction from {direction.get('from')}")
    # Its posts' copies are where the comments go: the channel is copied first.
    comments_of = _channel_id(direction.get("comments_of"), "comments_of")
    if comments_of is not None and comments_of not in CHAT_MAPPING:
        raise ValueError(
            f"direction from {direction.get('from')}: comments_of {comments_of} must be "
            "the source of a direction above this one"
        )
    if comments_of is not None and (
        direction.get("mode", yaml_config.get("mode")) == "forward"
        or "drip" in (direction.get("past_mode") or {})
        or any("#" in str(chat) for chat in [*direction["from"], *direction["to"]])
    ):
        # A forward can't go under a post, nor can a topic's message; a drip
        # doesn't copy the channel's posts first.
        raise ValueError(
            f"direction from {direction.get('from')}: comments_of doesn't go with mode: forward, "
            "past_mode: drip or topics"
        )
    sources: list = direction["from"]
    targets: list = direction["to"]
    # Built once per direction (not per source/target pair), so every pair
    # shares one filter instance — and its ReuploadCache — the same way
    # directions without their own `filters:` share `default_filters`.
    _direction_filters = with_footer(
        build_filters(direction.get("filters", None), default_filters),
        # A forward copies nothing: the project's isn't for it (its own is refused).
        direction.get("footer", None if direction.get("mode", yaml_config.get("mode")) == "forward"
                      else yaml_config.get("footer")),
        f"direction from {direction.get('from')}",
    )

    for source in sources:
        source, source_topic_id = _parse_chat_topic(source)

        for target in targets:
            target, target_topic_id = _parse_chat_topic(target)
            ctx = f"{source}->{target}"

            _direction_mode = _validate_mode(
                direction.get("mode", yaml_config.get("mode", "copy")),
                ctx,
            )
            _validate_forward_filters(
                _direction_filters, _direction_mode, ctx
            )
            _validate_watermark_filter_order(
                _direction_filters, source, ctx
            )
            _validate_strip_footer_order(_direction_filters, ctx)

            CHAT_MAPPING.setdefault(source, {}).setdefault(target, []).append(
                DirectionConfig(
                    disable_delete=_validate_bool(
                        direction.get("disable_delete", yaml_config.get("disable_delete", False)),
                        "disable_delete", ctx,
                    ),
                    disable_edit=_validate_bool(
                        direction.get("disable_edit", yaml_config.get("disable_edit", False)),
                        "disable_edit", ctx,
                    ),
                    filters=_direction_filters,
                    from_topic_id=source_topic_id,
                    to_topic_id=target_topic_id,
                    mode=_direction_mode,
                    past_mode=build_past_mode(direction.get("past_mode"), ctx),
                    send_delay=_validate_number(
                        direction.get("send_delay", _LIVE_SEND_DELAY), "send_delay", ctx
                    ),
                    fallback_link_url=_validate_link(
                        direction.get("fallback_link_url", yaml_config.get("fallback_link_url")),
                        ctx,
                    ),
                    dedup_hours=_validate_dedup_hours(
                        direction.get("dedup_hours", yaml_config.get("dedup_hours", 0)),
                        ctx,
                    ),
                    comments_of=comments_of,
                )
            )

# Once all the directions are read: the channel can have more below the comments'.
for _commented in {_c.comments_of for _t in CHAT_MAPPING.values() for _cs in _t.values() for _c in _cs
                   if _c.comments_of is not None}:
    if any(_c.past_mode is not None and _c.past_mode.drip_interval is not None
           for _cs in CHAT_MAPPING[_commented].values() for _c in _cs):
        raise ValueError(
            f"direction from {_commented}: past_mode: drip doesn't go with another direction's "
            f"comments_of: {_commented} — its posts are copied before their comments"
        )

if BROADCAST_TARGETS is not None and not BROADCAST_CHANNEL:
    raise ValueError("BROADCAST_TARGETS requires BROADCAST_CHANNEL to be set")

if BROADCAST_CHANNEL:
    _bc_send_delay: float = config("BROADCAST_SEND_DELAY", default=0.5, cast=float)
    _all_broadcast_targets: Dict[int, set] = {}
    if BROADCAST_TARGETS is not None:
        for _item in BROADCAST_TARGETS:
            try:
                _ch, _tp = _parse_chat_topic(_item)
            except ValueError:
                raise ValueError(
                    f"BROADCAST_TARGETS: invalid entry {_item!r} — "
                    "expected 'channel_id' or 'channel_id#topic_id'"
                ) from None
            _all_broadcast_targets.setdefault(_ch, set()).add(_tp)
    else:
        for _src, _targets in CHAT_MAPPING.items():
            if _src == BROADCAST_CHANNEL:
                continue
            for _tgt_id, _cfgs in _targets.items():
                for _cfg in _cfgs:
                    if _cfg.comments_of is not None:
                        continue  # Telegram puts the channel's posts into its group itself
                    _all_broadcast_targets.setdefault(_tgt_id, set()).add(_cfg.to_topic_id)

    _bc_filter = EmptyMessageFilter()
    for _tgt_id, _topic_ids in _all_broadcast_targets.items():
        _existing_topics = {
            _c.to_topic_id
            for _c in CHAT_MAPPING.get(BROADCAST_CHANNEL, {}).get(_tgt_id, [])
        }
        for _topic_id in _topic_ids:
            if _topic_id not in _existing_topics:
                CHAT_MAPPING.setdefault(BROADCAST_CHANNEL, {}).setdefault(
                    _tgt_id, []
                ).append(
                    DirectionConfig(
                        disable_delete=False,
                        disable_edit=False,
                        filters=_bc_filter,
                        to_topic_id=_topic_id,
                        mode="copy",
                        send_delay=_bc_send_delay,
                    )
                )
