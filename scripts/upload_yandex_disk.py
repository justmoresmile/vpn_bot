#!/usr/bin/env python3
"""
Upload JustVPN backup files to Yandex Disk via WebDAV (app password) or OAuth REST API.

Reads credentials from /root/.justvpn-backup.env (or environment):
  YANDEX_DISK_USER=just-cdn@yandex.ru
  YANDEX_DISK_WEBDAV_PASSWORD=<app password for Файлы/WebDAV>
  YANDEX_DISK_REMOTE_DIR=/JustVPN-Backups
  # Optional alternative:
  YANDEX_DISK_OAUTH_TOKEN=<oauth token>

Usage:
  python3 upload_yandex_disk.py --remote-subdir daily/20261225-110000 /path/file1 /path/file2
  python3 upload_yandex_disk.py --test
"""
import argparse
import os
import sys
from pathlib import Path
from urllib.parse import quote

import httpx

ENV_FILE = Path(os.getenv("JUSTVPN_BACKUP_ENV", "/root/.justvpn-backup.env"))


def load_env() -> dict[str, str]:
    cfg = dict(os.environ)
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def _webdav_mkcol_recursive(client: httpx.Client, remote_path: str) -> None:
    parts = [p for p in remote_path.strip("/").split("/") if p]
    current = ""
    for part in parts:
        current += "/" + quote(part)
        resp = client.request("MKCOL", f"https://webdav.yandex.ru{current}")
        # 201 Created, 405 Method Not Allowed (already exists), 301/200 OK
        if resp.status_code not in (200, 201, 301, 405):
            raise RuntimeError(f"WebDAV MKCOL {current} failed: HTTP {resp.status_code}")


def upload_via_webdav(
    user: str,
    password: str,
    base_dir: str,
    subdir: str,
    files: list[Path],
    test_only: bool = False,
) -> None:
    remote_dir = "/" + "/".join(
        p for p in (base_dir.strip("/"), subdir.strip("/")) if p
    )
    with httpx.Client(auth=(user, password), timeout=120.0, follow_redirects=True) as client:
        _webdav_mkcol_recursive(client, remote_dir)
        if test_only:
            print(f"YANDEX_DISK_WEBDAV_OK dir={remote_dir}")
            return
        for path in files:
            if not path.is_file():
                continue
            target = f"https://webdav.yandex.ru{remote_dir}/{quote(path.name)}"
            with path.open("rb") as fh:
                resp = client.put(target, content=fh)
            if resp.status_code not in (200, 201, 204):
                raise RuntimeError(f"WebDAV PUT {path.name} failed: HTTP {resp.status_code}")
            print(f"UPLOADED {path.name} -> {remote_dir}/{path.name} ({path.stat().st_size} bytes)")


def _oauth_mkdir_recursive(client: httpx.Client, remote_path: str) -> None:
    parts = [p for p in remote_path.strip("/").split("/") if p]
    current = ""
    for part in parts:
        current += "/" + part
        resp = client.put(
            "https://cloud-api.yandex.net/v1/disk/resources",
            params={"path": current},
        )
        if resp.status_code not in (201, 409):
            raise RuntimeError(f"OAuth MKDIR {current} failed: HTTP {resp.status_code}")


def upload_via_oauth(
    token: str,
    base_dir: str,
    subdir: str,
    files: list[Path],
    test_only: bool = False,
) -> None:
    remote_dir = "/" + "/".join(
        p for p in (base_dir.strip("/"), subdir.strip("/")) if p
    )
    headers = {"Authorization": f"OAuth {token}"}
    with httpx.Client(headers=headers, timeout=120.0, follow_redirects=True) as client:
        _oauth_mkdir_recursive(client, remote_dir)
        if test_only:
            print(f"YANDEX_DISK_OAUTH_OK dir={remote_dir}")
            return
        for path in files:
            if not path.is_file():
                continue
            remote_file = f"{remote_dir}/{path.name}"
            meta = client.get(
                "https://cloud-api.yandex.net/v1/disk/resources/upload",
                params={"path": remote_file, "overwrite": "true"},
            )
            meta.raise_for_status()
            href = meta.json()["href"]
            with path.open("rb") as fh:
                put_resp = httpx.put(href, content=fh, timeout=180.0)
            if put_resp.status_code not in (200, 201, 202):
                raise RuntimeError(f"OAuth PUT {path.name} failed: HTTP {put_resp.status_code}")
            print(f"UPLOADED {path.name} -> {remote_file} ({path.stat().st_size} bytes)")


def upload_files(subdir: str, file_paths: list[str], test_only: bool = False) -> bool:
    cfg = load_env()
    base_dir = cfg.get("YANDEX_DISK_REMOTE_DIR", "/JustVPN-Backups").strip() or "/JustVPN-Backups"
    token = cfg.get("YANDEX_DISK_OAUTH_TOKEN", "").strip()
    user = cfg.get("YANDEX_DISK_USER", "").strip()
    pwd = cfg.get("YANDEX_DISK_WEBDAV_PASSWORD", "").strip()
    files = [Path(p) for p in file_paths]

    if token:
        upload_via_oauth(token, base_dir, subdir, files, test_only=test_only)
        return True
    if user and pwd:
        upload_via_webdav(user, pwd, base_dir, subdir, files, test_only=test_only)
        return True
    if test_only:
        print("YANDEX_DISK_NOT_CONFIGURED (missing /root/.justvpn-backup.env)")
        return False
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload JustVPN backups to Yandex Disk")
    parser.add_argument("--remote-subdir", default="", help="Subdirectory inside YANDEX_DISK_REMOTE_DIR")
    parser.add_argument("--test", action="store_true", help="Verify Yandex Disk access without uploading files")
    parser.add_argument("files", nargs="*", help="Local files to upload")
    args = parser.parse_args()
    try:
        ok = upload_files(args.remote_subdir, args.files, test_only=args.test)
        if args.test and not ok:
            sys.exit(2)
    except Exception as exc:
        print(f"YANDEX_DISK_ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
