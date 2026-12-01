"""Offline guards for branch-specific Linux CI inputs; no Docker or operating data."""
import hashlib
import importlib.util
import json
from pathlib import Path
import re

from packaging.requirements import Requirement
import pytest


ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools/ci_linux"


def module(name):
    spec = importlib.util.spec_from_file_location("ci_linux_" + name, TOOLS / (name + ".py"))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def test_linux_manifest_matches_the_actual_branch_lock_and_markers():
    lock = json.loads((TOOLS / "inputs.lock.json").read_text())
    for name, expected in lock["source_locks"].items():
        assert hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == expected
    environment = {"python_version": "3.12", "python_full_version": "3.12.3",
                   "sys_platform": "linux", "os_name": "posix"}
    required = {}
    for line in (ROOT / "requirements-windows.lock").read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = Requirement(line)
        if item.marker is None or item.marker.evaluate(environment):
            assert canonical(item.name) not in required
            required[canonical(item.name)] = item.specifier
    wheels = {canonical(item["name"]): item["version"] for item in lock["wheels"]}
    declared = {canonical(name) for name in lock["test_runtime"]}
    assert declared == set(required) and len(declared) == 13
    assert all(wheels[name] in spec for name, spec in required.items())
    assert wheels["cffi"] == "2.0.0"


def test_changed_source_lock_is_rejected_before_download(tmp_path, monkeypatch):
    runner = module("run")
    monkeypatch.setattr(runner, "command", lambda *args, **kwargs: "synthetic-commit-or-tree")
    monkeypatch.setattr(runner.subprocess, "check_output", lambda *args, **kwargs: b"changed-lock")
    downloaded = []
    monkeypatch.setattr(runner, "download", lambda *args, **kwargs: downloaded.append(args))
    output = tmp_path / "new-evidence"
    with pytest.raises(RuntimeError, match="Branch dependency scope changed"):
        runner.prepare(output, "HEAD")
    assert not downloaded and not (output / "source.tar").exists()


def test_retired_or_unknown_fingerprint_mode_fails_closed(tmp_path, monkeypatch):
    probe = module("fingerprint")
    monkeypatch.setattr(probe, "BASE", tmp_path)
    (tmp_path / "inputs.lock.json").write_bytes((TOOLS / "inputs.lock.json").read_bytes())
    for mode in ("pr4", "unknown", None):
        report = {"checks": {}, "errors": {}, "measurements": {}}
        result = probe.inspect(mode, report)
        assert result["checks"] == {"valid_input": False}
        assert "sqlite" not in result["measurements"]
