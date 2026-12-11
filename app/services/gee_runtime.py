"""Recover Earth Engine initialization independently in each API process."""
from __future__ import annotations

import logging
import threading
import time

from app.db.session import SessionLocal
from app.services import gee_service

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_last_attempt = 0.0
_RETRY_INTERVAL_SECONDS = 30.0


def ensure_initialized(app) -> bool:
    """Retry a failed process-local initialization with a bounded request rate."""
    global _last_attempt
    if getattr(app.state, 'ee_initialized', False):
        return True
    with _lock:
        if getattr(app.state, 'ee_initialized', False):
            return True
        now = time.monotonic()
        if _last_attempt and now - _last_attempt < _RETRY_INTERVAL_SECONDS:
            return False
        _last_attempt = now
        db = None
        try:
            db = SessionLocal()
            app.state.ee_initialized = bool(gee_service.initialize_ee(db))
        except Exception as exc:  # noqa: BLE001 - keep failed initialization unavailable
            logger.warning('Earth Engine initialization retry failed: %s', type(exc).__name__)
            app.state.ee_initialized = False
        finally:
            if db is not None:
                db.close()
        return bool(app.state.ee_initialized)
