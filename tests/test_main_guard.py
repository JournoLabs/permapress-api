"""main-guard opens one issue per commit, however many it has opened before
(permapress decision 0190). It runs here with --dry-run and a fake gh."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")

MAIN_GUARD = Path(__file__).resolve().parent.parent / "scripts" / "main-guard"
BEFORE = "a" * 40
AFTER = "b" * 40
# Every commit is off staging and has no Deployment, so each push is reported.
FAKE_GH = """#!/usr/bin/env bash
case "$*" in
  *"/compare/"*) echo diverged ;;
  *"/issues?"*) cat "$TITLES" ;;
esac
"""
# More titles than a pipe holds: a reader that stops at a match kills the writer.
OTHERS = [f"main moved outside promote: {i:07d}" for i in range(6000)]


def push(tmp_path, titles):
    gh = tmp_path / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    listing = tmp_path / "titles"
    listing.write_text("".join(f"{title}\n" for title in titles))
    return subprocess.run(  # noqa: S603 — the script under test
        [BASH, MAIN_GUARD, "--dry-run", "push", BEFORE, AFTER, "false", "someone"],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "REPO": "example/repo",
            "TITLES": str(listing),
            "MAIN_GUARD_RETRY_SECONDS": "0",
        },
        capture_output=True,
        text=True,
        check=False,
    )


def test_a_reported_commit_is_found_ahead_of_a_long_list(tmp_path):
    r = push(tmp_path, [f"main moved outside promote: {AFTER[:7]}", *OTHERS])
    assert "Already reported: main moved outside promote: bbbbbbb" in r.stdout
    assert r.returncode == 0


@pytest.mark.parametrize("titles", [[], OTHERS])
def test_a_new_commit_is_reported(tmp_path, titles):
    r = push(tmp_path, titles)
    assert "Would open: main moved outside promote: bbbbbbb" in r.stdout
    assert r.returncode == 1
