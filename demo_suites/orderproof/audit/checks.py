import sqlite3
from contextlib import closing
from pathlib import Path


def value(field):
    return int(field) if field and field.lstrip("-").isdecimal() else field


def discrepancies(database):
    """只读连接与业务服务相互独立，SQL 对两种数据库一致。"""
    query = Path(__file__).with_name("checks.sql").read_text(encoding="utf-8")
    if isinstance(database, (str, Path)):
        uri = Path(database).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            rows = db.execute(query).fetchall()
    else:
        import psycopg

        with psycopg.connect(database.dsn) as db:
            db.execute("SET TRANSACTION READ ONLY")
            db.execute(
                psycopg.sql.SQL("SET LOCAL search_path TO {}").format(
                    psycopg.sql.Identifier(database.schema)
                )
            )
            rows = db.execute(query).fetchall()
    return [tuple(value(field) for field in row) for row in rows]
