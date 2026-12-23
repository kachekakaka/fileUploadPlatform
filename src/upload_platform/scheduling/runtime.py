from datetime import datetime, time, timedelta, timezone
import logging
import threading
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import case, func, insert, literal_column, or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from upload_platform.application.contracts import ScheduleRequest, Submission
from upload_platform.domain.core import Problem, uid
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.diagnostics import (
    format_exception_summary,
    format_sanitized_traceback,
)
from upload_platform.infrastructure.files import root_path, read_manifest

logger = logging.getLogger(__name__)


def next_fire(config, after):
    zone = ZoneInfo(config["timezone"])
    local = datetime.fromtimestamp(after, timezone.utc).astimezone(zone)
    date = local.date()
    clock = time.fromisoformat(config["local_time"])
    for offset in range(16):
        day = date + timedelta(days=offset)
        if config["kind"] == "weekly" and day.isoweekday() != config["weekday"]:
            continue
        candidate = datetime.combine(day, clock, zone).replace(fold=0)
        instant = candidate.timestamp()
        round_trip = datetime.fromtimestamp(instant, timezone.utc).astimezone(zone)
        # A gap does not round-trip; ambiguous wall times always use fold=0.
        if round_trip.replace(tzinfo=None) != candidate.replace(tzinfo=None):
            continue
        if instant > after:
            return instant
    raise Problem("invalid_schedule", "无法计算下一个计划点")


