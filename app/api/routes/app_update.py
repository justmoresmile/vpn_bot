import json
import os
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel

router = APIRouter(prefix="/app", tags=["App Update"])

PlatformName = Literal["android", "ios", "windows"]


class AppUpdateResponse(BaseModel):
    platform: PlatformName
    latest_version: str
    latest_build: int
    min_supported_build: int
    update_available: bool
    force_update: bool
    download_url: str | None = None
    sha256: str | None = None
    changelog: list[str] = []


def _parse_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_changelog(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [
            part.strip()
            for part in value.replace("\\n", "\n").splitlines()
            if part.strip()
        ]
    return []


def _load_release_manifest() -> dict[str, Any]:
    manifest_path = Path(
        os.getenv("APP_RELEASES_FILE", "app_releases.json")
    )
    if not manifest_path.is_file():
        return {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _platform_config(platform: PlatformName) -> dict[str, Any]:
    manifest = _load_release_manifest()
    file_cfg = manifest.get(platform)
    cfg: dict[str, Any] = dict(file_cfg) if isinstance(file_cfg, dict) else {}

    prefix = f"APP_{platform.upper()}_"
    env_version = os.getenv(f"{prefix}LATEST_VERSION")
    env_build = os.getenv(f"{prefix}LATEST_BUILD")
    env_min_build = os.getenv(f"{prefix}MIN_BUILD")
    env_url = os.getenv(f"{prefix}DOWNLOAD_URL") or os.getenv(f"{prefix}APK_URL")
    env_sha256 = os.getenv(f"{prefix}SHA256") or os.getenv(f"{prefix}APK_SHA256")
    env_changelog = os.getenv(f"{prefix}CHANGELOG")

    if env_version:
        cfg["latest_version"] = env_version.strip()
    if env_build:
        cfg["latest_build"] = _parse_int(env_build, cfg.get("latest_build", 0))
    if env_min_build:
        cfg["min_supported_build"] = _parse_int(
            env_min_build, cfg.get("min_supported_build", 0)
        )
    if env_url:
        cfg["download_url"] = env_url.strip()
    if env_sha256:
        cfg["sha256"] = env_sha256.strip().lower()
    if env_changelog:
        cfg["changelog"] = _parse_changelog(env_changelog)

    return cfg


@router.get("/update", response_model=AppUpdateResponse)
async def check_app_update(
    platform: PlatformName = Query(default="android"),
    version_code: int = Query(default=1, ge=0),
) -> AppUpdateResponse:
    cfg = _platform_config(platform)
    latest_build = _parse_int(cfg.get("latest_build"), 1)
    min_supported_build = _parse_int(cfg.get("min_supported_build"), 1)
    latest_version = str(cfg.get("latest_version") or "1.0.0")
    download_url = cfg.get("download_url")
    if isinstance(download_url, str):
        download_url = download_url.strip() or None
    else:
        download_url = None
    sha256 = cfg.get("sha256")
    if isinstance(sha256, str):
        sha256 = sha256.strip().lower() or None
    else:
        sha256 = None

    has_url = bool(download_url and download_url.startswith("https://"))
    update_available = has_url and latest_build > version_code
    force_update = update_available and version_code < min_supported_build

    return AppUpdateResponse(
        platform=platform,
        latest_version=latest_version,
        latest_build=latest_build,
        min_supported_build=min_supported_build,
        update_available=update_available,
        force_update=force_update,
        download_url=download_url if has_url else None,
        sha256=sha256,
        changelog=_parse_changelog(cfg.get("changelog")),
    )
