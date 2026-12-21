"""Assert every Python test file under tools/, e2e/, and certification/ is CI-wired."""
from pathlib import Path
import re
import sys

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import self_test_partitions as partitions

ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = ("tools", "e2e", "certification")
EXCLUDED_PREFIXES = ("certification/agent-e2e/corpus/",)
EXCLUDED_FILES = frozenset({
    "certification/agent-e2e/test_corpus.py",
    "certification/ai-arc/HELDOUT.md",
})
EXCLUDED_PATTERNS = (
    re.compile(r"^certification/agent-e2e/pack.*\.json$"),
    re.compile(r"^certification/ai-arc/heldout.*\.sealed$"),
)

# Existing unwired files held as a shrink-only ratchet until wired or retired.
# certification/terminal-journey/test_publication_intent.py runs nested inside
# tools/test_terminal_model_canary.py rather than directly from a workflow step.
UNWIRED_BASELINE = frozenset({
    "certification/console-read-approve/test_run.py",
    "certification/installed-clients/test_mcp_layer_address.py",
    "certification/installed-clients/test_regression_publish.py",
    "certification/operate-joined/test_run.py",
    "certification/terminal-journey/test_admit_local.py",
    "certification/terminal-journey/test_publication_intent.py",
    "certification/terminal-journey/test_sdk_bridge.py",
    "certification/terminal-journey/test_transport_failure.py",
    "e2e/dr-drill/test_contract.py",
    "e2e/test_cloud_tenant_fixture.py",
    "e2e/test_deployment_cell.py",
    "e2e/test_formats.py",
    "e2e/test_gp_batch_native.py",
    "e2e/test_historical_candidate.py",
    "e2e/test_update_rollback.py",
})


def is_excluded(relative_path):
    if relative_path in EXCLUDED_FILES or relative_path.startswith(EXCLUDED_PREFIXES):
        return True
    return any(pattern.match(relative_path) for pattern in EXCLUDED_PATTERNS)


def _discover_in_dir(root, top):
    paths = (path.relative_to(root).as_posix() for path in sorted((root / top).rglob("test_*.py")))
    return [relative for relative in paths if not is_excluded(relative)]


def discover_test_files(root):
    found = []
    for top in SCAN_ROOTS:
        found.extend(_discover_in_dir(root, top))
    return found


def covered_by_self_tests(relative_path):
    for entry in partitions.SELF_TEST_PATHS:
        if entry.endswith("/") and relative_path.startswith(entry):
            return True
        if relative_path == entry:
            return True
    return False


def _steps_in_yaml(document):
    if not isinstance(document, dict):
        return
    jobs = document.get("jobs") or {}
    for job in jobs.values():
        if isinstance(job, dict):
            yield from (step for step in job.get("steps") or [] if isinstance(step, dict))
    runs = document.get("runs")
    if isinstance(runs, dict):
        yield from (step for step in runs.get("steps") or [] if isinstance(step, dict))


def _yaml_steps(path):
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return list(_steps_in_yaml(doc))


def _local_action_dir(step):
    uses = str(step.get("uses", ""))
    if not uses.startswith("./.github/actions/"):
        return None
    return uses.split("@", 1)[0].removeprefix("./")


def _load_active_steps(root):
    workflow_steps = []
    for path in sorted((root / ".github/workflows").glob("*.yml")):
        workflow_steps.extend(_yaml_steps(path))
    used_actions = {action for step in workflow_steps if (action := _local_action_dir(step))}
    for action_dir in sorted(used_actions):
        action_file = root / action_dir / "action.yml"
        if action_file.is_file():
            workflow_steps.extend(_yaml_steps(action_file))
    return workflow_steps


def _pytest_command_targets(command, working_dir):
    targets = set()
    for raw in command.split():
        token = raw.strip("\"'")
        if token.startswith("-"):
            continue
        full = f"{working_dir}/{token}" if working_dir and not token.startswith(working_dir) else token
        targets.add(full.rstrip("/"))
    return targets


def _pytest_targets(run_text, working_dir):
    targets = set()
    for match in re.finditer(r"pytest\s+([^\n;|&#]+)", run_text):
        targets.update(_pytest_command_targets(match.group(1), working_dir))
    return targets


def _unittest_targets(run_text, working_dir):
    targets = set()
    for match in re.finditer(r"unittest\s+discover\s+([^\n;|&#]+)", run_text):
        dir_match = re.search(r"-s\s+(\S+)", match.group(1))
        if not dir_match:
            continue
        raw = dir_match.group(1).strip("\"'").rstrip("/")
        targets.add(f"{working_dir}/{raw}" if working_dir and not raw.startswith(working_dir) else raw)
    return targets


def _extract_harness_scripts(root, steps):
    harness = root / "e2e/harness/run_all.sh"
    if not harness.is_file():
        return []
    if not any("e2e/harness/run_all.sh" in str(step.get("run", "")) for step in steps):
        return []
    return [("e2e/harness", harness.read_text(encoding="utf-8"))]


def collect_workflow_coverage(root):
    steps = _load_active_steps(root)
    direct = []
    dirs = set()
    for step in steps:
        run_text = str(step.get("run", ""))
        wd = str(step.get("working-directory", "")).rstrip("/")
        direct.append((wd, run_text))
        dirs.update(_pytest_targets(run_text, wd))
        dirs.update(_unittest_targets(run_text, wd))
    harness_texts = _extract_harness_scripts(root, steps)
    return direct, dirs, harness_texts


def is_workflow_covered(relative_path, coverage):
    direct, dirs, harness_texts = coverage
    name = Path(relative_path).name
    if any(relative_path == target or relative_path.startswith(target + "/") for target in dirs if target):
        return True
    for wd, run_text in direct:
        if relative_path in run_text or (wd and f"{wd}/{name}" == relative_path and name in run_text):
            return True
    for harness_dir, text in harness_texts:
        if relative_path.startswith(harness_dir + "/") and name in text:
            return True
    return False


def test_all_python_test_files_are_wired_or_baselined():
    files = discover_test_files(ROOT)
    assert files, "expected to discover test_*.py files"
    coverage = collect_workflow_coverage(ROOT)
    unwired = {path for path in files if not covered_by_self_tests(path) and not is_workflow_covered(path, coverage)}
    added = sorted(unwired - UNWIRED_BASELINE)
    stale = sorted(UNWIRED_BASELINE - unwired)
    assert not added, f"new unwired test files not in SELF_TEST_PATHS or workflows: {added}"
    assert not stale, f"remove newly wired or deleted entries from UNWIRED_BASELINE: {stale}"


def test_excluded_paths_are_never_discovered(tmp_path):
    for rel in (
        "certification/agent-e2e/corpus/test_hidden.py",
        "certification/agent-e2e/test_corpus.py",
        "tools/test_real.py",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    assert discover_test_files(tmp_path) == ["tools/test_real.py"]
