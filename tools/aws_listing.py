"""Reading an AWS listing to its last page. An answer without the expected list raises: it never counts as empty."""
from __future__ import annotations

from typing import Any

from launch_stack_observations import require

# What each service calls the token of its next page, and the option that takes it.
PAGE_TOKENS = (('NextToken', '--next-token'), ('nextToken', '--next-token'), ('Marker', '--marker'),
               ('PaginationToken', '--pagination-token'), ('ContinuationToken', '--continuation-token'))


def _next_page(page: dict) -> tuple[str, ...]:
    return next(((option, page[name]) for name, option in PAGE_TOKENS if page.get(name)), ())


def read_all(aws: Any, command: tuple[str, ...], key: str) -> list[dict]:
    items: list[dict] = []
    page_args: tuple[str, ...] = ()
    seen = set()
    while True:
        page = aws(*command, *page_args)
        listed = page.get(key) if isinstance(page, dict) else None
        require(isinstance(listed, list), f'{command[0]} {command[1]} returned no {key}')
        items += listed
        page_args = _next_page(page)
        if not page_args:
            return items
        require(page_args not in seen, f'{command[0]} {command[1]} repeated a page')
        seen.add(page_args)
