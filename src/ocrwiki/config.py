"""Settings loaded from environment variables."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


class ConfigError(Exception):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    secret_key: str
    anthropic_api_key: str | None
    extract_model: str
    write_model: str
    data_dir: Path
    data_remote: str | None
    insecure_cookies: bool
    # proxies whose X-Forwarded-For uvicorn trusts (comma-separated IPs/CIDRs, or *)
    forwarded_allow_ips: str = "127.0.0.1"

    @property
    def state_dir(self) -> Path:
        return self.data_dir / ".ocrwiki"

    @property
    def app_db_path(self) -> Path:
        return self.state_dir / "app.db"

    @property
    def index_db_path(self) -> Path:
        return self.state_dir / "index.db"

    @property
    def staging_dir(self) -> Path:
        return self.state_dir / "staging"


def load_settings(env: Mapping[str, str] = os.environ) -> Settings:
    secret_key = env.get("SECRET_KEY", "")
    if not secret_key:
        raise ConfigError("SECRET_KEY must be set")
    return Settings(
        secret_key=secret_key,
        anthropic_api_key=env.get("ANTHROPIC_API_KEY") or None,
        extract_model=env.get("EXTRACT_MODEL") or "claude-haiku-5-5",
        write_model=env.get("WRITE_MODEL") or "claude-sonnet-5-5",
        data_dir=Path(env.get("DATA_DIR") or "/data"),
        data_remote=env.get("DATA_REMOTE") or None,
        insecure_cookies=env.get("OCRWIKI_INSECURE_COOKIES") == "1",
        forwarded_allow_ips=env.get("FORWARDED_ALLOW_IPS") or "127.0.0.1",
    )
