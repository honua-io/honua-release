"""The candidate installer package prefix: where a frozen candidate's Launch Stack package is published."""
from __future__ import annotations

from urllib.parse import urlsplit

PENDING = 'pending'
DISTINCT_PACKAGE_FIELDS = ('url', 'templateSha256')
UNBOUND_PACKAGE_VALUES = (None, '', PENDING)
QUALIFICATION_SUFFIX = '-qualification'


def is_candidate_prefix(url: object) -> bool:
    """An https prefix ending in / that carries no credentials, query or fragment to send or log."""
    if not isinstance(url, str) or any(character.isspace() for character in url):
        return False
    parts = urlsplit(url)
    return (parts.scheme == 'https' and bool(parts.hostname) and '@' not in parts.netloc
            and parts.path.endswith('/') and not parts.query and not parts.fragment and '#' not in url)


def package_collisions(customer: object, qualification: object) -> list[str]:
    """Fields that are concrete and equal in both the customer and qualification packages."""
    if not (isinstance(customer, dict) and isinstance(qualification, dict)):
        return []
    return [
        key for key in DISTINCT_PACKAGE_FIELDS
        if customer.get(key) not in UNBOUND_PACKAGE_VALUES and qualification.get(key) == customer.get(key)
    ]


def qualification_url(customer_url: str) -> str:
    """The prefix one publishing run gives the qualification copy of a customer package."""
    return f'{customer_url.removesuffix("/")}{QUALIFICATION_SUFFIX}/'
