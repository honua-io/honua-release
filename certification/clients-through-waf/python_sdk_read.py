"""Count one OGC API Features collection with the installed honua-sdk client: argv stack origin and collection id."""
from __future__ import annotations

import json
import os
import sys

from honua_sdk import HonuaClient

PAGE_LIMIT = 1000


def main() -> int:
    origin, collection = sys.argv[1], sys.argv[2]
    with HonuaClient(origin, api_key=os.environ["HONUA_GATE_STACK_KEY"]) as client:
        page = client.ogc_features().items(collection, limit=PAGE_LIMIT)
    print(json.dumps({"count": len(page.get("features") or [])}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
