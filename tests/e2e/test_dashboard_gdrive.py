"""Google Drive 真实 Chrome 浏览器端到端测试：OAuth PKCE 授权 -> 网盘上传目录浏览（只读置灰与重名目录 ID 绑定）-> 私有草稿预览 -> 不可变批次人工核验。"""

import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit
import urllib.request

import pytest

from helpers.browser_e2e import (
    CHROME_SKIP,
    dashboard_server,
    launch_chrome,
    require_browser_prerequisites,
    wait_until,
)
from test_cli_server_worker import Environment

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
from test_gdrive_real_engine_and_recovery import (  # noqa: E402
    LIVE_20_DIGIT_UID,
    MockGoogleDriveServer,
    _find_gdrive_fixture_exe,
)

pytestmark = CHROME_SKIP


def test_dashboard_gdrive_oauth_login_folder_id_browse_draft_and_dir_resolve_in_chrome(tmp_path):
    playwright = require_browser_prerequisites()
    exe = _find_gdrive_fixture_exe()
    if exe is None:
        pytest.skip(
            "requires protocol-fixture gdrive-upload-engine.exe for Chrome Google Drive E2E"
        )

    mock_srv = MockGoogleDriveServer()
    # 准备两个重名可写目录与一个只读目录
    mock_srv.add_folder("folder_dup_1", "同名备份", writable=True)
    mock_srv.add_folder("folder_dup_2", "同名备份", writable=True)
    mock_srv.add_folder("folder_ro_01", "只读归档", writable=False)

    caps_data = json.loads(
        subprocess.check_output([str(exe), "capabilities"], text=True, encoding="utf-8")
    )
    caps_file = tmp_path / "gdrive-caps.json"
    caps_file.write_text(json.dumps(caps_data), encoding="utf-8")
    oauth_file = tmp_path / "gdrive-oauth-client.json"
    oauth_file.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "530038973603-chrome-e2e.apps.googleusercontent.com",
                    "client_secret": "GOCSPX-TOP-SECRET-NEVER-LEAK",
                }
            }
        ),
        encoding="utf-8",
    )
    gdrive_cfg_file = tmp_path / "gdrive-engine.json"
    gdrive_cfg_file.write_text(
        json.dumps(
            {
                "executable": str(exe),
                "build_id": caps_data["engine_build_id"],
                "state_root": str(tmp_path / "gdrive-private"),
                "capabilities_file": str(caps_file),
                "oauth_client_file": str(oauth_file),
                "proxy_url": None,
                "allow_test_engine": True,
                "test_arguments": ["--fixture-url", mock_srv.base_url],
            }
        ),
        encoding="utf-8",
    )

    user_folder = tmp_path / "录制素材" / "场次B"
    (user_folder / "空文件夹").mkdir(parents=True)
    (user_folder / "说明.txt").write_bytes(b"chrome e2e gdrive upload")
    (user_folder / "空文件.txt").write_bytes(b"")

    env = Environment(tmp_path)
    env.config.pop("bilibili_config", None)
    env.config["gdrive_config"] = str(gdrive_cfg_file)
    try:
        with launch_chrome(playwright) as browser:
            with dashboard_server(env, data_dir=tmp_path / "core-data"):
                wait_until(lambda: env.http.get("/system/health").is_success)
                context = browser.new_context(viewport={"width": 1360, "height": 900})
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                expect = playwright.expect

                # 1. 账号页发起 Google OAuth PKCE 登录，验证授权链接安全属性且 DOM 零密钥泄漏
                page.goto(env.url + "/accounts")
                expect(page.get_by_role("heading", name="账号")).to_be_visible()
                add_btn = page.get_by_role("button", name="添加 Google Drive 账号")
                expect(add_btn).to_be_enabled()
                add_btn.click()
                page.get_by_role("button", name="开始 Google 授权").click()

                open_auth_btn = page.get_by_role("button", name="在浏览器中打开 Google 授权页")
                expect(open_auth_btn).to_be_visible(timeout=15000)
                auth_textbox = page.get_by_label("Google OAuth 授权链接")
                expect(auth_textbox).to_be_visible()
                href = auth_textbox.input_value()
                assert href
                parsed_auth = urlsplit(href)
                aq = parse_qs(parsed_auth.query)
                assert aq["code_challenge_method"] == ["S256"]

                # 模拟用户在系统浏览器完成同意并回调本机随机空闲端口
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(
                    f"{aq['redirect_uri'][0]}?code=chrome_e2e_code&state={aq['state'][0]}",
                    timeout=5,
                ) as cb_res:
                    assert cb_res.status == 200

                expect(page.get_by_text(f"ID {LIVE_20_DIGIT_UID}")).to_be_visible(timeout=20000)
                dom_html = page.content()
                assert "GOCSPX-TOP-SECRET-NEVER-LEAK" not in dom_html
                assert "credential_reference" not in dom_html

                # 2. 进入网盘上传页：标题自动切换为「Google Drive 手动上传」
                page.get_by_role("link", name="网盘上传").click()
                expect(page.get_by_role("heading", name="Google Drive 手动上传")).to_be_visible()

                page.get_by_label("本机绝对路径").fill(str(user_folder))
                page.get_by_role("button", name="加入清单").click()
                page.get_by_role("button", name="浏览网盘目录").click()

                # 只读文件夹置灰不可点，选中第 2 个同名文件夹精确绑定 folder_dup_2
                ro_btn = page.get_by_role("button", name="📁 只读归档（只读）")
                expect(ro_btn).to_be_visible(timeout=15000)
                expect(ro_btn).to_be_disabled()

                dup_btns = page.get_by_role("button", name="📁 同名备份")
                expect(dup_btns).to_have_count(2)
                dup_btns.nth(1).click()
                expect(page.get_by_text("远端目录：/同名备份")).to_be_visible(timeout=15000)
                page.get_by_role("button", name="选中当前目录").click()
                expect(page.get_by_text("已绑定文件夹 ID：folder_dup_2")).to_be_visible()

                # H2 交互核验：手动改写目录输入框会自动清除旧 folder_id，此时再次点浏览会安全回到根目录 '/' 而绝不伪造路径前缀
                page.get_by_label("网盘目标父目录").fill("/手填未绑定目录")
                expect(page.get_by_text("已绑定文件夹 ID：")).to_have_count(0)
                page.get_by_role("button", name="浏览网盘目录").click()
                expect(page.get_by_text("远端目录：/")).to_be_visible(timeout=15000)
                page.get_by_role("button", name="📁 同名备份").nth(1).click()
                expect(page.get_by_text("远端目录：/同名备份")).to_be_visible(timeout=15000)
                page.get_by_role("button", name="选中当前目录").click()
                expect(page.get_by_text("已绑定文件夹 ID：folder_dup_2")).to_be_visible()

                # 3. 生成私有草稿预览（零 upload.yaml 污染）并提交为不可变受理批次
                page.get_by_role("button", name="生成私有草稿并预览文件树").click()
                expect(page.get_by_text("/同名备份/场次B/说明.txt")).to_be_visible(timeout=15000)
                expect(page.get_by_text("/同名备份/场次B/空文件.txt")).to_be_visible()
                expect(page.get_by_text("/同名备份/场次B/空文件夹")).to_be_visible()
                assert not (user_folder / "upload.yaml").exists()

                page.get_by_role("button", name="确认冻结清单并提交上传").click()
                expect(page.get_by_role("heading", name="受理批次详情")).to_be_visible(
                    timeout=15000
                )
                batch_id = page.url.rsplit("/", 1)[-1]
                batch_json = env.http.get("/batches/" + batch_id).json()
                base_dir_op = next(
                    d for d in batch_json["directory_operations"] if d["remote_path"] == "/同名备份"
                )
                assert (
                    base_dir_op["snapshot"]["target"]["options"]["remote_directory_id"]
                    == "folder_dup_2"
                )

                # 4. 模拟目录操作处于 UNCERTAIN（旧执行已确认退出），通过网页表单填入 folder_dup_2 完成受监督人工核验
                with sqlite3.connect(tmp_path / "core-data/core.sqlite3") as conn:
                    att_id = "00000000-0000-4000-8000-000000000999"
                    conn.execute(
                        "INSERT OR IGNORE INTO workers(id, boot_id, pid, heartbeat_at, status) VALUES (?,?,?,?,?)",
                        ("w-e2e", "boot-e2e", 1234, 1.0, "ONLINE"),
                    )
                    conn.execute(
                        "INSERT INTO directory_attempts(id, operation_id, attempt_number, worker_id, status, phase, execution_id, fence, execution, exit_confirmed, host_sequence, recovery_generation, started_at, heartbeat_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            att_id,
                            base_dir_op["id"],
                            1,
                            "w-e2e",
                            "UNCERTAIN",
                            "mkdir_intent",
                            "exec-e2e",
                            1,
                            json.dumps({"adapter": "gdrive", "exit_proof": "previous_boot_exited"}),
                            1,
                            1,
                            0,
                            1.0,
                            1.0,
                            2.0,
                        ),
                    )
                    conn.execute(
                        "UPDATE directory_operations SET status='UNCERTAIN', current_attempt_id=?, attempt_count=1, fence=1 WHERE id=?",
                        (att_id, base_dir_op["id"]),
                    )

                page.get_by_role("button", name="刷新", exact=True).click()
                dir_row = page.get_by_role("row").filter(has_text="/同名备份").first
                dir_row.get_by_role("button", name="人工核验").click()
                page.get_by_label("远端目录 ID").fill("folder_dup_2")
                page.get_by_label("核验说明").fill("已在 Google Drive 核实该文件夹存在且可写")
                page.get_by_label("核验依据").fill(
                    "https://drive.google.com/drive/folders/folder_dup_2"
                )
                page.get_by_role("button", name="提交核验").click()
                expect(page.get_by_text("已记录目录 /同名备份 的人工核验结论")).to_be_visible(
                    timeout=15000
                )
                expect(page.get_by_text("fs_id folder_dup_2")).to_be_visible()
                assert not errors
    finally:
        mock_srv.close()
