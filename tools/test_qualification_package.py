"""Qualification installer package contract: manifest, lock, fetch, receipts and gate workflows."""
from __future__ import annotations

import copy
import hashlib
import io
import json
from pathlib import Path
import zipfile

import pytest
import yaml

import generate_platform_lock as generator
import installer_package as pkg
import release_promise_v2 as promise
import round_receipts as rounds
import run_runs_itself_qualification as ri_driver
import runs_itself_install as ri_install
import validate_platform as vp
import validate_platform_lock as lock_validator
from test_installer_package import (
    CONSOLE_HEX, SERVER_DIGEST, SERVER_IMAGE, FakeHost, published_template, server_pins,
)
from test_platform import _real_files
from test_platform_lock import DIGEST, INSTALLER_PACKAGE, REVISION, evidence_manifest, valid_lock
from test_release_promise_v2 import LOCK, built_row, receipt
from test_run_runs_itself_qualification import FakeRunsItselfAws, FakeTap, _config as _ri_config, _deps as _ri_deps, _fake_gate_runner
from test_runs_itself_install import FakeAws as FakeInstallAws, _config as _install_config

ROOT = Path(__file__).resolve().parents[1]
CUSTOMER_URL = "https://packages.example.test/candidate/customer/"
QUAL_URL = "https://packages.example.test/candidate/customer-qualification/"
CUSTOMER_TEMPLATE = published_template()
STALE_IMAGE = "ghcr.io/honua-io/honua-server@sha256:" + "8" * 64


def _qualification_template(image: str = SERVER_IMAGE) -> bytes:
    role = {"Type": "AWS::IAM::Role", "Properties": {"PermissionsBoundary": "b"}}
    return json.dumps({"Mappings": {"Published": {"Server": {"Image": image}}}, "Resources": {"Role": role}}).encode()


QUAL_TEMPLATE = _qualification_template()
QUAL_DIGEST = "sha256:" + "c" * 64


def _manifest_bytes(template: bytes, console_hex: str = CONSOLE_HEX) -> bytes:
    digests = {"console.zip": console_hex, "deploy.yaml": hashlib.sha256(template).hexdigest()}
    return json.dumps({"version": "2026.1-rc.3", "sha256": digests}, indent=2).encode() + b"\n"


def _dual_manifest(qual_overrides: dict | None = None, qual_template: bytes = QUAL_TEMPLATE) -> tuple[dict, FakeHost]:
    cust_manifest = _manifest_bytes(CUSTOMER_TEMPLATE)
    qual_manifest = _manifest_bytes(qual_template)
    customer = {"url": CUSTOMER_URL, "manifestSha256": pkg.sha256_digest(cust_manifest),
                "templateSha256": pkg.sha256_digest(CUSTOMER_TEMPLATE)}
    qual = {"url": QUAL_URL, "manifestSha256": pkg.sha256_digest(qual_manifest),
            "templateSha256": pkg.sha256_digest(qual_template), **(qual_overrides or {})}
    host = FakeHost({
        CUSTOMER_URL + "manifest.json": cust_manifest, CUSTOMER_URL + "deploy.yaml": CUSTOMER_TEMPLATE,
        QUAL_URL + "manifest.json": qual_manifest, QUAL_URL + "deploy.yaml": qual_template,
    })
    return {**server_pins(), "installer": {"sha": REVISION, "package": customer, "qualificationPackage": qual}}, host


def test_committed_manifest_declares_pending_qualification_package():
    manifest, matrix = _real_files()
    assert manifest["installer"]["qualificationPackage"] == {
        "url": "pending", "manifestSha256": "pending", "templateSha256": "pending",
    }
    assert not any("qualificationPackage" in error for error in vp.validate(manifest, matrix, None).errors)


@pytest.mark.parametrize(("field", "value", "expected"), [
    ("url", "http://example.test/qual/", "installer.qualificationPackage.url"),
    ("templateSha256", "sha256:short", "installer.qualificationPackage.templateSha256"),
    ("url", CUSTOMER_URL, "must differ from installer.package.url"),
    ("templateSha256", DIGEST, "must differ from installer.package.templateSha256"),
])
def test_validate_platform_refuses_bad_or_colliding_qualification_package(field, value, expected):
    manifest, matrix = _real_files()
    manifest["installer"]["package"] = {"url": CUSTOMER_URL, "manifestSha256": DIGEST, "templateSha256": DIGEST}
    manifest["installer"]["qualificationPackage"] = {
        "url": QUAL_URL, "manifestSha256": QUAL_DIGEST, "templateSha256": QUAL_DIGEST, field: value,
    }
    assert any(expected in error for error in vp.validate(manifest, matrix, None).errors)


