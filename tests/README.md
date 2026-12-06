# 测试运行入口

本页按功能列出环境、夹具、运行命令和跳过条件。如何选测及判定结果见[测试规范](../docs/测试/README.md)，业务预期见[需求](../docs/需求说明.md)。2026-11-16 的 Core MVP 验收与当日审查后的补验分别留档。[Core MVP 实施结果](../archive/方案/20261116-Core-MVP实施方案.md#产品实施结果) · [Core 审查修复结果](../archive/方案/20261116-Core-MVP审查修复.md#实际结果)

## 环境和安装

Bilibili 本地验证分为三个独立层次：Core 的独立 Python 协议 Fixture、私有引擎仓库的真实 Rust + HTTP 服务测试，以及本仓库的跨仓库联调。各轮结果、历次失败与真实平台验收范围见[集成实施记录](../archive/方案/20261116-Bilibili集成与自维护方案-v1.2.md#23-产品实施记录2026-11-17)。

Core MVP 验收使用 Windows、PowerShell 7 和 Python 3.11.1。完整测试依赖 Windows Job Object、WMI、本机 SQLite、回环 HTTP 和创建 junction 的能力。项目依赖范围见 [pyproject.toml](../pyproject.toml)，复现版本见 [requirements-dev.lock](../requirements-dev.lock)。

从仓库根目录运行，环境放仓外，安装见[运行说明](../docs/operations/core-mvp.md#安装与启动)。开发安装可用 `python -m pip install -e ".[test]"`；复用本次版本用锁文件安装后执行 `python -m pip install --no-deps -e .`。

## 命令和覆盖

以下 python 指所选虚拟环境解释器。每轮建立新证据目录；pytest 默认在 `../fileUploadPlatform_tmp/core-mvp-tests/<随机UUID>/` 保留数据库、合成作品、执行结果、进程日志和 CLI 记录，不清除旧轮次。可用 `UPLOAD_PLATFORM_TEST_ROOT` 指定其他仓外父目录。

```powershell
$evidenceRoot = Join-Path (Split-Path (Get-Location) -Parent) 'fileUploadPlatform_tmp'
$testRun = Join-Path $evidenceRoot ('core-mvp-' + [guid]::NewGuid().ToString())
New-Item -ItemType Directory -Path $testRun | Out-Null
python -m ruff check src tests tools
python -m ruff format --check src tests tools
python -m pytest tests -q --junitxml="$testRun/results.xml" *> "$testRun/pytest.log"
$LASTEXITCODE
```

退出码 0 且断言通过才表示该轮通过；同时检查日志异常与警告。Core 本机范围见下表。Dashboard 浏览器与 Rust 协议测试使用本文各自的环境配置，真实平台验收另记。

| 范围 | 命令 | 实际覆盖 |
| --- | --- | --- |
| 单元 | `python -m pytest tests/unit -q` | 状态图、聚合、元数据、YAML、路径、准备与写入失败、重试配置、时间/DST |
| SQLite/文件/并发 | `python -m pytest tests/integration -q` | 真库重开、进程/连接并发初始化、中断、约束、事务回滚、幂等/丢响应、轮次、租约、派发接管、迟到、junction；真实写锁等待跨越过期/续租/恢复/重试/规则计划点 |
| 契约 | `python -m pytest tests/contract -q` | 实际 FastAPI 处理链、来源、错误、分页、版本、请求日志、IPC/JSON Schema；PATCH 省略/null 区分与内部默认值规范化 |
| Windows 故障 | `python -m pytest tests/recovery -q` | 真宿主成功/失败/取消/超时、启动与退出核验前后的 Worker 崩溃、Job 丢失但子进程存活、持久退出证据恢复、身份不符不误杀、恢复竞争、人工处置、取消/成功竞争、真实旧代次迟到结果拒写 |
| 实际入口 | `python -m pytest tests/e2e -q` | CLI → HTTP API → 独立 Worker → Fake Host → 查询/重启；运行中取消及迟到成功、周期管理、SSE 续接、重放、服务不可达不写库 |

时间边界用可控 Clock 和真实 SQLite，不等待整天；进程/HTTP 用真实时间与子进程。媒体均为最小合成字节，Fake 不解析视频内容。新增账号只在测试库使用，不接触真实账号。

投稿目标开关的回归入口为 `python -m pytest -s tests/integration/test_unified_submissions.py tests/integration/test_persistence_submission.py -k "manually_disabled_fake or unselected or deactivated_between"`。用例通过本机 HTTP 停用 Fake 账号，检查公开预览、首次投稿、旧预览和已受理请求的重放。另验备用账号可保留，以及准备后、写事务前停用时整笔回滚。

Windows 启动资源的回归入口为 `python -m pytest -s tests/recovery/test_engine_launch.py`。其中 `stderr_open_failure` 在独立进程预热后连续五次打开父目录缺失的错误日志，输出每次垃圾回收后的系统句柄数、创建进程数和正常协议回显结果。`partial_launch` 覆盖其他管道分配、终端复制和私有日志文件流接管中断。

以下用例使用隔离的 SQLite 和 Windows 进程，可单独复验三种故障。

| 场景 | 从仓库根目录运行 |
| --- | --- |
| CLI 保存请求后中断，API 重启，外置清单继续受理和重放 | `python -m pytest tests/e2e/test_cli_server_worker.py -k resumes_external_manifest` |
| 查询退出证明已提交，协调进程中止，后继任务等待同一账号 | `python -m pytest tests/recovery/test_bilibili_queries.py` |
| Windows 拒绝创建引擎、交接前取消，以及只有启动意图的崩溃对照 | `python -m pytest tests/recovery/test_bilibili_crashes.py tests/recovery/test_engine_launch.py` |

六项 P2 的复现入口如下。性能对照须在同一台机器、同一测试环境串行运行，使用新的仓外测试目录，并加 `-s` 保留实测输出。

| 场景 | 从仓库根目录运行 |
| --- | --- |
| 账号页重新登录、添加同一 MID，归集占用期间等待、取消及自动完成 | `python -m pytest tests/integration/test_collection_recovery.py -k browser_login_waits_for_collection`，需下节的 Rust 测试引擎、HTTP 夹具、本机 Chrome 和面板构建 |
| 引擎崩溃后，用空白及混合证据经 HTTP 人工处置 | `python -m pytest tests/recovery/test_bilibili_queries.py -k rest_manual_resolution` |
| 公开预览后用 CLI 登记同一 YAML，再用该预览实际投稿 | `python -m pytest tests/e2e/test_cli_server_worker.py -k register_preserves_yaml` |
| 事件流等待 SQLite 写锁时，同一 API 上的健康请求能否先返回 | `python -m pytest -s tests/e2e/test_cli_server_worker.py -k sse_write_lock` |
| 50 个同账号任务的查询分类、9 次领取耗时，以及跨页领取和取消、过期 | `python -m pytest -s tests/integration/test_leases_and_schedules.py -k "occupied_account_claim_cost or claim_reaches_later_account"` |
| 每日复用三次的五张表行数、混合目标、外置来源、提交前停用与事务回滚 | `python -m pytest -s tests/integration/test_leases_and_schedules.py -k "daily_reuse or reused_dispatch"` |

## Bilibili 独立引擎与跨仓库检查

按名称归集用例复用下方的 Rust 测试引擎与 HTTP 夹具。运行 `python -m pytest tests/integration/test_bilibili_real_engine.py -k collection_after_acceptance` 检查分页、建集与加稿。运行 `python -m pytest tests/integration/test_collection_recovery.py` 检查独立进程、回执事务及跨来源查回。浏览器用例需要构建 `web/dist` 并设置 `UPLOAD_PLATFORM_TEST_CHROME` 指向本机 Chrome 可执行文件。

Core 新增 `test_bilibili_database.py`、`test_bilibili_runtime.py`、`test_bilibili_crashes.py`、`test_account_maintenance.py`、`test_bilibili_queries.py` 和 `test_bilibili_cli.py`，覆盖旧库只读拒绝、交接取消、身份/结果验证、实际 Worker 崩溃、账号维护、版本提交回滚、迟到查询、三个账号名额及 REST/CLI 入口。`tests/helpers/bilibili_fixture.py` 是独立进程，只生成合成协议，不导入 Adapter，不访问 B 站。

跨仓库测试 `tests/integration/test_bilibili_real_engine.py` 需要先在独立引擎仓库构建 `cargo build --locked -p bilibili-upload-engine --features protocol-fixture`，再设置：

```powershell
$env:BUE_TEST_EXECUTABLE = '<fixture EXE 的绝对路径>'
$env:BUE_HTTP_TEST_MODULE = '<独立引擎仓库>/tests/test_maintenance.py'
python -m pytest tests/integration/test_bilibili_real_engine.py -q
```

该项运行真实 Core、真实 Rust、SQLite、Windows Job 和本地 HTTP，核验登录协调、凭据引用、两 P 投稿及审核查询；不访问真实平台。缺少上述环境时明确跳过，完整集成验证必须提供环境并实际通过，不能以其余用例代替。

引擎 Rust 测试使用 `cargo test --locked -p biliup -p bilibili-upload-engine`。本机系统代理可能干扰 loopback，测试进程应设置 `NO_PROXY=127.0.0.1,localhost`；真实网络线路探测测试保持其原有 ignored 状态。引擎 HTTP 测试在引擎仓库运行 `python -m pytest tests -q --basetemp=<本轮唯一仓外目录>`，避免复用或清理其他轮次。生产构建不启用 `protocol-fixture`，不可用合成登录/投稿测试声明真实平台验收通过。

`integration/test_lock_time_boundaries.py` 在第二连接的 BEGIN IMMEDIATE 实际等待时推进 Clock；`recovery/test_review_boundaries.py` 用真实宿主输出、SQLite 接管及提交屏障覆盖审查缺陷。取消测试在取消前取得宿主/子进程句柄，结束后直接核验操作系统退出状态，不以再次调用被测恢复函数作为退出证明。late_result 按 duration_seconds 产生结果，分别验证当前有效结果可由恢复者采用、错误代次拒绝、旧执行者不能提交或覆盖后继任务。

`helpers/worker_once.py` 只供故障测试注入强制退出。缺少 PID 的启动窗口在产品侧保守阻塞；测试用独立证据回收自己创建的挂起进程，这种夹具清理不算产品自动恢复通过。保留失败数据库与证据，不按名称终止或删除未知临时目录。

## B18 受控入口本地模拟

在上文的测试虚拟环境中运行。使用空的仓外临时目录，每次另取新目录名。

```powershell
python -m pytest tests/integration/test_b18_admission.py tests/e2e/test_b18.py -q --basetemp="$testRun/b18"
```

测试自行生成引擎配置、账号、作品与清单，使用独立 SQLite、Windows Job 和模拟引擎。端到端用例经过实际 CLI、Server 和 Worker，在 `simulated-platform/` 留下两份模拟稿件，再按号读取并与原请求核对。预期一个单 P 任务和一个两段的多 P 任务，各只交接一次。另检查换账号、改素材或配置、并发重放、定时与周期派发、重启、交接前撤下清单，以及单 P 回查失败时的拒绝。模拟端和受控入口共用的仅是协议，运行无需真实账号。[B18 验收结果](../archive/方案/20261116-Bilibili集成与自维护方案-v1.2.md#237-b18-受控入口本地验证2026-11-18)

## 契约再生成

```powershell
$env:UPLOAD_PLATFORM_DATA_DIR = Join-Path $testRun 'contract-export'
python tools/export_contracts.py
```

生成 `schemas/`，不初始化业务库；生成后检查契约差异，文件存在不证明行为正确。本轮 Starlette TestClient 对 httpx 有弃用提示；实际 HTTP 另由独立 server/CLI 测试验证，后续升级客户端依赖需按影响范围验证。

## Dashboard 与统一投稿

后端覆盖独立和网页入口、Windows junction、双路径、配置版本、回执查回、并发、事务回滚、旧入口共用提交记录，以及按 MuMu 约定生成的单片和跨 Job 多 P YAML。

```powershell
python -m pytest tests/integration/test_unified_submissions.py -q
npm --prefix web ci
npm --prefix web run build
python -m pip install playwright
$env:UPLOAD_PLATFORM_TEST_CHROME = '<本机 Chrome 可执行文件的绝对路径>'
python -m pytest tests/e2e/test_dashboard.py -q
python -m pytest tests/e2e/test_full_embed.py -q
```

浏览器用例启动独立 API 和 Worker，使用本机 Chrome、合成素材与 Fake 目标。保存概览和任务截图；浏览器未配置时显式跳过。原生目录验证需由交互式 Windows 会话启动 API，分别选择允许目录和取消，再检查页面是否回填、是否创建作品。真实 Bilibili 投稿仍走授权的独立验收流程。

只验证作品页登记流程时，可运行 `python -m pytest tests/e2e/test_dashboard.py -k registers_a_draft`。用例先登记一个没有启用目标的作品，检查作品详情和零个任务，再启用目标、重新预览，检查同一作品下有一个任务。`test_unified_submissions.py` 另验空目标列表、全部取消勾选、登记重放、清单变更和预览过期，并核对公开预览和投稿均拒绝零目标清单。

工作区切换可运行 `python -m pytest tests/e2e/test_dashboard.py -k restores_only_current_deployment`。同一个 Chrome 页面和地址从测试库 A 切到 B，再回到 A，分别检查独立页和完整嵌入页。设置下述 `UPLOAD_PLATFORM_TEST_EMBED_BUNDLE` 后，同一用例会改用解压包的 API 和网页。

完整嵌入用例启动本机测试父页面，把测试 Chrome 中的 `127.0.0.1:8000` 映射到夹具端口。检查六栏导航、详情、消息、绑定与旧入口。要用同一用例验收成品，将 `UPLOAD_PLATFORM_TEST_EMBED_BUNDLE` 设为候选 ZIP 全新解压后的包根目录（内含 `runtime` 和 `dashboard`）。用例会运行包内 API 和面板，使用隔离数据库与合成账号、作品、任务。

### Windows 联调包验收

MuMu 交单、部署绑定或回执查回有变化时，使用已构建的候选 ZIP 和实际 MuMu 客户端。含 `release.json` 的配套包按其中的 `mumu_revision` 准备独立的客户端检出目录。用例会核对包内提交号和 Git 检出版本，发现不符即报错。使用无 Git 记录的导出目录时，版本匹配记为未核验。在测试环境安装该版本的 `requirements.txt`，留出本机端口 8765。独立面板改动从包内面板操作，嵌入改动按上文用成品运行 iframe 用例，启停改动按下文验便携包。

```powershell
$env:UPLOAD_PLATFORM_TEST_CHROME = '<Chrome 可执行文件的绝对路径>'
$env:UPLOAD_PLATFORM_TEST_ZIP = '<Windows ZIP 的绝对路径>'
$env:UPLOAD_PLATFORM_TEST_MUMU = '<MuMu 仓库的绝对路径>'
python -m pytest tests/e2e/test_windows_package.py -q -s
```

用例解压后用包内 Python 直接运行 API 与 Worker，用 MuMu 生成实际 YAML，核对作品编号和两段素材顺序后提交。首次受理后丢弃 HTTP 回执，移走清单并重启同库 API，再用原键查回并重发。两次均应返回原任务，模拟接收端只有一份稿件，其两段顺序与清单一致。换新库后，旧部署的请求应返回 409。仓外 `package-result.json` 记录 ZIP 名称、客户端提交号、回执和接收顺序。交付时说明该 ZIP 可交给谁、验过哪些动作及剩余项。真实 B 站结果按对应实机记录单列。

### MuMu 便携版验收

使用空闲的本机 8765 端口，配置本机 Chrome，每轮在仓外选一个较短的新测试目录。单包用例从全新解压目录运行无窗口命令，使用隔离的用户设置、测试库、合成任务及中文带空格路径。

```powershell
$env:UPLOAD_PLATFORM_TEST_PORTABLE_ZIP = '<Windows 便携 ZIP 的绝对路径>'
$env:UPLOAD_PLATFORM_TEST_CHROME = '<本机 Chrome 的绝对路径>'
python -m pytest tests/e2e/test_windows_portable.py -k 'not switch_database_format and not stops_closed_legacy_window' -q -s --basetemp '<较短的新仓外目录>'
```

换包时按输入版本选下列专项。缺包、端口被占用或用例跳过时，把对应场景列为未验，并记录原因。

- **跨数据库格式，例如 `.4 → .9`。** 旧包正常退出后，新包拒绝原目录，用新空目录取得另一部署编号。新包退出后再用旧包重开，原任务和执行次数应能查回。`switch-result.json` 留存两包、两种库格式、部署编号和原任务号。

  ```powershell
  $env:UPLOAD_PLATFORM_TEST_PREVIOUS_SCHEMA_ZIP = '<workspace-test.4 无窗口旧包的绝对路径>'
  $env:UPLOAD_PLATFORM_TEST_PORTABLE_ZIP = '<workspace-test.9 的绝对路径>'
  python -m pytest tests/e2e/test_windows_portable.py::test_switch_database_format_keeps_old_work -q --basetemp '<本次跨格式专项的新目录>'
  ```

- **同格式旧窗口，历史 `.2 → .3`。** 在隔离 Windows 桌面用 `.2` 打开并关闭窗口，让 `.3` 核对原部署并退出旧后台。两包均为格式 4。该专项使用的旧包变量仅供此场景。[历史验收](../archive/方案/20261128-MuMu后台启停.md#成品与验收结果)

  ```powershell
  $env:UPLOAD_PLATFORM_TEST_LEGACY_ZIP = '<workspace-test.2 带旧窗口包的绝对路径>'
  $env:UPLOAD_PLATFORM_TEST_PORTABLE_ZIP = '<workspace-test.3 的绝对路径>'
  python -m pytest tests/e2e/test_windows_portable.py::test_new_command_stops_closed_legacy_window -q --basetemp '<本次旧窗口专项的新目录>'
  ```

故障夹具覆盖端口已被占用、引擎能力文件缺失或不符、Worker 启动失败、旧库和原库缺失。本用例与真实投稿、B 站传输异常分别记结果。[实机通过条件](../docs/方案/20261121-MuMu用Windows便携版实施方案.md)

单独验证首次初始化与重试时，将上方单包命令的 `-k` 表达式换成 `"first_start or legacy_empty or startup_faults"`。正常退出等待归集需要前述 Rust 引擎和本机 HTTP 夹具，运行 `python -m pytest tests/integration/test_collection_recovery.py -k shutdown_drains -q`，分别覆盖慢加稿成功和回包丢失。

单独验证状态文件占用时，将上方单包命令的 `-k` 表达式换成 `"status_reader or role_record_contention"`。专项在隔离的第 12 版默认工作目录布局中，用真实读句柄分别占用 `server.json` 与 `worker.json`，验证短时恢复、持续失败时保留旧记录、错误传回控制命令，以及另一部署运行时的归属保护。

**按任务读取文件的成品验收。** 在测试 Python 环境中安装 Playwright 和对应 MuMu 的依赖，准备与包匹配的 MuMu 控制台、已构建的 `web/dist`、测试台账辅助代码、Chrome 和 FFmpeg。本机 8000、8765 端口须空闲。若辅助代码或前端单独存放，分别用 `UPLOAD_PLATFORM_TEST_MUMU_HELPERS` 指向含 `test_session_deliveries.py` 的目录、用 `UPLOAD_PLATFORM_TEST_MUMU_WEB` 指向匹配的 `dist` 目录。

```powershell
$env:UPLOAD_PLATFORM_TEST_ZIP = '<本次验收的 Windows ZIP 绝对路径>'
$env:UPLOAD_PLATFORM_TEST_MUMU = '<与包匹配的 MuMu 项目绝对路径>'
$env:UPLOAD_PLATFORM_TEST_CHROME = '<Chrome 可执行文件的绝对路径>'
$env:UPLOAD_PLATFORM_TEST_FFMPEG = '<FFmpeg 可执行文件的绝对路径>'
python -m pytest tests/e2e/test_windows_task_files.py::test_task_files_reach_receiver_and_mumu_reads_original_slices -v -rs
```

本用例从 `UPLOAD_PLATFORM_TEST_ZIP` 取包，前面的单包启停专项才读 `UPLOAD_PLATFORM_TEST_PORTABLE_ZIP`。输出须显示 `test_task_files_reach_receiver_and_mumu_reads_original_slices PASSED`。缺环境变量或 Playwright 而显示 `SKIPPED` 时，记录跳过原因并将该项列为未验。统一投稿的 API 集成用例可另跑 `python -m pytest tests/integration/test_unified_submissions.py`。

成品用例用受控接收端核对两段可解码 MP4，以颜色区分手动和自动任务。跨 API 重启后核对同一任务遇到一次 HTTP 503 再重试，用 Chrome 从两条 MuMu 切片打开原任务，并从新网页来源投稿。[按任务读取验收](../archive/方案/20261122-按任务读取投稿清单和素材.md#台式机成品验收)

## 界面扫码接口验证

Core/引擎联调仍使用上面的两个 `BUE_*` 环境变量，必须为支持 `login_interaction.version=1` 的实际 fixture 引擎。运行以下命令，覆盖 PNG/白名单 API、幂等、取消、账号互斥、真实 SQLite 提交失败、旧凭据恢复及 API 进程实际退出后的恢复；不依赖 mumu 或 Worker。

```powershell
python -m pytest tests/integration/test_login_sessions.py tests/recovery/test_gui_login_recovery.py tests/recovery/test_engine_launch.py -q
```

真实退出场景分别保留扫码中、凭据提交前后证据；有退出证据的扫码场景由测试独立持有原进程/Job 句柄，缺身份场景则要求保守恢复，不能把测试持有句柄当成产品无条件恢复能力。`helpers/gui_server.py` 仅是测试故障入口。引擎仓库 `tests/test_gui_login.py` 验证实际机器扫码 PNG、敏感信息隔离与未知平台码。共享 JobHost/维护服务变更时同时运行原 Fake、终端登录、上传与查询回归。mumu 账号页的真实扫码由其项目独立实测。适用部署与两项免除的现场验证见[本机真实扫码验收](../archive/方案/20261117-mumu界面扫码登录接入方案.md#14-本机真实扫码验收)。
