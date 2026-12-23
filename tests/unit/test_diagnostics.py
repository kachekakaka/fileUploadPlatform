"""统一脱敏与有界异常诊断辅助测试（WIN-COLD-TIMEOUT-STDERR / WIN-EXCEPTION-DIAGNOSTICS）。"""

import pytest
from pydantic import BaseModel, Field, ValidationError

from upload_platform.domain.core import Problem
from upload_platform.infrastructure.diagnostics import (
    format_exception_summary,
    format_sanitized_traceback,
    sanitize_text,
)


def test_sanitize_text_redacts_cookies_tokens_headers_and_url_queries():
    raw = (
        "Request failed Cookie: SESSDATA=secret_sess_123; bili_jct=csrf_456; DedeUserID=998877\n"
        "Set-Cookie: BDUSS=bduss_val_abc; STOKEN=stoken_def; PANPSC=panpsc_ghi; "
        "BAIDUID=baiduid_jkl; pass_token=pt_mno\n"
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.supersecret.sig\n"
        '{"access_token": "at_111", "refresh_token": "rt_222", "access_key": "ak_333", '
        '"credential": "cred_444", "password": "pw_555", "secret": "sec_666", '
        '"authorization": "Basic c2VjcmV0X2Jhc2lj", "token": "escaped_\\"tok_999"}\n'
        'Authorization="Bearer quoted_jwt_888"\n'
        "proxy=https://alice:super_pw_777@pan.baidu.com/rest/2.0/xpan/file?method=upload&access_token=tok_777&bdstoken=bds_888"
    )
    cleaned = sanitize_text(raw, max_chars=2000)
    for leaked in (
        "secret_sess_123",
        "csrf_456",
        "998877",
        "bduss_val_abc",
        "stoken_def",
        "panpsc_ghi",
        "baiduid_jkl",
        "pt_mno",
        "eyJhbGciOiJIUzI1NiJ9",
        "supersecret",
        "at_111",
        "rt_222",
        "ak_333",
        "cred_444",
        "pw_555",
        "sec_666",
        "c2VjcmV0X2Jhc2lj",
        "tok_999",
        "quoted_jwt_888",
        "super_pw_777",
        "tok_777",
        "bds_888",
    ):
        assert leaked not in cleaned, f"敏感值未打码: {leaked}\n{cleaned}"
    assert "<REDACTED>" in cleaned
    assert "pan.baidu.com/rest/2.0/xpan/file" in cleaned


def test_sanitize_text_folds_controls_and_bounds_head_or_tail():
    noisy = "prefix\x00\x07\x1b[31m" + ("A" * 100) + "TAIL_END_MARKER"
    head = sanitize_text(noisy, max_chars=60)
    tail = sanitize_text(noisy, max_chars=60, keep="tail")
    assert len(head) <= 60
    assert len(tail) <= 60
    assert "\x00" not in head and "\x07" not in head and "\x1b" not in head
    assert head.startswith("prefix")
    assert tail.endswith("TAIL_END_MARKER")


def test_format_exception_summary_handles_oserror_validation_problem_and_generic():
    os_exc = PermissionError(13, "Access is denied: token=top_secret_xyz")
    os_exc.winerror = 5
    os_summary = format_exception_summary(os_exc, max_chars=200)
    assert "PermissionError" in os_summary
    assert "winerror=5" in os_summary
    assert "top_secret_xyz" not in os_summary
    assert len(os_summary) <= 200

    class Sample(BaseModel):
        count: int = Field(ge=1)
        nested_token: int

    with pytest.raises(ValidationError) as exc_info:
        Sample.model_validate({"count": "BDUSS=leak_me_999", "nested_token": "SESSDATA=leak_888"})
    val_summary = format_exception_summary(exc_info.value, max_chars=200)
    assert "ValidationError" in val_summary
    assert "count" in val_summary
    assert "leak_me_999" not in val_summary
    assert "leak_888" not in val_summary
    assert len(val_summary) <= 200

    prob_summary = format_exception_summary(
        Problem("engine_unavailable", "失败 BDUSS=secret_bduss_1"), max_chars=200
    )
    assert "Problem(engine_unavailable)" in prob_summary
    assert "secret_bduss_1" not in prob_summary

    empty_summary = format_exception_summary(RuntimeError())
    assert empty_summary == "RuntimeError"


def test_format_sanitized_traceback_bounds_and_redacts():
    def inner():
        raise RuntimeError("boom Authorization: Bearer secret_jwt_token_999")

    try:
        inner()
    except RuntimeError as exc:
        tb = format_sanitized_traceback(exc, max_chars=400)
    assert "inner" in tb
    assert "RuntimeError" in tb
    assert "secret_jwt_token_999" not in tb
    assert "<REDACTED>" in tb
    assert len(tb) <= 400
