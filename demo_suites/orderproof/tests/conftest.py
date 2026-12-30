import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier, Thread

import pytest
from flask import request
from werkzeug.serving import make_server

from orderproof import create_app
from tests.client import ShopAPI


@pytest.fixture
def database(tmp_path):
    return tmp_path / "case.sqlite"


@pytest.fixture
def sql(database):
    def read(statement, params=()):
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
            return conn.execute(statement, params).fetchall()

    return read


class Clock:
    now = 1_900_000_000

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def app(database, clock):
    instance = create_app(database, clock=clock)

    @instance.before_request
    def rendezvous():
        gate = instance.extensions.get("barrier")
        if gate and request.method == "POST" and request.path != "/api/sessions":
            gate.wait(timeout=10)

    return instance


@pytest.fixture
def race(app):
    def run(*operations):
        app.extensions["barrier"] = Barrier(len(operations))
        try:
            with ThreadPoolExecutor(max_workers=len(operations)) as workers:
                jobs = [workers.submit(op) for op in operations]
                return [job.result(timeout=20) for job in jobs]
        finally:
            del app.extensions["barrier"]

    return run


@pytest.fixture
def jobs(app):
    return app.extensions["jobs"]


@pytest.fixture
def url(app):
    with make_server("127.0.0.1", 0, app, threaded=True) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.015}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


@pytest.fixture
def api(url):
    return ShopAPI(url)


@pytest.fixture
def other(url):
    return ShopAPI(url)
