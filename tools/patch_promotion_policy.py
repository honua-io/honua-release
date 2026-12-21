"""Owner-approved patch policy; authenticated inputs are retained by the existing fetcher."""
from __future__ import annotations

import re


def profile(record, selected, evidence_dir):
    from check_promotion_readiness import ReadinessError, _digest, _load, _time
    from fetch_promotion_evidence import _identity, MINTING_WORKFLOWS, MINTING_EVENTS, FetchError
    name = selected.get("profile", "ga")
    if name not in ("ga", "patch") or record.get("profile", "ga") != name:
        raise ReadinessError("promotion profile must match the signed selected lock")
    if name == "ga":
        if "baseline" in record or "changedComponents" in selected or "baselineLockDigest" in selected:
            raise ReadinessError("patch declarations require the signed patch profile")
        return {"name": name, "hours": 48, "canaries": 7}
    label = record.get("platformLabel")
    if (not isinstance(label, str) or re.fullmatch(r"[0-9]+\.[0-9]+\.[1-9][0-9]*-rc\.[1-9][0-9]*", label) is None
            or selected.get("platform", {}).get("id") != "honua-" + label):
        raise ReadinessError("patch profile requires a matching signed nonzero patch RC label")
    baseline = record.get("baseline")
    if not isinstance(baseline, dict):
        raise ReadinessError("patch requires an authenticated baseline")
    from check_promotion_readiness import _run_id
    run = _run_id(baseline.get("runId"), "baseline runId")
    root = evidence_dir / "baselines" / run
    previous = _load(root / "platform-lock.json", "patch baseline lock")
    metadata = _load(root / "run.json", "patch baseline metadata")
    try:
        _identity(metadata, "honua-io/honua-release", "trunk", run, MINTING_WORKFLOWS, MINTING_EVENTS)
    except FetchError as exc:
        raise ReadinessError("patch baseline producer identity refused") from exc
    train = _load(evidence_dir / "trains" / str(record.get("rcTrainRunId")) / "run.json", "selected train metadata")
    if _time(metadata.get("updated_at"), "baseline completedAt") >= _time(train.get("updated_at"), "selected train completedAt"):
        raise ReadinessError("patch baseline must precede the selected minting train")
    publication = _load(root / "publication.json", "published baseline release")
    tag = baseline.get("releaseTag")
    published = re.fullmatch(r"honua-([0-9]+)\.([0-9]+)\.([0-9]+)", tag or "")
    patch = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([1-9][0-9]*)-rc\.[1-9][0-9]*", label)
    baseline_platform = previous.get("platform", {}).get("id", "")
    baseline_version = re.fullmatch(r"honua-([0-9]+)\.([0-9]+)(?:\.([0-9]+))?(?:-rc\.[1-9][0-9]*)?", baseline_platform)
    if (not published or not patch or not baseline_version
            or published.group(1, 2) != patch.group(1, 2)
            or int(published[3]) >= int(patch[3])
            or baseline_version.group(1, 2) != published.group(1, 2)
            or int(baseline_version[3] or 0) != int(published[3])
            or publication.get("tag_name") != tag or publication.get("draft") is not False
            or publication.get("prerelease") is not False
            or type(publication.get("id")) is not int or publication["id"] <= 0
            or publication.get("html_url") != "https://github.com/honua-io/honua-release/releases/tag/" + tag
            or _time(publication.get("published_at"), "baseline publishedAt") > _time(train.get("updated_at"), "selected train completedAt")):
        raise ReadinessError("patch baseline must be an actual published same-series lower patch release")
    digest = _digest(root / "platform-lock.json")
    if _digest(root / "published-platform-lock.json") != digest:
        raise ReadinessError("published baseline lock differs from the certified baseline bytes")
    if digest != baseline.get("lockDigest") or digest != selected.get("baselineLockDigest"):
        raise ReadinessError("patch baseline digest does not match authenticated retained bytes")
    before, after = previous.get("components"), selected.get("components")
    changed = selected.get("changedComponents")
    if (not isinstance(before, dict) or not before or not isinstance(after, dict) or not after
            or not isinstance(changed, list) or not changed or any(not isinstance(c, str) for c in changed)
            or len(changed) != len(set(changed))):
        raise ReadinessError("patch requires exact nonempty changedComponents")
    actual = {c for c in set(before) | set(after) if before.get(c) != after.get(c)}
    if set(changed) != actual:
        raise ReadinessError("changedComponents does not match the complete baseline component diff")
    return {"name": name, "hours": 12, "canaries": 2}
