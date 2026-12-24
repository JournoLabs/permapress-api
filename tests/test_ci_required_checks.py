"""Promote requires every CI job by name, so a job that never ran on a commit parks it.

A job with an ``if:`` may be skipped or not run at all, so it isn't required.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_promote_requires_every_unconditional_ci_job() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    jobs = {job_id for job_id, job in workflow["jobs"].items() if "if" not in job}
    # Promote matches check runs, which carry a job's name when it has one.
    assert [j for j in jobs if "name" in workflow["jobs"][j]] == []

    promote = (ROOT / "scripts/promote").read_text()
    listed = re.search(r"^REQUIRED_CHECKS=\(([^)]*)\)", promote, re.MULTILINE)
    assert listed
    assert sorted(listed.group(1).split()) == sorted(jobs)


def test_ci_reads_the_repository_and_writes_nothing() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    assert workflow["permissions"] == {"contents": "read"}
