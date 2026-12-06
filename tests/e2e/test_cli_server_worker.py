from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from threading import Event, Thread, get_ident
import asyncio
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import time

import httpx
import pytest
from sqlalchemy import event, select
import uvicorn
from starlette.requests import Request

from conftest import save_manifest
from upload_platform.api.app import create_app
from upload_platform.application.contracts import Empty
from upload_platform.infrastructure import database as db
from upload_platform.application.submissions import PREVIEW_TTL, version
from upload_platform.cli.main import main
from upload_platform.domain.core import timestamp, uid


def wait_until(fn, timeout=45):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = fn()
            if last:
                return last
        except (httpx.HTTPError, KeyError):
            pass
        time.sleep(0.1)
    raise AssertionError(f"end-to-end condition timed out; last={last}")


class Environment:
    def __init__(self, directory):
        self.directory = directory
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.env = {
            **os.environ,
            "PYTHONUTF8": "1",
            "UPLOAD_PLATFORM_DATA_DIR": str(directory / "data"),
            "UPLOAD_PLATFORM_API_URL": self.url,
            "UPLOAD_PLATFORM_HEARTBEAT_SECONDS": "0.3",
            "UPLOAD_PLATFORM_LEASE_SECONDS": "3",
            "UPLOAD_PLATFORM_POLL_SECONDS": "0.05",
        }
        self.processes = []
        self.http = httpx.Client(
            base_url=self.url + "/api/v1",
            trust_env=False,
            follow_redirects=False,
            timeout=2,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        )
        self.commands = []

    def start(self, role, *, python_args=None):
        stream = open(self.directory / f"{role}-{len(self.processes)}.log", "w", encoding="utf-8")
        process = subprocess.Popen(
            [sys.executable, *(python_args or ["-m", "upload_platform", role])],
            env=self.env,
            stdout=stream,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.processes.append((process, stream))
        return process

    def cli(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, "-m", "upload_platform", "--json", *args],
            env=self.env,
            capture_output=True,
            encoding="utf-8",
            timeout=25,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.commands.append(
            {
                "args": args,
                "exit_code": result.returncode,
                "stdout": result.stdout,
                "stderr": result.stderr,
            }
        )
        if success:
            assert result.returncode == 0, self.commands[-1]
            return json.loads(result.stdout)
        return result

    def close(self):
        for process, stream in reversed(self.processes):
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
            stream.close()
        self.http.close()
        (self.directory / "commands.json").write_text(
            json.dumps(self.commands, ensure_ascii=False, indent=2), encoding="utf-8"
        )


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
                    control = health()
                    armed.set()
                    stream = pool.submit(observe, 0)
                    assert attempted.wait(timeout=5)
                    check = pool.submit(health)
                    before_release = bool(wait([check], timeout=0.6).done)
                    # In both builds give the event loop the same 600 ms window with the lock held.
                    if before_release:
                        time.sleep(max(0, 0.6 - check.result()))
                finally:
                    writer.rollback()
                elapsed = check.result(timeout=5)
            assert stream.result(timeout=6) == sequences
            first = marks()
            assert all(first[i] is not None for i in ids)
            updates = len(marker_updates)
            assert observe(sequences[0]) == sequences[1:]
            print(
                "SSE health_control_s",
                control,
                "health_with_SSE_s",
                elapsed,
                "before_release",
                before_release,
                "event_loop_writer",
                server_thread.ident in writers,
                "events",
                len(items),
                "mark_updates",
                updates,
            )
            assert before_release and server_thread.ident not in writers
            assert updates == 1 and marks() == first
    finally:
        event.remove(database.engine, "before_cursor_execute", trace)
        server.should_exit = True
        server_thread.join(timeout=10)
        api_socket.close()
        assert not server_thread.is_alive()


def test_cli_register_preserves_yaml_and_existing_public_preview(tmp_path, work_factory):
    directory, manifest = work_factory()
    path = directory / "upload.yaml"
    original = "# 保留这个注释和原有换行\r\n".encode() + path.read_bytes()
    path.write_bytes(original)
    work_id = manifest["work"]["id"]
    env = Environment(tmp_path)
    try:
        env.start("server")
        wait_until(lambda: env.http.get("/system/health").status_code == 200)
        preview = env.http.post(
            "/submissions/preview", json={"manifest_path": str(path), "asset_root": str(directory)}
        )
        assert preview.status_code == 200, preview.text
        registered = env.cli("work", "register", "--dir", str(directory))
        assert registered["operation_result"]["work_id"] == work_id
        assert path.read_bytes() == original
        accepted = env.http.post(
            "/submissions",
            json={"preview_id": preview.json()["preview_id"]},
            headers={"Idempotency-Key": uid()},
        )
        assert accepted.status_code == 201, accepted.text
        result = accepted.json()
        assert result["work_id"] == work_id
        (task_id,) = result["task_ids"]
        task = env.http.get("/tasks/" + task_id).json()
        assert task["status"] == "QUEUED" and task["snapshot"]["config_version"] == version(
            original
        )
        with sqlite3.connect(tmp_path / "data/core.sqlite3") as conn:
            assert conn.execute("SELECT count(*) FROM tasks").fetchone() == (1,)
    finally:
        env.close()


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


def test_cli_resumes_external_manifest_across_server_restarts(tmp_path, work_factory, monkeypatch):
    media, manifest = work_factory()
    work_id = manifest["work"]["id"]
    config_dir = tmp_path / "external"
    config_dir.mkdir()
    path = config_dir / "upload.yaml"
    (media / "upload.yaml").rename(path)
    target = manifest["upload_units"][0]["targets"][0]
    target["enabled"] = False
    save_manifest(config_dir, manifest)
    env = Environment(tmp_path)
    route = f"/works/{work_id}/submit"

    def interrupt_request(args, *, accepted):
        # Interrupt only the submit at the transport boundary. The CLI must write its real journal.
        request = httpx.Client.request

        def interrupt(client, method, url, **kwargs):
            if method == "POST" and url == route:
                if accepted:
                    response = request(client, method, url, **kwargs)
                    assert response.status_code == 201, response.text
                raise httpx.ReadError("interrupted submission")
            return request(client, method, url, **kwargs)

        with monkeypatch.context() as patch:
            for name in ("UPLOAD_PLATFORM_DATA_DIR", "UPLOAD_PLATFORM_API_URL"):
                patch.setenv(name, env.env[name])
            patch.setattr(httpx.Client, "request", interrupt)
            with pytest.raises(SystemExit) as exc:
                main(["--json", *args])
            assert exc.value.code == 3

    def restart(server):
        server.terminate()
        server.wait(timeout=10)
        # Advance just the restarted service's domain clock beyond the web preview deadline.
        program = (
            "import time, uvicorn\n"
            "from upload_platform.api.app import create_app\n"
            "from upload_platform.application.service import Service\n"
            "from upload_platform.config import Config\n"
            "from upload_platform.infrastructure.database import Database\n"
            "config = Config.from_env()\n"
            "database = Database(config)\n"
            f"service = Service(database, clock=lambda: time.time() + {PREVIEW_TTL + 1})\n"
            "uvicorn.run(create_app(config, database, service), host='127.0.0.1', "
            "port=int(config.host.rsplit(':', 1)[1]), proxy_headers=False)"
        )
        process = env.start("server", python_args=["-c", program])
        wait_until(lambda: env.http.get("/system/health").status_code == 200)
        return process

    try:
        server = env.start("server")
        wait_until(lambda: env.http.get("/system/health").status_code == 200)
        with httpx.Client(base_url=env.url + "/api/v1", trust_env=False) as browser:
            panel = {"Origin": env.url, "Sec-Fetch-Site": "same-origin"}
            token = browser.get("/dashboard/session", headers=panel).json()["csrf_token"]
            panel.update({"X-Upload-Platform-CSRF": token, "Idempotency-Key": uid()})
            draft = browser.post(
                "/dashboard/works/preview",
                headers=panel,
                json={
                    "manifest_path": str(path),
                    "asset_root": str(media),
                },
            ).json()
            assert draft["has_enabled_targets"] is False
            saved = browser.post(
                "/dashboard/works", headers=panel, json={"preview_id": draft["preview_id"]}
            )
            assert saved.status_code == 201, saved.text
        target["enabled"] = True
        save_manifest(config_dir, manifest)
        revision = version(path.read_bytes())
        web_preview = env.http.post(
            "/submissions/preview",
            json={
                "manifest_path": str(path),
                "asset_root": str(media),
            },
        ).json()
        interrupt_request(["work", "upload", work_id], accepted=False)
        (journal,) = (tmp_path / "data/requests").glob("*.json")
        pending = json.loads(journal.read_bytes())
        assert pending["state"] == "pending" and pending["route"] == route
        assert Path(pending["body"]["manifest_path"]) == path
        assert Path(pending["body"]["asset_root"]) == media
        assert pending["body"]["expected_version"] == revision
        with sqlite3.connect(tmp_path / "data/core.sqlite3") as conn:
            assert conn.execute("SELECT count(*) FROM tasks").fetchone() == (0,)
            assert conn.execute(
                "SELECT count(*) FROM idempotency_keys WHERE key=?", (pending["key"],)
            ).fetchone() == (0,)
        server = restart(server)
        expired = env.http.post(
            "/submissions",
            json={"preview_id": web_preview["preview_id"]},
            headers={"Idempotency-Key": uid()},
        )
        assert (expired.status_code, expired.json()["code"]) == (409, "preview_expired")
        args = ["request", "resume", pending["request_id"]]
        interrupt_request(args, accepted=True)
        assert json.loads(journal.read_bytes()) == pending
        missing = path.with_suffix(".moved")
        path.rename(missing)
        restart(server)
        result = env.cli(*args)
        (original,) = result["current_tasks"]
        assert original["status"] == "QUEUED"
        assert original["created_at"] > timestamp(web_preview["expires_at"])
        assert result["operation_result"]["tasks"][0]["task_id"] == original["id"]
        assert len(env.http.get(f"/works/{work_id}/tasks").json()["items"]) == 1
        missing.rename(path)
        for record in (
            env.cli("work", "preview", work_id),
            env.cli("work", "show", work_id),
            original["snapshot"],
        ):
            assert Path(record["manifest_path"]) == path and Path(record["directory"]) == media
            assert record["config_version"] == revision
            assert record["source"] == {"application": "local_import"}

        previous = original
        for action, options in (("reupload", []), ("reschedule", ["--at", "2099-01-01T00:00:00Z"])):
            env.cli("task", "cancel", previous["id"])
            path.write_bytes(path.read_bytes() + b"\n# new revision\n")
            submitted = env.cli("task", action, previous["id"], *options)
            record = json.loads((journal.parent / (submitted["request_id"] + ".json")).read_bytes())
            assert record["route"] == f"/tasks/{previous['id']}/resubmit"
            assert record["body"]["expected_version"] == version(path.read_bytes())
            child_id = submitted["operation_result"]["tasks"][0]["task_id"]
            child = env.cli("task", "status", child_id)
            assert child["previous_task_id"] == previous["id"]
            assert Path(child["snapshot"]["manifest_path"]) == path
            assert Path(child["snapshot"]["directory"]) == media
            assert child["snapshot"]["config_version"] == version(path.read_bytes())
            previous = child
        assert env.cli("task", "status", original["id"])["snapshot"] == original["snapshot"]
    finally:
        env.close()


@pytest.mark.parametrize(
    "scenario,expected", [("child", "CANCELLED"), ("late_result", "SUCCEEDED")]
)
def test_cli_running_cancel_and_late_success(tmp_path, work_factory, scenario, expected):
    import win32api
    import win32event
    from upload_platform.infrastructure.windows import stop_verified

    directory, _ = work_factory(scenario=scenario, duration=6)
    environment = Environment(tmp_path)
    handles = []
    execution = None
    try:
        server = environment.start("server")
        wait_until(lambda: environment.http.get("/system/health").status_code == 200)
        work_id = environment.cli("work", "register", "--dir", str(directory))["operation_result"][
            "work_id"
        ]
        task_id = environment.cli("work", "upload", work_id)["operation_result"]["tasks"][0][
            "task_id"
        ]
        environment.start("worker")
        wait_until(lambda: environment.http.get("/tasks/" + task_id).json()["status"] == "RUNNING")
        task = environment.http.get("/tasks/" + task_id).json()
        execution = task["attempt"]["execution"]
        handles.append(win32api.OpenProcess(0x00100000, False, execution["pid"]))
        if scenario == "child":
            child_pid = wait_until(
                lambda: next(
                    (
                        e["payload"]["child_pid"]
                        for e in environment.http.get(f"/tasks/{task_id}/events").json()["items"]
                        if e["payload"].get("child_pid")
                    ),
                    None,
                )
            )
            handles.append(win32api.OpenProcess(0x00100000, False, child_pid))
        cancelled = environment.cli("task", "cancel", task_id)
        assert cancelled["operation_result"]["status"] == "RUNNING"
        wait_until(lambda: environment.http.get("/tasks/" + task_id).json()["status"] == expected)
        result = environment.cli("task", "status", task_id)
        assert result["attempt"]["exit_confirmed"]
        assert all(
            win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_OBJECT_0
            for handle in handles
        )
        events = environment.cli("task", "events", task_id)["items"]
        assert sum(e["type"] == "attempt.finished" for e in events) == 1
        assert any(e["type"] == "task.cancel_not_effective" for e in events) == (
            expected == "SUCCEEDED"
        )
        assert bool(result["receipt"]) == (expected == "SUCCEEDED")
        assert len(environment.cli("task", "attempts", task_id)["items"]) == 1
        environment.cli("request", "resume", cancelled["request_id"])
        server.terminate()
        server.wait(timeout=5)
        environment.start("server")
        wait_until(lambda: environment.http.get("/system/health").status_code == 200)
        assert environment.cli("task", "status", task_id)["status"] == expected
    finally:
        if execution and any(
            win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_TIMEOUT
            for handle in handles
        ):
            stop_verified(execution)
        for handle in handles:
            handle.Close()
        environment.close()


def test_cli_register_preview_submit_execution_restart_and_request_replay(tmp_path, work_factory):
    directory, manifest = work_factory()
    independent = {
        "id": "clips",
        "mode": "independent",
        "videos": ["v1", "v2"],
        "targets": [{"platform": "fake", "account": "fake-default"}],
    }
    manifest["upload_units"].append(independent)
    del manifest["work"]["id"]
    manifest["work"]["ready"] = False
    save_manifest(directory, manifest)
    environment = Environment(tmp_path)
    try:
        server = environment.start("server")
        wait_until(lambda: environment.http.get("/system/health").status_code == 200)
        first = environment.cli("work", "prepare", "--dir", str(directory))
        second = environment.cli("work", "prepare", "--dir", str(directory))
        assert first["work"]["id"] == second["work"]["id"]
        assert first["work"]["ready"] is False
        environment.cli("work", "ready", "--dir", str(directory))
        registered = environment.cli(
            "work", "register", "--manifest", str(directory / "upload.yaml")
        )
        work_id = registered["operation_result"]["work_id"]
        assert environment.cli("work", "show", work_id)["status"] == "NOT_SUBMITTED"
        assert len(environment.cli("work", "preview", work_id)["expanded"]) == 3
        submitted = environment.cli("work", "upload", work_id)
        task_ids = [task["task_id"] for task in submitted["operation_result"]["tasks"]]
        assert len(task_ids) == 3
        cancelled = environment.cli("task", "cancel", task_ids[0])
        assert cancelled["operation_result"]["status"] == "CANCELLED"
        resubmitted = environment.cli("task", "reupload", task_ids[0])
        replacement = resubmitted["operation_result"]["tasks"][0]["task_id"]
        current_ids = [replacement, *task_ids[1:]]
        assert environment.cli("doctor")["workers"] == []
        worker = environment.start("worker")
        wait_until(
            lambda: all(
                environment.http.get("/tasks/" + task_id).json()["status"] == "SUCCEEDED"
                for task_id in current_ids
            )
        )
        for task_id in current_ids:
            task = environment.cli("task", "status", task_id)
            assert task["receipt"]["fake"] and task["attempt"]["exit_confirmed"]
        work_status = environment.cli("work", "status", work_id)
        assert work_status["work"]["status"] == "SUCCEEDED"
        assert len(work_status["tasks"]["items"]) == 4
        events = environment.cli("task", "events", replacement)["items"]
        assert any(event["type"] == "host.progress" for event in events)
        assert len(environment.cli("task", "attempts", replacement)["items"]) == 1
        # SSE reconnect is over a real socket, with exactly the same durable sequence.
        for after in (0, 1):
            with environment.http.stream(
                "GET",
                f"/tasks/{replacement}/events/stream",
                headers={"Last-Event-ID": str(after)},
                timeout=5,
            ) as stream:
                assert stream.status_code == 200
                event = next(
                    json.loads(line[6:])
                    for line in stream.iter_lines()
                    if line.startswith("data: ")
                )
                assert event["sequence"] == after + 1
        # Move source manifest after success; replay uses the saved original request.
        (directory / "upload.yaml").rename(directory / "moved.yaml")
        resumed = environment.cli("request", "resume", submitted["request_id"])
        assert resumed["operation_result"] == submitted["operation_result"]
        assert len(resumed["current_tasks"]) == 3
        worker.terminate()
        worker.wait(timeout=5)
        server.terminate()
        server.wait(timeout=5)
        environment.start("server")
        wait_until(lambda: environment.http.get("/system/health").status_code == 200)
        assert environment.cli("work", "show", work_id)["status"] == "SUCCEEDED"
        assert environment.cli("task", "status", task_ids[0])["status"] == "CANCELLED"
        assert environment.cli("task", "status", replacement)["previous_task_id"] == task_ids[0]
        assert len(list(directory.glob("*.mp4"))) == 2
        assert not list((tmp_path / "data").rglob("*.mp4"))
        time.sleep(3.1)
        assert all(not w["active"] for w in environment.cli("doctor")["workers"])
    finally:
        environment.close()


def test_cli_daily_weekly_rules_shared_tasks_and_versioned_management(tmp_path, work_factory):
    parent = tmp_path / "parent"
    _, manifest = work_factory(directory=parent / "work")
    environment = Environment(tmp_path)
    try:
        environment.start("server")
        wait_until(lambda: environment.http.get("/system/health").status_code == 200)
        fire = datetime.now(timezone.utc) + timedelta(seconds=12)
        local_time = fire.strftime("%H:%M:%S")
        daily = environment.cli(
            "schedule",
            "create",
            "--dir",
            str(parent),
            "--kind",
            "daily",
            "--time",
            local_time,
            "--timezone",
            "UTC",
        )["operation_result"]
        weekly = environment.cli(
            "schedule",
            "create",
            "--dir",
            str(parent),
            "--kind",
            "weekly",
            "--weekday",
            str(fire.isoweekday()),
            "--time",
            local_time,
            "--timezone",
            "UTC",
        )["operation_result"]
        assert len(environment.cli("schedule", "list")["items"]) == 2
        environment.start("worker")
        wait_until(
            lambda: (
                len(environment.http.get(f"/schedules/{daily['id']}/runs").json()["items"]) == 1
                and len(environment.http.get(f"/schedules/{weekly['id']}/runs").json()["items"])
                == 1
            )
        )
        wait_until(
            lambda: (
                environment.http.get("/works/" + manifest["work"]["id"]).json().get("status")
                == "SUCCEEDED"
            )
        )
        assert len(environment.cli("task", "list")["items"]) == 1
        runs = environment.cli("schedule", "runs", daily["id"])["items"]
        run = environment.cli("schedule", "run", runs[0]["id"])
        assert run["status"] == "COMPLETED" and len(run["tasks"]) == 1
        assert run["tasks"][0]["status"] == "SUCCEEDED"
        disabled = environment.cli("schedule", "disable", daily["id"])["operation_result"]
        assert disabled["enabled"] is False
        enabled = environment.cli("schedule", "enable", daily["id"])["operation_result"]
        assert enabled["enabled"] is True and enabled["version"] == 3
        updated = environment.cli(
            "schedule",
            "update",
            daily["id"],
            "--time",
            "23:59:59",
            "--max-attempts",
            "1",
            "--max-lateness-seconds",
            "10",
        )["operation_result"]
        assert updated["config"]["retry_policy"] == {"max_attempts": 1, "retry_delays_seconds": []}
        assert updated["config"]["max_lateness_seconds"] == 10
        assert len(environment.cli("schedule", "show", daily["id"])["versions"]) == 4
    finally:
        environment.close()


def test_cli_unreachable_keeps_saved_request_and_never_writes_database(tmp_path):
    environment = Environment(tmp_path)
    try:
        failed = environment.cli(
            "task", "cancel", "00000000-0000-0000-0000-000000000001", success=False
        )
        assert failed.returncode == 3
        failure = json.loads(failed.stderr)
        request_id = failure["details"]["request_id"]
        log = tmp_path / "data" / "requests" / (request_id + ".json")
        assert json.loads(log.read_text(encoding="utf-8"))["state"] == "pending"
        assert not (tmp_path / "data" / "core.sqlite3").exists()
    finally:
        environment.close()
