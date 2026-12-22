"""Replaces the database password and revokes an API key, and proves both took effect."""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import json
from pathlib import Path
import secrets
import string
import tempfile
from typing import Any

from .procedures import UPDATED, ChangeSetProcedure, check
from .service_api import API_KEYS_PATH, CONNECTIONS_PATH, ServiceError

DATABASE_USER = "honua_app"
PASSWORD_LENGTH = 48
PASSWORD_ALPHABET = string.ascii_letters + string.digits
PROBE_KEY_HOURS = 2
UNAUTHORIZED = 401


@dataclass
class CredentialRotation(ChangeSetProcedure):
    password_stages: tuple[str, ...] = ()
    probe_key: str = ""
    probe_key_id: str = ""

    def prepare(self) -> None:
        super().prepare()
        expires = self.harness.clock.utc_now() + dt.timedelta(hours=PROBE_KEY_HOURS)
        created = self.harness.api.request("POST", API_KEYS_PATH, json={
            "name": f"gate-{self.context.client_token}-revoked", "permissions": ["admin"],
            "expiresAt": expires.strftime("%Y-%m-%dT%H:%M:%SZ")})
        self.probe_key_id, self.probe_key = str(created["apiKey"]["id"]), str(created["key"])
        self._call_with_probe_key()

    def inject(self) -> None:
        self.session.mark_fault()
        self._revoke_probe_key()
        self.password_stages = self._store_new_password()
        self.changes.execute(self.update)

    def restored(self) -> bool:
        stack = self.harness.stack
        return (self.changes.ended_as(UPDATED) and not stack.health_problems()
                and stack.service()["taskDefinition"] != self.prior_task)

    def checks(self) -> dict[str, dict[str, Any]]:
        released = self.harness.stack.service()["taskDefinition"] == self.released_task()
        current = "AWSCURRENT" in self.password_stages
        return {
            **self.availability(),
            "stored_password_replaced": check(
                current and released, "tasks started after the new password became current serve requests" if current and released
                else "the new password is not in use"),
            "revoked_key_rejected": check(self._probe_key_is_rejected(), "the revoked key was sent again after recovery"),
        }

    def clean_up(self) -> None:
        super().clean_up()
        if self.probe_key_id:
            self._revoke_probe_key()

    def _revoke_probe_key(self) -> None:
        self.harness.api.request("POST", f"{API_KEYS_PATH}/{self.probe_key_id}/revoke")
        self.probe_key_id = ""

    def _call_with_probe_key(self) -> None:
        self.harness.api.with_key(self.probe_key).request("GET", CONNECTIONS_PATH)

    def _probe_key_is_rejected(self) -> bool:
        try:
            self._call_with_probe_key()
        except ServiceError as error:
            return error.status == UNAUTHORIZED
        return False

    def _store_new_password(self) -> tuple[str, ...]:
        """Passed in a private file, so that the password never appears in a command line or a log."""
        password = "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(PASSWORD_LENGTH))
        with tempfile.TemporaryDirectory() as folder:
            secret_file = Path(folder) / "credentials.json"
            secret_file.touch(mode=0o600)
            secret_file.write_text(json.dumps({"username": DATABASE_USER, "password": password}), encoding="utf-8")
            stored = self.harness.aws(
                "secretsmanager", "put-secret-value",
                "--secret-id", self.harness.stack.installation.resources["ApplicationDatabaseCredentials"],
                "--secret-string", f"file://{secret_file}")
        return tuple(stored.get("VersionStages") or [])
