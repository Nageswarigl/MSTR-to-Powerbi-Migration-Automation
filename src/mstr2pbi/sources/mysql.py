"""MySQL metadata source. Read-only: SELECT / DESCRIBE / SHOW only.

Same profiling/sampling rules as ``snowflake.SnowflakeMetadata``. Errors never echo
credentials.
"""
from __future__ import annotations

from typing import Any

from mstr2pbi.config import Settings
from mstr2pbi.sources._sql import (
    ColumnInfo, ColumnProfile, SourceError, assert_readonly, cap_limit, null_rate,
    quote_identifier,
)

__all__ = ["MysqlMetadata", "ColumnInfo", "ColumnProfile", "SourceError"]


class MysqlMetadata:
    def __init__(self, settings: Settings, connection: Any = None):
        self._settings = settings
        self._conn = connection

    def _connection(self):
        if self._conn is None:
            import pymysql

            m = self._settings.mysql
            try:
                self._conn = pymysql.connect(
                    host=m.host, port=m.port, user=m.user,
                    password=m.password.get_secret_value(), database=m.database,
                    connect_timeout=m.connect_timeout, read_timeout=m.read_timeout,
                    write_timeout=m.read_timeout, autocommit=True)
            except Exception as exc:
                raise SourceError(f"MySQL connection failed ({type(exc).__name__})") from None
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _run(self, sql: str, params: tuple = ()) -> tuple[list[tuple], list[str]]:
        assert_readonly(sql)
        cur = self._connection().cursor()
        try:
            cur.execute(sql, params) if params else cur.execute(sql)
            rows = [tuple(r) for r in cur.fetchall()]
            return rows, [d[0] for d in (cur.description or [])]
        finally:
            cur.close()

    def list_tables(self) -> list[str]:
        rows, _ = self._run("SHOW TABLES")
        return [str(r[0]) for r in rows]

    def describe(self, table: str) -> list[ColumnInfo]:
        rows, _ = self._run(f"DESCRIBE {quote_identifier(table, '`')}")
        # DESCRIBE columns: Field, Type, Null, Key, Default, Extra
        return [ColumnInfo(str(r[0]), str(r[1]), str(r[2]).upper() == "YES") for r in rows]

    def profile(self, table: str, column: str) -> ColumnProfile:
        t = quote_identifier(table, "`")
        c = quote_identifier(column, "`")
        if not self._settings.sampling.profiles:
            return ColumnProfile(None, None, None, None)
        rows, _ = self._run(
            f"SELECT COUNT(DISTINCT {c}), MIN({c}), MAX({c}), COUNT(*), COUNT({c}) FROM {t}")
        d, mn, mx, total, nn = rows[0]
        return ColumnProfile(d, mn, mx, null_rate(total, nn))

    def sample(self, table: str, limit: int) -> list[dict]:
        t = quote_identifier(table, "`")
        n = cap_limit(limit, self._settings.sampling.sample_rows)
        if n == 0:
            return []
        rows, cols = self._run(f"SELECT * FROM {t} LIMIT {n}")
        return [dict(zip(cols, r)) for r in rows]
