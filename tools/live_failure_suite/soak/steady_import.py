"""One small import of the load, followed until its rows have been read back and its table is gone."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
from http import HTTPStatus
from typing import Any, Callable, Iterable

from ..probe_layer import (
    BackgroundJob,
    collection_features,
    drop_table,
    imported_table,
    published_collection,
    start_publishing,
)
from ..service_api import CONNECTIONS_PATH, ServiceApi, ServiceError


def rows_checksum(rows: Iterable[str]) -> str:
    """The same for the same rows in any order, and different when one is missing, altered or stored twice."""
    return hashlib.sha256("\n".join(sorted(rows)).encode()).hexdigest()


def row_of(feature: dict[str, Any]) -> str:
    """The line of the CSV file that this feature was imported from."""
    longitude, latitude = (feature.get("geometry") or {}).get("coordinates", (float("nan"),) * 2)[:2]
    return f"{(feature.get('properties') or {}).get('name')},{longitude:.4f},{latitude:.4f}"


@dataclass(frozen=True)
class SentRows:
    count: int
    checksum: str


@dataclass
class SteadyImport:
    """A step that fails is taken again, because a fault may be what broke it."""

    api: ServiceApi
    table: str
    job: BackgroundJob
    sent: SentRows
    problem: str = ""
    is_verified: bool = False
    publication: BackgroundJob | None = None
    _step: Callable[[], Any] | None = field(init=False)

    def __post_init__(self) -> None:
        self._step = self._await_import

    @property
    def is_over(self) -> bool:
        return self._step is None

    @property
    def outcome(self) -> str:
        """Empty when every row was read back and nothing is left of the import."""
        if self.problem or self.is_over:
            return self.problem
        return f"{self.table} was not finished: its import is {self.job.status or 'unknown'}"

    def advance(self) -> None:
        if self._step is not None:
            self._step = self._step()

    def _await_import(self) -> Any:
        self.job.refresh(self.api)
        if not self.job.is_over:
            return self._await_import
        if self.job.status != "Completed":
            self.problem = f"{self.table} ended {self.job.status}"
            return None
        return self._publish

    def _publish(self) -> Any:
        """A conflict means that an earlier request was accepted although its answer was lost."""
        try:
            self.publication = start_publishing(self.api, imported_table(self.job.state), {
                "layerName": self.table, "serviceName": self.table, "srid": 4326})
        except ServiceError as error:
            if error.status != HTTPStatus.CONFLICT:
                raise
            self._remove_service()
            return self._publish
        return self._await_publication

    def _await_publication(self) -> Any:
        if not self.publication.is_over:
            self.publication.refresh(self.api)
            return self._await_publication
        if self.publication.status != "Completed":
            self.problem = f"publishing {self.table} ended {self.publication.status}"
            return self._drop
        return self._read_back

    def _read_back(self) -> Any:
        try:
            rows = [row_of(item) for item in collection_features(self.api, published_collection(self.publication))]
        except ServiceError as error:
            # Another task may not know the new layer yet. One that never does leaves the import unfinished.
            if error.status == HTTPStatus.NOT_FOUND:
                return self._read_back
            raise
        self.is_verified = rows_checksum(rows) == self.sent.checksum
        if not self.is_verified:
            self.problem = (f"{self.table} completed, but its {len(rows)} stored rows are not "
                            f"the {self.sent.count} rows that were sent")
        return self._withdraw

    def _withdraw(self) -> Any:
        self._remove_service()
        return self._drop

    def _drop(self) -> None:
        self._unless_gone(lambda: drop_table(self.api, imported_table(self.job.state)))

    def _remove_service(self) -> None:
        connection = imported_table(self.job.state).connection_id
        self._unless_gone(lambda: self.api.request(
            "DELETE", f"{CONNECTIONS_PATH}/{connection}/services/{self.table}"))

    @staticmethod
    def _unless_gone(remove: Callable[[], Any]) -> None:
        try:
            remove()
        except ServiceError as error:
            if error.status != HTTPStatus.NOT_FOUND:
                raise
