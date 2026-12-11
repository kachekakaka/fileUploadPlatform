"""百度网盘真实 Chrome 浏览器端到端测试：扫码登录 -> 网盘上传选材与目录浏览 -> 私有草稿预览 -> 统一提交 -> 不可变批次详情。"""

import json
import os
from pathlib import Path
import subprocess

import pytest

from helpers.browser_e2e import (
    CHROME_SKIP,
    dashboard_server,
    launch_chrome,
    require_browser_prerequisites,
    wait_until,
)
from test_cli_server_worker import Environment

# 复用 P2 跨仓真实引擎夹具
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
from test_baidu_real_engine_p2 import MockBaiduFixture  # noqa: E402

pytestmark = CHROME_SKIP


def _fixture_exe() -> Path | None:
    raw = os.environ.get("BAIDU_FIXTURE_ENGINE_EXE")
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_file() else None


def test_dashboard_baidu_qr_login_manual_upload_and_batch_detail_in_chrome(tmp_path):
    playwright = require_browser_prerequisites()
    exe = _fixture_exe()
    if exe is None:
        pytest.skip("requires BAIDU_FIXTURE_ENGINE_EXE for real Chrome Baidu E2E")

    fixture = MockBaiduFixture()
    fixture.dirs["/备份"] = {
        "fs_id": 800001,
        "path": "/备份",
        "server_filename": "备份",
        "size": 0,
        "isdir": 1,
    }
    caps_data = json.loads(
        subprocess.check_output([str(exe), "capabilities"], text=True, encoding="utf-8")
    )
    caps_file = tmp_path / "baidu-caps.json"
    caps_file.write_text(json.dumps(caps_data), encoding="utf-8")
    baidu_cfg_file = tmp_path / "baidu-engine.json"
    baidu_cfg_file.write_text(
        json.dumps(
            {
                "executable": str(exe),
                "build_id": caps_data["engine_build_id"],
                "state_root": str(tmp_path / "baidu-private"),
                "capabilities_file": str(caps_file),
                "allow_test_engine": True,
                "test_arguments": ["--fixture-url", fixture.base_url],
            }
        ),
        encoding="utf-8",
    )

    user_folder = tmp_path / "资料" / "项目A"
    (user_folder / "空目录").mkdir(parents=True)
    (user_folder / "说明.txt").write_bytes(b"chrome e2e baidu upload")
    (user_folder / "零字节.txt").write_bytes(b"")

    env = Environment(tmp_path)
    env.env.pop("UPLOAD_PLATFORM_BILIBILI_CONFIG", None)
    env.env["UPLOAD_PLATFORM_BAIDU_CONFIG"] = str(baidu_cfg_file)
    try:
        with dashboard_server(env, data_dir=tmp_path / "core-data"):
            wait_until(lambda: env.http.get("/system/health").is_success)
            with launch_chrome(playwright) as browser:
                context = browser.new_context(viewport={"width": 1360, "height": 900})
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                expect = playwright.expect

                # 1. Accounts page: Baidu QR login -> creates account with UID 1516492853, zero secrets in DOM
                page.goto(env.url + "/accounts")
                expect(page.get_by_role("heading", name="账号")).to_be_visible()
                add_baidu = page.get_by_role("button", name="添加 百度网盘 账号")
                expect(add_baidu).to_be_enabled()
                add_baidu.click()
                page.get_by_role("button", name="开始百度扫码").click()
                expect(page.get_by_text("UID 1516492853")).to_be_visible(timeout=25000)
                assert "BDUSS_FIXTURE_V1" not in page.content()
                assert "credential_reference" not in page.content()

                # 2. Navigate to Baidu Manual Upload (/upload) via sidebar
                page.get_by_role("link", name="网盘上传").click()
                expect(page.get_by_role("heading", name="百度网盘手动上传")).to_be_visible()

                # Add local folder path & browse remote directory /备份
                page.get_by_label("本机绝对路径").fill(str(user_folder))
                page.get_by_role("button", name="加入清单").click()
                page.get_by_role("button", name="浏览网盘目录").click()
                expect(page.get_by_role("button", name="📁 备份")).to_be_visible(timeout=15000)
                page.get_by_role("button", name="📁 备份").click()
                expect(page.get_by_text("远端目录：/备份")).to_be_visible(timeout=15000)
                page.get_by_role("button", name="选中当前目录").click()

                # 3. Build private draft & inspect preview tree
                page.get_by_role("button", name="生成私有草稿并预览文件树").click()
                expect(page.get_by_text("/备份/项目A/说明.txt")).to_be_visible(timeout=10000)
                expect(page.get_by_text("/备份/项目A/零字节.txt")).to_be_visible()
                expect(page.get_by_text("/备份/项目A/空目录")).to_be_visible()
                # Verify ZERO upload.yaml pollution in user's original directory!
                assert not (user_folder / "upload.yaml").exists()
                assert not (user_folder.parent / "upload.yaml").exists()

                # 4. Submit unified batch -> navigates to Batch Detail (/batches/{id})
                page.get_by_role("button", name="确认冻结清单并提交上传").click()
                expect(page.get_by_role("heading", name="受理批次详情")).to_be_visible(
                    timeout=15000
                )
                expect(page.get_by_text("/备份/项目A/空目录")).to_be_visible()
                expect(page.get_by_text("/备份/项目A/说明.txt")).to_be_visible()
                assert errors == []
    finally:
        env.close()
        fixture.close()
