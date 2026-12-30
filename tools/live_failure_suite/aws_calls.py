"""AWS calls of one run: paging, and a record of every call that changes something or that AWS refused."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Callable, TypeVar

from aws_refusals import REFUSAL_CODES, Refusal
from launch_stack_aws import AwsCommandError

from .waiting import Clock

READ_OPERATION_PREFIXES = ("describe-", "filter-", "get-", "list-")
MAX_PAGES = 50
REFUSAL_FILE = "refused-call.json"
# The install brings its own key and resource policies, so a refusal by one of them is not the suite's fault.
POLICIES_OF_AN_INSTALL = ("resource-based policy", "VPC endpoint policy")
INSTALLER_UPDATE_SCRIPT = "the installer's update script"

AwsCall = Callable[..., dict[str, Any]]
Result = TypeVar("Result")


def is_refusal(error: Exception) -> bool:
    return isinstance(error, AwsCommandError) and error.error_code in REFUSAL_CODES


@dataclass(frozen=True)
class RefusedCall:
    called: str
    code: str
    at: str
    # What the suite says of the refusal, and what the error itself says.
    refusal: str
    error: str

    @property
    def is_own(self) -> bool:
        """Whether the suite made the call itself and its own role was refused, by nothing the product brought."""
        return self.called != INSTALLER_UPDATE_SCRIPT and not any(
            policy in self.error for policy in POLICIES_OF_AN_INSTALL)

    @property
    def record(self) -> dict[str, str]:
        """All of it, for another step of the run to read back."""
        return asdict(self)

    def to_dict(self) -> dict[str, str]:
        return {"called": self.called, "code": self.code, "at": self.at, "refusal": self.refusal,
                "isOwn": self.is_own}


@dataclass
class RecordedAws:
    """Passes calls on and remembers when each change was made, so operator actions are counted, not assumed."""

    aws: AwsCall
    clock: Clock
    changes: list[tuple[float, str]] = field(default_factory=list)
    refusals: list[tuple[str, Refusal]] = field(default_factory=list)
    # Every refusal of the run, also after someone has answered for it.
    refused_calls: list[RefusedCall] = field(default_factory=list)

    def __call__(self, *command: str) -> dict[str, Any]:
        service, operation, *_ = command
        if not operation.startswith(READ_OPERATION_PREFIXES):
            self.changes.append((self.clock.monotonic(), f"{service}:{operation}"))
        return self.noting_refusal(f"{service} {operation}", lambda: self.aws(*command))

    def noting_refusal(self, called: str, call: Callable[[], Result]) -> Result:
        """Remember a refusal by the call it answered, because a caller may go on without the answer."""
        try:
            return call()
        except AwsCommandError as error:
            if is_refusal(error):
                refusal = error.refusal or Refusal(called)
                self.refusals.append((called, refusal))
                said = f"{type(error).__name__}: {error}"
                self.refused_calls.append(
                    RefusedCall(called, error.error_code, self.clock.moment().utc, str(refusal), said))
            raise

    def refusal_behind(self, error: Exception) -> RefusedCall | None:
        """The refused call that this very error came from; an error that only followed one has another cause."""
        said = f"{type(error).__name__}: {error}"
        return next((call for call in self.refused_calls if call.error == said), None)

    def take_refusals(self) -> list[tuple[str, Refusal]]:
        """The refusals nobody has answered for yet."""
        taken, self.refusals = self.refusals, []
        return taken

    def changes_between(self, started: float, ended: float) -> list[str]:
        return [name for at, name in self.changes if started < at <= ended]


def all_pages(aws: AwsCall, command: tuple[str, ...], key: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    token: tuple[str, ...] = ()
    for _ in range(MAX_PAGES):
        page = aws(*command, *token)
        items += page.get(key) or []
        next_token = page.get("nextToken") or page.get("NextToken")
        if not next_token:
            return items
        token = ("--next-token", str(next_token))
    raise RuntimeError(f"{command[0]} {command[1]} did not end after {MAX_PAGES} pages")
