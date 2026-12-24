"""Replaces the database password and revokes an API key, and proves both took effect."""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import json
import os
import secrets
import string
from typing import Any

from .gate_stack import as_utc
from .procedures import UPDATED, ChangeSetProcedure, check
from .service_api import API_KEYS_PATH, CONNECTIONS_PATH, ServiceError

DATABASE_USER = "honua_app"
PASSWORD_LENGTH = 48
PASSWORD_ALPHABET = string.ascii_letters + string.digits
PROBE_KEY_HOURS = 2
UNAUTHORIZED = 401
# The installer documents errors for "a minute or two" while tasks that still use the old password are replaced.
DOCUMENTED_INTERRUPTION_SECONDS = 120.0


@dataclass
class CredentialRotation(ChangeSetProcedure):
    password_stages: tuple[str, ...] = ()
    probe_key: str = ""
    probe_key_id: str = ""
    refused_request: str = ""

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
            "rotation_interruption_bounded": self._interruption(),
            "stored_password_replaced": check(
                current and released, "tasks started after the new password became current serve requests" if current and released
                else "the new password is not in use"),
            "revoked_key_rejected": check(self._probe_key_is_rejected(), "the revoked key was sent again after recovery"),
        }

    def learned_values(self) -> dict[str, tuple[str, ...]]:
        return {"refused_request": (self.refused_request,) if self.refused_request else ()}

    def logged_requests(self) -> tuple[str, ...]:
        return (self.refused_request,) if self.refused_request else ()

    def _interruption(self) -> dict[str, Any]:
        """Writes may fail only while ECS replaces the old tasks, for at most the time the installer documents."""
        tally, window = self.session.outage_tally, self._rotation_window()
        failures = [moment.utc for moment in (tally.first_failure, tally.last_failure) if moment]
        seconds = tally.interruption_seconds
        problems = []
        if failures and not (window and window[0] <= as_utc(failures[0]) and as_utc(failures[-1]) <= window[1]):
            problems.append("outside the rotation window")
        if seconds > DOCUMENTED_INTERRUPTION_SECONDS:
            problems.append(f"more than the documented {DOCUMENTED_INTERRUPTION_SECONDS:.0f} s")
        detail = ", ".join([f"{tally.failed} of {tally.sent} writes failed, over {seconds:.1f} s", *problems])
        return {**check(tally.sent > 0 and not problems, detail), "measured": {
            "failedWrites": tally.failed, "sentWrites": tally.sent, "interruptionSeconds": round(seconds, 1),
            "failedWritesAt": failures, "rotationWindow": [moment.isoformat() for moment in window or ()]}}

    def _rotation_window(self) -> tuple[dt.datetime, dt.datetime] | None:
        """From the start to the end of the one ECS deployment that brought the new password."""
        rotations = [item for item in self._deployments() if item["taskDefinition"] == self.released_task()]
        if len(rotations) != 1 or not rotations[0].get("finishedAt"):
            return None
        return as_utc(rotations[0]["createdAt"]), as_utc(rotations[0]["finishedAt"])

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
            self.refused_request = error.correlation_id
            return error.status == UNAUTHORIZED
        return False

    def _store_new_password(self) -> tuple[str, ...]:
        """Passed in a file that exists only in memory, so the password reaches no disk, command line or log."""
        password = "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(PASSWORD_LENGTH))
        with open(os.memfd_create("credentials"), "w", encoding="utf-8") as memory:
            json.dump({"username": DATABASE_USER, "password": password}, memory)
            memory.flush()
            stored = self.harness.aws(
                "secretsmanager", "put-secret-value",
                "--secret-id", self.harness.stack.installation.resources["ApplicationDatabaseCredentials"],
                "--secret-string", f"file:///proc/{os.getpid()}/fd/{memory.fileno()}")
        return tuple(stored.get("VersionStages") or [])
