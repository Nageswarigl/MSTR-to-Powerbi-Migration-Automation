"""Live, read-only smoke checks of Snowflake and MySQL. Opt-in: ``pytest -m live``.

Reads ``*_creds.json`` from ``$MSTR2PBI_CREDS_DIR`` (default: the repo's parent folder)
through ``load_settings``. Only lists tables/views and describes one; prints nothing.
"""
import os
from pathlib import Path

import pytest

from mstr2pbi.config import load_settings
from mstr2pbi.sources.mysql import MysqlMetadata
from mstr2pbi.sources.snowflake import SnowflakeMetadata

pytestmark = pytest.mark.live
CREDS = Path(os.environ.get("MSTR2PBI_CREDS_DIR", Path(__file__).resolve().parents[2]))


@pytest.fixture(scope="module")
def settings(tmp_path_factory):
    if not (CREDS / "snowflake_creds.json").is_file() or not (CREDS / "mysql_creds.json").is_file():
        pytest.skip("creds not available")
    cfg = tmp_path_factory.mktemp("cfg") / "config.yaml"
    cfg.write_text("{}\n")
    return load_settings(cfg, creds_dir=CREDS)


def test_snowflake_list_and_describe(settings):
    sf = SnowflakeMetadata(settings)
    try:
        objs = sf.list_objects(settings.snowflake.schema_)
        if objs:
            assert sf.describe(objs[0].name)
    finally:
        sf.close()


def test_mysql_list_and_describe(settings):
    my = MysqlMetadata(settings)
    try:
        tables = my.list_tables()
        if tables:
            assert my.describe(tables[0])
    finally:
        my.close()
