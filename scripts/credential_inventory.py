"""Read-only credential inventory (finding R-9).

    python -m scripts.credential_inventory [--max-age-days 180] [--json]

Lists every credential the application stores or reads, with its location,
protection state, age, and what to do next. It prints names, states, and dates
only; no secret value, length, or fingerprint ever leaves this process.

States:  sealed      encrypted at rest with the operator keyring
         plaintext   stored readable (migrate with scripts.encrypt_config_secrets
                     or the GEE credential rotation in app.services.storage_service)
         env         supplied through the environment, outside the database
         missing     referenced but absent
Actions: ok | migrate_required | rotate_recommended (older than --max-age-days)
         | provider_rotation_required (manual: only the provider can reissue it)
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys

from app.core import config_secrets, secret_encryption
from app.core.default_configs import is_sensitive_config_key
from app.db.models.gee_credential import GEECredential
from app.db.models.system_config import SystemConfig

_ENV_SECRET = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)", re.I)
_URL_WITH_PASSWORD = re.compile(r"^[a-z][a-z0-9+.-]*://[^/\s:@]+:[^@\s]+@", re.I)
_ENV_IGNORE = {"SECRET_ENCRYPTION_ACTIVE_KEY_ID", "SECRET_ENCRYPTION_KEYS_FILE"}


def _age_days(moment: dt.datetime | None, now: dt.datetime) -> int | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=dt.UTC)
    return max(0, (now - moment).days)


def _action(state: str, age: int | None, max_age: int) -> str:
    if state == "plaintext":
        return "migrate_required"
    if age is not None and age > max_age:
        # Provider-issued keys can only be reissued by the provider's account owner.
        return "provider_rotation_required"
    return "ok"


def config_rows(db, now: dt.datetime, max_age: int) -> list[dict]:
    rows = []
    for row in db.query(SystemConfig).order_by(SystemConfig.key).all():
        if not is_sensitive_config_key(row.key):
            continue
        stored = row.value_stored
        if not stored:
            continue  # nothing configured, nothing to protect
        state = "sealed" if config_secrets.is_sealed(stored) else "plaintext"
        age = _age_days(row.updated_at, now)
        rows.append({"kind": "system_config", "name": row.key, "state": state, "age_days": age,
                     "action": _action(state, age, max_age)})
    return rows


def gee_rows(db, now: dt.datetime, max_age: int, read_object=None) -> list[dict]:
    if read_object is None:
        from app.services import storage_service
        read_object = storage_service._read_object
    rows = []
    for cred in db.query(GEECredential).order_by(GEECredential.id).all():
        try:
            state = "sealed" if read_object(cred.bucket_path).startswith(secret_encryption.MAGIC) else "plaintext"
        except Exception:  # noqa: BLE001 - report the state, never the error text
            state = "missing"
        age = _age_days(cred.uploaded_at, now)
        action = "provider_rotation_required" if state == "missing" else _action(state, age, max_age)
        rows.append({"kind": "gee_service_account", "name": f"#{cred.id} {cred.label}", "state": state,
                     "age_days": age, "active": bool(cred.is_active),
                     "last_check_status": cred.last_check_status, "action": action})
    return rows


def env_rows(environ=None) -> list[dict]:
    environ = os.environ if environ is None else environ
    rows = []
    for name in sorted(environ):
        value = environ[name]
        embedded = bool(_URL_WITH_PASSWORD.match(value or ""))
        if not value or name in _ENV_IGNORE or not (_ENV_SECRET.search(name) or embedded):
            continue
        rows.append({"kind": "environment", "name": name, "state": "env", "age_days": None,
                     "embedded_credential_in_url": embedded, "action": "ok"})
    return rows


def build(db, *, max_age: int = 180, now: dt.datetime | None = None, read_object=None, environ=None) -> dict:
    now = now or dt.datetime.now(dt.UTC)
    items = config_rows(db, now, max_age) + gee_rows(db, now, max_age, read_object) + env_rows(environ)
    summary: dict[str, int] = {}
    for item in items:
        summary[item["action"]] = summary.get(item["action"], 0) + 1
    return {"generated_at": now.isoformat(timespec="seconds"), "max_age_days": max_age,
            "total": len(items), "summary": summary, "items": items}


def render_table(report: dict) -> str:
    lines = [f"Inventaris kredensial {report['generated_at']} (batas umur {report['max_age_days']} hari)",
             f"{'jenis':<20} {'nama':<42} {'status':<10} {'umur(h)':>8}  tindakan"]
    for item in report["items"]:
        age = "-" if item["age_days"] is None else str(item["age_days"])
        lines.append(f"{item['kind']:<20} {item['name'][:42]:<42} {item['state']:<10} {age:>8}  {item['action']}")
    lines.append("Ringkasan: " + json.dumps(report["summary"], sort_keys=True))
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-age-days", type=int, default=180)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    from app.db.session import SessionLocal
    db = SessionLocal()
    try:
        report = build(db, max_age=args.max_age_days)
    finally:
        db.close()
    print(json.dumps(report, indent=2) if args.json else render_table(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
