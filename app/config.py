"""Settings read from the environment (and a local .env file in development)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def load_env_file(path: Path | None = None) -> None:
    """Load KEY=VALUE lines from .env without overriding the real environment."""
    path = path or BASE_DIR / ".env"
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Settings:
    env: str  # "dev" or "prod"
    data_dir: Path
    timezone: str
    session_idle_minutes: int
    session_max_days: int
    # True only behind Caddy, where the client address and device name arrive in headers.
    trust_proxy: bool

    @property
    def is_prod(self) -> bool:
        return self.env == "prod"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "ridge.db"

    @property
    def cookie_name(self) -> str:
        # The __Host- prefix needs HTTPS, which local development does not have.
        return "__Host-ridge_session" if self.is_prod else "ridge_session"


def get_settings() -> Settings:
    load_env_file()
    env = os.environ.get("RIDGE_ENV", "dev").lower()
    return Settings(
        env=env,
        data_dir=Path(os.environ.get("RIDGE_DATA_DIR", str(BASE_DIR / "data"))),
        timezone=os.environ.get("RIDGE_TIMEZONE", "America/Toronto"),
        session_idle_minutes=int(os.environ.get("RIDGE_SESSION_IDLE_MINUTES", "720")),
        session_max_days=int(os.environ.get("RIDGE_SESSION_MAX_DAYS", "14")),
        trust_proxy=os.environ.get("RIDGE_TRUST_PROXY", "1" if env == "prod" else "0") == "1",
    )
