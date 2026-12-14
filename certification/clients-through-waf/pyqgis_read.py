"""Count one OGC API Features collection through QGIS's own oapif provider: argv landing URL and collection id."""
from __future__ import annotations

import json
import os
import sys

from qgis.core import Qgis, QgsApplication, QgsVectorLayer


def quoted(value: str) -> str:
    """A data source URI value, escaped the way QgsDataSourceUri parses it."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def main() -> int:
    landing, collection = sys.argv[1], sys.argv[2]
    application = QgsApplication([], False)
    application.initQgis()
    QgsApplication.messageLog().messageReceived.connect(
        lambda message, tag, _level: print(f"[{tag}] {message}", file=sys.stderr))
    uri = (f"url={quoted(landing)} typename={quoted(collection)} "
           f"http-header:X-API-Key={quoted(os.environ['HONUA_GATE_STACK_KEY'])}")
    layer = QgsVectorLayer(uri, "journey", "oapif")
    if not layer.isValid():
        print(f"layer is not valid: {layer.error().summary()}", file=sys.stderr)
        return 2
    count = sum(1 for _ in layer.getFeatures())
    print(json.dumps({"count": count, "client": f"QGIS {Qgis.version()}"}), flush=True)
    application.exitQgis()
    return 0


if __name__ == "__main__":
    sys.exit(main())
