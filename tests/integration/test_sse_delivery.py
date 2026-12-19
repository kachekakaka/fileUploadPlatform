"""Integration tests for pure read-only SSE delivery and Last-Event-ID resumption."""

import asyncio
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import closing
from dataclasses import replace
import json
import socket
import sqlite3
from threading import Event, Thread, get_ident
import time

import httpx
from sqlalchemy import event
from starlette.requests import Request
import uvicorn

from upload_platform.api.app import create_app
from upload_platform.application.contracts import Empty
from upload_platform.domain.core import uid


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
    api_socket = socket.socket()
    api_socket.bind(("127.0.0.1", 0))
    url = f"http://127.0.0.1:{api_socket.getsockname()[1]}"
    app = create_app(replace(config, api_url=url), database, service)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", proxy_headers=False))
    server_thread = Thread(target=lambda: server.run(sockets=[api_socket]), daemon=True)
    server_thread.start()
    armed = Event()
    writers = []

    def trace(conn, cursor, sql, params, context, many):
        if armed.is_set() and sql.strip().upper().startswith("BEGIN IMMEDIATE"):
            writers.append(get_ident())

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

            # 即使外部写连接持续持有 BEGIN IMMEDIATE 全局写锁，纯只读 SSE 与健康检查都能无阻塞完成
            with closing(sqlite3.connect(config.database)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                try:
                    health()
                    armed.set()
                    stream = pool.submit(observe, 0)
                    check = pool.submit(health)
                    stream_done = bool(wait([stream], timeout=5).done)
                    health_done = bool(wait([check], timeout=5).done)
                finally:
                    writer.rollback()
                check.result(timeout=5)
            assert stream_done and health_done
            assert stream.result(timeout=6) == sequences
            assert observe(sequences[0]) == sequences[1:]
            assert writers == [], f"纯只读 SSE 不应开启写事务: {writers}"
    finally:
        event.remove(database.engine, "before_cursor_execute", trace)
        server.should_exit = True
        server_thread.join(timeout=10)
        api_socket.close()
        assert not server_thread.is_alive()


def test_sse_partial_page_resumes_by_last_event_id_without_writes(
    database, config, service, submit_work
):
    _, _, tasks = submit_work()
    task_id = tasks[0]["task_id"]
    service.cancel(task_id, uid(), Empty())
    first, second = service.event_page(task_id)["items"]
    app = create_app(config, database, service)
    stream = app.url_path_for("stream", task_id=task_id)
    write_tx = []

    def trace(conn, cursor, sql, params, context, many):
        if sql.strip().upper().startswith("BEGIN IMMEDIATE"):
            write_tx.append(sql)

    async def interrupted_then_resumed_delivery():
        route = next(r for r in app.routes if r.name == "stream")

        async def receive():
            return {"type": "http.request"}

        request = Request({"type": "http", "path": stream, "headers": []}, receive)
        response = await route.endpoint(task_id, request, after_sequence=0)
        body = response.body_iterator
        assert json.loads((await anext(body)).split("data: ", 1)[1])["id"] == first["id"]
        await body.aclose()

        # 断线后凭 Last-Event-ID 续接，只收到未送达的后续事件且全程零写锁
        resume_req = Request(
            {
                "type": "http",
                "path": stream,
                "headers": [(b"last-event-id", str(first["sequence"]).encode("ascii"))],
            },
            receive,
        )
        resumed = await route.endpoint(task_id, resume_req, after_sequence=0)
        resumed_body = resumed.body_iterator
        assert json.loads((await anext(resumed_body)).split("data: ", 1)[1])["id"] == second["id"]
        await resumed_body.aclose()

    event.listen(database.engine, "before_cursor_execute", trace)
    try:
        asyncio.run(interrupted_then_resumed_delivery())
    finally:
        event.remove(database.engine, "before_cursor_execute", trace)
    assert write_tx == []
