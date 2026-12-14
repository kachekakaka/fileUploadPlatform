"""One optional NDJSON response for the lifetime of a synchronous preview."""

import asyncio
from threading import Event

from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from upload_platform.api.errors import error_body, public_problem


NDJSON = "application/x-ndjson"
PROGRESS_INTERVAL = 0.3


class PreviewStopped(Exception):
    pass


def stream_preview(request, preview, body, model, *, exclude_unset=True, **options):
    stopped = Event()
    stopping = getattr(request.app.state, "portable_stopping", None)
    request_id = request.state.request_id
    latest = None

    def report(phase, **counts):
        nonlocal latest
        if stopped.is_set() or (stopping and stopping.is_set()):
            raise PreviewStopped
        # A single writer replaces the snapshot. Never queue callbacks per file.
        latest = {"type": "progress", "phase": phase, **counts}

    def compute():
        try:
            result = preview(body, progress=report, **options)
            # StreamingResponse bypasses FastAPI's normal response_model handling.
            data = model.model_validate(result).model_dump_json(exclude_unset=exclude_unset)
            return b'{"type":"result","data":' + data.encode("utf-8") + b"}\n"
        except PreviewStopped:
            return None
        except Exception as exc:
            problem = public_problem(exc)
            error = error_body(problem, request_id)
            line = {"type": "error", "status": problem.status, "error": error}
            return JSONResponse(line).body + b"\n"

    async def lines():
        work = asyncio.create_task(run_in_threadpool(compute))
        sent = None
        try:
            while not work.done():
                ready, _ = await asyncio.wait([work], timeout=PROGRESS_INTERVAL)
                if ready:
                    break
                if (stopping and stopping.is_set()) or await request.is_disconnected():
                    return
                current = latest
                if current != sent:
                    sent = current
                    yield JSONResponse(current).body + b"\n"
            final = work.result()
            if final is not None:
                yield final
        finally:
            stopped.set()
            work.cancel()

    return StreamingResponse(lines(), media_type=NDJSON, headers={"Cache-Control": "no-store"})


def preview_responses():
    """OpenAPI describes the individual lines, including errors inside HTTP 200."""
    count = {"type": "integer", "minimum": 0}
    progress = {
        "type": "object",
        "required": ["type", "phase"],
        "properties": {
            "type": {"const": "progress"},
            "phase": {"enum": ["scan", "manifest", "files", "directories", "finalize"]},
            "found": count,
            "done": count,
            "total": count,
        },
    }
    result = {
        "type": "object",
        "required": ["type", "data"],
        "properties": {
            "type": {"const": "result"},
            "data": {"$ref": "#/components/schemas/SubmissionPreview"},
        },
    }
    error = {
        "type": "object",
        "required": ["type", "status", "error"],
        "properties": {
            "type": {"const": "error"},
            "status": {"type": "integer"},
            "error": {"$ref": "#/components/schemas/ErrorResponse"},
        },
    }
    return {
        200: {
            "description": "默认返回 JSON。progress=1 时按行返回 NDJSON，每行符合下列结构。"
            "零到多条 progress 后以一条 result 或 error 结束，缺少结束行表示预览未完成。",
            "content": {NDJSON: {"schema": {"oneOf": [progress, result, error]}}},
        }
    }
