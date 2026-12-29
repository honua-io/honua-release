"""The committed answers of a real server, one file for each scenario."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from .exchanges import Exchange

DIRECTORY = Path(__file__).resolve().parents[1] / "fixtures" / "gate-tool-recordings"


@dataclass(frozen=True)
class Recording:
    reading: dict[str, Any]
    exchanges: list[Exchange]


def load(name: str) -> Recording:
    written = json.loads((DIRECTORY / f"{name}.json").read_text(encoding="utf-8"))
    return Recording(written["reading"], [Exchange(**item) for item in written["exchanges"]])


def save(name: str, document: dict[str, Any]) -> None:
    """One exchange on a line, so that a new recording shows what changed."""
    lines = ",\n".join(json.dumps(item, sort_keys=True) for item in document["exchanges"])
    reading = json.dumps(document["reading"], sort_keys=True)
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    (DIRECTORY / f"{name}.json").write_text(f'{{"reading": {reading},\n"exchanges": [\n{lines}\n]}}\n', encoding="utf-8")
