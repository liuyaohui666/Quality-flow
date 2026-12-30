"""只启动本次创建的临时实例。绝不从环境读取现有数据库的连接串。"""

import os
import secrets
import shutil
import socket
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg
from psycopg.conninfo import make_conninfo


def binary(name):
    filename = name + ".exe" if os.name == "nt" else name
    on_path = shutil.which(filename)
    if on_path:
        return Path(on_path)
    roots = (Path("C:/Program Files/PostgreSQL"), Path("/usr/lib/postgresql"))
    for root in roots:
        for candidate in sorted(root.glob("*/bin/" + filename), reverse=True):
            return candidate
    raise FileNotFoundError(f"找不到 {name}，请将 PostgreSQL 的 bin 目录加入 PATH")


def run(*parts):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PG")}
    # Windows 上后台服务可能继承管道。用实例目录内的文件避免父进程等待管道 EOF。
    output = Path(parts[2]).parent / "control.log"
    with output.open("ab") as stream:
        outcome = subprocess.run(
            [str(part) for part in parts],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stream,
            stderr=subprocess.STDOUT,
            timeout=60,
        )
    if outcome.returncode:
        text = output.read_text(encoding="utf-8", errors="replace")
        raise RuntimeError(f"{Path(parts[0]).name} 失败\n{text}")


@contextmanager
def temporary_cluster():
    initdb = binary("initdb")
    control = initdb.with_name("pg_ctl.exe" if os.name == "nt" else "pg_ctl")
    with TemporaryDirectory(prefix="orderproof-pg-") as work:
        directory = Path(work).resolve()
        data = directory / "cluster"
        password = secrets.token_urlsafe(32)
        secret = directory / "password"
        secret.write_text(password + "\n", encoding="ascii")
        secret.chmod(0o600)
        run(
            initdb,
            "-D",
            data,
            "-U",
            "op_probe",
            "-A",
            "scram-sha-256",
            "--pwfile",
            secret,
            "--locale=C",
            "--encoding=UTF8",
            "--no-sync",
        )
        secret.unlink()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        options = f"-h 127.0.0.1 -p {port} -c shared_buffers=24MB -c max_connections=48"
        if os.name != "nt":
            options += " -c unix_socket_directories=''"
        log = directory / "server.log"
        try:
            run(control, "-D", data, "-l", log, "-o", options, "-w", "-t", "40", "start")
            dsn = make_conninfo(
                host="127.0.0.1",
                hostaddr="127.0.0.1",
                port=port,
                user="op_probe",
                password=password,
                dbname="postgres",
                connect_timeout=5,
                sslmode="disable",
                options="-c statement_timeout=12000 -c lock_timeout=8000",
            )
            with psycopg.connect(dsn) as db:
                actual = db.execute("SHOW data_directory").fetchone()[0]
                if not Path(actual).samefile(data):
                    raise RuntimeError("临时实例目录校验失败")
                version = db.execute("SHOW server_version").fetchone()[0]
            print(f"临时 PostgreSQL {version}，实例目录校验通过")
            yield dsn
        finally:
            if (data / "postmaster.pid").exists():
                run(control, "-D", data, "-w", "-t", "40", "-m", "fast", "stop")
            if (data / "postmaster.pid").exists():
                raise RuntimeError("临时服务器仍在运行")
