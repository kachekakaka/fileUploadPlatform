"""Windows 成品包与便携包端到端测试共用的解包、版本核验与进程托管辅助。"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import time
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile

import httpx

from helpers.bilibili_cases import write_fixture_engine_config

ORIGIN = "http://127.0.0.1:8765"
DEPLOYMENT = "X-Upload-Platform-Deployment"
FIXTURE_BUILD_ID = "core-protocol-v1-fixture"


def wait_until(fn, timeout=45):
    """在时限内轮询直到条件返回真值，超时抛出断言错误。"""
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


def assert_port_free(port=8765, host="127.0.0.1"):
    """确认本机测试端口未被其他进程占用。"""
    with socket.socket() as probe:
        probe.bind((host, port))


def extract_bundle(zip_path, destination):
    """校验 ZIP 完整性与干净度（不含数据库、媒体或日志），解压并返回唯一根目录。"""
    with ZipFile(zip_path) as archive:
        assert archive.testzip() is None
        assert not any(
            name.lower().endswith((".sqlite3", ".mp4", ".log")) for name in archive.namelist()
        )
        archive.extractall(destination)
    (bundle,) = destination.iterdir()
    return bundle


def verify_portable_readme(path, schema_version):
    """说明随包独立使用。相对链接须留在说明所在目录内。"""
    from tools.check_docs import parse_document

    path = path.resolve()
    text = path.read_text(encoding="utf-8-sig")
    versions = re.findall(r"本包使用数据库结构版本 (\d+)", text)
    assert versions == [str(schema_version)], (
        f"{path.name} 数据库版本与程序不符，说明为 {versions}，程序为 {schema_version}"
    )
    root = path.parent
    doc = parse_document(path, root, text=text)
    for link in doc.links:
        url = urlsplit(link.target)
        if url.scheme or url.netloc:
            continue
        target = (root / unquote(url.path)).resolve() if url.path else path
        assert target.is_relative_to(root) and target.exists(), f"包内引用无效：{link.target}"
        if url.fragment and target == path:
            assert unquote(url.fragment) in doc.anchors, f"说明标题不存在：{link.target}"


def verify_bundle_metadata(bundle, *, mumu_checkout=None):
    """核验包内运行时版本、OpenAPI 声明、Python 主次版本及可选 MuMu 修订号一致。"""
    python = bundle / "runtime/python.exe"
    python_version_output = subprocess.check_output([str(python), "--version"], text=True).strip()
    packaged_version = subprocess.check_output(
        [str(python), "-B", "-c", "from upload_platform import __version__; print(__version__)"],
        text=True,
    ).strip()
    assert packaged_version

    release_file = bundle / "release.json"
    has_release = release_file.is_file()
    release = json.loads(release_file.read_text(encoding="utf-8")) if has_release else {}

    if has_release:
        declared_python = release.get("python_version")
        assert isinstance(declared_python, str) and declared_python.strip(), (
            f"release.json 缺少有效的 python_version: {release}"
        )
        major_minor = ".".join(declared_python.strip().split(".")[:2])
        assert f"Python {major_minor}." in python_version_output, (
            python_version_output,
            declared_python,
        )
    else:
        assert python_version_output.startswith("Python 3."), python_version_output

    spec = json.loads((bundle / "schemas/openapi.json").read_text(encoding="utf-8"))
    health_params = spec["paths"]["/api/v1/system/health"]["get"]["parameters"]
    assert any(item["name"] == DEPLOYMENT and not item["required"] for item in health_params)
    assert spec["info"]["version"] == packaged_version
    if has_release:
        assert release.get("platform_version") == packaged_version, (release, packaged_version)

    declared_mumu_revision = release.get("mumu_revision")
    mumu_revision = None
    if mumu_checkout is not None and (Path(mumu_checkout) / ".git").exists():
        mumu_revision = subprocess.check_output(
            ["git", "-C", str(mumu_checkout), "rev-parse", "HEAD"], text=True
        ).strip()
        if declared_mumu_revision:
            assert mumu_revision == declared_mumu_revision, (
                f"MuMu 版本不符，包内声明 {declared_mumu_revision}，检出版本 {mumu_revision}"
            )

    return {
        "python": python,
        "release": release,
        "packaged_version": packaged_version,
        "declared_mumu_revision": declared_mumu_revision,
        "mumu_revision": mumu_revision,
    }


def prepare_fixture_engine_env(tmp_path, python_exe, *, control_extra=None):
    """为成品包测试生成模拟 B 站引擎配置与隔离环境变量（不注入已移除的白名单变量）。"""
    gate = tmp_path / "qr-confirmed"
    gate.touch()
    control_payload = {"qr_gate": str(gate)}
    if control_extra:
        control_payload.update(control_extra)

    config, control = write_fixture_engine_config(
        tmp_path,
        executable=python_exe,
        build_id=FIXTURE_BUILD_ID,
        state_dir_name="fixture-private",
        capabilities_extra={
            "upload_ready": True,
            "verified_publish_modes": ["self_only"],
            "supports_self_only": True,
            "metadata_limits": {
                "title": 80,
                "part_title": 80,
                "description": 2000,
                "tag": 20,
                "tag_count": 10,
                "part_count": 10,
            },
        },
        allow_self_only=True,
        control_payload=control_payload,
    )

    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("UPLOAD_PLATFORM_", "BUE_", "PYTHON"))
    }
    env["BUE_FIXTURE_CONTROL"] = str(control)
    config_overrides = {
        "bilibili_config": str(config),
        "heartbeat_seconds": 1,
        "lease_seconds": 8,
        "poll_seconds": 0.1,
    }
    return env, config_overrides


def package_http_client(origin=ORIGIN, *, timeout=3):
    """创建直连本机成品包 API 的无代理 HTTP 客户端。"""
    return httpx.Client(
        base_url=origin + "/api/v1",
        trust_env=False,
        timeout=timeout,
        limits=httpx.Limits(max_keepalive_connections=0),
        headers={"X-Upload-Platform-Client": "cli-v1"},
    )


@contextmanager
def launch(bundle, role, env, log, database, *, config_overrides=None):
    """通过 Windows Job Object 直接托管解压包内的 server 或 worker 进程，退出时确保进程树清空。"""
    import win32api
    import win32con
    import win32job

    cfg_payload = {
        **(config_overrides or {}),
        "data_dir": str(database),
        "dashboard_dir": str(bundle / "dashboard"),
    }
    cfg_path = log.with_suffix(".config.json")
    cfg_path.write_text(json.dumps(cfg_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    role_env = {
        key: value for key, value in env.items() if not key.upper().startswith("UPLOAD_PLATFORM_")
    }
    job = win32job.CreateJobObject(None, "")
    limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
    try:
        with log.open("wb") as stream:
            process = subprocess.Popen(
                [
                    str(bundle / "runtime/python.exe"),
                    "-m",
                    "upload_platform",
                    role,
                    "--config",
                    str(cfg_path),
                ],
                cwd=bundle,
                env=role_env,
                stdout=stream,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            try:
                handle = win32api.OpenProcess(
                    win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, process.pid
                )
                try:
                    win32job.AssignProcessToJobObject(job, handle)
                finally:
                    handle.Close()
                yield process
            finally:
                # 模拟强行终止以验证持久部署身份、回执与恢复行为。
                win32job.TerminateJobObject(job, 1)
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=15)

                def job_is_empty():
                    info = win32job.QueryInformationJobObject(
                        job, win32job.JobObjectBasicAccountingInformation
                    )
                    return info["ActiveProcesses"] == 0

                wait_until(job_is_empty, timeout=15)
    finally:
        job.Close()
