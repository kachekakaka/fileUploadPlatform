from contextlib import asynccontextmanager
import asyncio
import json
from typing import Literal

from fastapi import FastAPI, Request, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse, Response
from fastapi.openapi.utils import get_openapi
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from pydantic import ValidationError
from starlette.exceptions import HTTPException

from upload_platform import __version__
from upload_platform.application.contracts import (
    Registration,
    Submission,
    ResolutionRequest,
    DirectoryResolutionRequest,
    ScheduleRequest,
    SchedulePatch,
    Empty,
    CollectionCandidate,
    CollectionRetry,
    StrictModel,
)
from upload_platform.application.service import Service
from upload_platform.application import collections
from upload_platform.application.dashboard import (
    AccountView,
    BatchCancelResponse,
    BatchDetail,
    BatchPage,
    Dashboard,
    DirectoryEventPage,
    DirectoryOperationCancelResponse,
    DirectoryOperationDetail,
    DirectoryOperationResubmitResponse,
    DirectoryResolutionResponse,
    RemoteDirectoryListing,
    RemoteQueryList,
    RemoteQueryRow,
    TaskDetail,
    TaskPage,
)
from upload_platform.application.submissions import UnifiedSubmissions
from upload_platform.api import web
from upload_platform.application.remote_queries import RemoteQueries
from upload_platform.application.login_sessions import (
    LoginSessions,
    LoginRequest,
    LoginView,
    LoginList,
    SystemCapabilities,
    summary,
)
from upload_platform.application.accounts import (
    Accounts,
    AccountPreferences,
    MaintenanceRequest,
    ProcessIdentity,
    AccountEnabled,
)
from upload_platform.config import Config
from upload_platform.domain.core import Problem, uid, now, TASK_TRANSITIONS
from upload_platform.infrastructure import database as db
from upload_platform.scheduling.runtime import ScheduleService


class SystemHealth(StrictModel):
    api: Literal["ready"]
    database: Literal["ready"]
    deployment_id: str
    workers: list[dict]


