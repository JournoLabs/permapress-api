"""Workflows that act on a deployment run only in this repository, never in a fork.

Every job in every workflow but FORK_SAFE either starts its ``if`` with the
repository check or needs a job that does. ``&&`` binds tighter than ``||``, so a
guarded ``if`` has no ``||`` outside parentheses: ``guard && x || y`` runs whenever
y holds. A job whose ``if`` uses always(), failure() or cancelled() doesn't count as
guarded by its needs: those run even when the needed job was skipped.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
FORK_SAFE = ["ci.yml"]
REPO_GUARD = re.compile(
    r"^\s*github\.repository == 'JournoLabs/permapress-api'\s*(&&|$)",
)
RUNS_ANYWAY = re.compile(r"\b(always|failure|cancelled)\(\)")


def guarded_if(cond: str) -> bool:
    bare = re.sub(r"^\$\{\{\s*|\s*\}\}$", "", cond)
    if not REPO_GUARD.search(bare):
        return False
    top, prev = re.sub(r"'[^']*'", "''", bare), ""
    while top != prev:
        prev, top = top, re.sub(r"\([^()]*\)", "", top)
    return "||" not in top


def unguarded_jobs(jobs: dict) -> list[str]:
    def guarded(job_id: str, seen: set[str]) -> bool:
        job = jobs.get(job_id)
        if not job or job_id in seen:
            return False
        seen.add(job_id)
        cond = job.get("if")
        if isinstance(cond, str):
            if guarded_if(cond):
                return True
            if RUNS_ANYWAY.search(cond):
                return False
        needs = job.get("needs") or []
        if isinstance(needs, str):
            needs = [needs]
        return any(guarded(n, seen) for n in needs)

    return [job_id for job_id in jobs if not guarded(job_id, set())]


def test_workflow_jobs_run_only_in_this_repository() -> None:
    unguarded = []
    for path in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        if path.name in FORK_SAFE:
            continue
        workflow = yaml.safe_load(path.read_text())
        unguarded += [f"{path.name}: {job}" for job in unguarded_jobs(workflow["jobs"])]
    assert unguarded == [], "jobs that would run in a fork"


def test_guard_rules() -> None:
    guard = "github.repository == 'JournoLabs/permapress-api'"
    assert unguarded_jobs({"a": {"if": guard}}) == []
    assert (
        unguarded_jobs(
            {"a": {"if": f"${{{{ {guard} && github.event_name == 'push' }}}}"}},
        )
        == []
    )
    assert unguarded_jobs({"a": {"if": guard}, "b": {"needs": "a"}}) == []
    assert unguarded_jobs(
        {"a": {"if": guard}, "b": {"needs": ["a"], "if": "always()"}},
    ) == ["b"]
    assert unguarded_jobs(
        {"a": {"if": "github.repository == 'JournoLabs/permapress'"}},
    ) == ["a"]
    assert unguarded_jobs({"a": {"if": f"github.event_name == 'push' || {guard}"}}) == [
        "a",
    ]
    assert unguarded_jobs({"a": {}}) == ["a"]
    assert unguarded_jobs(
        {"a": {"if": f"{guard} && github.event_name == 'push' || inputs.force"}},
    ) == ["a"]
    assert (
        unguarded_jobs(
            {"a": {"if": f"{guard} && (github.event_name == 'push' || inputs.force)"}},
        )
        == []
    )
