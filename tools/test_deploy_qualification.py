"""Qualification policy tests; receipt references here are synthetic, never execution evidence."""
import copy

import pytest

import validate_platform as vp


@pytest.fixture
def candidate():
    manifest = vp._load_yaml(vp.MANIFEST_PATH)
    matrix = vp._load_yaml(vp.MATRIX_PATH)
    server = manifest["components"]["honua-server"]
    server.setdefault("awsLambdaImage", "ghcr.io/honua-io/honua-server:nightly-lambda-aot-synthetic-amd64")
    server.setdefault("awsLambdaDigest", "sha256:" + "d" * 64)
    server.setdefault("awsLambdaEcrDigest", vp.PENDING_ECR_MIRROR)
    row = matrix["deploy"]["honua-server"]["awsLambda"]["architectures"]["x86_64"]
    # Founder decision 2026-10-25 makes Lambda Preview. These policy tests re-scope it to GA, which
    # must restore the complete GA bill exactly as it applied before the decision.
    row.update(status="ga-target", releaseScope="ga-target")
    return manifest, matrix, row


def test_live_lambda_is_preview_and_never_required_for_candidate_admission():
    manifest = vp._load_yaml(vp.MANIFEST_PATH)
    matrix = vp._load_yaml(vp.MATRIX_PATH)
    row = matrix["deploy"]["honua-server"]["awsLambda"]["architectures"]["x86_64"]
    assert (row["status"], row["releaseScope"], row["qualification"]) == ("preview", "preview", "pending")
    assert "qualificationReceipt" not in row
    for phase in ("ga", "candidate-precut"):
        findings = vp.Findings()
        vp.check_deploy_qualification(manifest, matrix, findings, exact_candidate=True,
                                      deployment_phase=phase, deployment_qualification={})
        assert findings.ok, (phase, findings.errors)


def qualify(manifest, row):
    row.update(status="supported", qualification="passed", qualificationReceipt={
        "url": "https://example.invalid/test-only/lambda-preview-receipt.json",
        "candidateManifestDigest": vp.qualification_candidate_digest(manifest),
    })


@pytest.mark.parametrize("qualification", ["pending", "failed", "fabricated", None])
def test_supported_without_passed_qualification_rejected(candidate, qualification):
    manifest, matrix, row = candidate
    qualify(manifest, row)
    row["qualification"] = qualification
    result = vp.validate(manifest, matrix, None)
    assert not result.ok
    assert any("supported requires qualification: passed" in error for error in result.errors)


def test_ga_target_pending_accepted(candidate):
    manifest, matrix, row = candidate
    assert row["status"] == "ga-target" and row["qualification"] == "pending"
    assert vp.validate(manifest, matrix, None).ok


def test_supported_passed_receipt_accepted(candidate):
    manifest, matrix, row = candidate
    qualify(manifest, row)
    result = vp.validate(manifest, matrix, None)
    assert result.ok, result.errors


@pytest.mark.parametrize("receipt", [None, "https://example.invalid/receipt.json", {}])
def test_supported_without_receipt_rejected(candidate, receipt):
    manifest, matrix, row = candidate
    row.update(status="supported", qualification="passed", qualificationReceipt=receipt)
    result = vp.validate(manifest, matrix, None)
    assert not result.ok
    assert any("qualificationReceipt" in error for error in result.errors)


@pytest.mark.parametrize("field", ["sha", "digest", "awsLambdaDigest", "awsLambdaEcrDigest"])
def test_supported_wrong_candidate_receipt_rejected(candidate, field):
    manifest, matrix, row = candidate
    qualify(manifest, row)
    # Deliberate mutation after reference binding, not a fabricated release pin.
    manifest["components"]["honua-server"][field] += "-changed"
    result = vp.validate(manifest, matrix, None)
    assert not result.ok
    assert any("missing or wrong-candidate receipt" in error for error in result.errors)


@pytest.mark.parametrize("url", [None, "", "pending", "http://example.invalid/receipt", "https://example.invalid"])
def test_supported_invalid_receipt_reference_rejected(candidate, url):
    manifest, matrix, row = candidate
    qualify(manifest, row)
    row["qualificationReceipt"]["url"] = url
    result = vp.validate(manifest, matrix, None)
    assert not result.ok
    assert any("must reference an HTTPS receipt" in error for error in result.errors)


def test_supported_receipt_must_name_the_lane_artifact(candidate):
    manifest, matrix, row = candidate
    qualify(manifest, row)
    row["qualificationReceipt"]["url"] = "https://github.com/honua-io/honua-server/actions/runs/34415127857"
    result = vp.validate(manifest, matrix, None)
    assert not result.ok
    assert any("must name lambda-preview-receipt.json" in error for error in result.errors)


