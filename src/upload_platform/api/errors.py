"""Shared public errors before and after preview response headers are sent."""

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from upload_platform.domain.core import Problem


def public_problem(exc):
    if isinstance(exc, Problem):
        return exc
    if isinstance(exc, SQLAlchemyError):
        return Problem("service_unavailable", "数据库暂不可用，请使用原请求重试", 503)
    if isinstance(exc, ValidationError):
        return Problem(
            "invalid_request",
            "配置或描述不符合契约",
            422,
            {"errors": exc.errors(include_input=False, include_context=False)},
        )
    return Problem("internal_error", "服务处理失败，请保留请求标识后重试", 503)


def error_body(problem, request_id):
    return {
        "code": problem.code,
        "message": problem.message,
        "request_id": request_id,
        "details": problem.details,
    }
