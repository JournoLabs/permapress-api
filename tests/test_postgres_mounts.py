"""Where the Compose files mount things under the Postgres image's data path."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
# The Postgres 18 image declares this as a volume and keeps its data in DATA, inside it.
DECLARED = "/var/lib/postgresql"
DATA = f"{DECLARED}/18/docker"


def postgres_mounts(environment: str) -> dict[str, str]:
    """Each mount's target, and the named volume there or the mount's type."""
    compose = yaml.safe_load(
        (ROOT / f"docker-compose.{environment}.yml").read_text(),
    )
    mounts = {}
    for mount in compose["services"]["postgres"]["volumes"]:
        if isinstance(mount, str):
            source, target = mount.split(":")[:2]
        else:
            source, target = mount.get("source", mount["type"]), mount["target"]
        mounts[target] = source
    return mounts


def test_the_local_postgres_leaves_no_unnamed_volume():
    """Docker makes an unnamed volume for a declared path that nothing is mounted at,
    and `just down` leaves it behind. A mount below the path doesn't count."""
    assert postgres_mounts("local").get(DECLARED) == "tmpfs"


@pytest.mark.parametrize(
    ("environment", "volume"),
    [
        ("local", "permapress_api_local_postgres_data"),
        ("production", "production_postgres_data"),
    ],
)
def test_the_data_volume_stays_where_its_data_is(environment, volume):
    """The volume's root is the data directory. Mounted anywhere else, Postgres finds no
    database in it."""
    assert postgres_mounts(environment).get(DATA) == volume
