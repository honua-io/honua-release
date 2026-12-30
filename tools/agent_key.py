"""Which stored API key a secret belongs to, for tools that call /mcp: the server accepts only an agent key there."""
from __future__ import annotations


def active_agent_key(listing: dict, secret: str) -> dict | None:
    """The one active agent key in an admin API key listing whose prefix starts the secret, or None."""
    matches = [record for record in listing.get("data") or [] if record.get("status") == "active" and record.get("kind") == "agent"
               and record.get("keyPrefix") and secret.startswith(record["keyPrefix"])]
    return matches[0] if len(matches) == 1 else None