class ScheduleService:
    def __init__(self, service):
        self.service, self.database, self.clock = service, service.database, service.clock

    def create(self, key, request):
        def prepare():
            config = request.model_dump()
            config["parent_directory"] = str(root_path(config["parent_directory"]))
            return config

        def action(conn, config):
            at, identifier = self.clock(), uid()
            values = dict(
                id=identifier,
                version=1,
                enabled=config["enabled"],
                config=config,
                next_fire_at=next_fire(config, at) if config["enabled"] else None,
                created_at=at,
            )
            conn.execute(insert(db.schedules).values(**values))
            conn.execute(
                insert(db.schedule_versions).values(
                    id=uid(), schedule_id=identifier, version=1, config=config
                )
            )
            db.add_event(conn, identifier, "schedule.created", {"version": 1}, at=at, sequence=1)
            return values

        return self.service.mutate("POST:/schedules", key, request, prepare, action, 201)

    def patch(self, identifier, key, request):
        def prepare():
            with self.database.read() as conn:
                old = db.get(conn, db.schedules, identifier)
            supplied = request.model_dump(exclude_unset=True)
            supplied.pop("expected_version")
            config = ScheduleRequest.model_validate({**old["config"], **supplied}).model_dump()
            config["parent_directory"] = str(root_path(config["parent_directory"]))
            return config

        def action(conn, config):
            old = db.get(conn, db.schedules, identifier)
            if old["version"] != request.expected_version:
                raise Problem("version_conflict", "规则已经被修改，请重新读取", 409)
            at = self.clock()
            changed_time = any(
                config[field] != old["config"][field]
                for field in ("kind", "local_time", "timezone", "weekday")
            )
            following = old["next_fire_at"]
            if not config["enabled"]:
                following = None
            elif changed_time or not old["enabled"] or following is None:
                following = next_fire(config, at)
            values = dict(
                version=old["version"] + 1,
                enabled=config["enabled"],
                config=config,
                next_fire_at=following,
            )
            conn.execute(
                update(db.schedules)
                .where(db.schedules.c.id == identifier, db.schedules.c.version == old["version"])
                .values(**values)
            )
            conn.execute(
                insert(db.schedule_versions).values(
                    id=uid(), schedule_id=identifier, version=values["version"], config=config
                )
            )
            db.add_event(
                conn, identifier, "schedule.updated", {"version": values["version"]}, at=at
            )
            return {**old, **values}

        return self.service.mutate(
            f"PATCH:/schedules/{{schedule_id}}:{identifier}", key, request, prepare, action
        )

    def detail(self, identifier):
        with self.database.read() as conn:
            schedule = db.get(conn, db.schedules, identifier)
            schedule["versions"] = db.many(
                conn,
                select(db.schedule_versions)
                .where(db.schedule_versions.c.schedule_id == identifier)
                .order_by(db.schedule_versions.c.version),
            )
            return schedule

    def run_detail(self, identifier):
        with self.database.read() as conn:
            run = db.get(conn, db.runs, identifier)
            run["works"] = db.many(
                conn,
                select(db.run_works)
                .where(db.run_works.c.run_id == identifier)
                .order_by(db.run_works.c.directory),
            )
            run["tasks"] = db.many(
                conn,
                select(db.run_tasks, db.tasks.c.status)
                .join(db.tasks, db.tasks.c.id == db.run_tasks.c.task_id)
                .where(db.run_tasks.c.run_id == identifier),
            )
            run["directory_operations"] = db.many(
                conn,
                select(db.run_directory_operations, db.directory_operations.c.status)
                .join(
                    db.directory_operations,
                    db.directory_operations.c.id
                    == db.run_directory_operations.c.directory_operation_id,
                )
                .where(db.run_directory_operations.c.run_id == identifier),
            )
            run["summary"] = self.run_summary(
                run, run["works"], run["tasks"], run["directory_operations"]
            )
            return run

    @staticmethod
    def run_summary(run, works, tasks, directory_operations=()):
        summary = {
            "discovered": len(run["candidates"] or []),
            "created_tasks": sum(task["created"] for task in tasks),
            "reused_tasks": sum(not task["created"] for task in tasks),
            "skipped": sum(work["status"].startswith("SKIPPED") for work in works),
            "failed": sum(work["status"] == "ERROR" for work in works),
            "error": run["error"],
        }
        if directory_operations:
            summary["created_directory_operations"] = sum(
                op["created"] for op in directory_operations
            )
            summary["reused_directory_operations"] = sum(
                not op["created"] for op in directory_operations
            )
        return summary

    def with_recent_runs(self, schedules):
        if not schedules:
            return []
        schedule_ids = [s["id"] for s in schedules]
        r = db.runs.c
        with self.database.read() as conn:
            latest_by_schedule = {}
            for part in db.chunks(schedule_ids):
                ranked = (
                    select(
                        r.id,
                        r.schedule_id,
                        r.planned_at,
                        r.status,
                        r.error,
                        func.coalesce(func.json_array_length(r.candidates), 0).label("discovered"),
                        func.row_number()
                        .over(
                            partition_by=r.schedule_id,
                            order_by=(
                                r.planned_at.desc(),
                                literal_column("schedule_runs.rowid").desc(),
                            ),
                        )
                        .label("rn"),
                    )
                    .where(r.schedule_id.in_(part))
                    .subquery()
                )
                for row in db.many(conn, select(ranked).where(ranked.c.rn == 1)):
                    latest_by_schedule[row["schedule_id"]] = row
            run_ids = [row["id"] for row in latest_by_schedule.values()]
            work_counts = {}
            task_counts = {}
            dir_counts = {}
            if run_ids:
                rw = db.run_works.c
                rt = db.run_tasks.c
                rd = db.run_directory_operations.c
                for part in db.chunks(run_ids):
                    for row in db.many(
                        conn,
                        select(
                            rw.run_id,
                            func.coalesce(
                                func.sum(case((rw.status.like("SKIPPED%"), 1), else_=0)), 0
                            ).label("skipped"),
                            func.coalesce(
                                func.sum(case((rw.status == "ERROR", 1), else_=0)), 0
                            ).label("failed"),
                        )
                        .where(rw.run_id.in_(part))
                        .group_by(rw.run_id),
                    ):
                        work_counts[row["run_id"]] = row
                    for row in db.many(
                        conn,
                        select(
                            rt.run_id,
                            func.coalesce(
                                func.sum(case((rt.created.is_(True), 1), else_=0)), 0
                            ).label("created_tasks"),
                            func.coalesce(
                                func.sum(case((rt.created.is_(False), 1), else_=0)), 0
                            ).label("reused_tasks"),
                        )
                        .where(rt.run_id.in_(part))
                        .group_by(rt.run_id),
                    ):
                        task_counts[row["run_id"]] = row
                    for row in db.many(
                        conn,
                        select(
                            rd.run_id,
                            func.count().label("total"),
                            func.coalesce(
                                func.sum(case((rd.created.is_(True), 1), else_=0)), 0
                            ).label("created_directory_operations"),
                            func.coalesce(
                                func.sum(case((rd.created.is_(False), 1), else_=0)), 0
                            ).label("reused_directory_operations"),
                        )
                        .where(rd.run_id.in_(part))
                        .group_by(rd.run_id),
                    ):
                        dir_counts[row["run_id"]] = row
        results = []
        for schedule in schedules:
            run = latest_by_schedule.get(schedule["id"])
            if not run:
                results.append({**schedule, "recent_run": None})
                continue
            rid = run["id"]
            wc = work_counts.get(rid) or {}
            tc = task_counts.get(rid) or {}
            dc = dir_counts.get(rid)
            recent = {
                "id": rid,
                "planned_at": run["planned_at"],
                "status": run["status"],
                "discovered": run["discovered"],
                "created_tasks": tc.get("created_tasks", 0),
                "reused_tasks": tc.get("reused_tasks", 0),
                "skipped": wc.get("skipped", 0),
                "failed": wc.get("failed", 0),
                "error": run["error"],
            }
            if dc and dc["total"] > 0:
                recent["created_directory_operations"] = dc["created_directory_operations"]
                recent["reused_directory_operations"] = dc["reused_directory_operations"]
            results.append({**schedule, "recent_run": recent})
        return results

    def with_recent_run(self, schedule):
        return self.with_recent_runs([schedule])[0]


