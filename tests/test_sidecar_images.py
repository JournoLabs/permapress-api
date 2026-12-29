"""Every sidecar image installs exactly what its lockfile names.

`npm install` without the lockfile resolves transitive dependencies afresh at each
build, so the image can hold versions that CI never tested and that promote's Seed gate,
which reads the lockfiles, never saw."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILES = sorted(
    dockerfile.relative_to(ROOT).as_posix()
    for lock in ROOT.glob("services/*/package-lock.json")
    for dockerfile in ROOT.glob(f"compose/*/{lock.parent.name}/Dockerfile")
)


def test_the_sidecars_with_lockfiles_are_found():
    assert "compose/production/seed-gateway-proxy/Dockerfile" in DOCKERFILES


@pytest.mark.parametrize("dockerfile", DOCKERFILES)
def test_a_sidecar_image_installs_from_its_lockfile(dockerfile):
    lines = (ROOT / dockerfile).read_text().splitlines()
    service = Path(dockerfile).parent.name
    installs = [line for line in lines if re.match(r"RUN (--\S+ )*npm ", line)]
    # A cache mount keeps npm's downloads out of the image and changes no version.
    assert [re.sub(r"--mount=type=cache,\S+ ", "", line) for line in installs] == [
        "RUN npm ci --omit=dev",
    ]
    copies = "\n".join(lines[: lines.index(installs[0])])
    assert f"services/{service}/package-lock.json" in copies
