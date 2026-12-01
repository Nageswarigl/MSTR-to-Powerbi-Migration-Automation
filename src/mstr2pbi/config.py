"""Settings loader: YAML config + *_creds.json files + env overrides."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, SecretStr, ValidationError


class MstrSettings(BaseModel):
    url: str
    username: str
    password: SecretStr
    # Project to read dossiers from (set in config.yaml under mstr:, or in the creds JSON).
    project_id: str | None = None
    # 1 = standard auth (verified on 11.3.1260); 16 = LDAP.
    login_mode: int = 1


class SnowflakeSettings(BaseModel):
    account: str
    user: str
    role: str | None = None
    warehouse: str | None = None
    database: str | None = None
    schema_: str | None = Field(default=None, alias="schema")
    private_key: SecretStr
    passphrase: SecretStr | None = None
    # seconds; optional (old creds/config files without them keep working)
    login_timeout: int = 60
    network_timeout: int = 120

    model_config = {"populate_by_name": True}


class MysqlSettings(BaseModel):
    host: str
    port: int = 3306
    database: str
    user: str
    password: SecretStr
    # seconds; keep short so an unreachable server (network/VPN/IP allow-list) fails fast
    connect_timeout: int = 10
    # seconds per read/write on an open connection (used for both); a stalled query fails
    read_timeout: int = 120


class LlmSettings(BaseModel):
    platform_url: str | None = None
    realm: str = "digitalai"
    scopes: tuple[str, ...] = ("openid", "dai-svc")
    llm_service_url: str | None = None
    account_id: str | None = None
    app_name: str | None = None
    model_name: str = "anthropic.claude-sonnet-4-6"
    temperature: float = 0
    max_completion_tokens: int = 8096
    timeout_seconds: int = 120
    max_retries: int = 3
    platform_login_id: str | None = None
    platform_login_secret: SecretStr | None = None


class SamplingSettings(BaseModel):
    profiles: bool = True
    sample_rows: int = 0


def _mask(value: Any) -> Any:
    if isinstance(value, SecretStr):
        return "***"
    if isinstance(value, dict):
        return {k: _mask(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_mask(v) for v in value]
    return value


class Settings(BaseModel):
    mstr: MstrSettings
    snowflake: SnowflakeSettings
    mysql: MysqlSettings
    llm: LlmSettings = LlmSettings()
    sampling: SamplingSettings = SamplingSettings()

    def safe_dump(self) -> dict:
        """Dump with every SecretStr replaced by '***' (None stays None)."""
        raw = {k: dict(getattr(self, k)) for k in type(self).model_fields}
        return _mask(raw)


_CREDS_SECTIONS = ("mstr", "snowflake", "mysql")


def _read_creds(creds_dir: Path, section: str) -> dict:
    path = creds_dir / f"{section}_creds.json"
    if not path.is_file():
        raise FileNotFoundError(f"Credentials file not found: {path}")
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        # do not echo file contents
        raise ValueError(f"Credentials file {path} is not valid JSON (line {exc.lineno})") from None
    if not isinstance(content, dict):
        raise ValueError(f"Credentials file {path} must contain a JSON object")
    return content


def load_settings(config_path: Path, creds_dir: Path | None = None) -> Settings:
    config_path = Path(config_path)
    data: dict[str, Any] = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    creds_dir = Path(creds_dir) if creds_dir else config_path.resolve().parent
    for section in _CREDS_SECTIONS:
        merged = _read_creds(creds_dir, section)
        merged.update(data.get(section) or {})  # yaml may override
        data[section] = merged
    env_id = os.environ.get("PLATFORM_LOGIN_ID")
    if env_id:
        data.setdefault("llm", {})["platform_login_id"] = env_id
    env_secret = os.environ.get("PLATFORM_LOGIN_SECRET")
    if env_secret:
        data.setdefault("llm", {})["platform_login_secret"] = env_secret
    try:
        return Settings.model_validate(data)
    except ValidationError as err:
        # never include input values: they contain secrets
        problems = "; ".join(
            f"{'.'.join(str(x) for x in e['loc'])} ({e['type']})" for e in err.errors()
        )
        raise ValueError(
            f"Invalid settings (sections read from {config_path} and "
            f"{{mstr,snowflake,mysql}}_creds.json in {creds_dir}): {problems}"
        ) from None
