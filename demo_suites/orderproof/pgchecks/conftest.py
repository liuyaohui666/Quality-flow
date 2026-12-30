from uuid import uuid4

import psycopg
import pytest

from orderproof.db import Postgres
from pgchecks.cluster import temporary_cluster
from tests.conftest import api, app, clock, jobs, other, race, url  # noqa: F401


@pytest.fixture(scope="session")
def cluster():
    with temporary_cluster() as dsn:
        yield dsn


@pytest.fixture
def database(cluster):
    schema = "case_" + uuid4().hex
    with psycopg.connect(cluster, autocommit=True) as db:
        name = psycopg.sql.Identifier(schema)
        db.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(name))
        try:
            yield Postgres(cluster, schema)
        finally:
            db.execute(psycopg.sql.SQL("DROP SCHEMA {} CASCADE").format(name))


@pytest.fixture
def sql(database):
    def read(statement, params=()):
        with psycopg.connect(database.dsn) as db:
            db.execute("SET TRANSACTION READ ONLY")
            db.execute(
                psycopg.sql.SQL("SET LOCAL search_path TO {}").format(
                    psycopg.sql.Identifier(database.schema)
                )
            )
            return db.execute(statement.replace("?", "%s"), params).fetchall()

    return read