def test_pending_lambda_row_rejects_a_receipt(candidate):
    _manifest, _matrix, row = candidate
    row["qualificationReceipt"] = {
        "url": "https://example.invalid/test-only/lambda-preview-receipt.json",
        "candidateManifestDigest": "sha256:" + "a" * 64,
    }
    result = vp.validate(_manifest, _matrix, None)
    assert not result.ok
    assert any("must not carry a qualificationReceipt" in error for error in result.errors)


def test_lambda_matrix_rejects_any_architecture_besides_x86_64(candidate):
    manifest, matrix, _row = candidate
    matrix["deploy"]["honua-server"]["awsLambda"]["architectures"]["arm64"] = {
        "status": "ga-target",
        "qualification": "pending",
    }
    result = vp.validate(manifest, matrix, None)
    assert not result.ok
    assert any("must declare exactly x86_64" in error for error in result.errors)


def test_operating_envelope_publishes_current_deployment_scope():
    findings = vp.Findings()
    vp.check_operating_envelope(vp.OPERATING_ENVELOPE_PATH.read_text(encoding="utf-8"), findings)
    assert findings.ok, findings.errors


@pytest.mark.parametrize(("published", "obsolete", "boundary"), [
    ("AWS ECS on Fargate ARM64", "Docker Compose", "production target"),
    ("AWS Launch Stack CloudFormation template", "Terraform modules", "installation path"),
    ("single-host local evaluation quickstart", "GA production deployment", "local evaluation scope"),
    ("no AWS Lambda image and no Helm chart", "Lambda and Helm are Preview", "unavailable artifacts"),
    ("No deployment needs Redis", "Redis is required", "Redis-free deployment"),
])
def test_operating_envelope_rejects_obsolete_scope(published, obsolete, boundary):
    text = vp.OPERATING_ENVELOPE_PATH.read_text(encoding="utf-8")
    findings = vp.Findings()
    vp.check_operating_envelope(text.replace(published, obsolete, 1), findings)
    assert any(boundary in error for error in findings.errors), findings.errors


def test_operating_envelope_cannot_borrow_scope_from_another_section():
    text = vp.OPERATING_ENVELOPE_PATH.read_text(encoding="utf-8")
    prefix, section = text.split(vp.OPERATING_ENVELOPE_HEADING, 1)
    findings = vp.Findings()
    vp.check_operating_envelope(prefix + vp.OPERATING_ENVELOPE_HEADING + "\n## Historical scope\n" + section, findings)
    assert not findings.ok


def test_operating_envelope_rejects_missing_scope_section():
    findings = vp.Findings()
    vp.check_operating_envelope("# Historical operating envelope", findings)
    assert any("missing the 2026.1 deployment certification scope" in error for error in findings.errors)


def test_exact_candidate_pending_ga_target_rejected(candidate):
    manifest, matrix, _ = candidate
    result = vp.validate(manifest, matrix, None, exact_candidate=True)
    assert any("GA target, qualification pending" in error for error in result.errors)


def eks_row(matrix):
    # October 16 amendment: EKS remains Preview with honest qualification pending.
    return matrix["deploy"]["honua-helm"]["awsEks"]["architectures"]["x86_64"]


def test_exact_candidate_pending_eks_preview_is_never_reported_as_supported(candidate):
    manifest, matrix, row = candidate
    qualify(manifest, row)
    assert eks_row(matrix)["status"] == "preview" and eks_row(matrix)["qualification"] == "pending"
    result = vp.Findings()
    vp.check_deploy_qualification(manifest, matrix, result, exact_candidate=True)
    assert result.ok, result.errors
    assert "qualificationReceipt" not in eks_row(matrix)
    # Merely flipping scope back to GA must restore the complete-proof requirement.
    eks_row(matrix).update(status="ga-target", releaseScope="ga-target")
    result = vp.Findings()
    vp.check_deploy_qualification(manifest, matrix, result, exact_candidate=True)
    assert len(result.errors) == 1 and "GA target, qualification pending" in result.errors[0]


def test_exact_candidate_passed_ga_target_clears_qualification_gate(candidate):
    manifest, matrix, row = candidate
    qualify(manifest, row)
    result = vp.Findings()
    vp.check_deploy_qualification(manifest, matrix, result, exact_candidate=True)
    assert result.ok, result.errors


def test_receipt_binding_covers_other_candidate_components(candidate):
    manifest, matrix, row = candidate
    qualify(manifest, row)
    changed = copy.deepcopy(manifest)
    changed["components"]["honua-iac"]["sha"] += "-changed"
    result = vp.validate(changed, matrix, None)
    assert any("missing or wrong-candidate receipt" in error for error in result.errors)
