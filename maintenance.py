"""Verified database snapshots. Never restore over the configured database."""
import argparse
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile

from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parent


def copy_sqlite(source, destination):
    if not source.is_file():
        raise FileNotFoundError(source)
    if destination.exists():
        raise FileExistsError(destination)
    with sqlite3.connect(source.resolve().as_uri()+"?mode=ro", uri=True) as original:
        with sqlite3.connect(destination) as target:
            original.backup(target)
            if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("SQLite integrity check failed")
            if not target.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='items'").fetchone():
                raise RuntimeError("Missing inventory table")
    target.close()
    original.close()


def checksum(path):
    with path.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def snapshot(url, folder):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    sqlite = url.get_backend_name() == "sqlite"
    target = folder / (stamp + (".sqlite3" if sqlite else ".dump"))
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        partial = Path(temp)/"backup"
        if sqlite:
            source = ROOT / "instance" / url.database
            copy_sqlite(source, partial)
            copy_sqlite(partial, Path(temp)/"restore.sqlite3")
        elif url.get_backend_name() == "postgresql":
            env = dict(os.environ)
            for key, value in (("PGHOST",url.host), ("PGPORT",url.port), ("PGUSER",url.username),
                               ("PGPASSWORD",url.password), ("PGDATABASE",url.database)):
                if value is not None:
                    env[key] = str(value)
            for key in ("sslmode","sslrootcert","channel_binding","options"):
                if key in url.query:
                    env["PG"+key.upper()] = url.query[key]
            subprocess.run(["pg_dump","-w","-Fc","-f",str(partial)],env=env,check=True,timeout=3600)
            subprocess.run(["pg_restore","-f",os.devnull,str(partial)],check=True,timeout=3600)
        else:
            raise ValueError("Expected SQLite or PostgreSQL")
        digest = checksum(partial)
        partial.rename(target)
        target.with_suffix(".sha256").write_text(digest+"\n", encoding="ascii")
    return target


def restore_copy(source, target):
    if checksum(source) != source.with_suffix(".sha256").read_text().strip():
        raise ValueError("Backup checksum mismatch")
    if source.suffix != ".sqlite3":
        raise ValueError("Use pg_restore into a separate database for PostgreSQL archives")
    copy_sqlite(source, target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--restore-copy", nargs=2, type=Path, metavar=("SOURCE","NEW_FILE"))
    args = parser.parse_args()
    if args.restore_copy:
        restore_copy(*args.restore_copy)
    else:
        from config import Config
        print(snapshot(make_url(Config.SQLALCHEMY_DATABASE_URI),
                       Path(os.getenv("BACKUP_DIR", ROOT / "instance" / "backups"))))
