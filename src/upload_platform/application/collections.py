"""Persist collection progress independently of the upload receipt."""

from sqlalchemy import insert, select, update

from upload_platform.domain.core import Problem, now, uid
from upload_platform.infrastructure import database as db


def register_receipt(conn, task, evidence):
    name = task["snapshot"].get("collection_name")
    if not name:
        return
    target = task["snapshot"]["target"]
    verified = isinstance(evidence, dict) and evidence.get("verified_mid") == target["expected_mid"]
    aid = evidence.get("aid") if verified else None
    bvid = evidence.get("bvid") if verified else None
    ready = type(aid) is int and aid > 0
    job = db.one(conn, select(db.collection_jobs).where(db.collection_jobs.c.task_id == task["id"]))
    if job is None:
        conn.execute(
            insert(db.collection_jobs).values(
                id=uid(),
                task_id=task["id"],
                account_id=task["account_id"],
                name=name,
                state="pending" if ready else "needs_id",
                aid=aid if ready else None,
                bvid=bvid,
                due=now(),
            )
        )
    elif job["state"] == "needs_id" and ready:
        conn.execute(
            update(db.collection_jobs)
            .where(db.collection_jobs.c.id == job["id"])
            .values(
                aid=aid,
                bvid=bvid,
                state="pending",
                error=None,
                due=now(),
            )
        )


def summary(job):
    result = {
        k: job[k] for k in ("name", "state", "aid", "bvid", "season_id", "match_count", "error")
    }
    if (job["match_count"] or 0) > 1:
        result["notice"] = (
            f"找到 {job['match_count']} 个同名合集，已选第一个《{job['name']}》（编号 {job['season_id']}）"
        )
    if job["state"] == "needs_id":
        result["error"] = "待核对原稿件编号，请查询 B 站投稿结果"
    return result


def attach(conn, tasks):
    named = {row["id"]: row for row in tasks if row["snapshot"].get("collection_name")}
    if not named:
        return
    for row in named.values():
        row["collection"] = {"name": row["snapshot"]["collection_name"], "state": "awaiting_upload"}
    for job in db.many(
        conn, select(db.collection_jobs).where(db.collection_jobs.c.task_id.in_(named))
    ):
        named[job["task_id"]]["collection"] = summary(job)


def retry(conn, task_id):
    jobs = db.collection_jobs
    changed = conn.execute(
        update(jobs)
        .where(
            jobs.c.task_id == task_id,
            jobs.c.state.in_(["failed", "uncertain"]),
            jobs.c.owner.is_(None),
        )
        .values(state="pending", due=now())
    )
    if not changed.rowcount:
        raise Problem("collection_retry_unavailable", "当前归集状态无需重试或正在办理", 409)
    return {"task_id": task_id, "collection_state": "pending"}
