"""scripts/update.sh brings Postgres up, migrates, and only then replaces the app.

One `compose up` for the whole stack removes the old Postgres first and starts the new
one only after recreating every other container, while the old workers keep running with
no database. Migrating before that `up` means new code never serves on the old schema,
and a failed migration leaves the old containers running (permapress 0171). After the
swap it asks Django and each Node sidecar for /health, pings each Celery worker and
checks that beat runs, and fails the deploy if one never answers. The script runs here
in a temp repo with a docker-compose that records its arguments."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

GIT = shutil.which("git") or "git"
BASH = shutil.which("bash") or "bash"
ROOT = Path(__file__).resolve().parent.parent
UPDATE = ROOT / "scripts" / "update.sh"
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

    A command that contains FAIL_ON fails, every time or only the first FAIL_TIMES
    times. What the script printed is in run.output."""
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
        f'echo "$*" >>"{log}"\n'
        '[[ -z "${FAIL_ON:-}" || "$*" != *"$FAIL_ON"* ]] && exit 0\n'
        f'(( $(grep -cF -- "$FAIL_ON" "{log}") > ${{FAIL_TIMES:-999}} ))',
    )

    def run(*args: str, succeeds: bool = True, **env: str) -> list[str]:
        result = subprocess.run(  # noqa: S603 — the script under test
            [BASH, "scripts/update.sh", *args],
            cwd=repo,
            check=False,
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}",
                "PERMAPRESS_DOMAIN": "example.com",
                "BOUNDARY_DEPLOY_SHA": _git(repo, "rev-parse", "HEAD"),
                "HEALTH_ATTEMPTS": "3",
                "HEALTH_SLEEP_SECS": "0",
                **env,
            },
        )
        run.output = result.stdout + result.stderr
        assert (result.returncode == 0) is succeeds, run.output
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


SIDECARS = {
    "feed-ingest": "1986",
    "feed-publish": "1987",
    "feed-fixture": "1988",
    "seed-gateway-proxy": "1985",
}


# The node each worker's start script names; Celery's default is celery@<hostname>.
WORKERS = {"celeryworker": "celery", "celerypublishworker": "feed_publish"}
CHECKED = ["django", *SIDECARS, *WORKERS, "celerybeat"]


def _health_checks(ran: list[str], service: str) -> list[str]:
    return [line for line in ran if f" exec -T {service} " in line]


def test_the_sidecars_are_the_node_services_production_runs():
    compose = yaml.safe_load((ROOT / "docker-compose.production.yml").read_text())
    assert {
        name: service["expose"][0]
        for name, service in compose["services"].items()
        if (ROOT / "services" / name / "package.json").exists()
    } == SIDECARS


def test_every_celery_process_production_runs_is_checked():
    compose = yaml.safe_load((ROOT / "docker-compose.production.yml").read_text())
    assert {
        name
        for name, service in compose["services"].items()
        if str(service.get("command")).startswith("/start-celery")
    } == {*WORKERS, "celerybeat"}


def test_the_workers_start_as_the_nodes_the_check_pings():
    celery = ROOT / "compose" / "production" / "django" / "celery"
    assert " -n " not in (celery / "worker" / "start").read_text()
    publish = (celery / "publishworker" / "start").read_text()
    assert f" -n {WORKERS['celerypublishworker']}@%h" in publish


def test_a_deploy_asks_django_for_the_commit_it_deploys(deploy):
    ran = deploy()
    (check,) = _health_checks(ran, "django")
    (fetched,) = [
        line for line in deploy.output.splitlines() if "git: check out" in line
    ]
    assert f"assert '{fetched.split()[4]}' in ('', sha)" in check


def test_a_deploy_pings_each_worker_by_its_own_node(deploy):
    # Without -d any worker's reply passes, so one could answer for the other.
    ran = deploy()
    for service, node in WORKERS.items():
        (check,) = _health_checks(ran, service)
        assert "celery -A config.celery_app inspect ping" in check
        assert f'-d "{node}@$HOSTNAME"' in check
        assert ran.index(check) > ran.index(APP_UP)


def test_a_deploy_asks_every_sidecar_for_health_after_the_swap(deploy):
    ran = deploy()
    for service, port in SIDECARS.items():
        (check,) = _health_checks(ran, service)
        assert f"http://127.0.0.1:{port}/health" in check
        assert ran.index(check) > ran.index(APP_UP)


@pytest.mark.parametrize("service", CHECKED)
def test_a_service_that_never_answers_fails_the_deploy_by_name(deploy, service):
    ran = deploy(succeeds=False, FAIL_ON=f"exec -T {service} ")
    assert len(_health_checks(ran, service)) == 3  # noqa: PLR2004 — HEALTH_ATTEMPTS
    assert f"check failed after 3 attempts: {service}\n" in deploy.output
    assert "update ok" not in deploy.output


def test_a_failed_deploy_names_every_service_that_is_down(deploy):
    deploy(succeeds=False, FAIL_ON=" exec -T ")
    assert f"check failed after 3 attempts: {' '.join(CHECKED)}\n" in deploy.output


@pytest.mark.parametrize("service", ["django", "feed-publish", "celeryworker"])
def test_a_service_that_starts_slowly_is_asked_again(deploy, service):
    ran = deploy(FAIL_ON=f"exec -T {service} ", FAIL_TIMES="2")
    assert len(_health_checks(ran, service)) == 3  # noqa: PLR2004
    assert len(_health_checks(ran, "feed-ingest")) == 1


def test_health_only_checks_the_running_stack_and_changes_nothing(deploy):
    # The boot script runs this, before any deploy has named a commit.
    ran = deploy("--health-only", BOUNDARY_DEPLOY_SHA="")
    assert [line.split()[2:5] for line in ran] == [
        ["exec", "-T", service] for service in CHECKED
    ]


@pytest.mark.parametrize("service", ["django", "feed-publish", "celerybeat"])
def test_health_only_fails_when_a_service_is_down(deploy, service):
    deploy("--health-only", succeeds=False, FAIL_ON=f"exec -T {service} ")
    assert "check failed after 3 attempts" in deploy.output


def test_an_unknown_argument_is_refused(deploy, tmp_path):
    (tmp_path / "compose.log").touch()
    assert deploy("--helth-only", succeeds=False) == []
