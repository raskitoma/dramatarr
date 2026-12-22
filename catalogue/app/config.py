"""Runtime configuration, read from the environment."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # extra="ignore": .env also carries compose-level variables (DRAMADEX_PORT)
    # that are not application settings. Rejecting them would make the app
    # refuse to start over a value it does not need.
    model_config = SettingsConfigDict(
        env_prefix="DRAMADEX_", env_file=".env", extra="ignore"
    )

    db_url: str = "sqlite:///./data/dramadex.db"
    data_dir: Path = Path("./data")
    api_key: str = ""
    tz: str = "UTC"

    # Identify ourselves honestly: an operator who objects should be able to
    # reach us rather than having to block us.
    user_agent: str = "DramadexBot/0.1 (self-hosted metadata indexer)"

    # Cap on items ingested by a full_catalog run. 0 means uncapped.
    max_items: int = 50

    # INCREMENTAL runs skip the detail fetch for any title this source already
    # holds and saw (TitleSource.last_seen) within this many days. Without it
    # NetShort and GoodShort re-fetched their whole catalogues nightly.
    # 0 disables the skip.
    incremental_fresh_days: int = 7
    # Cap on titles fetched by one incremental run. 0 means uncapped.
    incremental_max_items: int = 250
    # Wall-clock budget per run, in seconds. A run that spends it stops
    # cooperatively and is recorded FAILED with its partial stats. 0 = unlimited.
    max_run_seconds: int = 3600
    full_max_run_seconds: int = 21600

    # Browser-backed fetching for hosts behind a Cloudflare challenge that plain
    # httpx cannot pass (reelfren.net). Requests to `browser_fetch_hosts` go to
    # the downloader service's internal `POST /api/fetch`, which fetches them
    # from inside a real Chrome session. Empty URL = disabled: every host uses
    # httpx, exactly as before. Hosts are exact names, comma-separated.
    browser_fetch_url: str = ""
    browser_fetch_key: str = ""
    browser_fetch_hosts: str = "reelfren.net,www.reelfren.net"
    # One browser request can include launching Chrome and clearing a
    # challenge, and the endpoint serialises requests, so this is generous.
    browser_fetch_timeout: float = 150.0

    # Raw response archive: how many historical payloads to keep per URL.
    archive_keep_versions: int = 1

    # Run the in-process scheduler. Turn it off to drive syncs entirely by hand.
    scheduler_enabled: bool = True
    scheduler_interval_seconds: int = 300
    # Earliest local hour a scheduled sync may start. None means "any time".
    sync_hour: int | None = 3

    # How many verified backups to keep.
    backup_keep: int = 7

    # Whether the `dedup` job MERGES or only reports. Off by default and meant to
    # stay off until a dry run has been read: a merge rewrites eleven tables and
    # retires ids the downstream app already stores, which is not something a
    # scheduled run should start doing because a container restarted.
    dedup_apply: bool = False

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def sqlite_path(self) -> Path | None:
        """Filesystem path of the SQLite database, if that is the engine."""
        if not self.db_url.startswith("sqlite"):
            return None
        return Path(self.db_url.split("sqlite:///", 1)[-1])

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "archive"

    @property
    def image_dir(self) -> Path:
        return self.data_dir / "images"

    def today(self) -> date:
        """The current run_date, in the configured timezone.

        Scheduling is capped at one run per source per job type per day, so the
        day boundary needs to be explicit rather than whatever the host thinks.
        """
        return datetime.now(ZoneInfo(self.tz)).date()


settings = Settings()
