import json

import pytest

from mstr2pbi.config import load_settings

FAKE = {
    "mstr": {"url": "https://mstr.example/api", "username": "u1", "password": "pw-mstr"},
    "snowflake": {
        "account": "acct", "user": "su", "role": "r", "warehouse": "w",
        "database": "d", "schema": "s", "private_key": "KEYDATA", "passphrase": "hunter2",
    },
    "mysql": {"host": "db.example", "port": 3307, "database": "m", "user": "mu", "password": "pw-my"},
}
YAML = """
llm:
  platform_url: https://platform.example
  llm_service_url: https://llm.example
  account_id: acc
  app_name: app
  timeout_seconds: 60
  max_retries: 2
"""


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.delenv("PLATFORM_LOGIN_SECRET", raising=False)
    for name, data in FAKE.items():
        (tmp_path / f"{name}_creds.json").write_text(json.dumps(data))
    cfg = tmp_path / "config.yaml"
    cfg.write_text(YAML)
    return tmp_path, cfg


def test_load_settings_reads_creds_files(setup):
    d, cfg = setup
    s = load_settings(cfg, creds_dir=d)
    assert s.mysql.host == "db.example"
    assert s.mysql.port == 3307
    assert s.mstr.username == "u1"
    assert s.snowflake.passphrase.get_secret_value() == "hunter2"
    assert s.llm.model_name == "anthropic.claude-sonnet-4-6"
    assert s.sampling.profiles is True


def test_env_overrides_secret(setup, monkeypatch):
    d, cfg = setup
    monkeypatch.setenv("PLATFORM_LOGIN_SECRET", "from-env")
    s = load_settings(cfg, creds_dir=d)
    assert s.llm.platform_login_secret.get_secret_value() == "from-env"


def test_safe_dump_masks_secrets(setup):
    d, cfg = setup
    s = load_settings(cfg, creds_dir=d)
    dumped = json.dumps(s.safe_dump())
    for secret in ("hunter2", "pw-mstr", "pw-my", "KEYDATA"):
        assert secret not in dumped
    assert "***" in dumped


def test_missing_creds_file_error_names_file_not_contents(setup):
    d, cfg = setup
    (d / "mysql_creds.json").unlink()
    with pytest.raises(FileNotFoundError) as e:
        load_settings(cfg, creds_dir=d)
    assert "mysql_creds.json" in str(e.value)
    assert "pw-my" not in str(e.value)


def test_validation_error_does_not_leak_secrets(setup):
    d, cfg = setup
    bad = dict(FAKE["mysql"])
    del bad["host"]
    bad["password"] = "LEAKME-sibling"
    (d / "mysql_creds.json").write_text(json.dumps(bad))
    with pytest.raises(ValueError) as e:
        load_settings(cfg, creds_dir=d)
    msg = str(e.value)
    assert "LEAKME-sibling" not in msg
    assert "input_value" not in msg
    assert "mysql" in msg and "host" in msg


def test_non_object_creds_file_raises_clear_error(setup):
    d, cfg = setup
    (d / "mstr_creds.json").write_text(json.dumps(["secret-in-list"]))
    with pytest.raises(ValueError) as e:
        load_settings(cfg, creds_dir=d)
    assert "mstr_creds.json" in str(e.value)
    assert "secret-in-list" not in str(e.value)
