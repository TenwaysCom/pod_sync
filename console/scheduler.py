from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone

from console.repository import HONG_KONG, due_sites
from console.retention import purge_reconciliation_history
from console.sync_service import trigger_sync


class ConsoleScheduler:
    """Fire the daily pipeline at the time stored for each site."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        if os.environ.get("POD_SYNC_DISABLE_SCHEDULER") == "1":
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="pod-sync-scheduler", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=2)

    def _loop(self) -> None:
        last_purged_on = None
        while not self._stop.is_set():
            try:
                # Retention deletes multi-hundred-MB run directories; scanning
                # and removing them every 20s needlessly stalls the scheduler.
                today = datetime.now(HONG_KONG).date()
                if last_purged_on != today:
                    purge_reconciliation_history()
                    last_purged_on = today
                now = datetime.now(timezone.utc)
                for site_code in due_sites(now):
                    try:
                        trigger_sync(site_code, connector_id=None, trigger="schedule")
                    except (RuntimeError, KeyError):
                        continue
            except Exception:
                pass
            if self._stop.wait(20):
                break
