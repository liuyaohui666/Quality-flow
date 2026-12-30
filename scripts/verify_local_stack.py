"""Run QualityFlow integration + E2E on throwaway, loopback-only services.

Requires initdb, pg_ctl, createdb, redis-server in PATH and dev dependencies.
Does not attach to an existing cluster or call a public model. Keep the venv
and service scratch space outside the tested source snapshot.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager, suppress
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.request import build_opener, ProxyHandler

import psutil
from redis import Redis
from redis.exceptions import RedisError

ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _ports():
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(4)]
        for s in sockets:
            s.bind((HOST, 0))
        return [str(s.getsockname()[1]) for s in sockets]


def _stop(proc):
    if proc.poll() is not None:
        return
    with suppress(psutil.NoSuchProcess):
        children = psutil.Process(proc.pid).children(recursive=True)
        for child in reversed(children):
            with suppress(psutil.NoSuchProcess):
                child.terminate()
        _, alive = psutil.wait_procs(children, timeout=3)
        for child in alive:
            with suppress(psutil.NoSuchProcess):
                child.kill()
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _wait(probe, proc, label):
    until = time.monotonic() + 45
    while time.monotonic() < until:
        if proc.poll() is not None:
            raise RuntimeError(
                f"{label} exited before readiness. Check local dependencies."
            )
        try:
            if probe():
                return
        except (OSError, RedisError):
            pass
        time.sleep(0.2)
    raise TimeoutError(f"{label} did not become ready")


def _healthy(url):
    with build_opener(ProxyHandler({})).open(url, timeout=1) as response:
        return response.status == 200


@contextmanager
def _postgres(folder, port, password, env):
    cluster = folder / "pg"
    key = folder / "key"
    key.write_text(password, encoding="ascii")
    subprocess.run(
        [
            "initdb",
            "-D",
            str(cluster),
            "-E",
            "UTF8",
            "--locale=C",
            "-A",
            "scram-sha-256",
            "--pwfile",
            str(key),
            "-U",
            "qflow",
            "--no-sync",
        ],
        env=env,
        check=True,
        timeout=90,
        creationflags=HIDDEN,
    )
    key.unlink()
    # pg_ctl can operate only on the unique cluster created above.
    ctl = ["pg_ctl", "-D", str(cluster), "-w"]
    try:
        subprocess.run(
            [
                *ctl,
                "-l",
                str(folder / "postgres.log"),
                "-o",
                f"-p {port} -h {HOST} -F",
                "start",
            ],
            env=env,
            check=True,
            timeout=90,
            creationflags=HIDDEN,
        )
        yield
    finally:
        if (cluster / "postmaster.pid").is_file():
            subprocess.run(
                [*ctl, "stop", "-m", "fast"],
                env=env,
                check=True,
                timeout=90,
                creationflags=HIDDEN,
            )


def verify(out: Path, stage: str, *, with_browser: bool = False):
    for tool in ("pg_ctl", "initdb", "createdb", "redis-server"):
        if not shutil.which(tool):
            raise RuntimeError(f"Missing executable: {tool}")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            ("QUALITY_FLOW_", "DEEPSEEK_", "PG", "CELERY_", "PYTEST_")
        )
    }
    out.mkdir(parents=True, exist_ok=True)
    pg, cache, target, api = _ports()
    key = secrets.token_hex(24)
    database = f"postgresql+psycopg://qflow:{key}@{HOST}:{pg}/"
    broker = f"redis://:{key}@{HOST}:{cache}/"
    env.update(
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        PYTEST_ADDOPTS="-p no:cacheprovider",
        PYTHONPATH=str(ROOT / "src"),
        NO_PROXY="localhost,127.0.0.1",
        QUALITY_FLOW_TEST_ADMIN_DATABASE_URL=database + "postgres",
        TASK7_REDIS_URL=broker + "14",
        REDIS_URL=broker + "0",
        QUALITY_FLOW_API_URL=f"http://{HOST}:{api}",
        QUALITY_FLOW_TARGET_URL=f"http://{HOST}:{target}",
        QUALITY_FLOW_DISPATCH_INTERVAL_SECONDS="0.10",
    )
    with ExitStack() as stack:
        scratch = Path(stack.enter_context(TemporaryDirectory(prefix="qfs-"))).resolve()
        if scratch.is_relative_to(ROOT):
            raise ValueError("Choose an OS temp directory outside the project")
        for key_name in ("HEALTH", "ARTIFACT", "STAGING", "WORKSPACE", "RUNTIME"):
            path = scratch / key_name.lower()
            path.mkdir()
            env[f"QUALITY_FLOW_{key_name}_ROOT"] = str(path)
        # Copy exactly the same source inputs as the application container.
        bundle = scratch / "app"
        bundle.mkdir()
        for name in (
            "src",
            "config",
            "demo_suites",
            "demo_target",
            "migrations",
            "scripts",
        ):
            shutil.copytree(
                ROOT / name,
                bundle / name,
                ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", ".env"),
            )
        for name in ("pyproject.toml", "alembic.ini"):
            shutil.copyfile(ROOT / name, bundle / name)
        env["QUALITY_FLOW_PROJECT_ROOT"] = str(bundle)

        def run(*args, timeout=300, extra=None):
            subprocess.run(
                args,
                cwd=ROOT,
                env={**env, **(extra or {})},
                check=True,
                timeout=timeout,
                creationflags=HIDDEN,
            )

        def start(name, *args, cwd=ROOT):
            log = stack.enter_context((scratch / f"{name}.log").open("wb"))
            proc = subprocess.Popen(
                args,
                cwd=cwd,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=HIDDEN,
            )
            stack.callback(_stop, proc)
            return proc

        def setup_database(name):
            env["DATABASE_URL"] = database + name
            run(
                "createdb",
                "-h",
                HOST,
                "-p",
                pg,
                "-U",
                "qflow",
                name,
                extra={"PGPASSWORD": key},
            )
            run(sys.executable, "-m", "alembic", "upgrade", "head")

        stack.enter_context(_postgres(scratch, pg, key, env))
        cfg = scratch / "redis.conf"
        cfg.write_text(
            f'bind {HOST}\nport {cache}\nsave ""\nappendonly no\nrequirepass {key}\n',
            encoding="ascii",
        )
        redis_server = start("redis", "redis-server", str(cfg), cwd=scratch)
        with Redis(
            host=HOST, port=int(cache), password=key, socket_timeout=1
        ) as client:
            _wait(client.ping, redis_server, "Redis")
        if stage in {"all", "integration"}:
            setup_database("testintegration")
            run(
                sys.executable,
                "-m",
                "pytest",
                "tests/integration",
                "-q",
                "--tb=short",
                f"--junitxml={out / 'integration.xml'}",
            )
        if stage == "integration":
            return
        setup_database("testapp")
        py = sys.executable
        tgt = start(
            "target",
            py,
            "-m",
            "uvicorn",
            "demo_target.app:app",
            "--port",
            target,
            "--host",
            HOST,
        )
        app = start(
            "api",
            py,
            "-m",
            "uvicorn",
            "quality_flow.api.app:app",
            "--port",
            api,
            "--host",
            HOST,
        )
        dispatch = start("dispatcher", py, "-m", "quality_flow.runtime", "dispatcher")
        recover = start("reconciler", py, "-m", "quality_flow.runtime", "reconciler")
        worker = start(
            "worker",
            py,
            "-m",
            "celery",
            "-A",
            "quality_flow.worker.tasks:celery_app",
            "worker",
            "--pool=solo",
            "--loglevel=INFO",
            "--queues=quality-flow",
            "--concurrency=1",
            "--without-mingle",
            "--without-gossip",
        )
        _wait(
            lambda: _healthy(env["QUALITY_FLOW_TARGET_URL"] + "/health"),
            tgt,
            "demo target",
        )
        _wait(
            lambda: _healthy(env["QUALITY_FLOW_API_URL"] + "/health/ready"), app, "API"
        )
        _wait(
            lambda: "ready." in (scratch / "worker.log").read_text(errors="replace"),
            worker,
            "Celery worker",
        )
        if any(p.poll() is not None for p in (dispatch, recover, redis_server)):
            raise RuntimeError("A local service stopped before E2E")
        if stage != "browser":
            run(
                py, "-m", "pytest", "tests/e2e", "-q", "--tb=short",
                "-x", f"--junitxml={out / 'e2e.xml'}", timeout=360,
            )
        if stage == "browser" or with_browser:
            run(
                py, "-m", "pytest", "tests/browser", "-q", "--tb=short",
                f"--junitxml={out / 'browser.xml'}", timeout=360,
            )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--out", type=Path, default=ROOT / "reports" / "stack")
    cli.add_argument("--stage", choices=("all", "integration", "e2e", "browser"), default="all")
    cli.add_argument("--with-browser", action="store_true", help="also exercise the Chromium console")
    args = cli.parse_args()
    verify(args.out.resolve(), args.stage, with_browser=args.with_browser)
