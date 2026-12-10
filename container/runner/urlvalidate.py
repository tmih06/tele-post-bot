"""Source URL validation for the runner.

Mirrors the Worker checks (scheme, userinfo, local/private literals) and adds
the authoritative DNS check: every resolved address must be a global IP
before yt-dlp is invoked. A residual DNS-rebinding window remains between
this check and yt-dlp's own lookups; yt-dlp extractors also follow site
redirects internally. That residual risk is documented in the README.
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

MAX_URL_LENGTH = 2048
_LOCAL_SUFFIXES = (".local", ".internal", ".intranet", ".home", ".corp", ".localhost")


def _literal_is_non_public(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    # IPv4-mapped IPv6: judge the embedded address.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not ip.is_global


def validate_source_url(raw: str) -> tuple[bool, str]:
    text = raw.strip()
    if text == "" or len(text) > MAX_URL_LENGTH:
        return False, "URL is empty or too long."
    try:
        parsed = urlparse(text)
    except ValueError:
        return False, "That does not look like a valid URL."
    if parsed.scheme not in ("http", "https"):
        return False, "Only http(s) links are supported."
    if parsed.username or parsed.password:
        return False, "Links with embedded credentials are not accepted."
    host = (parsed.hostname or "").lower()
    if host == "":
        return False, "URL has no host."
    if host == "localhost" or host.endswith(_LOCAL_SUFFIXES):
        return False, "Private or local addresses are not accepted."
    if "." not in host and host != "localhost":
        # Bare intranet hostnames are never public video sites. (Bare IP
        # literals without dots, such as "1271", are rejected here too.)
        return False, "Private or local addresses are not accepted."
    if _literal_is_non_public(host):
        return False, "Private or local addresses are not accepted."
    return True, ""


def resolve_host_is_public(hostname: str, resolver=socket.getaddrinfo) -> tuple[bool, str]:
    """True only when every DNS answer for the host is a global address."""
    try:
        infos = resolver(hostname, None)
    except (socket.gaierror, UnicodeError) as exc:
        return False, f"Could not resolve host: {exc.__class__.__name__}"
    if not infos:
        return False, "Host did not resolve."
    for info in infos:
        sockaddr = info[4]
        ip_text = str(sockaddr[0])
        if _literal_is_non_public(ip_text):
            return False, "Host resolves to a private or non-public address."
    return True, ""


def validate_and_resolve(raw: str, resolver=socket.getaddrinfo) -> tuple[bool, str]:
    ok, reason = validate_source_url(raw)
    if not ok:
        return False, reason
    host = (urlparse(raw.strip()).hostname or "").lower()
    return resolve_host_is_public(host, resolver=resolver)