def test_lock_generator_and_validator_record_distinct_qualification_package(tmp_path):
    qual_pkg = {"url": QUAL_URL, "manifestSha256": QUAL_DIGEST, "templateSha256": QUAL_DIGEST}
    manifest = {**evidence_manifest(), "installer": {
        "sha": REVISION, "package": INSTALLER_PACKAGE, "qualificationPackage": qual_pkg,
    }}
    manifest_path, matrix_path = tmp_path / "manifest.yaml", tmp_path / "matrix.yaml"
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    matrix_path.write_text(yaml.safe_dump({"contracts": {"sdk": {"version": "1"}}}), encoding="utf-8")
    draft = generator.generate(manifest_path, matrix_path)
    assert not any("installer" in item for item in draft.unresolved)
    assert draft.lock["installer"]["qualificationPackage"] == qual_pkg

    lock = copy.deepcopy(valid_lock())
    lock["installer"]["qualificationPackage"] = qual_pkg
    assert lock_validator.validate(lock).ok
    lock["installer"]["qualificationPackage"] = {**qual_pkg, "templateSha256": INSTALLER_PACKAGE["templateSha256"]}
    assert any("must differ from installer.package.templateSha256" in e for e in lock_validator.validate(lock).errors)


def test_lock_generator_refuses_colliding_qualification_template(tmp_path):
    manifest = {**evidence_manifest(), "installer": {
        "sha": REVISION, "package": INSTALLER_PACKAGE,
        "qualificationPackage": {**INSTALLER_PACKAGE, "url": QUAL_URL},
    }}
    manifest_path, matrix_path = tmp_path / "manifest.yaml", tmp_path / "matrix.yaml"
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    matrix_path.write_text(yaml.safe_dump({"contracts": {"sdk": {"version": "1"}}}), encoding="utf-8")
    draft = generator.generate(manifest_path, matrix_path)
    assert any("qualificationPackage.templateSha256" in item for item in draft.unresolved)


def test_installer_package_fetches_and_verifies_qualification_package(tmp_path, monkeypatch):
    doc, host = _dual_manifest()
    manifest_path = tmp_path / "platform-manifest.yaml"
    manifest_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    assert pkg.main(["--manifest", str(manifest_path), "--kind", "qualification",
                     "--out", str(tmp_path / "qual")], fetch=host) == 0
    assert (tmp_path / "qual" / "deploy.yaml").read_bytes() == QUAL_TEMPLATE
    assert output.read_text() == f"template_url={QUAL_URL}deploy.yaml\n"
    assert host.requested == [QUAL_URL + "manifest.json", QUAL_URL + "deploy.yaml"]


@pytest.mark.parametrize("overrides", [
    {"templateSha256": "pending"},
    {"templateSha256": pkg.sha256_digest(CUSTOMER_TEMPLATE)},
    {"url": CUSTOMER_URL},
    {"url": "https://packages.example.test/another-run/customer-qualification/"},
])
def test_installer_package_refuses_pending_or_colliding_qualification_before_network(tmp_path, overrides):
    doc, host = _dual_manifest(overrides)
    manifest_path = tmp_path / "platform-manifest.yaml"
    manifest_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    assert pkg.main(["--manifest", str(manifest_path), "--kind", "qualification",
                     "--out", str(tmp_path / "qual")], fetch=host) == 1
    assert host.requested == []


def test_release_promise_v2_fails_closed_when_qualification_hash_is_pending_missing_or_colliding():
    for mutator in (
        lambda d: d["installer"]["qualificationPackage"].__setitem__("templateSha256", "pending"),
        lambda d: d["installer"].pop("qualificationPackage"),
        lambda d: d["installer"]["qualificationPackage"].__setitem__(
            "templateSha256", d["installer"]["package"]["templateSha256"]
        ),
    ):
        lock = copy.deepcopy(LOCK)
        mutator(lock)
        candidate = promise.Candidate.from_lock(json.dumps(lock).encode())
        for row_id in ("install", "runs-itself"):
            problem = promise.receipt_problem(receipt(row_id, candidateId=candidate.id), built_row(row_id), candidate)
            assert problem == "the lock binds no qualificationTemplateSha256"


