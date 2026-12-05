from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

# Runtime data (job storage, logs, library snapshots, media) lives on the
# external Mote volume so the checkout stays small. A missing volume must fail
# loudly instead of silently writing into the repository.
DEFAULT_DATA_ROOT = Path("/Volumes/Mote/happy-bear-data")


def data_root() -> Path:
    configured = os.environ.get("HAPPYBEAR_DATA_ROOT")
    return (Path(configured).expanduser() if configured else DEFAULT_DATA_ROOT).resolve()


def require_data_root() -> Path:
    root = data_root()
    if not root.is_dir():
        raise RuntimeError(
            f"数据目录不可用：{root}（外置卷未挂载？）请挂载卷或设置 HAPPYBEAR_DATA_ROOT"
        )
    return root


@dataclass(frozen=True)
class Settings:
    token: str
    storage_dir: Path
    database_url: str


def load_settings() -> Settings:
    token = os.environ.get("REMOTE_JOBS_TOKEN")
    if not token:
        raise RuntimeError("REMOTE_JOBS_TOKEN is required")

    configured_storage = os.environ.get("REMOTE_JOBS_STORAGE")
    if configured_storage:
        storage_dir = Path(configured_storage).expanduser().resolve()
    else:
        storage_dir = require_data_root() / "storage"
    database_url = os.environ.get("REMOTE_JOBS_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("REMOTE_JOBS_DATABASE_URL is required")

    storage_dir.mkdir(parents=True, exist_ok=True)

    return Settings(token=token, storage_dir=storage_dir, database_url=database_url)
