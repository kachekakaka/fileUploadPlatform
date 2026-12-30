# 本机 Dashboard 与统一提交

Dashboard 与 API 共用 `http://127.0.0.1:8765`（便携隔离模式支持 `--api-url` 指定独立回环端口），Worker 作为独立进程共用同一数据目录。直接打开面板即可使用，在「账号」页按平台管理 Bilibili 与百度网盘扫码登录；引擎配置见 [Bilibili 操作说明](bilibili.md) 与 [百度网盘操作说明](baidu.md)。

## Windows 联调包

Windows x64 联调 ZIP 内置后端、嵌入式 Python、已构建的 Dashboard 与 `schemas/openapi.json`。解压后按包内 `README.md` 与 `Start.ps1` 分角色启动 API 与 Worker（共用同一个新的仓外数据目录），无需安装 Python 或 Node.js。

从源码构建联调包（在仓库根目录用 PowerShell 7 执行）：`pwsh -NoProfile -File tools/build_windows_zip.ps1 -OutputDirectory <仓外输出目录>`。验包命令见[测试运行入口](../../tests/README.md#windows-联调包验收)。

### Windows 便携版

含 `release.json` 的 Windows x64 便携版 ZIP（0.2.0 正式版见[归档记录](../../archive/方案/20261210-Bilibili-0.2.0正式版打包与验收方案.md#归档结论)）按配置打包正式 B 站和/或百度网盘引擎；Windows 默认路径长度限制下，请解压到较短的新目录。日常由 MuMu 无窗口启停命令管理后台并在 MuMu 网页内嵌打开，命令与返回约定见 [MuMu 后台启停](mumu-control.md)。

构建便携版 ZIP 时，在同一打包脚本追加 Bilibili 引擎参数（`-EngineDirectory`、`-EngineNoticesDirectory`、`-EngineBuildId`、`-EngineSourceRevision`、`-MuMuSourceRevision`）和/或百度引擎参数（`-BaiduEngineDirectory`、`-BaiduEngineNoticesDirectory`、`-BaiduEngineBuildId`、`-BaiduEngineSourceRevision`），源码版本参数传完整 40 位提交号，另可选 `-PortableRevision`（如 `portable`）。[便携验包入口](../../tests/README.md#mumu-便携版验收)

内嵌页面沿用 MuMu 传入的部署编号，获取会话或刷新后继续核对，错配返回 `409 binding`。

## 从源码构建与启动

从仓库根目录使用 PowerShell 7。按 [Core 安装说明](core-mvp.md#安装与启动)设置 `$pythonExe`，在启动 API 和 Worker 的两个终端使用同一数据目录、地址与[所需平台配置](core-mvp.md#配置)。前端构建需要 Node.js。

```powershell
npm --prefix web ci
npm --prefix web run build

$configPath = '<新的仓外配置文件路径，如 D:\runtime\config.json>'
@{ data_dir = '<新的仓外运行目录>'; api_url = 'http://127.0.0.1:8765' } | ConvertTo-Json | Set-Content -Path $configPath -Encoding utf8
& $pythonExe -m upload_platform server --config $configPath
```

另开终端使用同一 `$configPath` 运行 `& $pythonExe -m upload_platform worker --config $configPath`。空库首次启动创建 v7 结构。遇到不兼容的旧库（如 v5/v6）会保留原库并拒绝启动，升级见[升级步骤](baidu.md#从格式-v6-或-020格式-v5一步升级与回退)。可在配置文件中通过 `dashboard_dir` 指定自定义前端构建目录。

## 面板操作

- **概览**：查看数据库、平台能力、Worker 心跳，以及排队、执行、重试与待核验任务。
- **账号**：按平台管理 Bilibili 与百度网盘账号及扫码登录；扫码进行中刷新页面可恢复显示活动会话，百度账号支持配置默认远端目录偏好。
- **网盘上传**。打开「百度网盘手动上传」草稿页，选择[本机文件和文件夹](baidu.md#网页手动上传与不可变批次)，预览文件树（目录和文件超过 100 项时各自独立分页展示）、查看受理批次并处理失败项。
- **作品与批次**。填写素材根目录，清单分开存放时另填清单绝对路径，预览 `upload.yaml`。尚无启用目标时可点「仅登记作品」，启用目标后重新预览再提交。文件集回执分别列出文件任务和目录操作。即使只有目录，也可点「查看批次」核对逐项状态、等待原因或处理失败项；批次详情支持按「全部 / 进行中 / 异常 / 已成功」筛选并按每页 100 项独立分页查看目录和文件明细。原生选择器需从交互式 Windows 会话启动 API，不可用时可手动输入路径。
- **任务**：支持筛选、事件时间线（首屏单次加载最近 200 条，支持顶部「加载更早事件」往前翻页，窗口上限 1,000 条，实时推送超限自动裁剪旧端）、回执、取消、重提、远端查询、人工核验与合集补办。
- **定时规则**：创建、修改和启停每日/每周扫描规则并查看每轮运行摘要。
- **设置**：查看数据目录、Worker 心跳与引擎诊断信息。

**等待预览**。网盘上传和作品页的短请求直接显示结果。超过约半秒，按钮旁显示当前进度。连续 20 秒没有新进展时，页面提示仍在等待，有新进展后自动恢复。可点「停止等待」保留输入，或直接改选后重新预览。中断预览不会提交上传，也不影响已受理任务。

**作品提交后没收到回执**。可继续登记、预览和提交其他作品。回到同一工作区，按作品编号和原请求键逐笔点「查回原请求」。暂未查到不代表没交成功，仍需提交时才点「重试原请求」。刷新和查回不会自动重发。点「结束本次操作」只清除该笔浏览器记录，后台任务仍保留。首次提交被明确拒绝时，按提示修正后再提交。

作品预览展示作品标题、合集名、各单元视频、分 P 标题与目标账号，展开「查看完整投稿配置」可查看单元覆盖值和 B 站发布设置。逐稿汇总展示最终字段与发布选择仍待在面板补齐，需要核对逐稿最终结果时可对已登记作品运行 `upload-platform --config $configPath work preview <work-id>`（[Core 预览说明](core-mvp.md#准备登记与提交作品)）。

### MuMu 的 iframe 入口

父页面来源为 `http://127.0.0.1:8000`，将占位符替换为当前工作区保存的部署编号与资源编号：

| 用途 | iframe 地址 |
| --- | --- |
| 上传平台入口（默认概览） | `http://127.0.0.1:8765/embed/app/overview?deployment=<部署编号>` |
| 网盘上传（百度草稿） | `http://127.0.0.1:8765/embed/app/upload?deployment=<部署编号>` |
| 打开指定任务 | `http://127.0.0.1:8765/embed/app/tasks/<任务编号>?deployment=<部署编号>` |
| 打开指定作品 | `http://127.0.0.1:8765/embed/app/works/<作品编号>?deployment=<部署编号>` |

完整入口与独立面板共用主导航。「网盘上传」在「账号」与「作品」之间。MuMu 只需保留「上传平台」入口，如需单独的草稿快捷入口，可用上表地址直接打开。导航、刷新与前进后退均保留部署绑定。

旧版单页接入方仍兼容隐藏导航的 `/embed/accounts`、`/embed/works`、`/embed/tasks` 及对应详情地址（携带同一 `deployment` 参数）。独立访问地址为 `http://127.0.0.1:8765/`，网盘上传路径为 `/upload`。

两种嵌入入口共用消息信封 `{ protocol: "upload-platform-embed", version: 1, type, payload }`（ID 均为 UUID 字符串），父页收到 `ready` 后即可发送跳转消息：

| 方向 | type | payload |
| --- | --- | --- |
| 面板 → MuMu | `ready` | `{}` |
| MuMu → 面板 | `open-task` | `{ task_id }` |
| MuMu → 面板 | `open-account` | `{ account_id }` |
| 面板 → MuMu | `task-updated` | `{ id, status }` |
| 面板 → MuMu | `account-updated` | `{ id, status }` |

面板收发均校验 `window.parent` 与父页来源 `http://127.0.0.1:8000`；接入方发送须指定 iframe 确切来源（默认 `http://127.0.0.1:8765`），接收时核对该来源与 `iframe.contentWindow`。[消息实现](../../web/src/embed/protocol.ts)

## 程序和网页投稿

字段结构以 [OpenAPI](../../schemas/openapi.json) 为准。清单文件名为 `upload.yaml`（UTF-8，兼容 UTF-8 BOM；默认上限 `5 MiB`，可通过运行配置 JSON 或便携包 `release.json` 的 `max_manifest_bytes` 调整，硬上限 `16 MiB`），每次预览或自动投稿传入本机绝对 `manifest_path` 与 `asset_root`（可分开保存，素材路径相对 `asset_root` 且不得越界；调用方须保留原件至任务结束）。

- **自动投稿**：按原始 YAML 字节计算 `hashlib.blake2b(path.read_bytes(), digest_size=32).hexdigest()` 作为 `expected_version`，连同路径提交。调用方已自行核验待上传文件时可附带可选字段 `assets_verified: true`（默认 `false`），跳过受理期逐文件打开检查（仍核对清单版本、路径安全、根目录、账号、引擎能力与台账，执行前由 Worker 核验原件）。
- **手动投稿**。先调用 `POST /api/v1/submissions/preview`（同样支持可选 `assets_verified: true`），默认返回 JSON（零启用目标返回 `422 no_targets`）。凭成功结果的 `preview_id` 提交，有效期 10 分钟，API 重启后重新预览；有效期内清单版本与素材根目录未变时提交复用预览期文件核验。列表、概览及批次成员接口默认省略重复的 `snapshot.manifest`，需要查看完整配置时可查单条详情接口或批次顶层 `manifest_snapshot`。

**按需接收进度**。在预览地址加 `?progress=1`，请求体不变。根据响应类型读取。收到 `application/json` 时沿用原处理，收到 `application/x-ndjson` 时按 UTF-8 逐行解码，同一条消息可能跨多次读取。

- `type=progress` 表示当前阶段。文件检查可用 `done` 和 `total` 显示已完成数和总数。中间进度可能合并或跳过，快速预览可能只有结束行。调用方自行设置的总时限不会因平台发送进度而自动延长。
- 仅 `type=result` 的 `data` 是完整预览。流开始后即使 HTTP 为 200，也可能收到 `type=error`，用其中的 `status` 和 `error` 读取原业务错误。中途断流、缺少结束行或格式错误时不可确认提交。

标准交单与查回流程：

1. 为本次投稿生成随机 UUIDv4 并持久化键与请求正文。
2. 发送 JSON 至 `POST /api/v1/submissions`，请求头传 `Idempotency-Key`。
3. 响应丢失时，用同一 `Idempotency-Key` 调 `GET /api/v1/submissions/result` 查回原 Work/Task 编号；若返回 404 且意图仍有效，用同一键重放原正文。首次受理前遇到版本冲突则重新预览或冻结版本后换新键提交。
4. 查询最新投稿与合集进度时，用**原投稿键**调 `GET /api/v1/submissions/status`（返回各任务当前状态、AID/BVID 及 `collection` 摘要）。稿件已受理而归集失败时在面板打开原任务补办（面板为补办使用独立操作键，外部网页随后仍用原投稿键查 `status`；详见 [合集操作说明](bilibili.md#指定合集和分-p-标题)）。

调用方可先从 `GET /api/v1/system/health` 读取 `deployment_id`，并在后续请求携带 `X-Upload-Platform-Deployment` 校验目标部署（错配返回 `409 binding` 且不进入业务处理）。

公开投稿入口无需面板 Cookie，跨来源网页使用 `credentials: "omit"`，预检允许 `Content-Type`、`Idempotency-Key` 与 `X-Upload-Platform-Deployment`。从公网安全上下文访问回环地址时，按浏览器支持情况在 Fetch 指定 `targetAddressSpace: "loopback"`。[Chrome 本机网络访问说明](https://developer.chrome.com/docs/modern-web-guidance/guides/security/local-network-access)