def test_a_qualification_package_pinning_another_server_is_refused(tmp_path, capsys):
    doc, host = _dual_manifest(qual_template=_qualification_template(STALE_IMAGE))
    manifest_path = tmp_path / "platform-manifest.yaml"
    manifest_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    assert pkg.main(["--manifest", str(manifest_path), "--kind", "qualification",
                     "--out", str(tmp_path / "qual")], fetch=host) == 1
    assert "installer.qualificationPackage" in capsys.readouterr().err


def _console_zip_bytes() -> tuple[bytes, dict[str, bytes]]:
    files = {"index.html": b'<!doctype html><base href="/console/">', "config.json": b'{"apiBaseUrl":"/"}\n'}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buf.getvalue(), files


def _package_directory(path: Path, template: bytes, console_zip: bytes | None = None) -> Path:
    path.mkdir()
    (path / "deploy.yaml").write_bytes(template)
    console_hex = hashlib.sha256(console_zip).hexdigest() if console_zip is not None else CONSOLE_HEX
    if console_zip is not None:
        (path / "console.zip").write_bytes(console_zip)
    (path / "manifest.json").write_bytes(_manifest_bytes(template, console_hex))
    return path


@pytest.mark.parametrize(("templates", "refused"), [
    ((published_template(STALE_IMAGE), QUAL_TEMPLATE), "installer.package"),
    ((CUSTOMER_TEMPLATE, _qualification_template(STALE_IMAGE)), "installer.qualificationPackage"),
    ((published_template(""), QUAL_TEMPLATE), "installer.package"),
])
def test_an_install_receipt_is_refused_when_a_package_pins_another_server(tmp_path, templates, refused):
    customer, qualification = templates
    source = rounds.InstalledFrom(_package_directory(tmp_path / "customer", customer), REVISION,
                                  _package_directory(tmp_path / "qual", qualification))
    with pytest.raises(pkg.PackageError, match=f"{refused} .*Server.Image"):
        rounds.observed_identities({"imageDigest": SERVER_DIGEST}, {"TemplateBody": json.loads(qualification)}, source)


def test_observed_identities_record_both_distinct_templates_and_matching_console(tmp_path):
    console_zip, files = _console_zip_bytes()
    console_hex = hashlib.sha256(console_zip).hexdigest()
    origin = "https://d111.cloudfront.example"

    def served_console(url: str, **options) -> dict:
        assert options.get("follow_redirects") is False and options.get("headers") and "User-Agent" in options["headers"]
        rel = url.removeprefix(origin + "/console/") or "index.html"
        assert options.get("max_bytes") == len(files[rel])
        return {"url": url, "status": 200, "redirected": False, "headers": [], "body": files[rel]}

    customer_dir = _package_directory(tmp_path / "customer", CUSTOMER_TEMPLATE, console_zip)
    qual_dir = _package_directory(tmp_path / "qual", QUAL_TEMPLATE, console_zip)
    install = {"imageDigest": SERVER_DIGEST, "stackUrl": origin}
    deployed = {"TemplateBody": json.loads(QUAL_TEMPLATE)}
    source = rounds.InstalledFrom(customer_dir, REVISION, qual_dir, https_request=served_console)
    observed = rounds.observed_identities(install, deployed, source)
    assert observed == {
        "serverDigest": SERVER_DIGEST,
        "installerSha": REVISION,
        "templateSha256": pkg.sha256_digest(CUSTOMER_TEMPLATE),
        "qualificationTemplateSha256": pkg.sha256_digest(QUAL_TEMPLATE),
        "consoleBundleSha256": "sha256:" + console_hex,
    }
    (qual_dir / "manifest.json").write_bytes(_manifest_bytes(QUAL_TEMPLATE, "9" * 64))
    with pytest.raises(ValueError, match="console.zip differs"):
        rounds.observed_identities(install, deployed, source)


