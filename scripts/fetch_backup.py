"""Writes a database dump from R2 to stdout (for restores and the restore drill).

    python scripts/fetch_backup.py --list            # dumps in R2, newest last
    python scripts/fetch_backup.py > db.archive.gz   # newest dump
    python scripts/fetch_backup.py --key backups/dropforge-2026-11-27.archive.gz > db.archive.gz
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import storage  # noqa: E402

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--list", action="store_true")
    p.add_argument("--key")
    a = p.parse_args()
    if not storage.r2_ready():
        sys.exit("R2 isn't configured (R2_* variables)")
    b = os.environ["R2_BUCKET"]
    dumps = sorted(storage.r2_list(b, "backups/"), key=lambda o: o["LastModified"])
    if a.list:
        for o in dumps:
            print(f'{o["Key"]}\t{o["Size"] / 1e6:.1f} MB\t{o["LastModified"]:%Y-%m-%d %H:%M}', file=sys.stderr)
        sys.exit(0)
    key = a.key or (dumps[-1]["Key"] if dumps else None)
    if not key:
        sys.exit("No dumps in R2 yet")
    print(f"fetching {key}", file=sys.stderr)
    storage.client().download_fileobj(b, key, sys.stdout.buffer)
