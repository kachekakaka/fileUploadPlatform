"""文件和目录跨页领取用例共用的排队样本与查询计数。"""

from collections import Counter
from contextlib import contextmanager

from sqlalchemy import event, update


def queue_settlements(conn, table, now, cancel, expire, both):
    # 正常取消会直接进入终态。只在测试库构造待 Worker 收尾的三种排队项。
    # 普通项在 now 到期，三项排在其后，避免依赖同一时刻随机生成的编号。
    conn.execute(
        update(table)
        .where(table.c.id.in_([cancel, expire, both]))
        .values(next_attempt_at=now + 0.5)
    )
    conn.execute(
        update(table).where(table.c.id.in_([cancel, both])).values(cancel_requested_at=now)
    )
    conn.execute(
        update(table)
        .where(table.c.id.in_([expire, both]))
        .values(execution_type="scheduled", scheduled_at=now, max_lateness_seconds=0)
    )


@contextmanager
def count_claim_reads(database, queue):
    counts = Counter()

    def count_reads(conn, cursor, statement, params, context, many):
        words = statement.lower().split()
        if words[0] == "select":
            table = words[words.index("from") + 1]
            counts[table] += 1
            # 级联收尾也要读取同一张表，只有领取分页按队列次序读。
            if table == queue.name and "order" in words:
                counts["candidate_pages"] += 1

    event.listen(database.engine, "before_cursor_execute", count_reads)
    try:
        yield counts
    finally:
        event.remove(database.engine, "before_cursor_execute", count_reads)
