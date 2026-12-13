"""Security helpers for URL SSRF validation and untrusted media/text sanitization."""

from __future__ import annotations

import ipaddress
import re
import socket
from urllib.parse import urlparse

MAX_IMAGE_DOWNLOAD_BYTES = 10 * 1024 * 1024  # 10 MB hard cap
MAX_IMAGE_PIXELS = 25_000_000  # ~25 MP cap against decompression bombs

CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata",
    }
)


def is_safe_remote_url(url: str, *, resolve_dns: bool = False) -> bool:
    """Validate that a URL is HTTPS and does not target private/loopback/cloud-metadata hosts."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False

    if parsed.scheme.lower() != "https":
        return False

    hostname = (parsed.hostname or "").strip().lower()
    if not hostname or hostname in BLOCKED_HOSTNAMES or hostname.endswith(".internal"):
        return False

    # Direct IP literal check
    try:
        ip = ipaddress.ip_address(hostname)
        if not ip.is_global:
            return False
        return True
    except ValueError:
        pass

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(hostname, parsed.port or 443, proto=socket.IPPROTO_TCP)
            for info in infos:
                addr = ipaddress.ip_address(info[4][0])
                if not addr.is_global:
                    return False
        except OSError:
            return False

    return True


def sanitize_untrusted_text(text: str, *, max_length: int = 500) -> str:
    """Strip control characters and clamp length before embedding untrusted text in prompts."""
    cleaned = CONTROL_CHARS_RE.sub("", text).strip()
    return cleaned[:max_length]
