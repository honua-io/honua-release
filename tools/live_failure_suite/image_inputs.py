#!/usr/bin/env python3
"""Hands the images a run was dispatched with to its later steps, without the part of an address that may name an
account. The log shows the environment of every step, so nothing may be in it before it is masked."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re

IMAGE_INPUTS = {"server_image": "SERVER_IMAGE", "good_image_uri": "GOOD_IMAGE_URI", "bad_image_uri": "BAD_IMAGE_URI"}
PINNED_IMAGE_RE = re.compile(r"[a-z0-9./_-]+@sha256:[0-9a-f]{64}")


def main() -> int:
    given = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))["inputs"]
    images = {name: given.get(name) or "" for name in IMAGE_INPUTS}
    for image in filter(None, images.values()):
        print(f"::add-mask::{image.partition('@')[0]}")
    for name, image in images.items():
        if not PINNED_IMAGE_RE.fullmatch(image) and (image or name == "server_image"):
            print(f"::error::{name} must be pinned by digest")
            return 1
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as stream:
        stream.writelines(f"{variable}={images[name]}\n" for name, variable in IMAGE_INPUTS.items())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
