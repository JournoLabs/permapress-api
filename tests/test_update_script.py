"""scripts/update.sh brings Postgres up, migrates, and only then replaces the app.

One `compose up` for the whole stack removes the old Postgres first and starts the new
one only after recreating every other container, while the old workers keep running with
no database. Migrating before that `up` means new code never serves on the old schema,
and a failed migration leaves the old containers running (permapress 0171). The script
runs here in a temp repo with a docker-compose that records its arguments."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

GIT = shutil.which("git") or "git"
BASH = shutil.which("bash") or "bash"
UPDATE = Path(__file__).resolve().parent.parent / "scripts" / "update.sh"
COMPOSE = "-f docker-compose.production.yml"


def _stub(path: Path, body: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/usr/bin/env bash\n{body}\n")
    path.chmod(0o755)


def _git(cwd: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.run(  # noqa: S603 — fixed arguments on a temporary repository
        [GIT, *identity, *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def deploy(tmp_path):
    """Run update.sh for the repo's one commit; returns the compose commands it ran.

    A command that contains FAIL_ON fails."""
    repo = tmp_path / "repo"
    _stub(repo / "scripts" / "version", "echo 0.0.0")
    _stub(repo / "scripts" / "check-required-env.sh")
    shutil.copy(UPDATE, repo / "scripts" / "update.sh")
    for name in (".django", ".postgres"):
        env_file = repo / ".envs" / ".production" / name
        env_file.parent.mkdir(parents=True, exist_ok=True)
        env_file.touch()
    package = repo / "services" / "feed-publish" / "package.json"
    package.parent.mkdir(parents=True)
    package.write_text("{}\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "one")
    _git(repo, "remote", "add", "origin", str(repo))
    log = tmp_path / "compose.log"
    _stub(
        tmp_path / "bin" / "docker-compose",
        f'echo "$*" >>"{log}"\n[[ -z "${{FAIL_ON:-}}" || "$*" != *"$FAIL_ON"* ]]',
    )

    def run(*, succeeds: bool = True, **env: str) -> list[str]:
        result = subprocess.run(  # noqa: S603 — the script under test
            [BASH, "scripts/update.sh"],
            cwd=repo,
            check=False,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
                "PERMAPRESS_DOMAIN": "example.com",
                "BOUNDARY_DEPLOY_SHA": _git(repo, "rev-parse", "HEAD"),
                **env,
            },
        )
        assert (result.returncode == 0) is succeeds, result.stdout + result.stderr
        return log.read_text().splitlines()

    return run


POSTGRES_UP = f"{COMPOSE} up -d --no-build postgres"
# Without --no-deps, `run` recreates a Redis whose config changed under the old workers.
MIGRATE = f"{COMPOSE} run --rm --no-deps django python manage.py migrate --noinput"
APP_UP = f"{COMPOSE} up -d --no-build --remove-orphans"
DEPLOY_SETUP = f"{COMPOSE} run --rm django python manage.py deploy_setup"


def test_a_deploy_that_builds_migrates_before_it_replaces_the_app(deploy):
    assert deploy()[:5] == [
        f"{COMPOSE} build",
        POSTGRES_UP,
        MIGRATE,
        APP_UP,
        DEPLOY_SETUP,
    ]


def test_a_prebuilt_deploy_migrates_before_it_replaces_the_app(deploy):
    assert deploy(SKIP_BUILD="1")[:4] == [POSTGRES_UP, MIGRATE, APP_UP, DEPLOY_SETUP]


def test_a_failed_migration_leaves_the_old_app_running(deploy):
    ran = deploy(succeeds=False, SKIP_BUILD="1", FAIL_ON="manage.py migrate")
    assert ran == [POSTGRES_UP, MIGRATE]
