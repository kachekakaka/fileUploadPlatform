# MuMu 上传后台命令（Windows x64）

用户从 MuMu 网页进入「上传平台」。关闭浏览器后后台继续执行任务；明确退出时由 MuMu 调用本命令收尾。本文件同时作为便携 ZIP 根目录的独立 `README.md`，与包内 `schemas/` 配套使用。

## 调用

程序目录为解压后含 `release.json` 的上传包根目录，数据目录为当前工作区专用的绝对路径。MuMu 应在同一 Windows 用户下调用，沿用同一 `LOCALAPPDATA`（默认隔离配置 `--profile MuMu` 与地址 `--api-url http://127.0.0.1:8765`，MuMu 现有调用无需变更参数）。以下 Python 示例捕获 UTF-8 JSON，命令及其后台进程均无控制台窗口：

```python
import json
import subprocess
from pathlib import Path

def upload_control(action, bundle, data, deployment=None):
    args = [str(Path(bundle) / "runtime/python.exe"), "-B", "-X", "utf8",
            "-m", "upload_platform.portable_control", action,
            "--bundle", str(bundle), "--data-dir", str(data)]
    if deployment is not None:
        args += ["--expected-deployment", deployment]
    completed = subprocess.run(args, creationflags=subprocess.CREATE_NO_WINDOW,
                               stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8")
    return completed.returncode, json.loads(completed.stdout)
```

首次调用 `upload_control("start", bundle, data)` 后保存返回的 `deployment_id`。以后传入原 `deployment`，再次 `start` 可补齐缺失的后台角色。控制命令返回后不持续监视 Worker，`repaired` 只表示角色已补齐，原任务进度仍需查回。

明确退出时调用 `upload_control("stop", bundle, data, deployment)`。命令等待在途任务和归集收尾，调用方应在后台等待。切换版本请解压到新程序目录。

### 启动耗时声明与超时适配（`release.json`）

- 便携包根目录的 `release.json` 提供只读正整数字段 `control_start_timeout_sec`，由包内引擎能力检查超时（按引擎数累加）与 `server`/`worker` 就绪等待上限直接推导（当前三引擎包为 `210` 秒、双引擎包为 `180` 秒、单引擎包为 `150` 秒），用于表示 `portable_control start` 在慢盘/杀软冷启动下的最坏启动预算。
- 建议调用方（如 MuMu）在发起 `start` 前读取该字段，并在此基础上额外留出少量进程拉起与 I/O 缓冲（例如 `control_start_timeout_sec + 20` 秒）作为子进程等待上限，避免写死过短超时误杀冷启动；遇到不含该字段的旧便携包时，按调用方自身默认值回退即可。
- `stop` 需等待在途上传任务与合集归集安全收尾，**仍无固定耗时上限**，不得直接套用 `control_start_timeout_sec` 强杀进程，应由调用方在后台等待并自行决定兜底策略。

## 首次启动与换包

本包使用数据库结构版本 8。先核对数据目录和库格式，单看程序版本号不能判断是否需要升级。

- **首次启动**。使用独立空数据目录，保存返回的 `deployment_id`，在「账号」页配置账号。
- **已有 v8 库**。用旧包和原绑定正常退出后台，再用新程序目录、原数据目录和原部署编号启动。
- **已有 v5、v6 或 v7 库**。可一步升级至 v8。直接 `start` 会返回 `portable_database` 并保留原库。先按下方步骤演练。
- **早于 v5 的库**。本包不支持直接升级。需要查旧任务时，用兼容旧包和原绑定访问已停用的原库。

### v5 或 v6 升级与回退

以下演练与回退步骤同样适用于从 v7 一步升级至 v8。

**旧演练例外**。若 `20261219.1` 升级失败，遗留的 `migration-state.json` 可能指向原日常目录。保留失败副本和清单，勿直接回退或在其上续跑。用修复版（`20261219.2` 起）和重新取得的一致副本演练。

1. 从已停稳的工作区取得数据库和配套私有文件的一致副本。副本保留原部署编号，核对引擎配置和凭据路径均指向副本。各步使用同一独立数据目录、`--profile <非 MuMu 的独立名称>`、`--api-url http://127.0.0.1:<空闲端口>` 和 `--expected-deployment <原部署编号>`。并行开发测试也要分别隔离配置名、端口和数据目录。
2. 用新包对副本执行 `upgrade`。成功后仅用 `start --no-worker` 启动 API，查验账号、历史任务、批次、合集和已有请求的原键回执。上面的 Python 示例默认会启动 Worker，**副本演练不能直接照用**。
3. 用原绑定 `stop` 停稳副本。核对迁移清单的备份和恢复路径归属，确认升级后没有新增或变更业务记录，再执行 `rollback`，核对原格式及配套文件。若遇 `rollback_blocked` 或 `migration_wal_unclean`，保留现场并核查写入和未收尾的 WAL。
4. 演练通过并获准切换后，用旧包和原绑定正常退出日常后台。用新包对正式目录执行 `upgrade`，成功后沿用原编号正常 `start`。升级中断时 `migration_incomplete` 会阻止启动，核对清单后用原参数重跑 `upgrade` 收尾。

