"""Private filesystem view for one trial, and the checks that prove it."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import re
import subprocess

TRIAL_MOUNT = Path('/srv/trial')
CLI_MOUNT = Path('/srv/cli')
WORKSPACE = TRIAL_MOUNT / 'work'
MASKED_DIRECTORIES = ('/home', '/root', '/mnt', '/media', '/opt', '/run', '/tmp', '/var/tmp', '/dev/shm', '/dev/mqueue')
INSTRUCTION_FILES = ('CLAUDE.md', 'CLAUDE.local.md', 'AGENTS.md', 'AGENTS.override.md')
HOST_AGENT_HOMES = ('.claude', '.codex', '.agents')
HOST_SKILL_HOMES = ('.claude/skills', '.codex/skills', '.agents/skills')
PROBE_COMPLETE = 'probe-complete'
_VARIABLE = re.compile(r'[A-Z][A-Z0-9_]*')
# Which model, login, configuration or code a CLI and its shells use is the harness's to decide.
_RESERVED_VARIABLE = re.compile(r'(ANTHROPIC|CLAUDE|OPENAI|CODEX|LD|BASH|NODE|XDG)_\w*|ENV|SHELLOPTS|HTTPS?_PROXY|ALL_PROXY')
PROBE_TIMEOUT_SECONDS = 60

_NAMESPACE = ('unshare', '--user', '--map-root-user', '--mount', '--pid', '--fork', '--kill-child', '--mount-proc')
_ENTER = '''set -eu
trial=$1; cli=$2; shift 2
resolver=$(readlink -f /etc/resolv.conf); nameservers=$(cat /etc/resolv.conf)
mount -t tmpfs tmpfs /srv
mkdir /srv/trial /srv/cli
mount --bind "$trial" /srv/trial
mount --bind "$cli" /srv/cli
mount -o remount,bind,ro /srv/cli
for directory in ''' + ' '.join(MASKED_DIRECTORIES) + '''; do
  if [ -d "$directory" ]; then mount -t tmpfs tmpfs "$directory"; fi
done
if [ ! -e "$resolver" ]; then mkdir -p "$(dirname "$resolver")"; printf '%s\\n' "$nameservers" > "$resolver"; fi
mount -o remount,bind,ro /
cd /srv/trial/work
exec setpriv --bounding-set=-all --inh-caps=-all --ambient-caps=-all --no-new-privs -- "$@"
'''
_PROBE = '''while read -r _ mounted _; do
  case "$mounted" in
    /srv|/srv/trial|/proc*|/home*|/root*|/mnt*|/media*|/opt*|/run*|/tmp*|/var/tmp*|/dev/shm|/dev/mqueue) ;;
    *) if [ -w "$mounted" ]; then echo "writable: $mounted"; fi ;;
  esac
done < /proc/mounts
for path in "$@"; do if [ -e "$path" ]; then echo "$path"; fi; done
find / \\( -path /proc -o -path /sys \\) -prune -o \\( -name CLAUDE.md -o -name CLAUDE.local.md \\
  -o -name AGENTS.md -o -name AGENTS.override.md \\) -print 2>/dev/null
echo probe-complete
'''


class IsolationError(RuntimeError):
    """The arm could see something it must not see, or isolation could not be shown."""


@dataclass(frozen=True)
class Sandbox:
    """`trial` holds `home/` and `work/`; `cli_root` is the read-only CLI installation."""
    trial: Path
    cli_root: Path

    def command(self, argv: list[str]) -> list[str]:
        return [*_NAMESPACE, 'sh', '-c', _ENTER, 'enter', str(self.trial), str(self.cli_root), *argv]

    def environment(self, host_view: dict[str, str]) -> dict[str, str]:
        return {name: value.replace(str(self.trial), str(TRIAL_MOUNT)) for name, value in host_view.items()}


@dataclass(frozen=True)
class SessionInventory:
    """What the CLI itself reports it loaded."""
    skills: tuple[str, ...]
    mcp_servers: tuple[str, ...]


@dataclass(frozen=True)
class ExpectedSession:
    treatment: str
    treatment_present: bool
    host_skills: frozenset[str]
    mcp_servers: frozenset[str] = frozenset()


def _is_private_path(entry: str) -> bool:
    path = PurePosixPath(entry)
    return path.is_relative_to(WORKSPACE) and '..' not in path.parts


def require_private_environment(added: Mapping[str, str], session: Mapping[str, str]) -> None:
    """Refuse variables that would replace what the session was given or let it run programs from outside the trial."""
    for name, value in added.items():
        if not _VARIABLE.fullmatch(name) or _RESERVED_VARIABLE.fullmatch(name):
            raise IsolationError(f'a world may not set {name}')
        if name != 'PATH' and name in session:
            raise IsolationError(f'a world may not replace {name}')
    if 'PATH' in added:
        given = session['PATH'].split(':')
        foreign = [entry for entry in added['PATH'].split(':') if entry not in given and not _is_private_path(entry)]
        if foreign:
            raise IsolationError(f'PATH leaves the trial: {", ".join(map(repr, foreign))}')


def host_skill_names(home: Path) -> frozenset[str]:
    return frozenset(entry.name for relative in HOST_SKILL_HOMES if (home / relative).is_dir()
                     for entry in (home / relative).iterdir() if not entry.name.startswith('.'))


def require_maskable(paths: tuple[Path, ...]) -> None:
    """Refuse a layout the sandbox cannot hide, before any trial runs."""
    exposed = [str(path) for path in paths
               if not any(path.resolve().is_relative_to(root) for root in MASKED_DIRECTORIES)]
    if exposed:
        raise IsolationError(f'move these under one of {", ".join(MASKED_DIRECTORIES)}, which trials cannot see: '
                             f'{", ".join(exposed)}')


def visible_leaks(probe_output: str) -> list[str]:
    lines = probe_output.splitlines()
    if not lines or lines[-1] != PROBE_COMPLETE:
        raise IsolationError('the isolation probe did not finish')
    return sorted(set(lines[:-1]))


def probe(sandbox: Sandbox, hidden: list[Path]) -> None:
    """Fail unless the host is read-only and every path in `hidden` and every agent instruction file is absent."""
    completed = subprocess.run(sandbox.command(['sh', '-c', _PROBE, 'probe', *map(str, hidden)]),
                               capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
    if completed.returncode:
        raise IsolationError(f'the isolation probe failed: {completed.stderr.strip()[-300:]}')
    if leaks := visible_leaks(completed.stdout):
        raise IsolationError(f'visible inside the sandbox: {", ".join(leaks)}')


def require_expected_session(inventory: SessionInventory, expected: ExpectedSession) -> None:
    problems = []
    if (expected.treatment in inventory.skills) != expected.treatment_present:
        state = 'missing from the with-skill arm' if expected.treatment_present else 'loaded in the without-skill arm'
        problems.append(f'skill {expected.treatment} is {state}')
    host_skills = (expected.host_skills - {expected.treatment}) & set(inventory.skills)
    if host_skills:
        problems.append(f'host skills loaded: {", ".join(sorted(host_skills))}')
    connected = set(inventory.mcp_servers)
    if unplanned := connected - expected.mcp_servers:
        problems.append(f'unplanned MCP servers: {", ".join(sorted(unplanned))}')
    if missing := expected.mcp_servers - connected:
        problems.append(f'MCP servers not connected: {", ".join(sorted(missing))}')
    if problems:
        raise IsolationError('; '.join(problems))
