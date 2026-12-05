"""Development-only connection encryption fixture for the immutable published receipt."""
import sys
from pathlib import Path

_REPOSITORY = "ghcr.io/honua-io/honua-server"
_RECEIPT_DIGEST = "sha256:f3010ae672447e74061b66c2a6bbec9478d22e57507f50790657056f62e087f2"


def env_file(image: str) -> str:
    """Resolve the historical Development env file only for the pinned repository and digest."""
    name, separator, digest = image.rpartition("@")
    repository = name.partition(":")[0]
    if separator and (repository, digest) == (_REPOSITORY, _RECEIPT_DIGEST):
        return str(Path(__file__).with_name("historical-connection-key.env").resolve())
    return ""


if __name__ == "__main__":
    print(env_file(sys.argv[1]))
