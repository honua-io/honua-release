"""The candidate installer package prefix: where a frozen candidate's Launch Stack package is published."""
from __future__ import annotations

from urllib.parse import urlsplit


def is_candidate_prefix(url: object) -> bool:
    """An https prefix ending in / that carries no credentials, query or fragment to send or log."""
    if not isinstance(url, str) or any(character.isspace() for character in url):
        return False
    parts = urlsplit(url)
    return (parts.scheme == 'https' and bool(parts.hostname) and '@' not in parts.netloc
            and parts.path.endswith('/') and not parts.query and not parts.fragment and '#' not in url)
