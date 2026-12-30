# Core MVP 本机运行

本文介绍 Windows 本机 Core、CLI 和 Fake 模拟上传。API 与 Worker 是独立进程，共用本机 SQLite。CLI 业务操作只走 HTTP。另见 [Dashboard 与统一投稿](dashboard.md)、[Bilibili](bilibili.md) 和[百度网盘](baidu.md)。

## 安装与启动

在仓库根目录使用 PowerShell 7（`pwsh`）及 Python 3.11 或更高版本；环境与运行数据放在仓外，路径可替换为自己的本机绝对路径：

```powershell
$runtimeRoot = Join-Path (Split-Path (Get-Location) -Parent) 'fileUploadPlatform_datas'
$venvRoot = Join-Path $runtimeRoot 'venv'
python -m venv $venvRoot
$pythonExe = Join-Path $venvRoot 'Scripts/python.exe'
& $pythonExe -m pip install -r requirements-dev.lock
& $pythonExe -m pip install --no-deps -e .
$dataDir = Join-Path $runtimeRoot 'core-mvp'
$configPath = Join-Path $runtimeRoot 'config.json'
@{ data_dir = $dataDir; api_url = 'http://127.0.0.1:8765' } | ConvertTo-Json | Set-Content -Path $configPath -Encoding utf8
& $pythonExe -m upload_platform server --config $configPath
```

新终端不会继承上面的 PowerShell 变量。在仓库根目录重新指定相同的环境和现有配置，不要重建或覆盖配置文件。

```powershell
$runtimeRoot = Join-Path (Split-Path (Get-Location) -Parent) 'fileUploadPlatform_datas'
$configPath = Join-Path $runtimeRoot 'config.json'
& (Join-Path $runtimeRoot 'venv/Scripts/Activate.ps1')
```

在第二个终端运行 `upload-platform --config $configPath worker`。第三个终端沿用以上设置，运行 `upload-platform --config $configPath doctor`。只有 API 在线时任务可以排队，Worker 在线后才会执行。未激活虚拟环境时，可将命令开头的 `upload-platform` 换成该环境的 `& $pythonExe -m upload_platform`。

下文尖括号及其中的文字须替换成实际值，含空格的路径加引号。只有本地生成和标记清单的 `work prepare`、`work ready` 可省略 `--config`。

