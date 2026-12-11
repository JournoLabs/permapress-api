"""scripts/version: a commit's version is its ancestor count plus the offset in that
commit's own .version-offset, or the bare count without one (permapress 0260, 0312).
scripts/update.sh stamps the deploy with it."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
VERSION = ROOT / "scripts" / "version"

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("bash") is None,
    reason="needs git and bash",
)


GIT = shutil.which("git") or "git"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 — fixed arguments on a temporary repository
        [GIT, *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@ex.com", "commit", "-qm", name)
    return _git(repo, "rev-parse", "HEAD")


def _version(repo: Path, ref: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 — the script under test
        [str(VERSION), ref],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )


def test_version_adds_the_commits_own_offset(tmp_path):
    _git(tmp_path, "init", "-q")
    first = _commit(tmp_path, "a", "1")
    second = _commit(tmp_path, "b", "2")
    assert _version(tmp_path, second).stdout == "2\n"

    third = _commit(tmp_path, ".version-offset", "437\n")
    assert _version(tmp_path, third).stdout == "440\n"
    assert _version(tmp_path, "HEAD").stdout == "440\n"
    assert _version(tmp_path, first).stdout == "1\n"


def test_version_refuses_an_offset_that_is_not_a_number(tmp_path):
    _git(tmp_path, "init", "-q")
    _commit(tmp_path, ".version-offset", "twelve\n")
    result = _version(tmp_path, "HEAD")
    assert result.returncode != 0
    assert ".version-offset" in result.stderr


def test_update_sh_stamps_the_version_through_scripts_version():
    text = (ROOT / "scripts" / "update.sh").read_text()
    assert 'DEPLOY_VERSION="$(scripts/version HEAD)"' in text
    assert "rev-list --count" not in text
