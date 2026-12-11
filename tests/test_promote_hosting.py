"""Promote runs boundary in HOSTING_DIR, or in this clone's main checkout when it is
unset, so a clone without the hosting config can still promote. Git work stays in the
checkout promote runs from."""

import re
from pathlib import Path

PROMOTE = (Path(__file__).resolve().parent.parent / "scripts" / "promote").read_text()


def test_hosting_dir_defaults_to_the_main_checkout():
    assert re.search(r"^hosting=\$\{HOSTING_DIR:-\$checkout\}$", PROMOTE, re.MULTILINE)


def test_every_boundary_call_runs_in_the_hosting_dir():
    calls = [line for line in PROMOTE.splitlines() if "boundary update" in line]
    commands = [line for line in calls if not line.lstrip().startswith("#")]
    assert commands
    for line in commands:
        assert re.search(r'cd \\?"?\$hosting\\?"? && boundary update', line), line


def test_git_work_is_not_moved_to_the_hosting_dir():
    assert 'cd "$hosting"\n' not in PROMOTE
    assert 'git -C "$hosting"' not in PROMOTE


def test_comments_name_no_hosting_file():
    comments = [line for line in PROMOTE.splitlines() if line.lstrip().startswith("#")]
    for line in comments:
        assert not re.search(r"infra[.*]|\.envs?\b|user_data", line), line
