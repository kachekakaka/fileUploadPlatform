"""Dashboard 与 iframe 嵌入浏览器端到端测试的公共辅助。"""

from contextlib import contextmanager
import os
from pathlib import Path

import pytest

from helpers.bilibili_cases import write_fixture_engine_config
from helpers.windows_package import FIXTURE_BUILD_ID, launch, wait_until

__all__ = [
    "CHROME_SKIP",
    "DIST",
    "configure_bilibili_login_fixture",
    "dashboard_server",
    "launch_chrome",
    "require_browser_prerequisites",
    "wait_until",
]

DIST = Path(__file__).resolve().parents[2] / "web" / "dist"
CHROME_SKIP = pytest.mark.skipif(
    not os.getenv("UPLOAD_PLATFORM_TEST_CHROME"),
    reason="set path to Chrome for browser checks",
)


def require_browser_prerequisites(*, require_dist=True):
    """检查 Playwright 依赖及可选前端构建产物，返回 playwright.sync_api 模块。"""
    playwright = pytest.importorskip("playwright.sync_api")
    if require_dist:
        assert (DIST / "index.html").is_file(), "build web/dist before running the browser test"
    return playwright


@contextmanager
def launch_chrome(playwright, *, args=None):
    """启动本机 Chrome 浏览器并在结束时确保关闭。"""
    with playwright.sync_playwright() as runner:
        browser = runner.chromium.launch(
            executable_path=os.environ["UPLOAD_PLATFORM_TEST_CHROME"],
            args=args or [],
        )
        try:
            yield browser
        finally:
            browser.close()


@contextmanager
def dashboard_server(env, *, data_dir, log_name="bundle.log", use_embed_bundle=False):
    """按环境变量选择使用解压成品包或本地源码启动 Dashboard API 服务。"""
    bundle = os.getenv("UPLOAD_PLATFORM_TEST_EMBED_BUNDLE") if use_embed_bundle else None
    if bundle:
        with launch(
            Path(bundle),
            "server",
            env.env,
            env.directory / log_name,
            data_dir,
            config_overrides=env.config,
        ):
            yield
        return

    assert (DIST / "index.html").is_file(), "build web/dist before running the browser test"
    env.config["data_dir"] = str(data_dir)
    env.config["dashboard_dir"] = str(DIST)
    process = env.start("server")
    try:
        yield process
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)


def configure_bilibili_login_fixture(tmp_path, *, with_qr_gate=False):
    """构造仅用于本地浏览器登录/嵌入流程的模拟 B 站引擎配置与控制文件路径。"""
    gate = tmp_path / "confirm"
    config, control = write_fixture_engine_config(
        tmp_path,
        build_id=FIXTURE_BUILD_ID,
        control_payload={"qr_gate": str(gate)} if with_qr_gate else {},
    )
    return {"config": config, "control": control, "gate": gate}