def test_runs_itself_install_skips_publish_when_using_verified_qualification_template_url(tmp_path):
    aws = FakeInstallAws()
    published = []
    config = _install_config(tmp_path, qualification_template_url=QUAL_URL + "deploy.yaml")
    ri_install.install(config, aws, publish=published.append)
    assert published == []
    install_call = next(c for c in aws.calls if c[1] == "create-stack")
    assert install_call[install_call.index("--template-url") + 1] == QUAL_URL + "deploy.yaml"
    with pytest.raises(ri_install.ObservationError, match="template_url"):
        ri_install.validate_config(_install_config(tmp_path, qualification_template_url="http://bad/deploy.yaml"))


def test_runs_itself_qualification_verifies_stacks_against_qualification_package(tmp_path):
    qual_dir = tmp_path / "qual"
    qual_dir.mkdir()
    aws, tap = FakeRunsItselfAws(), FakeTap()
    deployed_body = aws._handle_cloudformation("get-template", ("--stack-name", "honua-gate-1"))["TemplateBody"]
    package_bytes = json.dumps(deployed_body, indent=2).encode() + b"\n"
    (qual_dir / "deploy.yaml").write_bytes(package_bytes)
    runner, _ = _fake_gate_runner(tap=tap)
    config = _ri_config(tmp_path, qualification_package=qual_dir)
    proof = ri_driver.run_qualification(config, _ri_deps(aws, runner, tap))
    expected_sha = pkg.sha256_digest(package_bytes)
    assert proof["rows"]["operates-2"]["status"] == "PASS" and proof["qualificationTemplateSha256"] == expected_sha
    assert "templateSha256" not in proof
    assert rounds.runs_itself_observed(proof)["qualificationTemplateSha256"] == expected_sha

    mismatch = tmp_path / "mismatch"
    mismatch.mkdir()
    (qual_dir / "deploy.yaml").write_bytes(b'{"Resources": {"Other": {"Type": "AWS::S3::Bucket"}}}\n')
    with pytest.raises(ri_driver.ObservationError, match="not created from the candidate installer package"):
        ri_driver.run_qualification(_ri_config(mismatch, qualification_package=qual_dir),
                                    _ri_deps(aws, runner, tap))


@pytest.mark.parametrize(("customer", "qual", "expected"), [
    (None, {"url": QUAL_URL}, []),
    ({"url": "", "templateSha256": "pending"}, {"url": "", "templateSha256": "pending"}, []),
    ({"url": CUSTOMER_URL, "templateSha256": DIGEST}, {"url": QUAL_URL, "templateSha256": QUAL_DIGEST}, []),
    ({"url": CUSTOMER_URL, "templateSha256": DIGEST}, {"url": CUSTOMER_URL, "templateSha256": QUAL_DIGEST}, ["url"]),
    ({"url": CUSTOMER_URL, "templateSha256": DIGEST}, {"url": CUSTOMER_URL, "templateSha256": DIGEST},
     ["url", "templateSha256"]),
])
def test_package_collisions_handles_unbound_and_colliding_fields_consistently(customer, qual, expected):
    assert pkg.package_collisions(customer, qual) == expected


def test_gate_workflows_wire_qualification_package_verification():
    launch = yaml.safe_load((ROOT / ".github/workflows/produce-launch-stack-proof.yml").read_text(encoding="utf-8"))
    launch_steps = {step.get("id"): step for step in launch["jobs"]["produce"]["steps"] if step.get("id")}
    assert "--kind customer" in launch_steps["package"]["run"]
    assert "--kind qualification" in launch_steps["package"]["run"]
    assert '--qualification-package "$RUNNER_TEMP/qualification-package"' in launch_steps["kept"]["run"]

    ri = yaml.safe_load((ROOT / ".github/workflows/produce-runs-itself-proof.yml").read_text(encoding="utf-8"))
    ri_steps = {step.get("id"): step for step in ri["jobs"]["produce"]["steps"] if step.get("id")}
    ids = [step.get("id") for step in ri["jobs"]["produce"]["steps"] if step.get("id")]
    assert ids.index("preflight") < ids.index("package") < ids.index("install")
    assert "--kind qualification" in ri_steps["package"]["run"]
    assert '--template-url "$HONUA_GATE_TEMPLATE_URL"' in ri_steps["install"]["run"]
    for step_id in ("rows_first", "rows_second"):
        assert '--qualification-package "$RUNNER_TEMP/qualification-package"' in ri_steps[step_id]["run"]
