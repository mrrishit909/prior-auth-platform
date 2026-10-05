import os

import psycopg
import pytest

ADMIN = os.environ.get("DATABASE_URL", "postgresql://app:app-dev-only@127.0.0.1:55101/app")
os.environ.setdefault("PHI_KEY", "tDqZ0e8c2m3cJ5m0o9oUO2a3l6m1pV7h3yq2c9m4n8E=")      # test-only key
os.environ["DATABASE_URL"] = ADMIN.rsplit("/", 1)[0] + "/app_test"


@pytest.fixture(scope="session")
def world():
    """A fresh database with a small seeded world, shared by the whole run."""
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute("DROP DATABASE IF EXISTS app_test WITH (FORCE)")
        c.execute("CREATE DATABASE app_test")
    from core import db
    from pa import seed
    db.migrate()
    w = seed.build_world(600)
    w["metrics"] = seed.write_world(w)
    yield w
    db.close()


@pytest.fixture(scope="session")
def client(world):
    from fastapi.testclient import TestClient

    from pa.api import app
    return TestClient(app)


def bearer(tenant, role):
    return {"Authorization": f"Bearer {tenant}-{role}-demo"}
