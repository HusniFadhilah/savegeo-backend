"""Seal legacy plaintext secrets in system_config (finding R-9).

    python -m scripts.encrypt_config_secrets           # dry run: counts only
    python -m scripts.encrypt_config_secrets --apply   # seal, verify, commit

Idempotent. Each value is sealed, opened again, and compared before the row is
updated; the whole run is one transaction, so a failure changes nothing. Output
contains key names and counts only, never values.
"""
from __future__ import annotations

import argparse
import hashlib
import sys

from app.core import config_secrets
from app.core.default_configs import is_sensitive_config_key
from app.db.models.system_config import SystemConfig
from app.db.session import SessionLocal


def run(db, *, apply: bool) -> dict:
    rows = db.query(SystemConfig).order_by(SystemConfig.key).all()
    summary = {"sealed_already": 0, "plaintext": 0, "empty": 0, "converted": 0, "keys_converted": []}
    for row in rows:
        if not is_sensitive_config_key(row.key):
            continue
        stored = row.value_stored
        if not stored:
            summary["empty"] += 1
        elif config_secrets.is_sealed(stored):
            summary["sealed_already"] += 1
        else:
            summary["plaintext"] += 1
            if apply:
                sealed = config_secrets.seal(row.key, stored)
                if not config_secrets.is_sealed(sealed):
                    raise RuntimeError("Penyegelan tidak dapat dilakukan: keyring enkripsi belum dikonfigurasi.")
                reopened = config_secrets.unseal(row.key, sealed)
                if hashlib.sha256((reopened or "").encode()).digest() != hashlib.sha256(stored.encode()).digest():
                    raise RuntimeError(f"Verifikasi gagal untuk {row.key}; tidak ada yang diubah.")
                row.value_stored = sealed
                summary["converted"] += 1
                summary["keys_converted"].append(row.key)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    db = SessionLocal()
    try:
        summary = run(db, apply=args.apply)
        if args.apply:
            db.commit()
        else:
            db.rollback()
    except Exception as exc:  # noqa: BLE001 - report without echoing values
        db.rollback()
        print(f"GAGAL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        db.close()
    print(("DITERAPKAN " if args.apply else "SIMULASI ") + str(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
