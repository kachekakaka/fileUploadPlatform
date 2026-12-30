# 测试运行入口

本页列出仓库现有测试目录、运行环境、夹具、常用命令与跳过条件。如何按风险选测及判定证据见[测试规范](../docs/测试/README.md)，业务预期见[需求说明](../docs/需求说明.md)，历史验收记录见[归档入口](../archive/README.md)。

## 环境和安装

本地验证分为三层：仓库内置的 Python 模拟夹具与核心测试、独立引擎仓库的 Rust 与本地 HTTP 夹具测试，以及本仓库的跨仓联调与成品验包。

完整本地测试运行在 Windows、PowerShell 7 与 Python 3.11+，依赖 Windows Job Object、WMI、本机 SQLite、回环 HTTP 与创建 Junction 的能力。依赖范围见 [pyproject.toml](../pyproject.toml)，锁定版本见 [requirements-dev.lock](../requirements-dev.lock)。本仓命令在仓库根目录执行。

## 命令和覆盖

优先使用[已安装本仓依赖的环境](../docs/operations/core-mvp.md#安装与启动)。将 `$pythonExe` 指向该环境的 `Scripts/python.exe`，若当前 `python` 已有依赖，可直接用下例。仅核对文档链接和索引需要 `markdown-it-py`，无需新建测试轮次。

```powershell
$pythonExe = (Get-Command python -CommandType Application | Select-Object -First 1).Source
& $pythonExe -B tools/check_docs.py
```

修改操作示例、CLI 参数、包内说明或库格式时，运行 `& $pythonExe -B -m pytest tests/unit/test_check_docs.py -q`。[文档用例](unit/test_check_docs.py)检查操作文档命令块和行内完整命令，仅解析参数，不执行登录或提交。随包说明按当前源码库版本检查，成品另见[便携版验收](#mumu-便携版验收)。

测试按[影响范围](../docs/测试/README.md#失败结果复用与停止条件)选用下表中的目录、文件或用例。测试夹具默认在仓外 `../fileUploadPlatform_tmp/core-mvp-tests/<随机UUID>/` 留存数据库、合成素材与日志，父目录可用 `UPLOAD_PLATFORM_TEST_ROOT` 指定。以下演示需要完整本地回归时如何另存本轮日志与 JUnit。

```powershell
$evidenceRoot = Join-Path (Split-Path (Get-Location) -Parent) 'fileUploadPlatform_tmp'
$testRun = Join-Path $evidenceRoot ('test-run-' + [guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $testRun | Out-Null
& $pythonExe -m ruff check src tests tools
& $pythonExe -m ruff format --check src tests tools
& $pythonExe -m pytest tests -q --junitxml="$testRun/results.xml" *> "$testRun/pytest.log"
$LASTEXITCODE
```

退出码 `0` 且断言通过才表示该轮通过；同时检查日志异常与警告。默认不依赖外部 ZIP、Chrome 或仓外 Rust 引擎的测试分层如下：

| 范围 | 命令 | 实际覆盖 |
| --- | --- | --- |
| 单元 | `& $pythonExe -m pytest tests/unit -q` | 状态转换、作品聚合、元数据与 YAML、路径规范、准备锁、重试策略、时区/DST、`Config.from_file` 配置文件契约、无环境变量 AST 静态守门、统一脱敏与异常诊断、`tools/check_docs.py` 正反例 |
| 契约 | `& $pythonExe -m pytest tests/contract -q` | FastAPI 中间件与来源限制、错误映射、稳定游标分页、定时规则版本与 PATCH 幂等、CLI 请求日志与重放、宿主 NDJSON 与 OpenAPI/JSON Schema |
| 集成（SQLite / 文件 / 接口） | `& $pythonExe -m pytest tests/integration -q` | 真库初始化与旧库只读拒开、并发与回滚、共享投稿台账、租约与写锁时间边界、周期调度与派发隔离、Junction 越界拦截、统一投稿与零目标草稿登记、纯只读 SSE 并发响应与断线续接、纯 Python Bilibili 能力与合集名校验、基于仓内夹具的面板同源 + CSRF 扫码 API、热点索引命中与空闲写锁/N+1/大批量优化（`test_internal_perf_hotpaths.py`、`test_internal_perf_api_and_batch.py`）、`assets_verified`/有效 `preview_id` 复用/单遍草稿扫描/列表与批次响应瘦身（`test_contract_verify_and_slim_responses.py`）、Schema v7 17 个索引真实查询计划/5 张无读表清理/纯只读 SSE/`leases` 整数主键/`workers` 惰性清理与近 24 小时窗口及 `v6→v7`/`v5→v7` 升级中断回退（`test_schema_v7_and_migration.py`）、作品查询 SQL 聚合去大快照/统一可配置清单上限与定时隔离/受监督百度与 B 站子进程长时分片进度收敛与事件节流及默认最新一页翻页（`test_memory_bounds_governance.py`） |
| 恢复（Windows 进程与故障） | `& $pythonExe -m pytest tests/recovery -q` | Fake 与 Bilibili 真实进程/Job 监督、取消与成功竞争、启动与交接窗口崩溃、引擎镜像临时占用（32/33）单/双引擎自动重试与安全守卫、百度操作查回 3 次超时自动重查、崩溃 stderr 内存脱敏尾部与全仓脱敏异常堆栈日志、宿主资源泄漏保护、便携状态文件锁与进程存活核验、账号维护与查询重启收尾、人工处置 |
| 端到端（CLI / Server / Worker） | `& $pythonExe -m pytest tests/e2e/test_cli_server_worker.py tests/e2e/test_bilibili_cli.py -q` | CLI → HTTP API → 独立 Worker → Fake/Bilibili 模拟宿主 → 取消/重提/重启/外置清单恢复/定时规则/审核查询 |

时间边界采用可控 `Clock` 与真实 SQLite，进程与 HTTP 用真实时间与子进程，媒体均为最小合成字节，不接触真实平台账号。`tests/fixtures/schema-v1.sql`、`schema-v5.sql`、`schema-v6.sql`、`schema-v7.sql` 为有意冻结的历史库结构夹具，用于验证 `Database.initialize()` 只读拒开旧库且不修改原库或生成 WAL，以及 `v5 / v6 / v7 → v8` 升级与安全回退（见 [Schema v8 迁移与回退](integration/test_schema_v8_and_migration.py)）。

[任务](integration/test_leases_and_schedules.py)与[目录](integration/test_file_set_batches_and_directories.py)的跨页领取用例共用[排队样本和查询计数](helpers/claim_queue.py)。在隔离库中构造带取消标记或超过迟到窗口的排队项，验证受阻账号的收尾、其他账号的领取和名额恢复。只统计候选分页时排除读取租约及依赖子项的查询。写锁等待期间的时间边界见[锁与时钟用例](integration/test_lock_time_boundaries.py)。

## Bilibili 独立引擎与跨仓库检查

仓库内置的 `tests/helpers/bilibili_fixture.py` 是独立子进程协议夹具，不访问真实 B 站，供默认集成、恢复与 CLI E2E 使用；`tests/helpers/bilibili_cases.py` 提供通用 B 站测试夹具与模拟引擎配置构造器；`tests/helpers/login_sessions.py` 提供网页面板同源 + CSRF 扫码客户端与跨仓 Rust 模拟引擎夹具；`tests/helpers/windows_package.py` 与 `tests/helpers/browser_e2e.py` 分别承载 Windows 成品包解包/版本核验/Job 托管与 Chrome/Playwright 浏览器公共辅助；`tests/helpers/worker_once.py` 与 `tests/helpers/gui_server.py` 仅用于故障注入。

跨仓测试文件（`tests/integration/test_bilibili_real_engine.py`、`tests/integration/test_collection_recovery.py`、`tests/integration/test_login_sessions.py`、`tests/recovery/test_gui_login_recovery.py`）连接真实 Rust 测试构建与本地 HTTP 模拟服务（不访问真实 B 站；其中 `test_login_sessions.py` 与 `test_gui_login_recovery.py` 主体走现行网页面板同源 + CSRF 入口，另保留独立 `gui-bridge-v1` 兼容契约用例）。须先在独立引擎仓库构建 `cargo build --locked -p bilibili-upload-engine --features protocol-fixture`，然后设置环境变量运行：

```powershell
$env:NO_PROXY = '127.0.0.1,localhost'
$env:BUE_TEST_EXECUTABLE = '<fixture EXE 的绝对路径>'
$env:BUE_HTTP_TEST_MODULE = '<独立引擎仓库>/tests/test_maintenance.py'
& $pythonExe -m pytest tests/integration/test_bilibili_real_engine.py tests/integration/test_collection_recovery.py tests/integration/test_login_sessions.py tests/recovery/test_gui_login_recovery.py -q
```

缺少 `BUE_*` 环境变量时上述 4 份文件显式跳过；需要验证跨仓引擎协议、归集或托管扫码恢复时必须提供环境并实跑通过。`test_collection_recovery.py` 中的浏览器用例另需已构建的 `web/dist`、Playwright 与 `UPLOAD_PLATFORM_TEST_CHROME`。

独立引擎仓库自身测试：`cargo test --locked -p biliup -p bilibili-upload-engine`（保持 `NO_PROXY=127.0.0.1,localhost`，真实网络线路测试维持 ignored 状态），以及在引擎仓库用该仓已安装依赖的解释器运行 `& $enginePythonExe -m pytest tests -q --basetemp '<本轮唯一仓外目录>'`。生产构建禁止启用 `protocol-fixture`。

## 契约再生成

```powershell
& $pythonExe tools/export_contracts.py --data-dir (Join-Path $testRun 'contract-export')
```

命令重新生成 `schemas/` 且不初始化业务库；生成后请核对契约差异。

## Dashboard 与统一投稿

浏览器用例分为独立面板与跨源投稿、作品草稿与回执恢复、B 站扫码与 601 提示、百度手动上传、MuMu 嵌入及面板连接收敛、千级分页筛选与任务详情事件窗口翻页裁剪（[test_dashboard_perf_ux.py](e2e/test_dashboard_perf_ux.py)）六组。需要 Playwright 和 `UPLOAD_PLATFORM_TEST_CHROME`。百度扫码到批次详情的用例还需要下节的 `BAIDU_FIXTURE_ENGINE_EXE`。按实际缺失条件记录跳过的用例。

[预览进度](e2e/test_dashboard_baidu.py)用合成账号、千文件选区和回环 HTTP 核对两个页面的中途计数与停顿恢复，并验证列表读取失败时查回原单、保留新草稿。[作品页](e2e/test_dashboard_works.py)覆盖停止等待、改选、断流、旧版 JSON、明确拒绝、多笔丢回执后独立查回或重试及纯目录批次。[统一提交](integration/test_unified_submissions.py)核对两种响应的一致性、权限、脱敏和预览期间执行已受理的模拟任务。

```powershell
npm --prefix web ci
npm --prefix web run build
& $pythonExe -m pip install playwright
$env:UPLOAD_PLATFORM_TEST_CHROME = '<本机 Chrome 可执行文件的绝对路径>'
& $pythonExe -m pytest tests/e2e/test_dashboard.py tests/e2e/test_dashboard_works.py tests/e2e/test_dashboard_bilibili.py tests/e2e/test_dashboard_baidu.py tests/e2e/test_dashboard_gdrive.py tests/e2e/test_dashboard_perf_ux.py tests/e2e/test_full_embed.py -q
```

## Google Drive 独立引擎与跨进程恢复

在同级引擎仓 `../gdrive-upload-engine` 构建 `cargo build --locked -p gdrive-upload-engine --features protocol-fixture`（测试构建严禁用于真实账号）后，运行 [Google Drive 跨仓集成与恢复测试](integration/test_gdrive_real_engine_and_recovery.py) 与 [Google Drive 面板浏览器 E2E](e2e/test_dashboard_gdrive.py)，覆盖 OAuth PKCE `S256` 授权与域名白名单、客户端配置故障与 `invalid_grant` 隔离、分页浏览与重名 `folder_id` 精确绑定、流式分块取消与 `308` 跨进程续传、同大小改 `mtime` 拦截、成品窗口 `200 / 308 / 404` 保守恢复及 `UNCERTAIN` 目录人工核验。三引擎单端故障隔离见 [test_engine_isolation.py](recovery/test_engine_isolation.py)。

## 百度网盘独立引擎、跨进程恢复与 P5 便携隔离/升级

- **本仓**。[文件集校验](unit/test_file_set_contracts.py)覆盖根路径复用、文件属性读取和目录联接替换。[私有草稿和面板](integration/test_baidu_manual_drafts_and_dashboard_p4.py)覆盖预览明细、版本冲突、待核验时排队、首次提交复查及进度视图。[文件及目录批次](integration/test_file_set_batches_and_directories.py)覆盖混合清单并发首提、批量写入回滚、受阻账号与其他账号分别领取、在途引用、局部重提、目录依赖、新旧快照及多轮历史复用。升级样本见[历史 v5 升级](integration/test_v6_schema_and_migration.py)与[Schema v7 索引及迁移回退](integration/test_schema_v7_and_migration.py)。
- **协议与恢复**。在同级引擎仓构建 `cargo build --locked -p baidu-upload-engine --features protocol-fixture`，将 `BAIDU_FIXTURE_ENGINE_EXE` 指向生成的测试 EXE。运行 [P2](integration/test_baidu_real_engine_p2.py) 和 [P3](recovery/test_baidu_upload_recovery_p3.py) 可验证扫码、名额、分片接管、源变更、冲突、0 字节、秒传及失联查验。真实 Windows 进程连接的是本机模拟服务。
- **定向恢复验证**。设置上述夹具后，用 `& $pythonExe -m pytest tests/recovery/test_baidu_upload_recovery_p3.py -k "worker_loss or directory_exit_proof or invalid_baidu_validation" -q -rs` 验证默认租期接管、API 句柄边界、核验与浏览失效后同 UID 重登及原任务恢复。测试只结束本用例创建的 Worker 或进程树。配好 Chrome 和前端构建后，[网盘与批次](e2e/test_dashboard_baidu.py)使用隔离库验证扫码往返、账号提示与刷新放缓、断线、超时、定向重提和同端口切换部署。
- **引擎临时占用**。使用上述百度测试 EXE 运行下方 P3 用例，核对文件与目录未启动时释放名额、取消优先及隔离恢复后继续原单。[尝试次数与依赖](recovery/test_engine_busy_retry.py)另用独立程序副本验证父目录等待和失败两种情况，无需外部引擎。

```powershell
$p3 = 'tests/recovery/test_baidu_upload_recovery_p3.py'
& $pythonExe -B -m pytest -q -rs "${p3}::test_locked_engine_releases_baidu_slot_for_next_file" "${p3}::test_isolated_baidu_waits_on_original_work[launch]"
```

- **P5 便携包**。在引擎仓运行 `cargo build --release --locked -p baidu-upload-engine`，用该版 EXE 输出 `capabilities.json`，将 `BAIDU_RELEASE_ENGINE_DIR` 指向两者所在的正式构建目录。[P5 套件](e2e/test_p5_portable_isolation_and_upgrade.py)覆盖打包输入、能力、A/B 隔离及合成 v5 副本升级回退。双引擎用例还需 `BUE_RELEASE_ENGINE_DIR` 指向含正式 B 站 EXE 和对应能力文件的目录。测试只锁临时副本，加载当前源码，覆盖两端交替占用、补起、解锁和仅 API 在线时的复查。
- **运行中故障**。[共享状态测试](recovery/test_engine_isolation.py)覆盖并发、迟到结果、退避和接手。业务用例另按上文提供两端协议夹具及 Chrome。跨平台积压测试同时需要 `BUE_TEST_EXECUTABLE`、`BUE_HTTP_TEST_MODULE` 和 `BAIDU_FIXTURE_ENGINE_EXE`。普通夹具验证单次未启动的收尾，[启用隔离的副本](helpers/engine_isolation.py)另验后续原单等待与恢复。正式验包始终使用正式引擎。

```powershell
& $pythonExe -m pytest tests/e2e/test_p5_portable_isolation_and_upgrade.py::test_dual_engine_isolation_and_repair tests/recovery/test_engine_isolation.py -q -rs
& $pythonExe -m pytest tests/e2e/test_p5_portable_isolation_and_upgrade.py::test_v5_copy_db_portable_upgrade_rehearsal_a31_a33_and_rollback -q -rs
```

验证成品嵌入、端口接管和跨工作区切换时，将 `UPLOAD_PLATFORM_TEST_EMBED_BUNDLE` 指向含 `runtime` 与 `dashboard` 的解压根目录，运行 `& $pythonExe -m pytest tests/e2e/test_full_embed.py tests/e2e/test_dashboard_works.py::test_works_restores_only_current_deployment -q`。原生选择器需在交互式 Windows 会话中人工核对选择与取消。

### Windows 联调包验收

[联调包用例](e2e/test_windows_package.py)会直接导入指定 MuMu 仓的模块。`$pythonExe` 所在联调环境需有本仓测试依赖、Playwright 以及 MuMu 调度模块使用的依赖（如 `psutil`），版本见对应 MuMu 仓的 `requirements.txt`。

1. **基础联调与丢回执恢复（`test_unpacked_zip_with_real_mumu_client`）**：需提供已构建的候选 ZIP、匹配的 MuMu 客户端目录（含 `release.json` 中的 `platform_version`、`python_version` 与 `mumu_revision` 动态校验）、本机 Chrome 及空闲 8765 端口（不要求 FFmpeg）。
2. **任务原片直传与 MuMu 控制台嵌入（`test_task_files_reach_receiver_and_mumu_reads_original_slices`）**。另需设置 `UPLOAD_PLATFORM_TEST_FFMPEG`、空闲 8000 端口及同版 MuMu 前端（默认 `web/dist`，可用 `UPLOAD_PLATFORM_TEST_MUMU_WEB` 指定）。用 MuMu 生产调度生成样本，从手动和自动两组切片打开 `/embed/app/tasks/{task}`，核对实际任务编号、成功状态、部署绑定和「任务」入口。完整菜单与页内跳转由[嵌入测试](e2e/test_full_embed.py)覆盖。页面分组及切片显示分别查 MuMu 的 `web/src/views/SegmentsView.vue` 和 `web/src/components/SegmentTable.vue`。

```powershell
$env:UPLOAD_PLATFORM_TEST_CHROME = '<Chrome 可执行文件的绝对路径>'
$env:UPLOAD_PLATFORM_TEST_ZIP = '<Windows ZIP 的绝对路径>'
$env:UPLOAD_PLATFORM_TEST_MUMU = '<MuMu 仓库的绝对路径>'
$env:UPLOAD_PLATFORM_TEST_FFMPEG = '<FFmpeg 可执行文件的绝对路径>' # 仅第二项原片直传用例需要
& $pythonExe -m pytest tests/e2e/test_windows_package.py -q -rs
```

仅修改第二项的页面定位且第一项的包、公共夹具和环境未变时，可沿用第一项结果，单跑 `& $pythonExe -m pytest tests/e2e/test_windows_package.py::test_task_files_reach_receiver_and_mumu_reads_original_slices -q -rs`。交付验包按实际构建和约定范围执行。

### MuMu 便携版验收

设置 `UPLOAD_PLATFORM_TEST_PORTABLE_ZIP` 指向待验 ZIP 后，可单独运行 `& $pythonExe -B -m pytest tests/e2e/test_windows_portable.py::test_portable_release_matches_runtime_and_readme -q -rs`。该用例一次解包，用包内 Python 读取启动预算和数据库版本，核对清单、根目录 README 及其相对引用，无需 Chrome 或空闲端口。

完整便携验收另需空闲的本机 8765 端口、本机 Chrome 与较短的仓外临时目录。旧格式拒开使用仓内 `tests/fixtures/schema-v1.sql`，无需历史 ZIP。

```powershell
$env:UPLOAD_PLATFORM_TEST_PORTABLE_ZIP = '<Windows 便携 ZIP 的绝对路径>'
$env:UPLOAD_PLATFORM_TEST_CHROME = '<本机 Chrome 的绝对路径>'
& $pythonExe -m pytest tests/e2e/test_windows_portable.py -q -rs --basetemp '<较短的新仓外目录>'
```

上述外部包或浏览器用例因缺环境变量而显示 `SKIPPED` 时，须在交付记录中明确记为未验证项。
