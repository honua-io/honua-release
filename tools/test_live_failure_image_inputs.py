"""The registry of an image may name an account, so it is masked before any step can print it."""

from __future__ import annotations

import json

import pytest

from tools.live_failure_suite import image_inputs

PINNED = "registry.example.invalid/honua/server@sha256:" + "a" * 64


def hand_over(tmp_path, monkeypatch, **given) -> int:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"inputs": given}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_ENV", str(tmp_path / "env"))
    return image_inputs.main()


def test_the_registry_is_masked_and_the_images_are_handed_over(tmp_path, monkeypatch, capsys):
    assert hand_over(tmp_path, monkeypatch, server_image=PINNED, bad_image_uri="") == 0
    assert capsys.readouterr().out == "::add-mask::registry.example.invalid/honua/server\n"
    assert (tmp_path / "env").read_text(encoding="utf-8") == f"SERVER_IMAGE={PINNED}\nGOOD_IMAGE_URI=\nBAD_IMAGE_URI=\n"


@pytest.mark.parametrize("given", [
    {}, {"server_image": "honua:latest"}, {"server_image": PINNED, "good_image_uri": "honua:latest"},
    {"server_image": f"{PINNED}\nPATH=x"}])
def test_an_image_without_its_digest_is_refused_by_its_name_alone(given, tmp_path, monkeypatch, capsys):
    assert hand_over(tmp_path, monkeypatch, **given) == 1
    said = capsys.readouterr().out.splitlines()[-1]
    assert said.endswith("must be pinned by digest") and "latest" not in said and not (tmp_path / "env").exists()
