"""Snowflake metadata source (key-pair auth). Read-only: SELECT / DESCRIBE / SHOW / GET_DDL.

The connection is created lazily unless one is injected (tests). Errors never echo
credentials. ``profile`` returns aggregates only (distinct/min/max/null rate); it returns an
all-None profile without querying when ``settings.sampling.profiles`` is False.
``sample`` returns [] unless ``settings.sampling.sample_rows > 0`` and caps ``limit`` to it.
"""
from __future__ import annotations

from typing import Any

from mstr2pbi.config import Settings
from mstr2pbi.sources._sql import (
    ColumnInfo, ColumnProfile, ObjectInfo, SourceError, assert_readonly, cap_limit,
    null_rate, check_part, parts_of, quote_identifier,
)

__all__ = ["SnowflakeMetadata", "ObjectInfo", "ColumnInfo", "ColumnProfile", "SourceError"]


def _private_key_der(pem: str, passphrase: str | None) -> bytes:
    from cryptography.hazmat.primitives import serialization

    try:
        key = serialization.load_pem_private_key(
            pem.encode(), password=passphrase.encode() if passphrase else None)
    except Exception as exc:  # never include key material
        raise SourceError(f"Could not load Snowflake private key ({type(exc).__name__})") from None
    return key.private_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption())


class SnowflakeMetadata:
    def __init__(self, settings: Settings, connection: Any = None):
        self._settings = settings
        self._conn = connection

    # -- connection -------------------------------------------------------
    def _connection(self):
        if self._conn is None:
            import snowflake.connector

            s = self._settings.snowflake
            kwargs = {"account": s.account, "user": s.user,
                      "private_key": _private_key_der(
                          s.private_key.get_secret_value(),
                          s.passphrase.get_secret_value() if s.passphrase else None),
                      "login_timeout": s.login_timeout, "network_timeout": s.network_timeout}
            for k, v in (("role", s.role), ("warehouse", s.warehouse),
                         ("database", s.database), ("schema", s.schema_)):
                if v:
                    kwargs[k] = v
            try:
                self._conn = snowflake.connector.connect(**kwargs)
            except Exception as exc:
                raise SourceError(f"Snowflake connection failed ({type(exc).__name__})") from None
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
            cols = [d[0] for d in (cur.description or [])]
            return rows, cols
        finally:
            cur.close()

    # -- metadata ---------------------------------------------------------
    def list_objects(self, schema: str | None = None) -> list[ObjectInfo]:
        schema = schema or self._settings.snowflake.schema_
        if schema is None:
            raise SourceError("schema is required")
        check_part(schema)
        rows, _ = self._run(
            "SELECT table_name, table_type FROM information_schema.tables "
            "WHERE table_schema = %s ORDER BY table_name", (schema,))
        return [ObjectInfo(r[0], "view" if "VIEW" in str(r[1]).upper() else "table")
                for r in rows]

    def _schema_and_table(self, name: "str | tuple[str, ...]") -> tuple[str | None, str]:
        """``name`` is a table name (literal, may contain '.') or a (schema, table) tuple."""
        parts = parts_of(name)
        if len(parts) == 2:
            return parts[0], parts[1]
        if len(parts) > 2:
            raise SourceError("expected a table name or (schema, table)")
        return self._settings.snowflake.schema_, parts[0]

    def describe(self, name: "str | tuple[str, ...]") -> list[ColumnInfo]:
        schema, table = self._schema_and_table(name)
        sql = ("SELECT column_name, data_type, is_nullable FROM information_schema.columns "
               "WHERE table_name = %s")
        params: tuple = (table,)
        if schema:
            sql += " AND table_schema = %s"
            params += (schema,)
        rows, _ = self._run(sql + " ORDER BY ordinal_position", params)
        return [ColumnInfo(r[0], str(r[1]), str(r[2]).upper() == "YES") for r in rows]

    def view_ddl(self, name: "str | tuple[str, ...]") -> str:
        quoted = self._qualified(name)
        rows, _ = self._run("SELECT GET_DDL('VIEW', %s)", (quoted,))
        return str(rows[0][0]) if rows else ""

    def _qualified(self, name: "str | tuple[str, ...]") -> str:
        schema, table = self._schema_and_table(name)
        return quote_identifier((schema, table) if schema else (table,), '"')

    def profile(self, name: "str | tuple[str, ...]", column: str) -> ColumnProfile:
        table = self._qualified(name)
        col = quote_identifier(column, '"')
        if not self._settings.sampling.profiles:
            return ColumnProfile(None, None, None, None)
        rows, _ = self._run(
            f"SELECT COUNT(DISTINCT {col}), MIN({col}), MAX({col}), COUNT(*), COUNT({col}) "
            f"FROM {table}")
        d, mn, mx, total, nn = rows[0]
        return ColumnProfile(d, mn, mx, null_rate(total, nn))

    def sample(self, name: "str | tuple[str, ...]", limit: int) -> list[dict]:
        table = self._qualified(name)
        n = cap_limit(limit, self._settings.sampling.sample_rows)
        if n == 0:
            return []
        rows, cols = self._run(f"SELECT * FROM {table} LIMIT {n}")
        return [dict(zip(cols, r)) for r in rows]
