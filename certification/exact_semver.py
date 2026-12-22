"""Literal producer versions shared by certification and the SDK matrix."""
import re

_NUMERIC = r"(?:0|[1-9][0-9]*)"
_IDENTIFIER = rf"(?:{_NUMERIC}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
_VERSION = re.compile(
    rf"{_NUMERIC}\.{_NUMERIC}\.{_NUMERIC}"
    rf"(?:-{_IDENTIFIER}(?:\.{_IDENTIFIER})*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)


def is_exact_semver(value: object) -> bool:
    """Check a literal published version without coercing tags or numeric fields."""
    return isinstance(value, str) and _VERSION.fullmatch(value) is not None
