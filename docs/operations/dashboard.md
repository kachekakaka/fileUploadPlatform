# 本机 Dashboard 与统一提交

Dashboard 和 API 共用 `http://127.0.0.1:8765`。Worker 作为另一个进程运行，使用同一运行目录。直接打开 Dashboard 即可进入页面；管理 Bilibili 投稿账号时在「账号」页发起扫码。Bilibili 引擎配置见[操作说明](bilibili.md)。

## Windows 联调包

Windows x64 ZIP 包含后端、Python 和已构建的 Dashboard。解压后使用包内的 `README.md` 和 `Start.ps1`，分别启动 API 和 Worker。两者使用同一个新的仓外数据目录。无需安装 Python 或 Node.js。

从源码制作同样的包，在仓库根目录使用 PowerShell 7 执行 `pwsh -NoProfile -File tools/build_windows_zip.ps1 -OutputDirectory <仓外输出目录>`。验证命令见 [测试运行入口](../../tests/README.md#windows-联调包验收)。

### MuMu 便携版候选

含 `release.json` 的 MuMu 配套 ZIP 将正式引擎一同解压。Windows 默认路径长度下，请选择较短的新目录，给包内依赖许可留出空间。当前用户入口是 MuMu 网页的「上传平台」。MuMu 启动器负责无窗口启动、绑定和退出，命令及返回示例见[MuMu 后台启停](mumu-control.md)。

构建候选包时，在同一脚本另传 `-EngineDirectory`、`-EngineNoticesDirectory`、`-EngineBuildId`、`-EngineSourceRevision` 和 `-MuMuSourceRevision`。两个源码版本参数传完整提交号。候选 ZIP 的命名带便携版本后缀。[便携验包入口](../../tests/README.md#mumu-便携版验收)

内嵌页面沿用 MuMu 提供的部署编号，获取会话或页面刷新后仍核对该编号。网页请求的部署冲突由接口返回 `409 binding`。

## 从源码构建与启动

使用 PowerShell 7，在仓库根目录执行。Python 环境见 [Core 安装说明](core-mvp.md#安装与启动)。前端构建验证使用 Node.js 24.18.0。

```powershell
npm --prefix web ci
npm --prefix web run build

$env:UPLOAD_PLATFORM_API_URL = 'http://127.0.0.1:8765'
$env:UPLOAD_PLATFORM_DATA_DIR = '<新的仓外运行目录>'
python -m upload_platform server
```

另开 PowerShell，设置同一个 `UPLOAD_PLATFORM_DATA_DIR`。配置 Bilibili 时，两个进程使用相同的引擎配置。启动 Worker。

```powershell
python -m upload_platform worker
```

`UPLOAD_PLATFORM_DATA_DIR` 使用空目录初始化上传平台数据库结构版本 5。旧库保留原处，服务发现旧结构时会拒绝启动。可用 `UPLOAD_PLATFORM_DASHBOARD_DIR` 指向构建出的 `web/dist`。

## 面板操作

- 「概览」显示数据库、平台及 Worker 心跳，以及排队、执行、重试和待核验的任务。
- 「账号」管理 Bilibili 投稿账号。扫码进行中刷新页面后，会恢复显示活动会话。
- 「作品」可填写本次素材根目录并预览 `upload.yaml`。如清单独立保存，填入该清单的绝对路径。点「仅登记作品」只保存作品，还没选投稿目标时也可以登记。之后要投稿，在 `upload.yaml` 中启用目标，重新点「预览配置」，再点「提交上传任务」。等待回执时刷新或离开页面，可用同一浏览器回到原工作区的作品页，选择「查回原请求」或「重试原请求」。切到另一工作区仍可投稿，各自的待查记录保存在浏览器本地。原生目录选择器需要从当前交互式 Windows 会话启动 API。服务无法显示选择器时可手动输入路径。
- 「任务」支持服务端筛选、事件时间线、回执、取消、重提、远端查询和人工核验。显示的操作随任务状态和平台变化。结果待核验时需要先确认远端结果。
- 「定时规则」支持每日、每周和启停。创建时为本规则指定扫描目录。最近运行摘要报告作品发现、任务创建、跳过和失败；投稿是否成功见任务详情。
- 「设置」可查看平台数据目录、Worker 心跳及引擎诊断。

作品预览列出作品标题、合集名称（如有）、每个单元的视频、分 P 标题和目标账号。「查看完整投稿配置」可查单元覆盖值及 B 站发布设置。页面尚未按稿汇总最终标题、简介、标签、封面和发布选择。需要核对逐稿结果时，可对已登记作品运行 `upload-platform work preview <work-id>`。[Core 预览说明](core-mvp.md#准备登记与提交作品)

### MuMu 的 iframe 入口

父页面来源为 `http://127.0.0.1:8000`。将以下地址中的占位符替换为当前 MuMu 工作区保存的部署编号，以及要打开的作品或任务编号。

| 用途 | iframe 地址 |
| --- | --- |
| 上传平台按钮，默认打开概览 | `http://127.0.0.1:8765/embed/app/overview?deployment=<部署编号>` |
| 打开指定任务 | `http://127.0.0.1:8765/embed/app/tasks/<任务编号>?deployment=<部署编号>` |
| 打开指定作品 | `http://127.0.0.1:8765/embed/app/works/<作品编号>?deployment=<部署编号>` |

完整入口显示上传平台自己的导航。打开详情、返回列表、浏览器前进后退及刷新都保留部署绑定。第 9 版可继续使用隐藏导航的 `/embed/accounts`、`/embed/works`、`/embed/tasks` 及其原有详情地址，携带同一个 `deployment` 参数。独立访问仍打开 `http://127.0.0.1:8765/`。

两种嵌入入口共用消息信封 `{ protocol: "upload-platform-embed", version: 1, type, payload }`。编号均为 UUID 字符串。父页等到 `ready` 后即可发送打开页面的消息。

| 方向 | type | payload |
| --- | --- | --- |
| 面板 → MuMu | `ready` | `{}` |
| MuMu → 面板 | `open-task` | `{ task_id }`，打开指定任务 |
| MuMu → 面板 | `open-account` | `{ account_id }`，打开指定账号 |
| 面板 → MuMu | `task-updated` | `{ id, status }`，任务编号及状态 |
| 面板 → MuMu | `account-updated` | `{ id, status }`，账号编号及可用状态 |

面板接收时核对发送窗口为 `window.parent`、来源为 `http://127.0.0.1:8000`，再检查协议、版本和编号。它只向这个父页来源发送通知。接入方发往面板时指定 iframe 的确切来源（默认 `http://127.0.0.1:8765`），收通知时核对该来源及 `iframe.contentWindow`。[消息实现](../../web/src/embed/protocol.ts) · [嵌入测试中的父页示例](../../tests/e2e/test_full_embed.py) · [原协议决定](../../archive/方案/20261120-fileUploadPlatform-Dashboard与统一提交实施方案.md#12-iframe-页面与消息协议)

## 程序和网页投稿

请求字段和响应以 [OpenAPI](../../schemas/openapi.json) 为准。配置文件名为 `upload.yaml`，使用 UTF-8，大小最多 1 MiB。自动投稿按原始 YAML 字节计算 `hashlib.blake2b(path.read_bytes(), digest_size=32).hexdigest()`，连同 `manifest_path`、`asset_root` 和 `expected_version` 发送。手动投稿先调用 `POST /api/v1/submissions/preview`。有效清单没有启用目标时，公开预览立即返回 `422 no_targets`。预览成功后，提交时传入返回的 `preview_id`。预览有效期为 10 分钟，重启 API 后可重新预览。

每次预览或自动投稿都提供本机的清单绝对路径和素材根目录。清单可在素材根目录之外，清单中的素材路径一律相对于本次素材根目录，实际打开的普通文件须位于根目录内。平台按任务保存的路径执行和重试，调用方须保留原件直至任务结束。

1. 为本次投稿生成随机 UUIDv4，持久保存键和请求正文。
2. 将正文通过 JSON 发送到 `POST /api/v1/submissions`，在头部传入 `Idempotency-Key`。
3. 响应丢失时，用同一个头部请求 `GET /api/v1/submissions/result`。找到即用返回的原 Work 和 Task 编号。只读查回返回 404 时，根据当前投稿意图决定是否重放原正文。需要重放时继续用同一键。
4. 首次受理前若版本冲突，重新预览或冻结新版本后，以新键提交。历史回执无需读取 YAML。
5. 查最新进度时，以**原投稿键**调用 `GET /api/v1/submissions/status`。它返回原单每个任务的当前投稿状态、已有的 AID/BVID 和 `collection`。其中 `notice` 说明同名选择，`error` 说明失败或待核对原因。网页重开后仍可按原键查询。
6. 稿件已受理而归集失败或待核对时，在面板打开原任务，按页面提示补办。面板调用管理接口 `POST /api/v1/tasks/{task_id}/collection/retry`，为这一次补办使用**独立的操作键**。同一次操作重发沿用该键及正文，另一次显式补办才新建操作键。外部网页随后仍用原投稿键查 `status`。`result` 始终返回最初受理的作品和任务编号。[填写合集和分 P 标题](bilibili.md#指定合集和分-p-标题)

MuMu 先从 `GET /api/v1/system/health` 取得 `deployment_id`，随后在请求里携带 `X-Upload-Platform-Deployment`。同库重启沿用编号，新库生成新编号。该头可省略，传错则返回 409 `binding`，请求不会进入业务处理。已保存的投稿需要回到原部署查回。

公开投稿请求无需面板 Cookie。跨来源网页使用 `credentials: "omit"`，预检允许 `Content-Type`、`Idempotency-Key` 和 `X-Upload-Platform-Deployment`。Chrome 等浏览器从公网来源访问回环地址时还可能要求授予本机网络权限。发起网页需使用安全上下文，并按浏览器支持情况在 Fetch 指定 `targetAddressSpace: "loopback"`。浏览器拒绝访问时，请求可能尚未到达 API。[Chrome 本机网络访问说明](https://developer.chrome.com/docs/modern-web-guidance/guides/security/local-network-access)