class Scheduler:
    def __init__(self, service, owner, lease_seconds=30):
        self.service, self.database, self.clock = service, service.database, service.clock
        self.owner, self.lease_seconds = owner, lease_seconds

    def evaluate(self):
        at = self.clock()
        with self.database.read() as conn:
            rules = db.many(
                conn,
                select(db.schedules).where(
                    db.schedules.c.enabled.is_(True), db.schedules.c.next_fire_at <= at
                ),
            )
        for rule in rules:
            planned, count = rule["next_fire_at"], 1
            following = next_fire(rule["config"], planned)
            while following <= at:
                planned, count = following, count + 1
                following = next_fire(rule["config"], planned)
            with self.database.transaction() as conn:
                at = self.clock()
                while following <= at:
                    planned, count = following, count + 1
                    following = next_fire(rule["config"], planned)
                changed = conn.execute(
                    update(db.schedules)
                    .where(
                        db.schedules.c.id == rule["id"],
                        db.schedules.c.version == rule["version"],
                        db.schedules.c.enabled.is_(True),
                        db.schedules.c.next_fire_at == rule["next_fire_at"],
                    )
                    .values(next_fire_at=following)
                )
                if changed.rowcount != 1:
                    continue
                identifier = uid()
                skipped = at - planned > rule["config"]["max_lateness_seconds"]
                conn.execute(
                    insert(db.runs).values(
                        id=identifier,
                        schedule_id=rule["id"],
                        version=rule["version"],
                        planned_at=planned,
                        started_at=at,
                        first_missed_at=rule["next_fire_at"],
                        merged_count=count,
                        config=rule["config"],
                        status="SKIPPED" if skipped else "PENDING",
                        generation=0,
                    )
                )
                db.add_event(
                    conn,
                    rule["id"],
                    "schedule.skipped" if skipped else "schedule.triggered",
                    {"run_id": identifier, "planned_at": planned, "merged_count": count},
                    at=at,
                )
                self.service.fault("schedule_before_commit")

    def _has_claimable_run(self):
        at = self.clock()
        with self.database.read() as conn:
            return (
                conn.scalar(
                    select(db.runs.c.id)
                    .where(
                        db.ACTIVE_RUNS_PREDICATE,
                        or_(
                            db.runs.c.status == "PENDING",
                            (db.runs.c.status == "DISPATCHING") & (db.runs.c.expires_at <= at),
                        ),
                    )
                    .limit(1)
                )
                is not None
            )

    def claim_run(self):
        if not self._has_claimable_run():
            return None
        with self.database.transaction() as conn:
            at = self.clock()
            run = db.one(
                conn,
                select(db.runs)
                .where(
                    db.ACTIVE_RUNS_PREDICATE,
                    or_(
                        db.runs.c.status == "PENDING",
                        (db.runs.c.status == "DISPATCHING") & (db.runs.c.expires_at <= at),
                    ),
                )
                .order_by(db.runs.c.planned_at, db.runs.c.id)
                .limit(1),
            )
            if run is None:
                return None
            changes = {
                "owner": self.owner,
                "generation": run["generation"] + 1,
                "expires_at": at + self.lease_seconds,
                "status": "DISPATCHING",
            }
            conn.execute(update(db.runs).where(db.runs.c.id == run["id"]).values(**changes))
            return {**run, **changes}

    def owned(self, conn, run):
        current = db.get(conn, db.runs, run["id"])
        if (
            current["status"] != "DISPATCHING"
            or current["owner"] != self.owner
            or current["generation"] != run["generation"]
            or current["expires_at"] <= self.clock()
        ):
            raise Problem("dispatch_fenced", "派发所有权已失效", 409)
        return current

    def renew(self, run):
        with self.database.transaction() as conn:
            self.owned(conn, run)
            conn.execute(
                update(db.runs)
                .where(db.runs.c.id == run["id"])
                .values(expires_at=self.clock() + self.lease_seconds)
            )

    def dispatch(self, run):
        stop = threading.Event()

        def heartbeat():
            while not stop.wait(self.lease_seconds / 3):
                try:
                    self.renew(run)
                except Exception:
                    stop.set()

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            self._dispatch(run)
        finally:
            stop.set()
            thread.join(timeout=self.lease_seconds)

    def _dispatch(self, run):
        parent_root = None
        if run["candidates"] is None:
            try:
                parent_root = root_path(run["config"]["parent_directory"])
                candidates = sorted(
                    [str(p) for p in parent_root.iterdir() if p.is_dir()],
                    key=lambda s: (s.casefold(), s),
                )
            except (OSError, Problem) as exc:
                detail = format_exception_summary(exc, max_chars=240)
                logger.warning(
                    "定时调度父目录枚举失败: run_id=%s schedule_id=%s detail=%s\n%s",
                    run["id"],
                    run["schedule_id"],
                    detail,
                    format_sanitized_traceback(exc),
                )
                with self.database.transaction() as conn:
                    self.owned(conn, run)
                    conn.execute(
                        update(db.runs)
                        .where(db.runs.c.id == run["id"])
                        .values(
                            status="COMPLETED_WITH_ERRORS",
                            error=f"父目录枚举失败: {detail}",
                        )
                    )
                return
            with self.database.transaction() as conn:
                current = self.owned(conn, run)
                if current["candidates"] is None:
                    conn.execute(
                        update(db.runs)
                        .where(db.runs.c.id == run["id"])
                        .values(candidates=candidates)
                    )
                else:
                    candidates = current["candidates"]
        else:
            candidates = run["candidates"]
        self.service.fault("candidates_saved")
        with self.database.read() as conn:
            done_dirs = set(
                conn.scalars(
                    select(db.run_works.c.directory).where(db.run_works.c.run_id == run["id"])
                )
            )
        for directory in candidates:
            if directory in done_dirs:
                continue
            try:
                if parent_root is None:
                    parent_root = root_path(run["config"]["parent_directory"])
                candidate_root = root_path(directory)
                if candidate_root.parent != parent_root:
                    raise Problem("invalid_path", "周期候选目录经重解析后不是父目录的直接子目录")
                raw = read_manifest(directory, max_bytes=self.database.config.max_manifest_bytes)
                # Validate schema even when not ready, but no media reads or submission marks.
                from upload_platform.application.contracts import Manifest

                manifest = Manifest.model_validate(raw)
                if not manifest.work.ready:
                    self.record_error(run, directory, "SKIPPED_NOT_READY", None)
                    done_dirs.add(directory)
                    continue
                prepared = self.service.prepare_work(directory, manifest)
                execution = Submission(retry_policy=run["config"]["retry_policy"])
                with self.database.transaction() as conn:
                    self.owned(conn, run)
                    response = self.service.submit_prepared(
                        conn, prepared, execution, from_schedule=True
                    )
                    result_id = uid()
                    conn.execute(
                        insert(db.run_works).values(
                            id=result_id,
                            run_id=run["id"],
                            directory=directory,
                            work_id=response["work_id"],
                            status="DISPATCHED",
                        )
                    )
                    if response["tasks"]:
                        conn.execute(
                            insert(db.run_tasks),
                            [
                                dict(
                                    id=uid(),
                                    run_id=run["id"],
                                    run_work_id=result_id,
                                    task_id=task["task_id"],
                                    created=task["created"],
                                )
                                for task in response["tasks"]
                            ],
                        )
                    dir_ops = response.get("directory_operations", [])
                    if dir_ops:
                        conn.execute(
                            insert(db.run_directory_operations),
                            [
                                dict(
                                    id=uid(),
                                    run_id=run["id"],
                                    run_work_id=result_id,
                                    directory_operation_id=dir_op["directory_operation_id"],
                                    created=dir_op["created"],
                                )
                                for dir_op in dir_ops
                            ],
                        )
                    self.service.fault("dispatch_before_commit")
                done_dirs.add(directory)
            except SQLAlchemyError:
                # Shared persistence failure: stop, preserve unprocessed candidates for takeover.
                raise
            except Problem as exc:
                if exc.code == "dispatch_fenced":
                    raise
                self.record_error(
                    run, directory, "ERROR", {"code": exc.code, "message": exc.message}
                )
            except (ValidationError, OSError, ValueError, RuntimeError) as exc:
                detail = format_exception_summary(exc, max_chars=240)
                logger.warning(
                    "定时调度作品校验或派发失败: run_id=%s directory=%s detail=%s\n%s",
                    run["id"],
                    directory,
                    detail,
                    format_sanitized_traceback(exc),
                )
                self.record_error(
                    run,
                    directory,
                    "ERROR",
                    {"code": type(exc).__name__, "message": f"作品校验或派发失败: {detail}"},
                )
        with self.database.transaction() as conn:
            self.owned(conn, run)
            errors = db.one(
                conn,
                select(db.run_works).where(
                    db.run_works.c.run_id == run["id"], db.run_works.c.status == "ERROR"
                ),
            )
            conn.execute(
                update(db.runs)
                .where(db.runs.c.id == run["id"])
                .values(status="COMPLETED_WITH_ERRORS" if errors else "COMPLETED")
            )
            db.add_event(
                conn,
                run["schedule_id"],
                "schedule.dispatched",
                {"run_id": run["id"]},
                at=self.clock(),
            )

    def record_error(self, run, directory, status, error):
        with self.database.transaction() as conn:
            self.owned(conn, run)
            conn.execute(
                insert(db.run_works).values(
                    id=uid(), run_id=run["id"], directory=directory, status=status, error=error
                )
            )

    def tick(self):
        self.evaluate()
        run = self.claim_run()
        if run:
            self.dispatch(run)
        return run