**恢复已有业务的工作区**。先核对工作区当前绑定、数据目录及最新受理记录。整套复制会保留部署编号，仅凭编号无法区分在用库和停用源库。保持源库停用，避免两份库同时派发。已有新增业务时，先停稳并保全当前库、私有文件和配置，核对新增记录后再评估恢复方案，不能直接用旧副本覆盖。

## 接入可选的 B 站合集

普通投稿可省略 `work.collection_name`。如需按名称归入合集，在 `upload.yaml` 的 `work` 下增加 `collection_name`，各视频的分 P 标题继续写在 `assets.videos[].metadata.title`（省略时沿用文件名）。

提交方保存统一投稿时的 UUIDv4 `Idempotency-Key`：调用 `GET /api/v1/submissions/result` 查回原始受理回执，调用 `GET /api/v1/submissions/status` 查看各原任务的 `posting`（投稿状态）与 `collection`（归集状态、同名 `notice`、选中 `season_id` 及 `error`）。投稿已受理而归集失败时可在面板原任务页补办归集。完整接口与清单结构见包内 `schemas/openapi.json` 与 `schemas/manifest-v1.json`。

## 返回约定

标准输出为单行 JSON，包含 `version: 1`、`ok`、`status`、中文 `message`、`data_dir`、`log_dir` 与命令日志路径 `control_log`。参数校验通过后另含 `profile`、`api_url`，`start` 成功时另含 `worker_enabled`。后台日志位于数据目录下的 `logs/server.log` 与 `logs/worker.log`。

参数解析失败（含 `--help`、缺必填参数或未知参数）或配置名非法时，命令返回退出码 2、`invalid_arguments` 和 `control_log: null`，不创建配置目录，也不写任何配置的日志。解析成功且配置名有效后，命令写入 `%LOCALAPPDATA%\fileUploadPlatform\<配置名>\control.log`，省略 `--profile` 时使用 `MuMu`。此后的业务校验错误（如 `stop` 缺部署编号）也写入对应日志。日志不可写时 `control_log` 为 `null`。

| 退出码 | 处理 |
| --- | --- |
| 0 | 成功。启动返回 `started`（两角色新建）、`reused`（两角色复用）或 `repaired`（补齐缺失角色），`started_roles` 列出本次启动的 `server`/`worker`；退出返回 `stopped` 或 `already_stopped`；升级返回 `upgraded`、`finalized` 或 `already_upgraded`；回退返回 `rolled_back` 或 `already_rolled_back`。 |
| 1 | 操作失败，查看 `code`（如 `portable_database`、`migration_incomplete`、`rollback_blocked`）、中文原因及日志，保留原绑定。 |
| 2 | 参数错误，包括缺失或传入无效的部署编号、`--profile` 或 `--api-url`。 |
| 3 | 预期部署编号与原数据库或迁移状态不符，原绑定须保留。 |
| 4 | 端口、运行归属冲突或检测到仍在运行的旧后台进程（`migration_active_worker`）；可核验运行记录时 `conflict` 提供占用方的 `data_dir`、`bundle`、`deployment_id`，未知占用方仅报端口冲突。 |
| 5 | 存在并发启停/升级操作或角色锁占用，请稍后重试。 |

同一整合启动首次收到 `started` 时可登记由本次负责收尾；后续查询返回 `reused` 时保留既有归属，首次即收到 `reused`/`repaired` 则按外部已有服务处理，避免误停他人进程。错误统一返回 `ok: false`、`status: "error"` 与稳定 `code`，不要依据冲突信息自动替换工作区绑定或强杀占用方。

遇到短暂状态文件占用时命令会自动重试；若返回退出码 1 且 `code: "portable_state_file"`，直接展示 `message` 中的操作、路径、Windows 错误与重试次数（原状态文件不会被破坏），排查占用后沿用同一绑定重试。

### 双引擎包仅一端暂不可用

一端 EXE 被占用或能力检查超时、另一端通过全部检查时，常规 `start` 可成功。`message` 和控制日志列出可用端和等待端。启动结果只说明后台角色就绪。查询 `GET /api/v1/platforms` 时，暂停端显示 `configured=true`、`enabled=false`、`reason=engine_unavailable`。

保留原绑定和原请求键。能完成本地校验的任务可以先排队，网盘目标目录可手填。解除占用后后台自动复查，`RETRY_WAIT` 项沿用原单继续。尝试次数已耗尽或启动配置无效时，确认未启动且状态为 `FAILED`，修复后仅重提失败项。结果不明先查回，勿另建一单。缺少后台角色时仍用原绑定调用 `start` 补齐。

两端都不可用、单引擎包检查失败、构建或能力不符时仍报错。升级及 `--no-worker` 副本演练也须通过全部检查。命令失败时已有后台可能仍在运行。

## 嵌入面板

MuMu 保留「上传平台」入口即可。默认打开 `http://127.0.0.1:8765/embed/app/overview?deployment=<工作区保存的部署编号>`。在面板主导航的「账号」与「作品」之间点击「网盘上传」，即可在同一 iframe 打开百度草稿页。

如需宿主快捷入口，直接将 iframe 指向 `/embed/app/upload?deployment=<同一部署编号>`，使用上传后台的地址和端口。沿用 `upload-platform-embed` 第 1 版消息协议，无需额外跳转消息。旧版 `/embed/accounts` 等单页入口仍隐藏面板导航。
