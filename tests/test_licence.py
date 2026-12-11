"""The code is MIT: LICENSE names the copyright holder, pyproject.toml and every
service's package.json declare MIT, and the governance files a contributor reads
first exist."""

import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOLDER = "Yachtcopter LLC"


def test_licence_file_is_mit_and_names_the_holder():
    text = (ROOT / "LICENSE").read_text()
    assert text.startswith("MIT License\n")
    assert re.search(rf"^Copyright \(c\) 2024-2026 {HOLDER}$", text, re.MULTILINE)


def test_governance_files_exist():
    for name in ("CONTRIBUTING.md", "SECURITY.md", "TRADEMARK.md"):
        assert (ROOT / name).is_file(), name


def test_pyproject_declares_mit():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["license"] == "MIT"


def test_every_service_package_declares_mit():
    manifests = sorted((ROOT / "services").glob("*/package.json"))
    assert manifests
    for manifest in manifests:
        assert json.loads(manifest.read_text()).get("license") == "MIT", manifest