def create_app(config=None, database=None, service=None):
    config = config or Config.from_env()
    database = database or db.Database(config)
    service = service or Service(database)
    schedules = ScheduleService(service)
    accounts = Accounts(service)
    login_sessions = LoginSessions(accounts)
    remote_queries = RemoteQueries(service)
    dashboard = web.DashboardAccess(config)
    dashboard_data = Dashboard(service, login_sessions)

    @asynccontextmanager
    async def lifespan(app):
        from upload_platform.execution.job_observer import JobObserver

        app.state.deployment_id = database.initialize()
        await asyncio.to_thread(remote_queries.recover_exited)
        accounts.recover_observers()
        login_sessions.start()
        observer = JobObserver(database)
        observer.start()
        try:
            yield
        finally:
            await asyncio.to_thread(observer.close)
            await asyncio.to_thread(login_sessions.close)
            database.close()

    app = FastAPI(
        title="Upload Platform", version=__version__, lifespan=lifespan, redirect_slashes=False
    )
    app.state.database, app.state.service = database, service
    app.state.login_sessions = login_sessions

    def error(request, problem):
        return JSONResponse(
            {
                "code": problem.code,
                "message": problem.message,
                "request_id": getattr(request.state, "request_id", uid()),
                "details": problem.details,
            },
            status_code=problem.status,
            headers={"Cache-Control": "no-store"}
            if request.url.path.startswith("/api/v1/account-login-sessions")
            else None,
        )

    @app.middleware("http")
    async def local_only(request, call_next):
        request.state.request_id = uid()
        headers = request.headers
        gui = headers.get("x-upload-platform-client") == "gui-bridge-v1"
        path = request.url.path
        gui_route = path == "/api/v1/account-login-sessions" or path.startswith(
            "/api/v1/account-login-sessions/"
        )
        gui_read = request.method == "GET" and (
            path in ("/api/v1/system/health", "/api/v1/system/capabilities")
            or (path == "/api/v1/accounts" and request.query_params.get("view") == "summary")
        )
        if gui and not (gui_route or gui_read):
            return error(request, Problem("forbidden_source", "界面接入标识不允许访问此入口", 403))
        forwarded = any(
            name in ("forwarded", "x-real-ip", "via") or name.startswith("x-forwarded-")
            for name in headers
        )
        if headers.getlist("host") != [config.host] or forwarded:
            return error(
                request,
                Problem("forbidden_source", "只接受指定本机地址且不允许转发头", 403),
            )
        browser = any(name == "origin" or name.startswith("sec-fetch-") for name in headers)
        public = path in web.PUBLIC_METHODS
        if public and request.method == "OPTIONS":
            try:
                return web.cors(web.preflight(request))
            except Problem as exc:
                return web.cors(error(request, exc))
        dashboard_api = (
            not public
            and path.startswith("/api/v1/")
            and (browser or path == web.DASHBOARD_SESSION)
        )
        deployment_id = app.state.deployment_id if path.startswith(web.PREFIX + "/") else None
        expected = headers.getlist(web.DEPLOYMENT_HEADER)
        resource = path.endswith("/events/stream") or path.endswith("/qr")
        if resource and request.method == "GET":
            expected += request.query_params.getlist("deployment")
        embedded = headers.get("referer", "").startswith(dashboard.origin + "/embed/")
        if deployment_id and (expected or embedded) and expected != [deployment_id]:
            message = (
                "上传平台部署已切换，请核对原单" if expected else "此 MuMu 工作区尚未绑定上传平台"
            )
            conflict = error(request, Problem("binding", message, 409))
            conflict.headers[web.DEPLOYMENT_HEADER] = deployment_id
            conflict.headers["Cache-Control"] = "no-store"
            return web.cors(conflict) if public else conflict
        request.state.dashboard = dashboard_api
        if dashboard_api:
            try:
                if gui:
                    raise Problem("forbidden_source", "桥接接口只接受本机程序请求", 403)
                dashboard.authorize(request)
            except Problem as exc:
                return error(request, exc)
        if request.method in web.WRITES:
            if not (public or dashboard_api or (gui and gui_route)) and (
                headers.get("x-upload-platform-client") != "cli-v1"
            ):
                return error(request, Problem("forbidden_source", "修改请求缺少客户端标识", 403))
            if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                denied = error(
                    request, Problem("invalid_content_type", "修改请求只接受 application/json", 400)
                )
                return web.cors(denied) if public else denied
        response = await call_next(request)
        if public:
            web.cors(response)
        if deployment_id:
            response.headers[web.DEPLOYMENT_HEADER] = deployment_id
        if path == web.PREFIX + "/system/health":
            response.headers["Cache-Control"] = "no-store"
        if gui_route or (dashboard_api and not path.endswith("/events/stream")):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Request-ID"] = request.state.request_id
        return response

    @app.exception_handler(Problem)
    async def problem_handler(request, exc):
        return error(request, exc)

    @app.exception_handler(HTTPException)
    async def http_handler(request, exc):
        return error(
            request,
            Problem(
                "not_found" if exc.status_code == 404 else "http_error",
                "接口不存在" if exc.status_code == 404 else "请求方法不支持",
                exc.status_code,
            ),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request, exc):
        errors = exc.errors()
        status = 400 if any(e["type"] == "json_invalid" for e in errors) else 422
        details = [{"loc": e["loc"], "type": e["type"], "message": e["msg"]} for e in errors]
        return error(
            request, Problem("invalid_request", "请求不符合契约", status, {"errors": details})
        )

    @app.exception_handler(SQLAlchemyError)
    async def database_handler(request, exc):
        return error(
            request, Problem("service_unavailable", "数据库暂不可用，请使用原请求重试", 503)
        )

    @app.exception_handler(ValidationError)
    async def model_handler(request, exc):
        return error(
            request,
            Problem(
                "invalid_request",
                "配置或描述不符合契约",
                422,
                {"errors": exc.errors(include_input=False, include_context=False)},
            ),
        )

    @app.exception_handler(Exception)
    async def unexpected_handler(request, exc):
        return error(request, Problem("internal_error", "服务处理失败，请保留请求标识后重试", 503))

    def key(request):
        return request.headers.get("idempotency-key")

    def response(result, request=None):
        status, data = result
        if request is not None:
            data = web.management_view(request, data)
        return JSONResponse(data, status_code=status)

    prefix = "/api/v1"

    @app.get(prefix + "/accounts")
    def account_list(view: Literal["summary"] | None = None):
        with database.read() as conn:
            values = db.many(conn, select(db.accounts))
            for value in values:
                value["blocks"] = db.many(
                    conn,
                    select(db.account_blocks).where(db.account_blocks.c.account_id == value["id"]),
                )
            return {
                "items": [summary(x, x["blocks"]) for x in values] if view == "summary" else values
            }

    def client_maintenance(operation_id):
        if accounts.get(operation_id)["execution"].get("login_session"):
            raise Problem("login_server_owned", "界面扫码由服务托管，请使用会话入口", 409)

    @app.get(prefix + "/system/capabilities", response_model=SystemCapabilities)
    def system_capabilities():
        return login_sessions.capabilities()

    @app.post(prefix + "/account-login-sessions", status_code=202, response_model=LoginView)
    def login_create(body: LoginRequest, request: Request):
        return response(login_sessions.create(key(request), body))

    @app.get(prefix + "/account-login-sessions", response_model=LoginList)
    def login_list(active: bool = True, account_id: str | None = None):
        return login_sessions.listing(active, account_id)

    @app.get(prefix + "/account-login-sessions/{session_id}", response_model=LoginView)
    def login_get(session_id: str):
        return login_sessions.view(session_id)

    @app.get(
        prefix + "/account-login-sessions/{session_id}/qr",
        response_class=Response,
        responses={
            200: {"content": {"image/png": {"schema": {"type": "string", "format": "binary"}}}}
        },
    )
    def login_image(session_id: str, challenge_id: str):
        return Response(login_sessions.image(session_id, challenge_id), media_type="image/png")

    @app.post(prefix + "/account-login-sessions/{session_id}/cancel", response_model=LoginView)
    def login_cancel(session_id: str, body: Empty, request: Request):
        return response(login_sessions.cancel(session_id, key(request)))

    @app.post(prefix + "/account-login-sessions/{session_id}/resume", response_model=LoginView)
    def login_resume(session_id: str, body: Empty, request: Request):
        return response(login_sessions.resume(session_id, key(request)))

    @app.patch(prefix + "/accounts/{account_id}")
    def account_enabled(account_id: str, body: AccountEnabled, request: Request):
        return response(accounts.enabled(account_id, key(request), body), request)

    @app.patch(
        prefix + "/accounts/{account_id}/preferences",
        response_model=AccountView,
        response_model_exclude_unset=True,
    )
    def account_preferences(account_id: str, body: AccountPreferences, request: Request):
        return response(accounts.preferences(account_id, key(request), body), request)

    @app.get(
        prefix + "/accounts/{account_id}/remote-directories",
        response_model=RemoteDirectoryListing,
    )
    def account_remote_directories(
        account_id: str,
        dir: str = Query("/"),
        page: int = Query(1, ge=1),
        page_size: int = Query(200, ge=1, le=1000),
    ):
        from upload_platform.adapters.baidu.runtime import list_remote_dir

        with database.read() as conn:
            account = db.get(conn, db.accounts, account_id)
        return list_remote_dir(
            config, account, dir, page=page, page_size=page_size, database=database
        )

    @app.post(prefix + "/account-maintenance", status_code=201)
    def maintenance_create(body: MaintenanceRequest, request: Request):
        return response(accounts.create(key(request), body))

    @app.get(prefix + "/account-maintenance/{operation_id}")
    def maintenance_get(operation_id: str):
        return accounts.get(operation_id)

    @app.post(prefix + "/account-maintenance/{operation_id}/start")
    def maintenance_start(operation_id: str, body: Empty, request: Request):
        client_maintenance(operation_id)
        return response(accounts.start(operation_id, key(request)))

    @app.post(prefix + "/account-maintenance/{operation_id}/process")
    def maintenance_process(operation_id: str, body: ProcessIdentity, request: Request):
        client_maintenance(operation_id)
        return response(accounts.process(operation_id, key(request), body))

    @app.post(prefix + "/account-maintenance/{operation_id}/complete")
    def maintenance_complete(operation_id: str, body: Empty, request: Request):
        client_maintenance(operation_id)
        return response(accounts.complete(operation_id, key(request)))

    @app.post(prefix + "/account-maintenance/{operation_id}/identified")
    def maintenance_identified(operation_id: str, body: Empty, request: Request):
        client_maintenance(operation_id)
        return response(accounts.identified(operation_id, key(request)))

    @app.post(prefix + "/works", status_code=201)
    def register(body: Registration, request: Request):
        return response(service.registration(key(request), body))

    @app.get(prefix + "/works")
    def works(limit: int = Query(50, ge=1, le=200), cursor: str | None = None):
        page = service.listing(db.works, limit, cursor)
        page["items"] = [service.work(item["id"]) for item in page["items"]]
        return page

    @app.get(prefix + "/works/{work_id}")
    def work(work_id: str):
        return service.work(work_id)

    @app.post(prefix + "/works/{work_id}/preview")
    def preview(work_id: str, body: Empty):
        return service.preview(work_id)

    @app.post(prefix + "/works/{work_id}/submit", status_code=201)
    def submit(work_id: str, body: Submission, request: Request):
        return response(service.submit(work_id, key(request), body))

    @app.get(prefix + "/works/{work_id}/tasks")
    def work_tasks(work_id: str, limit: int = Query(50, ge=1, le=200), cursor: str | None = None):
        service.work(work_id)
        return service.listing(db.tasks, limit, cursor, work_id=work_id)

    @app.get(prefix + "/tasks", response_model=TaskPage)
    def tasks(
        limit: int = Query(50, ge=1, le=200),
        cursor: str | None = None,
        work_id: str | None = None,
        status: str | None = None,
        platform: Literal["bilibili", "baidu", "fake"] | None = None,
        account_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
        sort: Literal["newest", "oldest"] | None = None,
    ):
        if status and status not in TASK_TRANSITIONS:
            raise Problem("invalid_status", "未知任务状态")
        return dashboard_data.tasks(
            limit, cursor, sort, work_id, status, account_id, platform, since, until
        )

    @app.get(
        prefix + "/tasks/{task_id}", response_model=TaskDetail, response_model_exclude_unset=True
    )
    def task(task_id: str, request: Request):
        data = service.task(task_id)
        actions = service.available_actions(data)
        if data.get("collection"):
            retryable = data["collection"]["state"] in ("failed", "uncertain")
            actions["collection/retry"] = {
                "allowed": retryable,
                "reason": None if retryable else "当前无需重试归集",
            }
            if retryable:
                with database.read() as conn:
                    sequence = collections.confirmation_sequence(conn, task_id)
                if sequence is not None:
                    actions["collection/retry"]["confirmation_sequence"] = sequence
        query_reason = None
        try:
            remote_queries.prepare(task_id)
        except Problem as exc:
            query_reason = exc.message
        actions["query"] = {"allowed": query_reason is None, "reason": query_reason}
        return web.management_view(request, {**data, "available_actions": actions})

    @app.post(prefix + "/tasks/{task_id}/query")
    def task_query(task_id: str, body: Empty, request: Request):
        return response(remote_queries.query(task_id, key(request)), request)

    def member_work_id(relation, identifier):
        # A history lookup or a resubmit only needs membership, not the full
        # manifest, receipts and last attempt of a large batch.
        with database.read() as conn:
            work_id = conn.scalar(select(relation.c.work_id).where(relation.c.id == identifier))
        if work_id is None:
            raise Problem("not_found", "资源不存在", 404)
        return work_id

    @app.get(prefix + "/tasks/{task_id}/queries")
    def task_queries(task_id: str, request: Request):
        member_work_id(db.tasks, task_id)
        with database.read() as conn:
            value = {
                "items": db.many(
                    conn,
                    select(db.remote_queries)
                    .where(db.remote_queries.c.task_id == task_id)
                    .order_by(
                        db.remote_queries.c.started_at.desc(),
                        db.remote_queries.c.generation.desc(),
                    ),
                )
            }

        return web.management_view(request, value)

    @app.post(prefix + "/tasks/{task_id}/collection/verify")
    def verify_collection_candidate(task_id: str, body: CollectionCandidate, request: Request):
        return response(remote_queries.query(task_id, key(request), body), request)

    @app.post(prefix + "/tasks/{task_id}/cancel")
    def cancel(task_id: str, body: Empty, request: Request):
        return response(service.cancel(task_id, key(request), body))

    @app.post(prefix + "/tasks/{task_id}/collection/retry")
    def retry_collection(task_id: str, body: CollectionRetry, request: Request):
        return response(
            service.mutate(
                "collection-retry:" + task_id,
                key(request),
                body,
                lambda: None,
                lambda conn, _: collections.retry(conn, task_id, body.confirmed_absent_at_sequence),
            )
        )

    @app.post(prefix + "/tasks/{task_id}/resubmit", status_code=201)
    def resubmit(task_id: str, body: Submission, request: Request):
        # Reading the task is safe on replay; never access its files before key lookup.
        work_id = member_work_id(db.tasks, task_id)
        return response(service.submit(work_id, key(request), body, previous=task_id))

    @app.post(prefix + "/tasks/{task_id}/resolve")
    def resolve(task_id: str, body: ResolutionRequest, request: Request):
        return response(service.resolve(task_id, key(request), body))

    @app.get(prefix + "/tasks/{task_id}/attempts")
    def attempts(
        task_id: str,
        request: Request,
        limit: int = Query(50, ge=1, le=200),
        cursor: str | None = None,
    ):
        member_work_id(db.tasks, task_id)
        return web.management_view(
            request, service.listing(db.attempts, limit, cursor, task_id=task_id)
        )

    @app.get(prefix + "/tasks/{task_id}/resolutions")
    def resolutions(task_id: str, limit: int = Query(50, ge=1, le=200), cursor: str | None = None):
        member_work_id(db.tasks, task_id)
        return service.listing(db.resolutions, limit, cursor, task_id=task_id)

    @app.get(prefix + "/tasks/{task_id}/events")
    def events(
        task_id: str, after_sequence: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)
    ):
        return service.event_page(task_id, after_sequence, limit)

    @app.get(prefix + "/tasks/{task_id}/events/stream")
    async def stream(task_id: str, request: Request, after_sequence: int = Query(0, ge=0)):
        await asyncio.to_thread(member_work_id, db.tasks, task_id)
        try:
            after = int(request.headers.get("last-event-id", after_sequence))
            if after < 0:
                raise ValueError()
        except ValueError as exc:
            raise Problem("invalid_cursor", "Last-Event-ID 必须为非负整数") from exc

        def mark_published(delivered):
            with database.transaction() as conn:
                conn.execute(
                    update(db.outbox)
                    .where(db.outbox.c.event_id.in_(delivered), db.outbox.c.published_at.is_(None))
                    .values(published_at=now())
                )

        async def generate():
            nonlocal after
            stopping = getattr(app.state, "portable_stopping", None)
            while not (stopping and stopping.is_set()) and not await request.is_disconnected():
                page = await asyncio.to_thread(service.event_page, task_id, after, 200)
                if not page["items"]:
                    yield ": keepalive\n\n"
                    await asyncio.sleep(0.5)
                    continue
                delivered = []
                try:
                    for item in page["items"]:
                        yield f"id: {item['sequence']}\nevent: task\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
                        after = item["sequence"]
                        delivered.append(item["id"])
                finally:
                    if delivered:
                        await asyncio.to_thread(mark_published, delivered)

        return StreamingResponse(
            generate(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
        )

    @app.post(prefix + "/schedules", status_code=201)
    def create_schedule(body: ScheduleRequest, request: Request):
        return response(schedules.create(key(request), body))

    @app.get(prefix + "/schedules")
    def list_schedules(
        limit: int = Query(50, ge=1, le=200),
        cursor: str | None = None,
        view: Literal["summary"] | None = None,
    ):
        page = service.listing(db.schedules, limit, cursor)
        if view == "summary":
            page["items"] = [schedules.with_recent_run(row) for row in page["items"]]
        return page

    @app.get(prefix + "/schedules/{schedule_id}")
    def get_schedule(schedule_id: str):
        return schedules.detail(schedule_id)

    @app.patch(prefix + "/schedules/{schedule_id}")
    def patch_schedule(schedule_id: str, body: SchedulePatch, request: Request):
        return response(schedules.patch(schedule_id, key(request), body))

    @app.get(prefix + "/schedules/{schedule_id}/runs")
    def schedule_runs(
        schedule_id: str, limit: int = Query(50, ge=1, le=200), cursor: str | None = None
    ):
        schedules.detail(schedule_id)
        return service.listing(db.runs, limit, cursor, schedule_id=schedule_id)

    @app.get(prefix + "/schedule-runs/{run_id}")
    def schedule_run(run_id: str):
        return schedules.run_detail(run_id)

    @app.get(prefix + "/dashboard/batches/{batch_id}", include_in_schema=False)
    def batch_progress(batch_id: str, request: Request):
        if not request.state.dashboard:
            raise Problem("forbidden_source", "批次进度仅供本机面板读取", 403)
        return web.management_view(request, dashboard_data.batch_progress(batch_id))

    @app.get(prefix + "/batches", response_model=BatchPage)
    def batches(
        limit: int = Query(20, ge=1, le=200),
        cursor: str | None = None,
        work_id: str | None = None,
    ):
        return service.batch_list(limit=limit, cursor=cursor, work_id=work_id)

    @app.get(prefix + "/batches/{batch_id}", response_model=BatchDetail)
    def batch_detail(batch_id: str, request: Request):
        return web.management_view(request, service.batch(batch_id))

    @app.post(prefix + "/batches/{batch_id}/cancel", response_model=BatchCancelResponse)
    def batch_cancel(batch_id: str, body: Empty, request: Request):
        return response(service.cancel_batch(batch_id, key(request), body))

    @app.get(
        prefix + "/directory-operations/{operation_id}",
        response_model=DirectoryOperationDetail,
    )
    def directory_operation_detail(operation_id: str, request: Request):
        data = service.directory_operation(operation_id)
        actions = dict(data["available_actions"])
        query_reason = None
        try:
            remote_queries.prepare_directory(operation_id)
        except Problem as exc:
            query_reason = exc.message
        actions["query"] = {"allowed": query_reason is None, "reason": query_reason}
        return web.management_view(request, {**data, "available_actions": actions})

    @app.post(
        prefix + "/directory-operations/{operation_id}/query",
        response_model=RemoteQueryRow,
        response_model_exclude_unset=True,
    )
    def directory_operation_query(operation_id: str, body: Empty, request: Request):
        return response(remote_queries.query_directory(operation_id, key(request)), request)

    @app.get(
        prefix + "/directory-operations/{operation_id}/queries",
        response_model=RemoteQueryList,
        response_model_exclude_unset=True,
    )
    def directory_operation_queries(operation_id: str, request: Request):
        member_work_id(db.directory_operations, operation_id)
        with database.read() as conn:
            value = {
                "items": db.many(
                    conn,
                    select(db.remote_queries)
                    .where(db.remote_queries.c.directory_operation_id == operation_id)
                    .order_by(
                        db.remote_queries.c.started_at.desc(),
                        db.remote_queries.c.generation.desc(),
                    ),
                )
            }
        return web.management_view(request, value)

    @app.post(
        prefix + "/directory-operations/{operation_id}/cancel",
        response_model=DirectoryOperationCancelResponse,
    )
    def directory_operation_cancel(operation_id: str, body: Empty, request: Request):
        return response(service.cancel_directory_operation(operation_id, key(request), body))

    @app.post(
        prefix + "/directory-operations/{operation_id}/resubmit",
        status_code=201,
        response_model=DirectoryOperationResubmitResponse,
    )
    def directory_operation_resubmit(operation_id: str, body: Submission, request: Request):
        return response(service.resubmit_directory_operation(operation_id, key(request), body))

    @app.post(
        prefix + "/directory-operations/{operation_id}/resolve",
        response_model=DirectoryResolutionResponse,
    )
    def directory_operation_resolve(
        operation_id: str, body: DirectoryResolutionRequest, request: Request
    ):
        return response(service.resolve_directory_operation(operation_id, key(request), body))

    @app.get(
        prefix + "/directory-operations/{operation_id}/events",
        response_model=DirectoryEventPage,
    )
    def directory_operation_events(
        operation_id: str,
        after_sequence: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
    ):
        return service.directory_event_page(operation_id, after_sequence, limit)

    @app.get(prefix + "/platforms")
    def platforms():
        return {"items": dashboard_data.platforms()}

    @app.get(prefix + "/system/overview")
    def overview():
        return dashboard_data.overview(app.version)

    @app.get(prefix + "/system/health", response_model=SystemHealth)
    def health():
        with database.read() as conn:
            conn.execute(select(db.schema_version)).all()
            registered = db.many(conn, select(db.workers))
        return {
            "api": "ready",
            "database": "ready",
            "deployment_id": app.state.deployment_id,
            "workers": [
                {
                    **worker,
                    "active": worker["status"] == "RUNNING"
                    and worker["heartbeat_at"] > now() - config.lease_seconds,
                }
                for worker in registered
            ],
        }

    web.attach_web(app, config, dashboard, UnifiedSubmissions(service))

    def public_openapi():
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
        schema["components"]["schemas"]["ErrorResponse"] = {
            "type": "object",
            "required": ["code", "message", "request_id", "details"],
            "properties": {
                "code": {"type": "string"},
                "message": {"type": "string"},
                "request_id": {"type": "string"},
                "details": {"type": "object", "additionalProperties": True},
            },
            "additionalProperties": False,
        }
        for path, methods in schema["paths"].items():
            for method, operation in methods.items():
                if path.startswith(web.PREFIX + "/"):
                    operation.setdefault("parameters", []).append(
                        {
                            "name": web.DEPLOYMENT_HEADER,
                            "in": "header",
                            "required": False,
                            "description": "预期部署 UUID。与当前数据库不符时返回 409，业务操作不会执行。",
                            "schema": {"type": "string", "format": "uuid"},
                        }
                    )
                if method in ("post", "patch") and path not in web.PUBLIC_METHODS:
                    headers = [
                        {
                            "name": "X-Upload-Platform-Client",
                            "in": "header",
                            "required": True,
                            "schema": (
                                {"type": "string", "enum": ["cli-v1", "gui-bridge-v1"]}
                                if path.startswith("/api/v1/account-login-sessions")
                                else {"type": "string", "const": "cli-v1"}
                            ),
                        }
                    ]
                    if not path.endswith("/preview"):
                        headers.append(
                            {
                                "name": "Idempotency-Key",
                                "in": "header",
                                "required": True,
                                "schema": {"type": "string", "format": "uuid"},
                            }
                        )
                    operation.setdefault("parameters", []).extend(headers)
                for status in (400, 403, 404, 409, 410, 422, 503):
                    operation.setdefault("responses", {})[str(status)] = {
                        "description": "统一错误响应",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/ErrorResponse"}
                            }
                        },
                    }
        app.openapi_schema = schema
        return schema

    app.openapi = public_openapi
    return app
