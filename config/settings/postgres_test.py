"""
The test settings on the Postgres the app runs on, for tests that need its locks.
``scripts/test-postgres`` runs them, each run in its own database.
"""

import socket

from . import base
from .test import *  # noqa: F403

# By address: psycopg looks a name up through Python's socket module, which the network
# guard in conftest.py blocks once tests run.
DATABASES = {
    "default": {
        **base.DATABASES["default"],
        "HOST": socket.gethostbyname(base.DATABASES["default"]["HOST"]),
    },
}
