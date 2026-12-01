import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from mstr2pbi.config import Settings
from mstr2pbi.sources._sql import ColumnInfo, UnsafeIdentifierError, quote_identifier
from mstr2pbi.sources.mysql import MysqlMetadata
from mstr2pbi.sources.snowflake import SnowflakeMetadata, _private_key_der


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows, self.description = [], None

    def execute(self, sql, params=()):
        self.conn.executed.append((sql, params))
        self.rows, cols = self.conn.responder(sql, params)
        self.description = [(c,) for c in cols]

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class FakeConn:
    def __init__(self, responder=lambda sql, params: ([], [])):
        self.responder, self.executed = responder, []

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        pass


def settings(profiles=True, sample_rows=0):
    return Settings.model_validate({
        "mstr": {"url": "https://x/api", "username": "u", "password": "p"},
        "snowflake": {"account": "a", "user": "u", "schema": "PUB", "private_key": "k"},
        "mysql": {"host": "h", "database": "d", "user": "u", "password": "p"},
        "sampling": {"profiles": profiles, "sample_rows": sample_rows},
    })


def test_view_ddl_uses_get_ddl():
    conn = FakeConn(lambda s, p: ([("create view v as select 1",)], ["x"]))
    out = SnowflakeMetadata(settings(), conn).view_ddl(("PUB", "MY_VIEW"))
    assert out == "create view v as select 1"
    sql, params = conn.executed[0]
    assert "GET_DDL('VIEW'" in sql and params == ('"PUB"."MY_VIEW"',)


def test_list_objects_and_describe():
    def resp(sql, params):
        if "information_schema.tables" in sql:
            return [("A", "BASE TABLE"), ("B", "VIEW")], []
        return [("ID", "NUMBER", "NO"), ("N", "TEXT", "YES")], []
    sf = SnowflakeMetadata(settings(), FakeConn(resp))
    objs = sf.list_objects("PUB")
    assert [(o.name, o.kind) for o in objs] == [("A", "table"), ("B", "view")]
    assert sf.describe("A") == [ColumnInfo("ID", "NUMBER", False), ColumnInfo("N", "TEXT", True)]


def test_profile_returns_aggregates_only():
    conn = FakeConn(lambda s, p: ([(5, 1, 9, 10, 8)], []))
    prof = SnowflakeMetadata(settings(), conn).profile("T", "C")
    assert (prof.distinct, prof.min, prof.max, prof.null_rate) == (5, 1, 9, 0.2)
    sql = conn.executed[0][0]
    assert "COUNT(DISTINCT" in sql and "SELECT *" not in sql and "LIMIT" not in sql


def test_profile_disabled_runs_no_query():
    conn = FakeConn()
    p = MysqlMetadata(settings(profiles=False), conn).profile("t", "c")
    assert (p.distinct, p.min, p.max, p.null_rate) == (None, None, None, None)
    assert conn.executed == []


def test_sample_disabled_by_default_returns_empty():
    conn = FakeConn()
    assert SnowflakeMetadata(settings(), conn).sample("T", 10) == []
    assert MysqlMetadata(settings(), conn).sample("t", 10) == []
    assert conn.executed == []


def test_sample_limit_capped_to_setting():
    conn = FakeConn(lambda s, p: ([(1, "a")], ["id", "n"]))
    rows = MysqlMetadata(settings(sample_rows=3), conn).sample("t", 1000)
    assert rows == [{"id": 1, "n": "a"}]
    assert conn.executed[0][0].endswith("LIMIT 3")


NASTY = ["Sales (2020)", "pct%", "order#", "a.b", "Région", "it's", 'say "hi"', "t; DROP", "t`x"]


def _my(n):
    return "`" + n.replace("`", "``") + "`"


def _sf(n):
    return '"' + n.replace('"', '""') + '"'


@pytest.mark.parametrize("name", NASTY)
def test_mysql_end_to_end_nasty_names(name):
    def resp(sql, params):
        if sql == "SHOW TABLES":
            return [(name,)], []
        if sql.startswith("DESCRIBE"):
            return [("c", "int", "YES")], []
        if "COUNT(DISTINCT" in sql:
            return [(1, 1, 1, 1, 1)], []
        return [(1,)], ["c"]
    conn = FakeConn(resp)
    m = MysqlMetadata(settings(sample_rows=2), conn)
    (t,) = m.list_tables()
    m.describe(t); m.profile(t, name); m.sample(t, 9)
    q = _my(name)
    sqls = [e[0] for e in conn.executed]
    assert sqls[1] == f"DESCRIBE {q}"
    assert sqls[2] == f"SELECT COUNT(DISTINCT {q}), MIN({q}), MAX({q}), COUNT(*), COUNT({q}) FROM {q}"
    assert sqls[3] == f"SELECT * FROM {q} LIMIT 2"


