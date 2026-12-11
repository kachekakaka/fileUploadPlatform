# 测试运行入口

本页列出仓库现有测试目录、运行环境、夹具、常用命令与跳过条件。如何按风险选测及判定证据见[测试规范](../docs/测试/README.md)，业务预期见[需求说明](../docs/需求说明.md)，历史验收记录见[归档入口](../archive/README.md)。

## 环境和安装

本地验证分为三层：仓库内置的 Python 模拟夹具与核心测试、独立引擎仓库的 Rust 与本地 HTTP 夹具测试，以及本仓库的跨仓联调与成品验包。

完整本地测试运行在 Windows、PowerShell 7 与 Python 3.11+，依赖 Windows Job Object、WMI、本机 SQLite、回环 HTTP 与创建 Junction 的能力。依赖范围见 [pyproject.toml](../pyproject.toml)，锁定版本见 [requirements-dev.lock](../requirements-dev.lock)，仓外虚拟环境安装见[Core 安装说明](../docs/operations/core-mvp.md#安装与启动)（开发安装可用 `python -m pip install -e ".[test]"`）。

## 命令和覆盖

每轮测试默认在仓外 `../fileUploadPlatform_tmp/core-mvp-tests/<随机UUID>/` 保留数据库、合成素材、执行结果与日志，不清除旧轮次；可通过 `UPLOAD_PLATFORM_TEST_ROOT` 指定其他仓外父目录。

```powershell
$evidenceRoot = Join-Path (Split-Path (Get-Location) -Parent) 'fileUploadPlatform_tmp'
$testRun = Join-Path $evidenceRoot ('test-run-' + [guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $testRun | Out-Null
python -m ruff check src tests tools
python -m ruff format --check src tests tools
python tools/check_docs.py
python -m pytest tests -q --junitxml="$testRun/results.xml" *> "$testRun/pytest.log"
$LASTEXITCODE
```

退出码 `0` 且断言通过才表示该轮通过；同时检查日志异常与警告。默认不依赖外部 ZIP、Chrome 或仓外 Rust 引擎的测试分层如下：

| 范围 | 命令 | 实际覆盖 |
| --- | --- | --- |
| 单元 | `python -m pytest tests/unit -q` | 状态转换、作品聚合、元数据与 YAML、路径规范、准备锁、重试策略、时区/DST、`tools/check_docs.py` 正反例 |
| 契约 | `python -m pytest tests/contract -q` | FastAPI 中间件与来源限制、错误映射、稳定游标分页、定时规则版本与 PATCH 幂等、CLI 请求日志与重放、宿主 NDJSON 与 OpenAPI/JSON Schema |
| 集成（SQLite / 文件 / 接口） | `python -m pytest tests/integration -q` | 真库初始化与旧库只读拒开、并发与回滚、共享投稿台账、租约与写锁时间边界、周期调度与派发隔离、Junction 越界拦截、统一投稿与零目标草稿登记、SSE 写锁响应与分批投递、纯 Python Bilibili 能力与合集名校验、基于仓内夹具的面板同源 + CSRF 扫码 API |
| 恢复（Windows 进程与故障） | `python -m pytest tests/recovery -q` | Fake 与 Bilibili 真实进程/Job 监督、取消与成功竞争、启动与交接窗口崩溃、宿主资源泄漏保护、便携状态文件锁与进程存活核验、账号维护与查询重启收尾、人工处置 |
| 端到端（CLI / Server / Worker） | `python -m pytest tests/e2e/test_cli_server_worker.py tests/e2e/test_bilibili_cli.py -q` | CLI → HTTP API → 独立 Worker → Fake/Bilibili 模拟宿主 → 取消/重提/重启/外置清单恢复/定时规则/审核查询 |

时间边界采用可控 `Clock` 与真实 SQLite，进程与 HTTP 用真实时间与子进程，媒体均为最小合成字节，不接触真实平台账号。`tests/fixtures/schema-v1.sql` 为有意冻结的历史库结构负向夹具，用于验证 `Database.initialize()` 在只读探查阶段拒开旧库且不修改原库或生成 WAL。

## Bilibili 独立引擎与跨仓库检查

仓库内置的 `tests/helpers/bilibili_fixture.py` 是独立子进程协议夹具，不访问真实 B 站，供默认集成、恢复与 CLI E2E 使用；`tests/helpers/bilibili_cases.py` 提供通用 B 站测试夹具与模拟引擎配置构造器；`tests/helpers/login_sessions.py` 提供网页面板同源 + CSRF 扫码客户端与跨仓 Rust 模拟引擎夹具；`tests/helpers/windows_package.py` 与 `tests/helpers/browser_e2e.py` 分别承载 Windows 成品包解包/版本核验/Job 托管与 Chrome/Playwright 浏览器公共辅助；`tests/helpers/worker_once.py` 与 `tests/helpers/gui_server.py` 仅用于故障注入。

跨仓测试文件（`tests/integration/test_bilibili_real_engine.py`、`tests/integration/test_collection_recovery.py`、`tests/integration/test_login_sessions.py`、`tests/recovery/test_gui_login_recovery.py`）连接真实 Rust 测试构建与本地 HTTP 模拟服务（不访问真实 B 站；其中 `test_login_sessions.py` 与 `test_gui_login_recovery.py` 主体走现行网页面板同源 + CSRF 入口，另保留独立 `gui-bridge-v1` 兼容契约用例）。须先在独立引擎仓库构建 `cargo build --locked -p bilibili-upload-engine --features protocol-fixture`，然后设置环境变量运行：

```powershell
$env:NO_PROXY = '127.0.0.1,localhost'
$env:BUE_TEST_EXECUTABLE = '<fixture EXE 的绝对路径>'
$env:BUE_HTTP_TEST_MODULE = '<独立引擎仓库>/tests/test_maintenance.py'
python -m pytest tests/integration/test_bilibili_real_engine.py tests/integration/test_collection_recovery.py tests/integration/test_login_sessions.py tests/recovery/test_gui_login_recovery.py -q
```

缺少 `BUE_*` 环境变量时上述 4 份文件显式跳过；需要验证跨仓引擎协议、归集或托管扫码恢复时必须提供环境并实跑通过。`test_collection_recovery.py` 中的浏览器用例另需已构建的 `web/dist`、Playwright 与 `UPLOAD_PLATFORM_TEST_CHROME`。

独立引擎仓库自身测试：`cargo test --locked -p biliup -p bilibili-upload-engine`（保持 `NO_PROXY=127.0.0.1,localhost`，真实网络线路测试维持 ignored 状态），以及在引擎仓库运行 `python -m pytest tests -q --basetemp=<本轮唯一仓外目录>`。生产构建禁止启用 `protocol-fixture`。

## 契约再生成

```powershell
$env:UPLOAD_PLATFORM_DATA_DIR = Join-Path $testRun 'contract-export'
python tools/export_contracts.py
```

命令重新生成 `schemas/` 且不初始化业务库；生成后请核对契约差异。

## Dashboard 与统一投稿

浏览器 E2E 拆分为 5 份职责清晰的套件，分别覆盖独立面板核心流程与跨源投稿（`test_dashboard.py`）、作品草稿与丢回执/跨工作区恢复（`test_dashboard_works.py`）、B 站扫码 UI 与 601 提示（`test_dashboard_bilibili.py`）、百度网盘扫码账号/网页手动上传/不可变批次详情（`test_dashboard_baidu.py`），以及完整嵌入 `/embed/app/*`、旧单页 `/embed/*` 协议与端口接管拦截（`test_full_embed.py`）（未设置 `UPLOAD_PLATFORM_TEST_CHROME` 或未安装 Playwright 时显式跳过）：

```powershell
npm --prefix web ci
npm --prefix web run build
python -m pip install playwright
$env:UPLOAD_PLATFORM_TEST_CHROME = '<本机 Chrome 可执行文件的绝对路径>'
python -m pytest tests/e2e/test_dashboard.py tests/e2e/test_dashboard_works.py tests/e2e/test_dashboard_bilibili.py tests/e2e/test_dashboard_baidu.py tests/e2e/test_full_embed.py -q
```

## 百度网盘独立引擎、跨进程恢复与 P5 便携隔离/升级

- **跨仓受监督协议与恢复测试**：在同级引擎仓构建夹具版 `cargo build --locked -p baidu-upload-engine --features protocol-fixture`，设置 `BAIDU_FIXTURE_ENGINE_EXE` 后运行 `tests/integration/test_baidu_real_engine_p2.py` 与 `tests/recovery/test_baidu_upload_recovery_p3.py`（覆盖多平台扫码、共享名额租约、强杀分片续传、同大小内容篡改 `SOURCE_CHANGED`、0 字节、秒传、冲突 `fail`、`precreate`/`create`/`mkdir` 失联与只读远端查验）；纯主仓契约、草稿与迁移验证见 `tests/integration/test_v6_schema_and_migration.py` 与 `tests/integration/test_baidu_manual_drafts_and_dashboard_p4.py`。
- **P5 正式生产引擎、A/B 隔离与 0.2.0(v5) 副本升级回退**：构建生产版 `cargo build --release --locked -p baidu-upload-engine` 并产出 `capabilities.json`，设置 `BAIDU_RELEASE_ENGINE_DIR` 后运行 `tests/e2e/test_p5_portable_isolation_and_upgrade.py`（覆盖生产 `baidu-upload-engine.exe` 能力核验、A/B 同机双实例隔离、v5→v6 便携升级/中断拦截/回退复原及 A33 三路 POST 重放）。

如需用成品解压目录验证完整嵌入、端口接管防误写和跨工作区切换，另设 `UPLOAD_PLATFORM_TEST_EMBED_BUNDLE` 指向解压后的包根目录（内含 `runtime` 与 `dashboard`），运行 `python -m pytest tests/e2e/test_full_embed.py tests/e2e/test_dashboard_works.py::test_works_restores_only_current_deployment -q`。原生目录选择器需在交互式 Windows 会话中人工核对选择目录与取消。

### Windows 联调包验收

`tests/e2e/test_windows_package.py` 包含两项联调包验收用例：

1. **基础联调与丢回执恢复（`test_unpacked_zip_with_real_mumu_client`）**：需提供已构建的候选 ZIP、匹配的 MuMu 客户端目录（含 `release.json` 中的 `platform_version`、`python_version` 与 `mumu_revision` 动态校验）、本机 Chrome 及空闲 8765 端口（不要求 FFmpeg）。
2. **任务原片直传与 MuMu 控制台嵌入（`test_task_files_reach_receiver_and_mumu_reads_original_slices`）**：在上述前提外，另需设置 `UPLOAD_PLATFORM_TEST_FFMPEG`、空闲 8000 端口及已构建的 MuMu 前端（可选 `UPLOAD_PLATFORM_TEST_MUMU_WEB`），通过 MuMu 生产调度生成录制样本并验证 `/embed/app/tasks/{task}` 嵌入。

```powershell
$env:UPLOAD_PLATFORM_TEST_CHROME = '<Chrome 可执行文件的绝对路径>'
$env:UPLOAD_PLATFORM_TEST_ZIP = '<Windows ZIP 的绝对路径>'
$env:UPLOAD_PLATFORM_TEST_MUMU = '<MuMu 仓库的绝对路径>'
$env:UPLOAD_PLATFORM_TEST_FFMPEG = '<FFmpeg 可执行文件的绝对路径>' # 仅第二项原片直传用例需要
python -m pytest tests/e2e/test_windows_package.py -q -rs
```

### MuMu 便携版验收

需要空闲的本机 8765 端口、本机 Chrome 与较短的仓外临时目录（旧格式数据库拒开保护已直接复用仓内 `tests/fixtures/schema-v1.sql` 自包含校验，无需外部历史 ZIP）：

```powershell
$env:UPLOAD_PLATFORM_TEST_PORTABLE_ZIP = '<Windows 便携 ZIP 的绝对路径>'
$env:UPLOAD_PLATFORM_TEST_CHROME = '<本机 Chrome 的绝对路径>'
python -m pytest tests/e2e/test_windows_portable.py -q -rs --basetemp '<较短的新仓外目录>'
```

上述外部包或浏览器用例因缺环境变量而显示 `SKIPPED` 时，须在交付记录中明确记为未验证项。
