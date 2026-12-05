"""Create and inspect a loopback-only pre-release PostgreSQL custom backup."""
from __future__ import annotations

import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.engine import make_url

from app.core.config import get_settings
from scripts.audit_model_recovery import digest, dump


def main():
    settings = get_settings()
    url = make_url(settings.database_url)
    if settings.app_env != "development" or url.host not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Only local development backup is allowed")
    pg_dump = shutil.which("pg_dump")
    pg_restore = shutil.which("pg_restore")
    if not pg_dump or not pg_restore:
        raise ValueError("PostgreSQL backup tools are required")
    folder = Path("var/model_recovery/backups")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"pre_release_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.dump"
    if target.exists():
        raise ValueError("Backup exists")
    environment = dict(os.environ)
    environment["PGPASSWORD"] = url.password or ""
    environment["PGCONNECT_TIMEOUT"] = "15"
    args = [pg_dump, "-h", url.host, "-p", str(url.port or 5432), "-U", url.username or "postgres",
            "-d", url.database, "--format=custom", "--file", str(target)]
    subprocess.run(args, env=environment, check=True, capture_output=True)
    listing = subprocess.run([pg_restore, "--list", str(target)], check=True, capture_output=True)
    if not target.is_file() or target.stat().st_size == 0 or b"TABLE" not in listing.stdout:
        raise ValueError("Backup inspection failed")
    result = {"path": str(target.resolve()), "sha256": digest(target), "bytes": target.stat().st_size,
              "pg_restore_list_pass": True, "restore_executed": False, "database_host": url.host,
              "created_at": datetime.now(UTC).isoformat()}
    dump(folder / "latest.json", result)
    print(f"Local pre-release backup inspected: {target.name}, {result['bytes']} bytes")


if __name__ == "__main__":
    main()
