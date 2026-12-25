import re
from typing import List, Optional, Set, Tuple
from urllib.parse import parse_qsl, urlencode


def normalize_url(url: str) -> str:
    """`url` in lower case without its scheme, every link form that opens a
    Telegram chat as `t.me/<name>`."""
    norm = re.sub(r"^https?://", "", url, flags=re.IGNORECASE).lower()
    norm, sign, fragment = norm.partition("#")
    # Every form below reaches the same chat as t.me/X — fold them into
    # one so a t.me/… entry covers all.
    if norm.startswith("tg://resolve?"):
        query = parse_qsl(norm[len("tg://resolve?"):])
        domain = next((v for k, v in query if k == "domain"), "")
        rest = [(k, v) for k, v in query if k != "domain"]
        norm = f"t.me/{domain}" + (f"?{urlencode(rest)}" if rest else "")
    norm = re.sub(
        r"^(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)(?=[/?]|$)", "t.me", norm
    )
    norm = re.sub(r"^([a-z0-9_]+)\.t\.me(?=[/?]|$)", r"t.me/\1", norm)  # <name>.t.me
    norm = re.sub(r"^t\.me/s/(?=[^/?])", "t.me/", norm)  # public channel web preview
    if not re.match(r"t\.me(?:[/?]|$)", norm):
        norm += sign + fragment  # a site's page may be there; it never changes the target chat
    return norm.rstrip("/")


class UrlMatcher:
    """https://github.com/tkem/uritools/"""

    # RFC 3986 Appendix B
    RE = re.compile(
        r"""
    (?:([A-Za-z][A-Za-z0-9+.-]*):)?  # scheme (RFC 3986 3.1)
    (?://([^/?#]*))?                 # authority
    ([^?#]*)                         # path
    (?:\?([^#]*))?                   # query
    (?:\#(.*))?                      # fragment
    """,
        flags=re.VERBOSE,
    )

    AUTHORITY_GROUP_INDEX = 2
    PATH_GROUP_INDEX = 3

    # RFC 3986 2.2 gen-delims
    COLON, AT = (":", "@")

    DIGITS = "0123456789"

    SEARCH_URL_RE = re.compile(
        r"(?:https?:\/\/)?(www\.)?[-\w@:%.\+~#=]{1,256}\.[\w]{2,24}\b([-\w@:%\+.~#?&//=]*)"
    )

    def __init__(
        self,
        blacklist: Optional[Set[str]] = None,
        whitelist: Optional[Set[str]] = None,
    ):
        """UrlMatcher

        Args:
            blacklist (set, optional):
                URLs that will be matched, with everything under them
                (t.me/name: its posts too). Defaults to set().

            whitelist (set, optional):
                URLs that will be NOT matched.
                Will be applied after the `blacklist`. Defaults to set().
        """
        self._blacklist = {normalize_url(v) for v in blacklist or set()}
        self._whitelist = {normalize_url(v) for v in whitelist or set()}

    def search(self, text: str) -> List[Tuple[int, int]]:
        """Search for matched URLs within text

        Args:
            text (str): Text

        Returns:
            List[Tuple[int, int]]: Matched URLs
        """
        return [
            url.span()
            for url in self.SEARCH_URL_RE.finditer(text)
            if self.match(url.group())
        ]

    def match(self, url: str) -> bool:
        """Checks if URL matched

        Args:
            url (str): URL

        Returns:
            bool: Indicates that URL matched
        """
        if url is None:
            return False

        host, path = self._get_url_components(normalize_url(url))

        if not host:
            return False

        host = host.lower()

        if not path:
            full_url = host
        else:
            # ///path -> /path
            path = f"/{path.lstrip('/').lower()}"
            full_url = f"{host}{path}"

        if (
            self._blacklist
            and host not in self._blacklist
            and full_url not in self._blacklist
            # an entry covers what is under it: a channel's posts
            and not any(full_url.startswith(f"{b}/") for b in self._blacklist)
        ):
            return False

        if self._whitelist and (
            host in self._whitelist
            or full_url in self._whitelist
            or any(
                full_url == w
                or full_url.startswith(
                    (w if w.endswith("/") else f"{w}/", f"{w}?")
                )
                for w in self._whitelist
            )
        ):
            return False

        return True

    def _get_url_components(self, url: str) -> Tuple[Optional[str], Optional[str]]:
        """Get host and path from [url]"""
        if not re.match(r"[A-Za-z][A-Za-z0-9+.-]*://", url):  # not one inside, a redirect's target
            # prepend default http scheme
            url = f"http://{url}"

        url_parts = self.RE.match(url)
        if url_parts is None:
            return None, None

        authority: Optional[str] = url_parts.group(self.AUTHORITY_GROUP_INDEX)
        if authority is None:
            return None, None

        path: Optional[str] = url_parts.group(self.PATH_GROUP_INDEX)

        _, _, hostinfo = authority.rpartition(self.AT)
        host, _, port = hostinfo.rpartition(self.COLON)

        if port.lstrip(self.DIGITS):
            return hostinfo, path
        else:
            return host, path
