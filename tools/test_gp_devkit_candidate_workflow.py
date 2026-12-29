"""The devkit workflow packs from the server checkout and hands on what it packed."""
import hashlib
import os
from pathlib import Path
import subprocess
import zipfile

import yaml

ROOT = Path(__file__).resolve().parents[1]
JOBS = yaml.safe_load((ROOT / ".github/workflows/gp-devkit-candidate.yml").read_text(encoding="utf-8"))["jobs"]


def test_the_devkit_workflow_packs_from_the_checkout_with_the_sdk_of_its_global_json():
    package, qualification = JOBS["package"], JOBS["installed-qualification"]
    steps = {step["name"]: step for step in package["steps"] if "name" in step}
    pack = steps["Pack the actual CLI with source provenance"]
    assert pack["working-directory"] == "server"
    assert "dotnet pack src/Honua.Geoprocessing/Cli/Honua.Geoprocessing.Cli.csproj" in pack["run"]
    assert 'global_json_version("server/global.json")' in steps["Read the SDK the server builds with"]["run"]
    setup, = [step for step in package["steps"] if "setup-dotnet" in step.get("uses", "")]
    assert setup["with"]["dotnet-version"] == "${{ steps.sdk.outputs.version }}"
    acquired, = [step for step in qualification["steps"] if "tools/gp_fetch_sdk.py --version" in step.get("run", "")]
    assert acquired["env"]["SDK_VERSION"] == "${{ needs.package.outputs.sdk_version }}"


def test_the_devkit_workflow_retains_the_hash_of_the_package_it_packed(tmp_path: Path):
    source, version = "1" * 40, "1.2.3-preview.1"
    package = tmp_path / f"package/Honua.Geoprocessing.Cli.{version}.nupkg"
    package.parent.mkdir()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("Honua.Geoprocessing.Cli.nuspec", f"""<package><metadata>
<id>Honua.Geoprocessing.Cli</id><version>{version}</version>
<repository url="https://github.com/honua-io/honua-server" commit="{source}" /></metadata></package>""")
        archive.writestr("tools/net11.0/any/honua-gp.dll", b"packed devkit")
    (tmp_path / "tools").symlink_to(ROOT / "tools")
    script, = [step["run"] for step in JOBS["package"]["steps"]
               if step.get("id") == "identity"]
    environment = {**os.environ, "SERVER_SHA": source, "PACKAGE_VERSION": version, "GITHUB_OUTPUT": str(tmp_path / "output")}
    result = subprocess.run(["bash", "-c", script], cwd=tmp_path, env=environment, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "output").read_text() == f"sha256={hashlib.sha256(package.read_bytes()).hexdigest()}\n"