server 固定绑定 `127.0.0.1`，拒绝转发头和错误 `Host`；当前只支持本机访问。[网页与公开投稿入口](dashboard.md#程序和网页投稿)

## 配置

遵循 [ADR 0004](../adr/0004-file-based-configuration-no-env-vars.md)，项目禁止通过业务环境变量配置服务，也禁止写入系统/用户环境变量；API、Worker 与 CLI 统一通过 `--config <绝对路径>` 读取同一份 UTF-8 JSON 配置文件（拒绝未知字段、非空标量 `null`、UNC/ADS 或相对路径）。按需配置一个或两个真实平台，均未配置时仅使用 Fake。更换环境请使用新目录，服务不会把旧版本或陌生数据库当作空库覆盖。

| JSON 字段 | 默认值 / 要求 | 用途 |
| --- | --- | --- |
| `data_dir` | 必填，本机盘符绝对路径 | 数据库、执行结果和日志根目录 |
| `api_url` | `http://127.0.0.1:8765` | API 监听地址与 CLI 目标，须含端口 |
| `requests_dir` | `data_dir/requests` | CLI 请求日志目录，可指定另一仓外绝对路径 |
| `dashboard_dir` | 仓库 `web/dist` | 构建后的 Dashboard 静态文件目录 |
| `bilibili_config` | 未设置时不启用 B 站引擎 | 指向仓外 [Bilibili 引擎配置](bilibili.md#部署边界) |
| `baidu_config` | 未设置时不启用百度引擎 | 指向仓外[百度网盘引擎配置](baidu.md#部署边界) |
| `heartbeat_seconds` | `10` | Worker 心跳秒数 |
| `lease_seconds` | `30` | 租期秒数，须大于心跳周期 |
| `handshake_timeout` | `30` | 宿主握手等待秒数 |
| `cancel_timeout` | `10` | 取消及退出等待秒数 |
| `execution_timeout` | `300` | Fake 单次执行总时限秒数 |
| `baidu_inspect_timeout` | `45` | 百度只读操作状态查回单次超时秒数（超时最多自动重查至 3 次） |
| `baidu_query_timeout` | `60` | 百度短时远端目录浏览/查询超时秒数 |
| `poll_seconds` | `0.25` | Worker 轮询周期秒数 |
| `busy_timeout_ms` | `5000` | SQLite 忙等待毫秒数（非负整数） |
| `max_manifest_bytes` | `5242880`（5 MiB），正整数且 `<= 16777216`（16 MiB） | 全平台读取 `upload.yaml` 的统一字节上限（便携包亦可通过 `release.json` 可选字段 `max_manifest_bytes` 透传） |

数据库文件为 `core.sqlite3`（WAL、外键、`synchronous=FULL`、5 秒 busy timeout）。首次空库初始化会创建当前结构并登记 `fake-default` 账号；重启时核验版本与结构，不兼容时拒绝启动并保留原库。

## 准备、登记与提交作品

每个作品目录包含自己的 `upload.yaml`。`upload-platform work prepare --dir <作品目录>` 生成模板和固定 UUID，重复执行复用已有编号，默认 `ready: false`。编号非法、重复 YAML 键或目录独占锁冲突时会报错退出。

```yaml
version: 1
work:
  id: "6e4f1a80-6b25-4f30-9d0c-12b38ad78591"
  ready: false
  title: "示例作品"
assets:
  videos:
    - id: part-1
      path: first.mp4
    - id: part-2
      path: second.mp4
upload_units:
  - id: full-episode
    mode: multipart
    videos: [part-1, part-2]
    targets:
      - platform: fake
        account: fake-default
```

`multipart` 组成一份多 P 投稿，`independent` 按视频拆分为独立任务。字段规则、覆盖层级和契约见[设计 D02](../设计说明.md#d02-领域与数据约束)与 [schemas](../../schemas/README.md)。

```text
upload-platform work ready --dir <作品目录>
upload-platform --config $configPath work register --dir <作品目录>
upload-platform --config $configPath work preview <work-id>
```

首次提交可选择立即上传（`upload-platform --config $configPath work upload <work-id>`）或一次性定时：

```powershell
$workId = '<作品编号>'
$scheduledAt = [DateTimeOffset]::Now.AddMinutes(10).ToString('yyyy-MM-ddTHH:mm:sszzz')
upload-platform --config $configPath work upload $workId --at $scheduledAt
```

使用 `upload-platform --config $configPath work status <work-id>` 查看作品，`upload-platform --config $configPath task status <task-id>` 查看任务。`register --manifest <路径>` 等价于 `--dir`；手动 `upload` 不要求 `ready: true`，周期规则选材要求 `ready: true`。平台按本地引用直接读取原件，执行期间请保持文件可用（交接原则见 [需求 R02](../需求说明.md#r02-文件交接与归属)）。

`work preview` 会逐稿展示最终标题、分 P、来源层级及 `create_new_submission` / `reuse_current`。`--json` 可置于任意位置，预览输出到 stderr、stdout 保留单个 JSON。

## 查询、取消与再次提交

```text
upload-platform --config $configPath task list --limit 50
upload-platform --config $configPath task attempts <task-id>
upload-platform --config $configPath task events <task-id>
upload-platform --config $configPath task events <task-id> --before-sequence <earliest-sequence> --limit 50
upload-platform --config $configPath task events <task-id> --follow --after-sequence 0
upload-platform --config $configPath task cancel <task-id>
```

列表凭 `next_cursor` 与 `--cursor` 翻页；`task events` 默认返回最新一页（按 `sequence` 升序展示，并给出 `earliest_sequence`、`next_sequence` 与 `has_more`），可用 `--before-sequence` 往前翻页或 `--after-sequence` 正向增量查询（两者互斥，`--follow` 不允许搭配 `--before-sequence`）；事件流凭 `Last-Event-ID` 续接，消费方按事件 `id` 去重。取消返回实际状态（已取消、取消请求已记录、取消未生效或结果待核验）。

只有当前轮次任务已结束且结果明确时，才可显式重新上传（`upload-platform --config $configPath task reupload <当前任务编号>`）或重新安排：

```powershell
$currentTaskId = '<结果明确且已结束的当前任务编号>'
$scheduledAt = [DateTimeOffset]::Now.AddMinutes(10).ToString('yyyy-MM-ddTHH:mm:sszzz')
upload-platform --config $configPath task reschedule $currentTaskId --at $scheduledAt
```

提交和重提支持 `--max-attempts` 与 `--retry-delays-seconds 30,120`（关闭自动重试用 `--max-attempts 1 --retry-delays-seconds ""`，延迟项数为总尝试数减一）；定时命令另支持 `--max-lateness-seconds`（默认 86400）。

## 每日、每周规则

```text
upload-platform --config $configPath schedule create --dir <父目录> --kind daily --time 08:00:00
upload-platform --config $configPath schedule create --dir <父目录> --kind weekly --weekday 1 --time 08:00:00 --timezone Asia/Shanghai
upload-platform --config $configPath schedule list
upload-platform --config $configPath schedule show <schedule-id>
upload-platform --config $configPath schedule update <schedule-id> --time 09:00:00
upload-platform --config $configPath schedule disable <schedule-id>
upload-platform --config $configPath schedule enable <schedule-id>
upload-platform --config $configPath schedule runs <schedule-id>
upload-platform --config $configPath schedule run <run-id>
```

默认时区 `Asia/Shanghai`，`weekday` 为 ISO 1—7，默认迟到窗口 24 小时。规则修改校验 `expected_version`，冲突不覆盖；改时间或重新启用从下一计划点生效，仅改重试配置保留原计划点；停用不撤销已建任务。周期去重、作品隔离与补执行边界见[需求 R04](../需求说明.md#r04-定时与队列)。

## 请求重放与人工处置

修改命令先落盘 `requests/<request-id>.json` 再发 HTTP。中断或丢响应后执行 `upload-platform --config $configPath request resume <request-id>` 原键重放：已受理请求即使清单移走仍可查回；外置清单未受理前若服务重启，将核对原文件位置与版本后继续受理，发生版本冲突（`version_conflict`）则重新预览后发起新请求。退出码 `0` 表示成功，`2` 表示输入或状态冲突，`3` 表示服务或请求日志不可用。

任务进入 `UNCERTAIN` 时，先查任务详情、事件和尝试记录。Fake 的观察依据为 `fake://<execution-id>/observation`，确认旧执行退出且依据有效后执行处置：

```text
upload-platform --config $configPath task resolve <task-id> --conclusion succeeded --reason "核对模拟观察记录" --evidence <evidence-ref>
upload-platform --config $configPath task resolve <task-id> --conclusion failed --reason "模拟记录显示未成功" --evidence <evidence-ref>
upload-platform --config $configPath task resolve <task-id> --conclusion uncertain --reason "仍无法确认"
upload-platform --config $configPath task resolutions <task-id>
```

## 进程与排查

每个 Attempt 独占 `executions/<attempt-id>/`，保存结果、观察记录与脱敏 stderr（具体进程监督、Job 退出证明与恢复机制见[设计 D05](../设计说明.md#d05-worker执行宿主与恢复)）。

- 出现 `recovery.blocked`（如 `job_exit_unconfirmed`、进程身份不符或启动窗口缺 PID）时，平台会保守保持 `RECOVERY_PENDING` 与名额占用；请保留数据库、执行目录和进程现场排查，**切勿手改数据库强行释放名额或改写状态**。
- 正常停机请先停止新提交、等待在途任务结束，再依次退出 Worker 与 API（Ctrl+C 会等待受限监督收尾）；不要按进程名强杀服务。
- 备份或保留排查现场时，请一并保留数据库、执行目录与请求日志。

## Fake 场景

`target.options` 支持 `scenario`、`duration_seconds`（0—300）与 `failures_before_success`（默认 `success`、`0.2` 秒）。可用故障场景包括 `retryable`、`permanent`、`crash`、`cancel_safe`、`cancel_uncertain`、`invalid_result`、`late_result`、`child`、`hang`、`no_handshake`、`crash_before_go`，仅用于隔离测试，回执均为模拟结果。
