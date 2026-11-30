"""Small flushed startup/shutdown journal; no capture, configuration or polling.

Normal problem events use the asynchronous ProblemsService. These few boundary
records must survive an event loop that is stopping or a late Python finalizer.

New records use one owned slot, ``events-qt-lifecycle-ring.jsonl``, and its
previous generation. Each file is at most 1 MiB. Windows recycles that pair
through the shared diagnostic owner; other platforms stop accepting writes
once both files are full. Historical ``events-qt-lifecycle-<pid>.jsonl`` files
and their ``.1`` backups are not adopted or deleted.

The shared writer keeps schema fields only. Stage, exit code, known pool
counts, thread idents and allowlisted thread roles stay. Other thread names
and pool keys are not stored as text.
"""
from datetime import datetime, timezone
import os
from pathlib import Path
import threading

BOUNDARY_LOG = "events-qt-lifecycle-ring.jsonl"
FILE_LIMIT = 1024 * 1024
_EVENT_KEYS = ("stage", "sourceCommit", "buildFingerprint", "closing", "closeReady",
               "hookRunning", "pendingWrites", "exitCode", "reason")
_POOL_KEYS = ("session", "resources", "settings", "privateEvidence")


class LifecycleJournal:
    def __init__(self, work_root):
        logical = Path(work_root) / "nightmare-live" / BOUNDARY_LOG
        from diagnostic_storage import slot_path
        self.path = slot_path(logical, "boundary")

    def record_event(self, event):
        try:
            if not isinstance(event, dict):
                return
            row = {key: event[key] for key in _EVENT_KEYS if key in event}
            pools = event.get("pools")
            if isinstance(pools, dict):
                kept, extra = {}, []
                for key, value in list(pools.items())[:16]:
                    if type(value) is not int or value < 0 or value > 1_000_000:
                        continue
                    if key in _POOL_KEYS:
                        kept[key] = value
                    else:
                        extra.append(value)
                if kept:
                    row["pools"] = kept
                if extra:
                    row["writerActiveThreads"] = extra[:16]
            threads = []
            for thread in threading.enumerate()[:16]:
                name = thread.name if isinstance(thread.name, str) else ""
                threads.append(dict(ident=thread.ident, daemon=bool(thread.daemon),
                                     thread_name_prefix=name[:80]))
            row.update(time=datetime.now(timezone.utc).isoformat(), event="qt-lifecycle",
                       processId=os.getpid(), pythonThreads=threads)
            from diagnostic_storage import append_record
            append_record(self.path, row, file_limit=FILE_LIMIT)
        except Exception:
            pass  # Diagnostics cannot prevent normal shutdown.