@pytest.mark.parametrize("name", NASTY)
def test_snowflake_end_to_end_nasty_names(name):
    def resp(sql, params):
        if "information_schema.tables" in sql:
            return [(name, "VIEW")], []
        if "information_schema.columns" in sql:
            return [("c", "TEXT", "YES")], []
        if "GET_DDL" in sql:
            return [("ddl",)], []
        if "COUNT(DISTINCT" in sql:
            return [(1, 1, 1, 1, 1)], []
        return [(1,)], ["c"]
    conn = FakeConn(resp)
    sf = SnowflakeMetadata(settings(sample_rows=2), conn)
    (o,) = sf.list_objects("PUB")
    assert o.name == name
    sf.describe(o.name); sf.view_ddl(o.name); sf.profile(o.name, name); sf.sample(o.name, 9)
    q = '"PUB".' + _sf(name)
    ex = conn.executed
    assert ex[1][1] == (name, "PUB")
    assert ex[2] == ("SELECT GET_DDL('VIEW', %s)", (q,))
    assert ex[3][0] == (f"SELECT COUNT(DISTINCT {_sf(name)}), MIN({_sf(name)}), MAX({_sf(name)}), "
                        f"COUNT(*), COUNT({_sf(name)}) FROM {q}")
    assert ex[4][0] == f"SELECT * FROM {q} LIMIT 2"


def test_identifier_with_semicolon_is_safely_quoted():
    assert quote_identifier("t; DROP", "`") == "`t; DROP`"
    assert quote_identifier("t; DROP", '"') == '"t; DROP"'
    assert quote_identifier('t"x', '"') == '"t""x"'
    assert quote_identifier("t`x", "`") == "`t``x`"
    conn = FakeConn(lambda s, p: ([("c", "int", "YES")], []))
    MysqlMetadata(settings(), conn).describe("t; DROP")
    assert conn.executed[0][0] == "DESCRIBE `t; DROP`"


def test_schema_qualified_parts():
    assert quote_identifier(("S", "a.b"), '"') == '"S"."a.b"'
    conn = FakeConn(lambda s, p: ([(1, 1, 1, 1, 1)], []))
    SnowflakeMetadata(settings(), conn).profile(("OTHER", "T"), "C")
    assert conn.executed[0][0].endswith('FROM "OTHER"."T"')


@pytest.mark.parametrize("bad", ["", "a\x00b", "a\nb", "a\x1fb"])
def test_control_characters_rejected(bad):
    with pytest.raises(UnsafeIdentifierError):
        quote_identifier(bad, '"')
    conn = FakeConn()
    with pytest.raises(UnsafeIdentifierError):
        MysqlMetadata(settings(sample_rows=5), conn).sample(bad, 1)
    assert conn.executed == []


def test_mysql_describe_maps_types():
    rows = [("id", "int(11)", "NO", "PRI", None, ""), ("name", "varchar(20)", "YES", "", None, "")]
    conn = FakeConn(lambda s, p: (rows, []))
    cols = MysqlMetadata(settings(), conn).describe("orders")
    assert cols == [ColumnInfo("id", "int(11)", False), ColumnInfo("name", "varchar(20)", True)]
    assert conn.executed[0][0] == "DESCRIBE `orders`"


def test_mysql_list_tables():
    conn = FakeConn(lambda s, p: ([("a",), ("b",)], []))
    assert MysqlMetadata(settings(), conn).list_tables() == ["a", "b"]


def test_only_readonly_statements():
    from mstr2pbi.sources._sql import SourceError, assert_readonly
    with pytest.raises(SourceError):
        assert_readonly("DROP TABLE x")
    with pytest.raises(SourceError):
        assert_readonly("DELETE FROM x")


def test_guard_rejects_multi_statement_and_comment_prefix():
    from mstr2pbi.sources._sql import SourceError, assert_readonly
    for bad in ["SELECT 1; DROP TABLE x", "/* x */ DROP TABLE t", "-- c\nDROP TABLE t",
                "SELECT 1;"]:
        with pytest.raises(SourceError):
            assert_readonly(bad)
    assert_readonly("SELECT * FROM `a;b` WHERE x = 'p;q'")


@pytest.mark.parametrize("passphrase", [None, "pw"])
def test_private_key_pem_to_der(passphrase):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    enc = (serialization.BestAvailableEncryption(passphrase.encode())
           if passphrase else serialization.NoEncryption())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, enc).decode()
    der = _private_key_der(pem, passphrase)
    assert serialization.load_der_private_key(der, None).private_numbers() == key.private_numbers()


def test_bad_key_error_does_not_leak():
    from mstr2pbi.sources._sql import SourceError
    with pytest.raises(SourceError) as e:
        _private_key_der("SECRETPEM", None)
    assert "SECRETPEM" not in str(e.value)
