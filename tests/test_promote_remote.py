"""Promote reads and pushes the remote whose URL is this repository, whatever the
clone calls it (permapress decision 0324). Its public_remote function runs here
against remotes in a temp repo; nothing is fetched."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("bash") is None,
    reason="needs git and bash",
)

GIT = shutil.which("git") or "git"
BASH = shutil.which("bash") or "bash"
PROMOTE = (Path(__file__).resolve().parent.parent / "scripts" / "promote").read_text()
FUNCTION = re.search(
    r"^public_remote\(\) \{\n.*?\n\}\n",
    PROMOTE,
    re.MULTILINE | re.DOTALL,
)


def pick(tmp_path, remotes):
    subprocess.run([GIT, "init", "-q"], cwd=tmp_path, check=True)  # noqa: S603 — temp repo
    for name, url in remotes.items():
        subprocess.run(  # noqa: S603 — fixed arguments on a temporary repository
            [GIT, "remote", "add", name, url],
            cwd=tmp_path,
            check=True,
        )
    function = FUNCTION
    assert function
    script = "set -euo pipefail; say() { printf '%s\\n' \"$*\"; }\n" + function.group(0)
    script += "public_remote JournoLabs/permapress-api"
    return subprocess.run(  # noqa: S603 — the function under test
        [BASH, "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )


def test_promote_has_the_function():
    assert FUNCTION


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:JournoLabs/permapress-api.git",
        "https://github.com/journolabs/PermaPress-API.git/",
        "ssh://git@github.com/JournoLabs/permapress-api",
    ],
)
def test_finds_the_public_repository_under_any_name(tmp_path, url):
    r = pick(tmp_path, {"origin": "git@github.com:someone/fork.git", "upstream": url})
    assert (r.returncode, r.stdout.strip()) == (0, "upstream")


@pytest.mark.parametrize(
    "remotes",
    [
        {"origin": "git@github.com:JournoLabs/permapress.git"},
        {"origin": "git@github.com:JournoLabs/permapress-api-extras.git"},
        {},
    ],
)
def test_refuses_without_it(tmp_path, remotes):
    r = pick(tmp_path, remotes)
    assert r.returncode == 1
    assert "No remote of this clone is JournoLabs/permapress-api" in r.stderr


def test_refuses_two(tmp_path):
    r = pick(
        tmp_path,
        {
            "a": "git@github.com:JournoLabs/permapress-api.git",
            "b": "https://github.com/JournoLabs/permapress-api",
        },
    )
    assert r.returncode == 1
    assert "Two remotes" in r.stderr


def test_no_git_call_names_origin():
    lines = [
        line
        for line in PROMOTE.splitlines()
        if not line.lstrip().startswith("#") and re.search(r"\borigin\b", line)
    ]
    assert lines == []
