"""Keep the named Baidu Job queryable across Worker loss; never stop or finish a job here."""

from functools import lru_cache
import logging
import os
import threading

from sqlalchemy import case, select, text

from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.windows import boot_id, process_creation

log = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _user():
    import win32api
    import win32security as security

    token = security.OpenProcessToken(win32api.GetCurrentProcess(), 8)
    try:
        return security.ConvertSidToStringSid(
            security.GetTokenInformation(token, security.TokenUser)[0]
        )
    finally:
        token.Close()


def _event(database):
    return f"Local\\UploadPlatform-Observe-{_user()}-{database.deployment_id}"


def retain_job(database, attempt_id):
    """Signal the API after the identity transaction, before resuming the suspended host."""
    if not getattr(database, "deployment_id", None):
        return
    import pywintypes
    import win32event as events

    signal = ack = None
    try:
        name = _event(database)
        signal = events.OpenEvent(events.EVENT_MODIFY_STATE, False, name)
        ack = events.CreateEvent(None, False, False, name + "-" + attempt_id)
        events.SetEvent(signal)
        if events.WaitForSingleObject(ack, 1000) != events.WAIT_OBJECT_0:
            log.warning("Independent Job observer timed out for %s", attempt_id)
    except (pywintypes.error, OSError) as exc:
        log.debug("Job observer unavailable: %s", exc.winerror)
    finally:
        if ack:
            ack.Close()
        if signal:
            signal.Close()


class JobObserver:
    """One event per deployment. The database is the only source of process identities."""

    def __init__(self, database):
        self.database = database
        self.handles = {}
        self.stopped = False
        self.thread = None

    def start(self):
        if os.name != "nt" or not (self.database.config.baidu or self.database.config.gdrive):
            return
        import pywintypes
        import win32event as events

        try:
            self.name = _event(self.database)
            self.signal = events.CreateEvent(None, False, True, self.name)
        except (pywintypes.error, OSError):
            log.exception("Cannot start independent Job observation")
            return
        self.thread = threading.Thread(target=self._watch, daemon=True, name="baidu-jobs")
        self.thread.start()

    def close(self):
        if self.thread is not None:
            import win32event as events

            self.stopped = True
            events.SetEvent(self.signal)
            self.thread.join()
            self.signal.Close()
            for identifier in list(self.handles):
                self._release(identifier)

    def _release(self, identifier):
        for handle in self.handles.pop(identifier):
            handle.Close()

    def _watch(self):
        import win32event as events

        while not self.stopped:
            signal = events.WaitForSingleObject(
                self.signal, 5000 if self.handles else events.INFINITE
            )
            if self.stopped:
                return
            try:
                self._refresh(signal == events.WAIT_OBJECT_0)
            except Exception:
                log.exception("Cannot refresh independent Job handles")

    def _refresh(self, notified):
        import pywintypes
        import win32api
        import win32event as events
        import win32job

        current = {}
        with self.database.read() as conn:
            for table, owner, prefix in (
                (db.attempts, db.tasks, "Local\\UploadPlatform-"),
                (db.directory_attempts, db.directory_operations, "Local\\UploadPlatform-Dir-"),
            ):
                # The periodic release check only needs IDs. Never reload the
                # growing event history of a Job already held by this process.
                identity = (
                    case((table.c.id.not_in(self.handles), table.c.execution)) if notified else None
                )
                key = table.c.task_id if table is db.attempts else table.c.operation_id
                rows = conn.execute(
                    select(table.c.id, table.c.execution_id, identity)
                    .join(owner, key == owner.c.id)
                    .where(
                        text(f"{table.name}.status IN ('CREATED','STARTING','RUNNING')"),
                        table.c.exit_confirmed.is_(False),
                        owner.c.current_attempt_id == table.c.id,
                        owner.c.fence == table.c.fence,
                    )
                )
                for identifier, execution_id, ex in rows:
                    if identifier in self.handles:
                        current[identifier] = None
                    elif (
                        ex
                        and ex.get("adapter") in ("baidu", "gdrive")
                        and ex.get("assigned")
                        and ex.get("job_name") == prefix + execution_id
                    ):
                        current[identifier] = ex
        for identifier in self.handles.keys() - current.keys():
            self._release(identifier)
        for identifier, ex in current.items():
            if ex is None or ex.get("boot_id") != boot_id():
                continue
            process = job = None
            try:
                process = win32api.OpenProcess(0x00100000 | 0x1000, False, ex["pid"])
                if process_creation(process) != ex["creation_time"]:
                    continue
                job = win32job.OpenJobObject(0x0004, False, ex["job_name"])
                if not win32job.IsProcessInJob(process, job):
                    continue
                self.handles[identifier] = (process, job)
                process = job = None
                ack = events.OpenEvent(
                    events.EVENT_MODIFY_STATE, False, self.name + "-" + identifier
                )
                try:
                    events.SetEvent(ack)
                finally:
                    ack.Close()
            except (pywintypes.error, OSError, KeyError, TypeError) as exc:
                log.debug("Cannot observe or acknowledge %s: %s", identifier, type(exc).__name__)
            finally:
                if job:
                    job.Close()
                if process:
                    process.Close()
