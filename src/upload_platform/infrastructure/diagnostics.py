"""统一脱敏与有界异常诊断辅助（无状态纯函数，绝不输出敏感凭据原文）。"""

import logging
import re
import traceback
from typing import Literal

from pydantic import ValidationError

from upload_platform.domain.core import Problem

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_COOKIE_HEADER = re.compile(r"(?im)\b((?:set-)?cookie\s*:\s*)([^\r\n]+)")
_AUTH_HEADER = re.compile(
    r"(?i)\b(authorization\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|(?:(?:bearer|basic|token)\s+)?[^\s,;'\")}\]]+)"
)
_BEARER_TOKEN = re.compile(r"(?i)\b(bearer\s+)[^\s,;'\")}\]]+")
_URL_PATTERN = re.compile(r"(?i)(?:https?|socks5h?)://[^\s'\"<>)}\]]+")
_URL_USERINFO = re.compile(r"(?i)((?:https?|socks5h?)://)([^/\s@]+)@")
_URL_QUERY_VALUE = re.compile(r"([?#&][^=&#\s]+)=([^&#\s]*)")

_SENSITIVE_KEYS = (
    "SESSDATA|bili_jct|DedeUserID__ckMd5|DedeUserID|"
    "BDUSS|STOKEN|PANPSC|BAIDUID|pass_token|bdstoken|"
    "session_uri|client_secret|code_verifier|"
    "authorization|access_token|refresh_token|access_key|credentials|credential|"
    "password|passwd|secret|cookies|cookie|token|api_key|apikey|session_id|csrf"
)
_JSON_SECRET = re.compile(
    rf"(?i)([\"'](?:{_SENSITIVE_KEYS})[\"']\s*:\s*)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^,\s}}\]]+)"
)
_KV_SECRET = re.compile(
    rf"(?i)\b((?:{_SENSITIVE_KEYS})\s*[:=]\s*)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;&}}\]]+)"
)


def _redact_url_query(match: re.Match[str]) -> str:
    url = _URL_USERINFO.sub(r"\1<REDACTED>@", match.group(0))
    if "?" not in url and "#" not in url:
        return url
    return _URL_QUERY_VALUE.sub(r"\1=<REDACTED>", url)


def sanitize_text(
    text: str | None,
    *,
    max_chars: int = 512,
    keep: Literal["head", "tail"] = "head",
) -> str:
    """脱敏常见凭据/Cookie/Token/URL 参数并严格截断长度。"""
    if not text or max_chars <= 0:
        return ""
    cleaned = str(text).replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _ANSI_ESCAPE.sub("", cleaned)
    cleaned = _CONTROL_CHARS.sub(" ", cleaned)
    cleaned = _COOKIE_HEADER.sub(r"\1<REDACTED>", cleaned)
    cleaned = _AUTH_HEADER.sub(r"\1<REDACTED>", cleaned)
    cleaned = _BEARER_TOKEN.sub(r"\1<REDACTED>", cleaned)
    cleaned = _URL_PATTERN.sub(_redact_url_query, cleaned)
    cleaned = _JSON_SECRET.sub(r'\1"<REDACTED>"', cleaned)
    cleaned = _KV_SECRET.sub(r"\1<REDACTED>", cleaned)
    cleaned = cleaned.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    if max_chars <= 3:
        return cleaned[-max_chars:] if keep == "tail" else cleaned[:max_chars]
    if keep == "tail":
        return "..." + cleaned[-(max_chars - 3) :]
    return cleaned[: max_chars - 3] + "..."


def format_exception_summary(exc: BaseException, *, max_chars: int = 300) -> str:
    """生成 `<异常类型>: <脱敏有界说明>`，绝不回显敏感原始输入。"""
    exc_type = type(exc).__name__
    if isinstance(exc, Problem):
        detail = sanitize_text(exc.message, max_chars=max_chars)
        summary = f"Problem({exc.code}): {detail}" if detail else f"Problem({exc.code})"
        return sanitize_text(summary, max_chars=max_chars)
    if isinstance(exc, ValidationError):
        items = []
        for err in exc.errors(include_url=False, include_context=False, include_input=False)[:3]:
            loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
            items.append(f"{loc}({err.get('type', 'invalid')})")
        total = exc.error_count()
        suffix = f" (+{total - len(items)} more)" if total > len(items) else ""
        detail = ", ".join(items) + suffix
        summary = f"{exc_type}: {detail}" if detail else exc_type
        return sanitize_text(summary, max_chars=max_chars)
    if isinstance(exc, OSError):
        parts: list[str] = []
        winerror = getattr(exc, "winerror", None)
        if winerror is not None:
            parts.append(f"winerror={winerror}")
        if exc.errno is not None:
            parts.append(f"errno={exc.errno}")
        msg = exc.strerror or str(exc)
        if msg:
            parts.append(str(msg))
        if exc.filename:
            parts.append(f"path={exc.filename}")
        detail = " ".join(parts).strip()
        summary = f"{exc_type}: {detail}" if detail else exc_type
        return sanitize_text(summary, max_chars=max_chars)
    raw = str(exc).strip()
    summary = f"{exc_type}: {raw}" if raw else exc_type
    return sanitize_text(summary, max_chars=max_chars)


def format_sanitized_traceback(exc: BaseException, *, max_chars: int = 4000) -> str:
    """格式化有界脱敏调用栈供服务端日志输出，保留最内层栈帧与脱敏异常摘要。"""
    frames = "".join(traceback.format_tb(exc.__traceback__, limit=-20))
    headline = format_exception_summary(exc, max_chars=min(500, max_chars))
    combined = f"{frames}{headline}" if frames else headline
    return sanitize_text(combined, max_chars=max_chars, keep="tail")


def log_deferred_exception(
    target_logger: logging.Logger,
    label: str,
    exc: BaseException,
    *,
    context: str = "",
    fenced_codes: tuple[str, ...] = ("execution_fenced", "dispatch_fenced"),
) -> None:
    """记录后台循环或监督延后异常：围栏冲突记简洁 warning，其余保留脱敏摘要与堆栈。"""
    suffix = f" {context}" if context else ""
    summary = format_exception_summary(exc, max_chars=300)
    if isinstance(exc, Problem) and exc.code in fenced_codes:
        target_logger.warning("%s: %s%s", label, summary, suffix)
        return
    target_logger.warning(
        "%s: %s%s\n%s",
        label,
        summary,
        suffix,
        format_sanitized_traceback(exc),
    )
