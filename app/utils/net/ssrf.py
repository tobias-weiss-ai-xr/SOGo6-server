"""SSRF guard — require HTTPS URLs that resolve only to public addresses.

Used by outbound-fetch features (web-push endpoints, …). Mirrors the
validation performed by the calendar ICS fetcher (which additionally supports
operator-curated trusted hosts); this is the strict variant: **https only**,
and no private / loopback / link-local / reserved / multicast addresses after
resolution. Rejected URLs raise :class:`RequestException` with
``ERROR_VALIDATION_ERROR`` so callers degrade to a structured 400.
"""
from __future__ import annotations

import ipaddress
import socket
import urllib.parse

from app.utils.errors import ERROR_VALIDATION_ERROR
from app.utils.exceptions import RequestException

_DISALLOWED = (
    "addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast"
)


def _blocked_reason(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    """Return a short reason if *addr* must never be contacted, else None."""
    blocked_by_address = (
        addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast
    )
    if blocked_by_address:
        return "loopback/link-local/reserved/multicast"
    if addr.is_private:
        return "private (RFC 1918 / ULA)"
    # Cloud metadata endpoints are link-local (169.254.0.0/16) and thus already
    # covered above; an explicit check keeps intent visible.
    if addr.is_link_local:
        return "link-local (covers 169.254.x.x metadata)"
    return None


def require_public_https_url(url: str) -> str:
    """Validate *url* for SSRF safety and return its HTTPS scheme normalized.

    :raises RequestException: with ``ERROR_VALIDATION_ERROR`` if the URL is not
        https, has no hostname, cannot be resolved, or resolves (partially) to a
        non-public address.
    """
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception as exc:
        raise RequestException("Invalid URL", ERROR_VALIDATION_ERROR) from exc

    if parsed.scheme != "https":
        raise RequestException(
            f"Only https endpoints are allowed, got '{parsed.scheme}'", ERROR_VALIDATION_ERROR
        )

    hostname: str | None = parsed.hostname
    if not hostname:
        raise RequestException("URL has no hostname", ERROR_VALIDATION_ERROR)

    try:
        resolved = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        raise RequestException(
            f"Cannot resolve hostname '{hostname}'", ERROR_VALIDATION_ERROR
        ) from exc

    public_seen = False
    for info in resolved:
        ip_str = str(info[4][0]).split("%")[0]
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        reason = _blocked_reason(addr)
        if reason:
            raise RequestException(
                f"Endpoint '{hostname}' resolves to {reason} address {ip_str}; "
                "refusing SSRF-prone outbound request",
                ERROR_VALIDATION_ERROR,
            )
        public_seen = True

    if not public_seen:
        raise RequestException(f"No usable address for '{hostname}'", ERROR_VALIDATION_ERROR)
    return parsed.scheme + "://" + (parsed.netloc or hostname)
