"""Offline SQLite backup restore utility. Stop the bot before restoring."""
from __future__ import annotations

import argparse
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from config import _load_dotenv
from database import SCHEMA_VERSION


def check_database(path: Path) -> None:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        result = connection.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError(f"SQLite integrity check failed for {path.name}.")
        if int(connection.execute("PRAGMA user_version").fetchone()[0]) > SCHEMA_VERSION:
            raise RuntimeError("Backup database version is newer than this program.")
    finally:
        connection.close()


def make_backup(source: Path, destination: Path) -> None:
    src = sqlite3.connect(str(source))
    dst = sqlite3.connect(str(destination))
    try:
        src.backup(dst)
        check = dst.execute("PRAGMA integrity_check").fetchone()
        if not check or check[0] != "ok":
            raise RuntimeError("New backup failed SQLite integrity check.")
    finally:
        dst.close()
        src.close()
    os.chmod(destination, 0o600)


def main() -> None:
    _load_dotenv()
    os.umask(0o077)
    data_dir = Path(os.getenv("DATA_DIR", "./data")).expanduser().resolve()
    backup_dir = data_dir / "backups"
    active_db = data_dir / "ton_lease.sqlite3"
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(backup_dir, 0o700)

    parser = argparse.ArgumentParser(description="Create or restore TON Lease SQLite backups.")
    parser.add_argument(
        "--restore",
        metavar="BACKUP",
        help="restore a backup from the local backups directory (the bot must be stopped)",
    )
    args = parser.parse_args()

    if not args.restore:
        if not active_db.exists():
            raise SystemExit("Database does not exist yet.")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        destination = backup_dir / f"ton_lease-{stamp}.sqlite3"
        make_backup(active_db, destination)
        print(destination)
        return

    selected = Path(args.restore).expanduser().resolve()
    if selected.parent != backup_dir.resolve() or not selected.is_file():
        raise SystemExit("Choose a backup file inside the configured data/backups directory.")
    check_database(selected)
    data_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if active_db.exists():
        safety_copy = backup_dir / f"ton_lease-before-restore-{stamp}.sqlite3"
        make_backup(active_db, safety_copy)
    temporary = data_dir / "ton_lease.restore.tmp"
    source = sqlite3.connect(f"file:{selected}?mode=ro", uri=True)
    destination = sqlite3.connect(str(temporary))
    try:
        source.backup(destination)
        result = destination.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError("Restored copy failed SQLite integrity check.")
    finally:
        destination.close()
        source.close()
    os.chmod(temporary, 0o600)
    os.replace(temporary, active_db)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(active_db) + suffix)
        if sidecar.exists():
            sidecar.unlink()
    print(f"Restored {selected.name} to {active_db}")


if __name__ == "__main__":
    main()
