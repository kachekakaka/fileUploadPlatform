"""Integration tests for SSE delivery locking and partial-page outbox marking."""

import asyncio
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
import json
import socket
import sqlite3
from threading import Event, Thread, get_ident
import time

import httpx
from sqlalchemy import event, select
from starlette.requests import Request
import uvicorn

from upload_platform.api.app import create_app
from upload_platform.application.contracts import Empty
from upload_platform.domain.core import uid
from upload_platform.infrastructure import database as db


def wait_until(fn, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fn():
            return
        time.sleep(0.05)
    raise AssertionError("condition not met before timeout")


def test_sse_write_lock_leaves_api_responsive(database, config, service, submit_work):
    _, _, tasks = submit_work()
    task_id = tasks[0]["task_id"]
    service.cancel(task_id, uid(), Empty())
    items = service.event_page(task_id)["items"]
    sequences = [e["sequence"] for e in items]
    assert len(sequences) >= 2
    ids = [e["id"] for e in items]
    api_socket = socket.socket()
    api_socket.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{api_socket.getsockname()[1]}"
    app = create_app(replace(config, api_url=url), database, service)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", proxy_headers=False))
    server_thread = Thread(target=lambda: server.run(sockets=[api_socket]), daemon=True)
    server_thread.start()
    attempted, armed = Event(), Event()
    writers, marker_updates = [], []

    def trace(conn, cursor, sql, params, context, many):
        if armed.is_set() and sql == "BEGIN IMMEDIATE":
            writers.append(get_ident())
            attempted.set()
        if sql.startswith("UPDATE outbox_events"):
            marker_updates.append(sql)

    def marks():
        with database.read() as conn:
            return dict(
                conn.execute(
                    select(db.outbox.c.event_id, db.outbox.c.published_at).where(
                        db.outbox.c.event_id.in_(ids)
                    )
                ).all()
            )

    event.listen(database.engine, "before_cursor_execute", trace)
    try:
        wait_until(lambda: server.started)
        with (
            httpx.Client(base_url=url + "/api/v1", trust_env=False, timeout=6) as client,
            ThreadPoolExecutor() as pool,
        ):

            def observe(after):
                received = []
                with client.stream(
                    "GET", f"/tasks/{task_id}/events/stream", headers={"Last-Event-ID": str(after)}
                ) as stream:
                    stream.raise_for_status()
                    for line in stream.iter_lines():
                        if line.startswith("data: "):
                            received.append(json.loads(line[6:])["sequence"])
                        elif line.startswith(": keepalive"):
                            return received

            def health():
                start = time.perf_counter()
                assert client.get("/system/health").status_code == 200
                return time.perf_counter() - start

            with sqlite3.connect(config.database) as writer:
                writer.execute("BEGIN IMMEDIATE")
                try:
                    health()
                    armed.set()
                    stream = pool.submit(observe, 0)
                    assert attempted.wait(timeout=5)
                    check = pool.submit(health)
                    before_release = bool(wait([check], timeout=0.6).done)
                    if before_release:
                        time.sleep(max(0, 0.6 - check.result()))
                finally:
                    writer.rollback()
                check.result(timeout=5)
            assert stream.result(timeout=6) == sequences
            first = marks()
            assert all(first[i] is not None for i in ids)
            updates = len(marker_updates)
            assert observe(sequences[0]) == sequences[1:]
            assert before_release and server_thread.ident not in writers
            assert updates == 1 and marks() == first
    finally:
        event.remove(database.engine, "before_cursor_execute", trace)
        server.should_exit = True
        server_thread.join(timeout=10)
        api_socket.close()
        assert not server_thread.is_alive()


def test_sse_partial_page_marks_only_successfully_sent_events(
    database, config, service, submit_work
):
    _, _, tasks = submit_work()
    task_id = tasks[0]["task_id"]
    service.cancel(task_id, uid(), Empty())
    first, second = service.event_page(task_id)["items"]
    app = create_app(config, database, service)
    stream = app.url_path_for("stream", task_id=task_id)

    async def interrupted_delivery():
        route = next(r for r in app.routes if r.name == "stream")

        async def receive():
            return {"type": "http.request"}

        request = Request({"type": "http", "path": stream, "headers": []}, receive)
        response = await route.endpoint(task_id, request, after_sequence=0)
        body = response.body_iterator
        assert json.loads((await anext(body)).split("data: ", 1)[1])["id"] == first["id"]
        # The sender finished the first write, but its connection closed during the second write.
        assert json.loads((await anext(body)).split("data: ", 1)[1])["id"] == second["id"]
        await body.aclose()

    asyncio.run(interrupted_delivery())
    with database.read() as conn:
        published = dict(conn.execute(select(db.outbox.c.event_id, db.outbox.c.published_at)).all())
        assert published[first["id"]] is not None and published[second["id"]] is None
