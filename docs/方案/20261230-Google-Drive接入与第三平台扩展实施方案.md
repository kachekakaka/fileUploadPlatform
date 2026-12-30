# Google Drive 接入与第三平台扩展实施方案

| 项目 | 内容 |
| --- | --- |
| 创建日期 | 2026-12-30 |
| 更新日期 | 2026-12-30 |
| 状态 | **待验证**（2026-12-30 第一阶段 P0 独立引擎本地实现、双轴审查与真号试传已通过；第二阶段主仓 Schema v8、Python `gdrive` 适配器、三引擎隔离、Vue 面板接入、双轴独立代码审查修复及本机全套自动化/Chrome E2E 回归已全部通过；仅余在隔离实例 A 用正式三引擎组合做一次经面板→Worker→真实云盘全链路冒烟确认及日常工作区 `v7 → v8` 换版演练） |
| 涉及仓库 | 可修改范围（已获 `/implement 2` 与第二阶段 `/implement` 授权）：独立引擎仓 `../gdrive-upload-engine`（已完成 P0 本地交付与真号试传）与本仓 `fileUploadPlatform`（已完成第二阶段全量代码、契约、测试与长期文档落地）；`../bilibili-upload-engine`、`../baidu-upload-engine` 与 MuMu 仅作只读参照或回归联调，本轮未修改 |
| 关联需求与待办 | [待办 GOOGLE-DRIVE-UPLOAD](../待办.md) · [R01–R07、R09、R10](../需求说明.md#r09-百度网盘) · [D01–D06](../设计说明.md#d01-模块与入口边界) · [业务术语](../../CONTEXT.md) |
| 关联决策（ADR） | [ADR 0001](../adr/0001-reference-local-upload-files.md) · [ADR 0002](../adr/0002-baidu-self-maintained-rust-engine.md) · [ADR 0003](../adr/0003-baidu-file-tasks-directory-operations-and-immutable-batch.md) · [ADR 0004](../adr/0004-file-based-configuration-no-env-vars.md) |
| 已确认设计 | 2026-12-30 反重力会话 `25b4f833-ad74-49e1-8fbb-8804458249ce` 第 2、3、5 轮确认独立轻量 Rust 引擎 `gdrive-upload-engine.exe` 由现有 Worker 监督、使用 `drive` 全盘权限浏览已有目录并显式配置本机代理；第 6–9 轮合入[评审建议](codex://threads/01a2c579-ff0b-7a51-94d6-c899cd4fd977)前两批改进与 6 处边界修正；第 10–11 轮用户下达 `/implement 2` 要求补入复审终审 3 个细节（文件夹免 `size` 核对、补回 `Session URI` `200/201` 直采与 `"root"` 真实 ID 映射、人工确认目录成功强制核验远端属性匹配）并启动 P0 阶段。 |
| 专项授权 | 2026-12-30 [Codex 原始讨论](codex://threads/01a2c556-f384-7002-a4e8-eb7250b750e7)第 3 轮。**仅授权在 Google 登录的 PKCE `S256` 中使用 SHA-256，严禁用于上传文件**。上述选择不授权开工、登录真实账号或操作云端文件。 |
| 下一步 | 按需在隔离实例 A（独立端口与数据目录）通过网页「账号 / 网盘上传」面板对真实 Google Drive 专用测试目录跑一次全栈冒烟确认，随后可将正式引擎 `verified_supervised_exec` 置为 `true` 并演练日常库 `v7 → v8` 升级归档。 |

---

## 1. 问题

平台当前已支持 Bilibili 视频投稿与[百度网盘文件集备份](20261123-百度网盘接入与第二平台扩展实施方案.md)，需要按待办 `GOOGLE-DRIVE-UPLOAD` 在现有 Worker 调度与监督体系中接入 **Google Drive（谷歌云端硬盘）**，作为与百度网盘并列的层次存储上传目标。

2026-12-30 对 GitHub 主流 Google Drive 仓库的实时元数据、未关 Issues 与底层上传源码核查表明，**现成高星开源 CLI 或自动生成 SDK 均存在明显断层，不能直接套壳作为受监督子进程**：

| 仓库 | Stars / 未关 Issues | 语言 / 许可证 / 最近推送 | 源码与 Issues 核实的硬伤 | 本轮结论 |
| --- | ---: | --- | --- | --- |
| `rclone/rclone` | 62,042 / 1,667 | Go / MIT / `2026-12-26` | `backend/drive/upload.go` 将续传 `Location` 仅存于内存，**进程退出后重跑无法跨进程续传已传分片**（Issue #87 长期未决）；列表延迟或中断重试易产生同名双份文件；单二进制体积大且无法接入 Core 成品代次许可与 `UNCERTAIN` 取证 | 不直接套壳；借鉴其默认禁用 HTTP/2、分块对齐与 `429` 退避经验 |
| `googleworkspace/cli` (`gws`) | 32,964 / 138 | Rust / Apache-2.0 / `2026-12-15` | `executor.rs` 仅实现 `uploadType=multipart` 单请求直传，**无 `uploadType=resumable` 大文件分片与断点续传**；Issues 存在多账号受限（#439）、凭据缓存分裂（#876）、解密失败静默删除凭据文件（#886）及工作目录路径沙箱限制（#743） | 不采用其上传与凭据管理逻辑 |
| `googleapis/google-api-python-client` / `iterative/PyDrive2` | 9,008 / 58<br>669 / 17 | Python / Apache-2.0 / `2026-12-29` | 底层强依赖旧同步库 `httplib2`（Issue #1118），历史上存在 `HTTP 308` 重定向误判、0 字节文件开 `resumable` 报 `400`、长传中途令牌过期 `401` 等问题；且与现有独立 EXE 进程监督及镜像隔离架构不一致 | 不采用 |
| `prasmussen/gdrive` / `odeke-em/drive` | 8,930 / 432<br>6,724 / 287 | Go / MIT（已归档）<br>Go / Apache-2.0（`2024-02`） | 已归档或停更近三年，依赖已封禁的共享密钥或已废弃的 OOB 复制验证码登录 | 淘汰 |
| `glotlabs/gdrive` (3.x) | 2,132 / 110 | Rust / MIT / `2024-08-03` | 已停更两年多；`src/common/delegate.rs` 同样仅在内存保存 `resumable_upload_url`，杀进程即丢进度；固定 `8085` 回调端口易冲突，且依赖私有分支的旧版 `google-drive3` 与 `hyper 0.14` | 淘汰 |
| `Byron/google-apis-rs` (`google-drive3`) | 1,139 / 37 | Rust / MIT / `2026-10-17` | 处于维护模式的机器生成封装，底层分块传输与跨进程恢复控制僵硬 | 不采用其生成上传层 |
| `mizorewww/gdirect` / `joshuarli/gdrive` | 870 / 1<br>0 / 0 | Rust / GPL-2.0 / `2026-12-28`<br>Rust / MIT / `2026-12-30` | 前者为 **GPL-2.0 传染性许可证**，不可迁入代码；后者强依赖全文件 SHA-256 摘要校验，违反本项目文件零 SHA-256 与零预扫盘约束，但其使用的 Google 官方 `files.generateIds` 预绑定对象 ID 防重思路有参考价值 | 不迁入代码；按批轻量采用官方 `files.generateIds` 接口能力 |
| `apache/opendal` | 5,596 / 123 | Rust / Apache-2.0 / `2026-12-30` | 通用存储最大公约数抽象，不暴露持久化 `Session URI`、0 字节状态探针与 Core 代次许可控制 | 抽象方向不匹配 |

此外，Google Drive 与百度网盘存在四项关键协议与运行环境差异，方案必须正面解决：

1. **同目录允许重名（基于 `fileId` 而非唯一路径）**：Google Drive 原生允许同一父目录下并存多个同名文件与同名文件夹。若每次按路径逐层反查或断网盲目重发创建请求，既会产生成倍的 `files.list` 请求触发 `429` 限流，也会在云盘静默造出同名重复文件或传错同名目录。
2. **登录须走自建桌面 OAuth 2.0 + Loopback PKCE `S256`**：Google 已封禁公共内置密钥与旧 OOB 流程，需使用部署者在 Google Cloud 创建并切换至 `In Production`（免官方商业审核、解除测试态 7 天过期）的桌面客户端凭据，通过本机随机空闲回环端口接收浏览器授权回调。
3. **本机出站代理与无环境变量约束**：国内 Windows 环境访问 Google 接口通常依赖本机代理，同时全仓须严守 [ADR 0004](../adr/0004-file-based-configuration-no-env-vars.md)（严禁读取 `HTTP_PROXY` / `HTTPS_PROXY` 等环境变量）。
4. **0 字节边界与零文件 SHA-256 约束**：Resumable 协议对 0 字节区间会报 `400`，需独立分支处理；且除登录 PKCE `S256` 外，文件登记、预览、上传与续传全程不得计算文件 SHA-256，遵循 [ADR 0001](../adr/0001-reference-local-upload-files.md) 不预先全文件扫盘。

---

## 2. 解决方案

延续 Bilibili 与百度网盘验证成熟的“**Core 唯一业务权威 + 受监督独立轻量 Rust 引擎**”架构，最小化扩展既有网盘链路：

1. **新建轻量自维护 Rust 引擎（`../gdrive-upload-engine`）**：采用与现有双引擎一致的精简依赖（`tokio` + `reqwest` + `serde`），直接对接 Google Drive 官方 REST API v3 标准端点（OAuth 令牌交换/刷新、`about.get` 身份查询、`files.list` 分页目录浏览与 `pageSize=2` 精确按名查重、`files.generateIds` 按批预领对象 ID、`files.create` 目录/0 字节文件创建、`uploadType=resumable` 分块上传与会话探针）。引擎禁用系统环境变量代理，从显式配置文件加载可选 `proxy_url` 与私有 OAuth 客户端凭据。
2. **面板浏览器授权（PKCE `S256`）、后台静默刷新与故障分类隔离**：在账号页选择 Google Drive 并发起绑定时，引擎监听 `127.0.0.1:0` 随机空闲端口，经面板展示/打开 Google 官方授权页（Scope 为 `https://www.googleapis.com/auth/drive`），回调换取长期 `refresh_token` 并核验稳定用户标识 `user.permissionId`。日常执行与跨小时大文件上传由引擎凭 `refresh_token` 自动静默续期短期 `access_token`；严格区分本地客户端配置/代理故障与用户刷新令牌吊销（仅 `invalid_grant` 等明确授权失效才阻塞账号提示同号重登）。
3. **复用 `file_set` / `DirectoryOperation` / `Batch` 并全链路闭环父目录 ID**：前端直接复用现有「网盘上传」（`/upload`）栏目，按所选网盘账号联动百度网盘或 Google Drive 的目录树浏览、私有草稿预览与批次提交。父 `DirectoryOperation`（含正常执行与人工确认成功）将 Google `folder_id` 写入既有 `directory_operations.remote_fs_id` 列，普通提交复用已有终态目录、显式重提与下游子项执行均严格核验并直传该 `parent_folder_id`（缺失即阻断，绝不回退根目录），消除逐层路径解析开销与同名目录串台风险。
4. **预绑定对象 ID + 持久化 `Session URI` 跨进程断点续传与保守恢复**：引擎按账号批量预领官方对象 ID（`files.generateIds`，先扣减池并刷盘再绑定至操作记录；手写多层基准目录按路径分段各绑专属 ID），配合 Resumable `Location`（`Session URI`）首块前原子落盘；尾块发送前停止传输并断开连接即可安全记为取消；崩溃重启后结合打开句柄的 `size + mtime` 核对原件未变，仅在取得 `200` 匹配对象时确证成功、取得 `308` 未完成证明（或未进成品阶段）时安全续传，而已进成品阶段后查得 `404`（无法排除已被外部删除或权限变更）或 `409` 属性不符时一律保守保留 `UNCERTAIN`。
5. **Schema `v7 → v8` 平滑升级与三引擎独立隔离**：数据库升至 v8（仅扩展平台检查约束纳入 `gdrive`，不增设新表），支持从 v7（及既有受支持旧版）一步一致备份升级与安全回退；`EngineIsolation` 与便携启动器扩展为三引擎独立隔离，Google Drive 未配置、代理不通或引擎临时被占时，不影响 Bilibili 与百度网盘正常运行。

---

## 3. 用户场景

1. **配置代理与浏览器登录绑定**：作为平台用户，我在仓外私有配置文件中填好自建 Google 桌面 OAuth 客户端凭据与本机 `proxy_url` 后，在面板「账号」页点击绑定 Google Drive 账号，点击打开浏览器完成一次 Google 授权（首次点「高级 → 继续前往」），面板自动接收本机回环回调、核验并展示账号名称与稳定 `permissionId`，全程无需手动复制粘贴验证码或 Token。
2. **重登防串号与在途保护**：作为平台用户，当我的 Google 授权被手动撤销需重新登录时，系统先暂停该账号领取新任务、等待在途文件与目录操作安全退出后再更新凭据，且强制校验新登账号的 `permissionId` 与原绑定一致，不一致时拒绝覆盖并报错（`UID_MISMATCH`）。
3. **跨小时大文件上传自动刷新短期令牌**：作为平台用户，我上传数十 GB 录播文件耗时超过 1 小时（`access_token` 默认有效期）时，引擎在后台凭 `refresh_token` 自动静默刷新短期访问令牌并继续传输分块，不会在半途因 `401` 失败重来。
4. **直接浏览并选择云盘既有老文件夹**：作为平台用户，我在「网盘上传」页切换到已启用的 Google Drive 账号，点击浏览远端目录，可以直接展开和选中我以前在 Google 云盘网页端建好的任意文件夹（如 `/录播备份/2026`），并保存账号默认与最近使用目录。
5. **原样上传文件树、空文件夹与 0 字节文件**：作为平台用户，我在面板选择本机单个或多个文件及多层文件夹（默认保留顶层目录名，不复制原件、不向原目录写入 `upload.yaml`、拒绝符号链接/Junction），预览文件树与字节汇总后提交；系统冻结为不可变 `Batch`，原样在 Google Drive 创建空目录与 0 字节空文件，大文件按分块流式上传且不对文件计算 SHA-256 或预先扫盘。
6. **同名文件冲突拒绝与同名目录防歧义**：作为平台用户，当目标父目录下已存在未在回收站的同名文件时，该文件任务明确按 `fail` 判定冲突（`REMOTE_FILE_EXISTS`），绝不覆盖旧文件或静默造出第二个同名文件；当目标位置已是单个同名文件夹时安全复用并标注 `already_exists_dir`；若我在 YAML 手填路径而云盘同一父目录下原本存在 2 个及以上同名文件夹导致无法唯一确定目标时，目录操作明确报 `AMBIGUOUS_REMOTE_DIRECTORY` 并阻塞子项，绝不盲猜传错目录。
7. **纯分片期安全取消**：作为平台用户，我在 Google Drive 大文件传输分片期间点击取消单文件或取消批次，引擎在进入最后一块成品提交前安全停止后续分块传输、关闭连接并记为 `CANCELLED`（未完结的临时上传会话不会在云盘产生可见文件），且取消单文件不连带取消同批其他文件依赖的父目录。
8. **崩溃/断电后的跨进程断点续传、预绑定 ID 防重与保守 `UNCERTAIN` 闭环**：作为平台用户，若上传中途进程被强杀、断网或电脑断电，Worker 恢复后确认旧进程树退出：在未进入成品阶段或 `Session URI` 0 字节探针明确返回 `308` 未完成时，核对当前打开文件句柄的 `size + mtime` 未变后直接从断点续传（若原件已被替换为另一同大小文件则拒绝拼装并报错）；若创建请求或尾块发出瞬间断电，引擎按预绑定的 Google `fileId` 查询返回 `200` 且属性吻合时自动恢复为 `SUCCEEDED`，若无 `308` 证明且查得 `404`（无法排除曾落成后被外部删除或无权读取）或 `409` 核验不符时严格保留 `UNCERTAIN` 绝不盲目重传；对进入 `UNCERTAIN` 的目录操作，人工确认成功时必须填入核实后的远端文件夹 ID，保证后续子文件准确传入该目录而绝不误传根目录。
9. **同一作品多平台共享原件与三引擎故障隔离**：作为平台用户，我可以在同一 `upload.yaml` 作品中并存 Bilibili 视频单元、百度网盘 `file_set` 单元与 Google Drive `file_set` 单元共享本地原件；当本机代理未开或 Google Drive 引擎 EXE 临时不可用时，Bilibili 投稿与百度网盘上传依然正常启动和执行。
10. **开发 A / 日常 B 隔离与 Schema v8 一步升级回退**：作为日常运维用户，开发与故障演练在独立隔离实例 A 进行；正式交付实例 B 从当前 Schema v7（及既有受支持源库）经一致备份一步升级至 v8，完整保留原有 B 站与百度账号、作品、批次、回执、事件、部署绑定及回退能力。

---

## 4. 实施决策

### 4.1 独立引擎选型、配置与显式代理边界

- **独立引擎仓库 `../gdrive-upload-engine`**：
  - 采用 Apache-2.0 许可证与 Rust 2021 Workspace（拆分为核心协议库 `gdrive-core` 与受监督 CLI 宿主 `gdrive-upload-engine`），依赖与现有 `../baidu-upload-engine`、`../bilibili-upload-engine` 对齐（`tokio`、`reqwest`、`serde`、`serde_json`、`clap`、`url`、`sha2`、`base64`、`rand`），不引入 `google-drive3` 生成库。
  - **严格的 SHA-256 代码边界**：`sha2::Sha256` 仅封装在 `auth::pkce_s256_challenge(verifier: &str)` 单一函数内，仅供 OAuth 登录生成 `code_challenge` 调用；上传、查重、断点记录与回执模块物理隔离不导入 `sha2`，并在引擎单测与静态审查中核验。
  - **显式代理与 HTTP 传输策略（遵循 [ADR 0004](../adr/0004-file-based-configuration-no-env-vars.md)）**：
    - `reqwest::Client::builder()` 统一调用 `.no_proxy()` **显式关闭一切系统环境变量（`HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`）自动探测**；仅当引擎配置显式提供非空 `proxy_url`（支持 `http://`、`https://`、`socks5://` 本机或指定代理地址）时，按该配置挂载 `reqwest::Proxy::all(&proxy_url)`（本机回环回调监听 `127.0.0.1` 不走外部代理）。
    - 借鉴 `rclone` Drive 后端稳定性实践，分块上传客户端默认使用 HTTP/1.1（`http1_only()`），连接与单块读写设明确超时，对网络抖动、`429 Too Many Requests`、`500/502/503/504` 按指数退避重试当前分块或先发状态探针核实偏移后再续传。
- **配置结构扩展**：
  - 主仓 [config.py](../../src/upload_platform/config.py) 的 `Config` 与 `_CONFIG_FILE_KEYS` 新增可选 `gdrive_config`（加载 `src/upload_platform/adapters/gdrive/config.py` 中的 `GDriveEngineConfig`），`state_root` 与 Core `data_dir`、Bilibili `state_root`、百度 `state_root` 两两严格路径分离。
  - `GDriveEngineConfig` 字段：`executable`、`build_id`、`state_root`、`capabilities_file`、`oauth_client_file`（指向仓外私有 JSON，含 `client_id` 与桌面端 `client_secret`，文件大小上限 64 KiB，拒绝相对路径/UNC/ADS）、可选 `proxy_url`（默认 `None`，校验合法 URL Scheme 与 Host，禁止内嵌凭据明文回显到错误详情或日志），以及测试专用 `allow_test_engine` / `test_arguments`。
  - 仓内新增模块 `src/upload_platform/adapters/gdrive/`（`config.py`、`protocol.py`、`runtime.py`），在 [registry.py](../../src/upload_platform/adapters/registry.py) 注册 `gdrive` 的 `PlatformSpec`（`allowed_modes={"file_set"}`，`min_concurrency=1`，`max_concurrency=1`，`supports_directories=True`）。

### 4.2 OAuth 2.0 + Loopback PKCE `S256` 登录与静默续期

- **不新建第二套账号维护状态机**，直接扩展 [login_sessions.py](../../src/upload_platform/application/login_sessions.py)、[accounts.py](../../src/upload_platform/application/accounts.py) 与前端 [LoginPanel.vue](../../web/src/platforms/LoginPanel.vue)：
  - `LoginRequest`、`MaintenanceRequest`、`LoginView`、`GuiLoginCapability` 的平台枚举纳入 `"gdrive"`。
  - **引擎 `supervised-login` 交互流程**：
    1. 校验 `oauth_client_file` 可读且格式有效（缺失或无效时立即返回明确错误码 `OAUTH_CLIENT_NOT_CONFIGURED`，不空等超时）；
    2. 绑定 `127.0.0.1:0` 取得操作系统分配的随机空闲端口 `port`，生成高熵随机 `state` 与 RFC 7636 PKCE `code_verifier`（43–128 字符 URL 安全随机串）及 `code_challenge = BASE64URL_NO_PAD(SHA256(code_verifier))`；
    3. 构造授权 URL（端点 `https://accounts.google.com/o/oauth2/v2/auth`，`scope=https://www.googleapis.com/auth/drive`，`access_type=offline`，`prompt=consent` 确保首次及重登均可靠签发 `refresh_token`，`redirect_uri=http://127.0.0.1:<port>/oauth2/callback`，`code_challenge_method=S256`），向 Core stdout 输出 `login_oauth_ready` 事件（含 `challenge_id`、`auth_url`、`deadline_at`）；
    4. Core 严格校验 `auth_url` 必须为 `https://accounts.google.com/` 下的合法 URL（防止恶意引擎注入 `javascript:` 或钓鱼域名），存入内存会话视图 `Challenge`（新增判别字段 `kind: "qr" | "oauth_url"`：B 站与百度保持 `kind="qr"` + `image_path` 零破坏兼容；Google Drive 返回 `kind="oauth_url"` + `auth_url`）；
    5. 前端 [LoginPanel.vue](../../web/src/platforms/LoginPanel.vue) 在 `challenge.kind === "oauth_url"` 时渲染「在浏览器中打开 Google 授权页」按钮（`window.open(auth_url, "_blank", "noopener,noreferrer")`）与「复制授权链接」兜底按钮，兼容独立浏览器与 MuMu iframe 嵌入；
    6. 用户在系统浏览器授权跳回本机回环地址后，引擎校验 `state` 一致（拒绝跨站伪造回调），关闭监听端口，输出 `verifying_identity` 阶段事件，通过显式 `proxy_url`（若配置）调用 `https://oauth2.googleapis.com/token` 交换令牌，并调用 `GET https://www.googleapis.com/drive/v3/about?fields=user(permissionId,displayName,emailAddress)` 取得稳定 `user.permissionId` 与展示名称（如 `displayName (emailAddress)`）；
    7. 若为既有账号重新登录（传入了 `expected_uid`），引擎强制核对 `permissionId == expected_uid`：不符时绝不改写原凭据，立即返回 `UID_MISMATCH`；核对通过后在 `state_root/credentials/` 下写入新版本凭据文件（含 `refresh_token`、短期 `access_token`、`expires_at` 及绑定 `permissionId`），仅向 Core 返回脱敏的 `credential_reference`、`verified_uid`（`permissionId`）与 `display_name`。
- **短期令牌静默续期、配置故障隔离与明确失效处理**：
  - `access_token` 约 3600 秒有效属常规现象，**不走 Core 数据库级维护任务轮询**：引擎每次受监督操作启动时若距离过期不足 300 秒，或在长时分块传输中途距过期不足 300 秒 / 收到单次 `401`，直接在引擎内部持同凭据版本本地文件锁调用 `oauth2.googleapis.com/token` 刷新短期 `access_token` 并原子更新缓存文件，分块传输无缝继续。
  - **严格区分部署配置/网络错误与用户授权失效**：
    - 本地 `oauth_client_file` 缺失、JSON 损坏或 Google 返回客户端身份错误（如 `invalid_client` / `unauthorized_client`）统一映射为 `OAUTH_CLIENT_INVALID`（配置故障）；本机 `proxy_url` 不可达、连接超时或 Google `429 / 5xx` 映射为网络可重试错误——这两类局部故障**严禁触发 `schedule_renewal` 将已绑定的正常账号标为 `credential_invalid`**，避免配错代理或客户端文件后误废正常账号并反复催促用户重登。
    - 仅当 Google 令牌端点明确返回用户刷新令牌已吊销或过期失效（如 HTTP 400 `invalid_grant`）时，引擎才返回 `CREDENTIAL_INVALID`；Core 扩展 [accounts.py](../../src/upload_platform/application/accounts.py) 的 `schedule_renewal`（将原本仅针对 `platform == "baidu"` 的分支扩展覆盖 `"gdrive"`），清除同版本 `credential_unverified` 并写入 `credential_invalid` 暂停该账号新领取，不创建无交互后台 `renew` 操作，等待用户在面板以同一 `permissionId` 重新完成浏览器授权。

### 4.3 目录 ID 直传、查重与防同名双份（零新增表、消除逐层 N+1 查询）

对照软件设计“能直接算就不绕路查”与“上游已拿到的数据直接传给下游”原则，在不修改 `directory_operations` 与 `tasks` 表结构的前提下，直接利用既有 `directory_operations.remote_fs_id` 与父子外键链：

1. **目录浏览接口兼容扩展与分页**：
   - `GET /api/v1/accounts/{account_id}/remote-directories`（[app.py](../../src/upload_platform/api/app.py)）按 `account["platform"]` 分发至 `baidu` 或 `gdrive` 适配器，支持可选 `parent_id: str | None = None` 与分页游标 `page_token: str | None = None`（百度继续按 `dir` + `page` 浏览）。
   - 对 Google Drive：`parent_id` 缺省或 `"/"` 时查 `"root"`（查询条件 `'<parent_id>' in parents and mimeType = 'application/vnd.google-apps.folder' and 'me' in owners and trashed = false`，显式请求 `fields="nextPageToken,files(id,name,mimeType,ownedByMe,driveId,capabilities(canAddChildren))"`，按 `pageSize` 有界拉取并透传 `next_page_token`），仅展示账号本人个人云盘目录、不全量拉取超长目录；每个条目返回展示路径 `path`、目录名 `name`、`fs_id`（`folder_id`）及可写状态。
2. **目标配置与清单展开**：
   - `file_set` 目标 `target.options` 沿用规范化展示路径 `remote_directory`（如 `"/"` 或 `"/录播备份/2026"`，保证批次详情、任务列表与去重台账的人类可读路径展示和百度完全一致），对 `gdrive` 额外允许可选 `remote_directory_id: str | None`（当用户在面板目录树点选了某个已有目标文件夹时填入其精确 `folder_id`，选根目录 `"/"` 时为 `"root"`；账号偏好 `preferences` 同步允许记录默认目录对应的可选 `default_remote_directory_id`）。
   - [manifest.py](../../src/upload_platform/application/manifest.py) 展开规则保持不变：`remote_directory != "/"` 时生成顶层基准目录操作 `RESERVED_DIRECTORY_LOGICAL_ID`，本地子目录按层级生成挂有 `parent_operation_id` 的子 `DirectoryOperation`，每个文件 `Task` 挂有 `parent_directory_operation_id`（直接传往根目录 `"/"` 的顶层文件其 `parent_directory_operation_id` 为 `None`，对应远端 `parent_folder_id = "root"`）。
3. **执行期 `parent_folder_id` 直传、精确按名查重（含分页续翻与归属核验）与目录恢复闭环**：
   - **顶层基准目录操作（`RESERVED_DIRECTORY_LOGICAL_ID`）**：
     - 若 `target.options` 带 `remote_directory_id`：引擎直接调用 `files.get(fileId=remote_directory_id, fields="id,name,mimeType,trashed,ownedByMe,driveId,capabilities(canAddChildren)")` 单次核验：必须存在、未入回收站、确为文件夹、确属本人个人云盘拥有（`driveId` 为空且 `ownedByMe == true`，排除企业共享盘及他人“与我共享”文件夹，不符报 `REMOTE_DIR_NOT_OWNED`）且 `canAddChildren == true`（无写入权限报 `REMOTE_DIR_NOT_WRITABLE`，不存在或已删报 `REMOTE_BASE_DIR_NOT_FOUND`，均为 `permanent`）；核验通过即以 `result_source = "already_exists_dir"`、`remote_fs_id = folder_id` 完成。
     - 若未带 `remote_directory_id`（如手写 `upload.yaml` 填了多层路径 `remote_directory: "/录播备份/2026/12月"`）：一个顶层基准目录操作可能跨越多个待新建层级。引擎在 `state_root/operations/<operation_id>.json` 中维护有序路径分段记录 `segments: [{index, name, parent_folder_id, preallocated_file_id, mkdir_intent, resolved_folder_id, result_source}]`，从 `"root"` 逐段推进：某段查重命中唯一本人可写文件夹时直接固化该段 `resolved_folder_id`（不消耗预生成 ID）；查重为 `0` 个确需新建时，才为该段分配并原子固化唯一的 `preallocated_file_id`（同一分段 `index` 跨重启绝不分配第 2 个 ID），落盘该段 `mkdir_intent` 后创建并固化 `resolved_folder_id` 再进入下一段；任一段发现 `>= 2` 个同名目录或同名普通文件立即报 `AMBIGUOUS_REMOTE_DIRECTORY` / `PATH_IS_FILE`（`permanent`）。若在第 `k` 段创建期间断电，恢复时前 `k-1` 段直接复用已固化的 `resolved_folder_id`，仅对第 `k` 段按第 4.4 节成品恢复规则核验（核验 `200` 匹配则补齐第 `k` 段继续推进后续分段；无法排除已创建时整项保守转 `UNCERTAIN`）。全部层级完成后将末层 `resolved_folder_id` 写入 `directory_operations.remote_fs_id`。
   - **后续每一层子 `DirectoryOperation` 与每一个文件 `Task`**：
     - Worker 在准备执行读取数据库的同一只读查询中，直接读取其 `parent_operation_id` / `parent_directory_operation_id` 对应父行已持久化的 `remote_fs_id` 作为 `parent_folder_id` 传入引擎；**仅当无父目录操作（目标即为根目录 `"/"`）时才使用 `"root"`，若存在父操作但父行 `remote_fs_id` 为空，立即以 `PARENT_FOLDER_ID_MISSING` 阻断报错，严禁静默回退至根目录 `"root"`**。
     - **按名查重（`pageSize=2` + `nextPageToken` 按需续翻，不设跨任务目录列表缓存）**：同层查重查询携带精确过滤 `'<parent_folder_id>' in parents and name = '<转义名称>' and trashed = false`，设置 `pageSize=2` 并完整请求 `fields="nextPageToken,files(id,name,mimeType,ownedByMe,driveId,capabilities(canAddChildren))"`。鉴于 Google `files.list` 允许单页实际返回条数少于 `pageSize` 且附带 `nextPageToken`，引擎按停止阈值循环收集：文件查重一旦累计命中 `>= 1` 条即刻停止报 `REMOTE_FILE_EXISTS`；目录查重一旦命中普通文件或累计命中 `>= 2` 个文件夹即刻停止报 `PATH_IS_FILE` / `AMBIGUOUS_REMOTE_DIRECTORY`；仅当累计条数未达上述停止阈值且 `nextPageToken` 非空时才继续请求下一页，直至 `nextPageToken` 为空（绝大多数无同名场景第一页 `nextPageToken` 为空，仍仅 1 次几百字节请求，同时杜绝服务端单页少返漏查）。对照软件设计“少加新机制、少存副本、控制内存占用”原则，**明确不引入跨子进程父目录列表缓存**。
     - 子目录操作：查重完结为 `0` 个则携带本操作唯一预绑定 ID 创建并返回 `created` + `folder_id`；恰为 `1` 个文件夹时核验 `driveId` 为空、`ownedByMe == true` 且 `canAddChildren == true`（不满足分别报 `REMOTE_DIR_NOT_OWNED` / `REMOTE_DIR_NOT_WRITABLE`），通过则复用返回 `already_exists_dir` + 该 `folder_id`。
     - 文件任务：查重命中 `>= 1` 项（无论文件或目录），按 `conflict_policy = "fail"` 立即报 `REMOTE_FILE_EXISTS`（`permanent`）。
   - **普通提交复用、显式重提父目录 ID 核对与目录人工处置补齐 `remote_fs_id`**：
     - 同步扩展 [service.py](../../src/upload_platform/application/service.py) 中**新批次普通提交复用既有终态目录操作**（约第 1051 行 `referenced_terminal` 分支）与**显式重提父目录匹配 `_matching_parent`**（约第 860 行）：对 `gdrive` 除校验 `remote_path` 与 `expected_uid` 外，均须核对目标 `remote_directory_id`（若指定）与既有记录一致，且复用的 `SUCCEEDED` 目录操作具备非空 `remote_fs_id`（缺失或漂移时拒绝静默复用并提示重新预览/重提），防止同名目录串台。
     - 扩展 [contracts.py](../../src/upload_platform/application/contracts.py) 的 `DirectoryResolutionRequest` 与 [service.py](../../src/upload_platform/application/service.py) 的 `resolve_directory_operation`：新增可选字段 `remote_fs_id: str | None = None`。当人工将 `gdrive` 的 `UNCERTAIN` 目录操作确认为 `conclusion = "succeeded"` 时，不能仅校验 ID 字符格式（防止误粘贴其他无关文件夹 ID 导致后续子文件传错位置）：优先复用该操作已预绑定的 `preallocated_file_id` 及已落库的受监督远端查询 `last_observation`；无论复用或人工补填 `remote_fs_id`（合法字符格式 `^[A-Za-z0-9_-]{3,256}$`），均须具有匹配的远端查询证据（或当场经受监督 `supervised-stat` 核实该 ID 存在、未入回收站、`ownedByMe == true`、`driveId` 为空、`canAddChildren == true`、确为文件夹 `application/vnd.google-apps.folder`，且其 `parents` 与 `name` 同当前目录操作目标完全吻合）后，才允许原子写入 `directory_operations.remote_fs_id` 并转 `SUCCEEDED`（百度保持可选兼容）。

### 4.4 文件流式分块、0 字节分支、取消与跨进程断点恢复

复用百度已验证的两阶段“持久 `engine_operations` 受理 → Core 授予当前代次许可 → 成品意图落盘 → 退出取证”协议骨架（提炼 `adapters/baidu/` 与 `adapters/gdrive/` 可共用的受监督循环与有界 JSON 读取辅助，避免复制粘贴两套 900 行监督循环）：

- **零预扫盘、流式有界内存与同会话 `size + mtime` 断点保护**：
  - 严格遵守 [ADR 0001](../adr/0001-reference-local-upload-files.md) 与内存约束：登记、预览、提交与首次上传均不进行提交前后文件变化比对，上传前仅打开本地原件句柄校验最终路径未越界、非重解析点，并从同一次句柄 `metadata()` 系统调用零额外开销地取得 `file_size` 与最后修改时间 `mtime_ns`，**绝不预读整文件计算任何哈希**。
  - 分块大小取 `256 KiB` 整数倍（默认 `8 MiB`），引擎循环每次仅在单个复用缓冲区内读取当前 `8 MiB` 块流式发送，常驻内存恒定在数 MiB 级别。
- **按批轻量池化 `files.generateIds` 预绑定远端对象 ID（防断电重复发号顺序 + 服务端 `409` 防双份）**：
  - 为防止同一创建请求在断网重试时造出双份同名对象，并支持断电重启后按确定 ID 查证已落成成品，同时避免逐文件同步申请 ID 增加网络往返（对照软件设计第 2、4 条）：
    1. 引擎在私有 `state_root/id_pools/<uid>.json` 下按账号维护轻量单文件 ID 池：仅当池为空且本次操作确需在远端新建目录或文件时，调用 `GET https://www.googleapis.com/drive/v3/files/generateIds?count=50&space=drive` 批量补池（`count=50` 为初始候选批量值，实际文件锁与落盘延迟开销在 P0 与压测阶段实测核定，不预先写死性能定论；不新增 Core 数据库表）；
    2. **防断电重复发号的严格落盘顺序**：持同账号短文件锁从池中取出 1 个 ID 时，**必须先将扣减后的 `id_pools/<uid>.json` 写入同目录临时文件、`fsync` 并原子重命名落稳，随后再将该 `preallocated_file_id` 写入 `state_root/operations/<operation_id>.json`（多层手写基准目录则写入对应层级 `segments[k].preallocated_file_id`）并 `fsync`**。极端断电瞬间至多损耗 1 个未绑定的空闲预生成 ID，绝不会将同一个 ID 重复发放给两个不同操作或层级；一旦绑定固化，同一目标对象跨进程恢复始终复用原 `preallocated_file_id`；
    3. 目录创建、0 字节文件创建与非空文件 Resumable 初始化的请求 JSON Body 均显式传入 `"id": "<preallocated_file_id>"`，且所有创建/上传请求 URL 均显式声明 `?fields=id,name,size,parents,md5Checksum,mimeType,ownedByMe,trashed` 确保一次返回完整回执字段（若同一 ID 被重复提交创建，Google 服务端返回 `409 Conflict` 阻止产生第二份同名对象）。
- **0 字节文件专门路径**：
  - 当 `file_size == 0` 时，同层查重通过并固化 `preallocated_file_id` 后直接落盘 `create_intent` 并向 Core 报告，调用单请求创建空文件（`POST /drive/v3/files?fields=id,name,size,parents,md5Checksum,mimeType,ownedByMe,trashed` 附 `id`、`name`、`mimeType` 与 `parents=[parent_folder_id]`，不携带无效 `Content-Range`），核验返回 `id == preallocated_file_id` 且 `int(size) == 0` 后产出成功回执（`source = "zero_byte_create"`）。
- **非空文件 Resumable 上传与跨进程恢复状态机**：
  1. **会话建立与立即落盘**：同层查重通过并固化 `preallocated_file_id` 后，调用 `POST https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&fields=id,name,size,parents,md5Checksum,mimeType,ownedByMe,trashed`（Header 带 `X-Upload-Content-Length: <file_size>`，Body 带 `id: preallocated_file_id`、`name` 与 `parents: [parent_folder_id]`）。Google 此时仅分配临时会话（7 天有效，未传完最后一块前云盘不生成可见正式文件）。引擎收到响应头 `Location`（`session_uri`）后，**在发送任何文件字节前**将其连同 `operation_id`、`expected_uid`、`parent_folder_id`、`preallocated_file_id`、`remote_path`、`file_size`、`mtime_ns`、`confirmed_offset = 0` 原子刷盘至 `state_root/checkpoints/<operation_id>.json`（注意：`session_uri` 含上传凭据语义，视为敏感字段，仅留引擎私有 `state_root`，绝不回传前端或打入明文日志！）。
  2. **非尾块传输与安全取消**：对偏移 `< file_size` 且不含文件末尾字节的分块，发送 `PUT <session_uri>`（`Content-Range: bytes <start>-<end>/<file_size>`），期望 `308 Resume Incomplete` 并按响应 `Range` 推进 `confirmed_offset`、上报 `uploading_chunks` 进度（Core 侧复用 [leases.py](../../src/upload_platform/execution/leases.py) 的 `_compact_observed_events` 与 5% / 10 秒里程碑节流）。在此阶段收到 Core `cancel` 指令时，**立即停止下一块读取并关闭当前传输连接，即可依据“尚未进入尾块 `create_intent`、远端不可能落成正式文件”安全标记本地 checkpoint 为 `cancelled` 并返回 `outcome = "cancelled"`**（注：Google Drive API v3 官方上传文档未提供与 Google Cloud Storage 相同的 `DELETE <session_uri>` 返回 `499` 取消保证；主动发送 `DELETE <session_uri>` 仅留待 P0 实测评估作为尽力清理临时会话的可选动作，其响应绝不作为判定取消成功的前提）。
  3. **尾块成品提交（`create_intent`）**：当即将发送包含最后一个字节（`end == file_size - 1`）的尾块（单块可传完的 `<= 8 MiB` 小文件则首块即尾块）时，**发送前必须先在引擎本地持久落盘 `finalize_intent = true` 并向 Core 输出 `create_intent` 关键阶段事件**（此后锁定成品窗口，不再响应中途取消）。收到 `200 OK` 或 `201 Created` 后校验返回 JSON 的 `id == preallocated_file_id` 且 `int(size) == file_size`，落盘成功回执（`remote_fs_id = file.id`，`md5 = file.get("md5Checksum")`，`source = "resumable_commit"`）并完成。
  4. **崩溃接管与保守恢复判定（严禁将 `404` 误判为未上传或将 `409` 直接当成功）**：
     - 进程异常退出后，Core 确认进程树退出（`exit_confirmed`，复用 `JobObserver` 句柄观察），调用引擎本地只读 `inspect-operation` 读取持久化状态：
       - **本地已有有效成功回执** → 直接恢复为 `SUCCEEDED`；
       - **尚未进入成品意图阶段**（文件未落盘 `finalize_intent` / `create_intent`，单层目录或当前分段未落盘 `mkdir_intent`）→ 从未发出能落成正式对象的请求：若已请求取消则记 `CANCELLED`，否则安全转 `RETRY_WAIT`；下一 `Attempt` 尝试复用旧 `session_uri` 时，先核验重新打开的原文件句柄仍可读且 `file_size`、`mtime_ns` 与 checkpoint 一致（任一变化即放弃旧会话并以 `SOURCE_FILE_CHANGED` 永久失败收尾，防止同大小替换原件拼出损坏文件），再发 `PUT <session_uri>`（`Content-Length: 0`, `Content-Range: bytes */<file_size>`）：
         - 返回 `308` + `Range: bytes=0-<last>` → `seek` 至 `last + 1` 续传剩余分片（无 `Range` 头从 `0` 续传）；
         - 返回 `200 / 201` 及属性完整匹配的文件对象 → 直接采信并产出成功回执（无需额外再发 `files.get`）；
         - 返回 `404 / 410`（会话已过期，且因从未进入尾块 `finalize_intent` 确认未落成文件）→ 丢弃过期 `session_uri`，沿用原 `preallocated_file_id` 重新执行同层查重后开启新会话；
       - **已进入成品意图阶段**（尾块 `create_intent`、0 字节 `create_intent` 或目录当前层 `mkdir_intent` 已落盘但缺回执），或执行期间收到 **`409 Conflict`**：Google Drive 官方定义 `files.get` 返回 `404` 既可能是“对象不存在”，也可能是“对象曾创建但已被外部彻底删除或权限变更”，因此**绝不能凭 `404` 倒推上次未上传成功**，也绝不能凭 `409` 未经核验直接认定成功。引擎先确定期望父目录的真实 ID（**根目录别名映射**：当目标父目录为别名 `"root"` 时，Google 返回的 `file.parents` 实际存放该账号根目录的真实长 ID 而非字面量 `"root"`，引擎须在登录/账号核验或首次涉及 `"root"` 时通过 `files.get(fileId="root", fields="id")` 解析并缓存该账号真实 `root_folder_id` 用于 `parents` 比对，并在 P0 实测核验）；对象属性匹配标准区分类型：**普通文件与 0 字节文件须核对 `int(size) == file_size`，而文件夹（`application/vnd.google-apps.folder`）在 Google Drive API 中不返回 `size` 字段，必须跳过 `size` 核对**（仅核对未入回收站、`ownedByMe == true`、`driveId` 为空、父目录真实 ID、`name` 与 `mimeType`）。受监督只读核验子命令 `probe-operation` 按下表严格判定（符合 [R06](../需求说明.md#r06-执行监督与恢复)）：
         - 持有 `session_uri` 时，0 字节探针（`Content-Range: bytes */<file_size>`）直接返回 **`200 / 201`** 且返回文件对象满足上述属性匹配（`id == preallocated_file_id`） → **直接确认成功**，复用该响应补齐回执收尾 `SUCCEEDED`（省去额外 `files.get` 请求）；
         - `files.get(fileId=preallocated_file_id)` 返回 **`200`** 且满足上述按类型的属性匹配标准 → **确认成功**（文件/单层目录或末层目录补齐回执收尾 `SUCCEEDED`；多层目录中间分段固化该段 `resolved_folder_id` 后可安全继续后续未建分段）；
         - 持有 `session_uri` 且 `0` 字节探针（`Content-Range: bytes */<file_size>`）明确返回 **`308 Resume Incomplete`** → 上传服务端正面证明尾块未完成提交、尚未落成正式文件，未请求取消且原文件 `size + mtime_ns` 未变时可安全转 **`RETRY_WAIT`** 从断点补传尾块；
         - 创建或重试收到 **`409 Conflict`**（预绑定 ID 已存在） → 立即按原 `preallocated_file_id` 调用 `files.get` 核验：仅 `200` 且满足上述按类型的属性匹配才确认成功，属性不符或返回 `404`/错误一律保留 **`UNCERTAIN`**；
         - `files.get(fileId=preallocated_file_id)` 返回 **`404`** 且无上述 `308` 未完成证明（含目录/0 字节操作，或 `session_uri` 亦返回 `404/410`/不可达） → 无法排除远端曾落成，**严格保留 `UNCERTAIN`** 并释放并发名额，禁止自动重传；
         - 网络超时、代理断开、`5xx` 或响应异常 → **保留 `UNCERTAIN`**。
- **事后远端查询（`supervised-stat`）**：
  - 对已有回执（`remote_fs_id`）或已在 `engine_operations` / 引擎记录中绑定 `preallocated_file_id` 的任务与目录，直接按精确 `files.get(fileId=..., fields="id,name,mimeType,size,md5Checksum,ownedByMe,trashed,parents")` 查回（区分正常存在、已移入回收站或 `404` 不可见/无读取权限），仅追加 `last_observation`，绝不倒改历史 `Receipt`。

### 4.5 数据库 Schema v7 → v8、三引擎隔离与面板共用

- **数据库升级（v7 → v8）**：
  - [database.py](../../src/upload_platform/infrastructure/database.py) 将 `SCHEMA_VERSION` 升为 `8`，不新增表、不改动现有 17 个热点索引，仅调整 3 张表的平台约束：
    - `accounts`：`platform IN ('fake','bilibili','baidu','gdrive')`，并新增 `platform != 'gdrive' OR (concurrency_limit = 1 AND remote_user_id IS NOT NULL AND remote_user_id != '' AND length(remote_user_id) <= 128 AND credential_reference IS NOT NULL)`（不限制 `permissionId` 必须无前导零纯数字，避免特殊账号格式不兼容）；
    - `account_maintenance`：`platform IN ('bilibili','baidu','gdrive')`；
    - `engine_operations`：`platform IN ('baidu','bilibili','fake','gdrive')`。
  - [migration.py](../../src/upload_platform/infrastructure/migration.py) 冻结 `_build_v7_metadata()`（并新增 `tests/fixtures/schema-v7.sql` 夹具），在一致备份与 `migration-state.json` 保护下重建上述受约束表并恢复索引，支持 `v7 → v8`（以及保留既有 `v5/v6 → v8` 升级路径）一步升级、外键与完整性校验及 fail-closed 安全回退。
- **三引擎共享内存隔离与便携包**：
  - [engine_isolation.py](../../src/upload_platform/infrastructure/engine_isolation.py) 的 `_NAMES` 扩展为 `{"bilibili": "B 站", "baidu": "百度网盘", "gdrive": "Google Drive"}`；[registry.py](../../src/upload_platform/adapters/registry.py) 的 `probe_engine_capabilities` 遍历 `("bilibili", "baidu", "gdrive")`。
  - [portable.py](../../src/upload_platform/portable.py) 支持可选第三引擎 `gdrive-upload-engine.exe`（允许双引擎包与三引擎包按 `release.json` 声明工作；常规启动仍保持至少一端完整通过即可启动服务，被占用或超时的单端独立隔离并后台退避复查；`control_start_timeout_sec(engine_count)` 已按声明引擎数动态计算，无需硬编码改写）。
- **网盘草稿与前端面板复用**：
  - [drafts.py](../../src/upload_platform/application/drafts.py) 解除 `account["platform"] != "baidu"` 硬编码，允许 `"baidu"` 与 `"gdrive"` 启用账号构建私有 `file_set` 草稿（单元逻辑 ID 与目标平台按账号所属平台生成，Google Drive 点选目录时透传可选 `remote_directory_id`，空目录提示文案按实际平台名称动态生成）。
  - [web.py](../../src/upload_platform/api/web.py) 新增语义化入口 `POST /api/v1/dashboard/cloud-drafts/preview`，同时保留原 `POST /api/v1/dashboard/baidu-drafts/preview` 指向同一处理函数确保向后兼容。
  - 前端保持现有 7 个主导航栏目不变（不新增顶层菜单）：
    - [web/src/platforms/registry.ts](../../web/src/platforms/registry.ts) 新增 `gdrive` 模块（名称 `Google Drive`，图标 `G`，身份标签 `ID`，复用通用登录面板与网盘回执展示组件）；
    - [BaiduUpload.vue](../../web/src/features/upload/BaiduUpload.vue)（路由仍为 `/upload`「网盘上传」）扩展为加载全部已实现网盘平台（`baidu`、`gdrive`）及其账号：支持按平台筛选或直接切换网盘账号，自动切换对应账号的默认/最近目录、目录树浏览（Google Drive 携带 `parent_id` / `remote_directory_id` 与分页加载）及提交待查记录恢复。
- **主仓既有“百度专属硬编码”泛化清单**（实施时须逐项核对改造，禁止遗漏正整数 ID 假设）：

| 模块文件 | 当前百度专属硬编码 | 本轮泛化做法 |
| --- | --- | --- |
| [contracts.py](../../src/upload_platform/application/contracts.py) | `FileSetTarget` 仅含 `BaiduTarget`；`DirectoryResolutionRequest` 无远端目录 ID 字段 | 新增 `GDriveOptions`（含可选 `remote_directory_id`）与 `GDriveTarget` 并入 `FileSetTarget`；`DirectoryResolutionRequest` 增加可选 `remote_fs_id` |
| [service.py](../../src/upload_platform/application/service.py) | 仅 `platform == "baidu"` 写入 `engine_operations`；普通提交复用终态目录（第 1051 行）与重提 `_matching_parent`（第 860 行）仅核对路径与 UID；文件人工处置 `resolve`（第 1590 行）仅允许 `bilibili`/`baidu`；`resolve_directory_operation`（第 2101 行）人工确认成功未写 `remote_fs_id` | `baidu` 与 `gdrive` 均记录 `engine_operations`；普通提交复用终态目录与 `_matching_parent` 均核对 `gdrive` 的 `remote_directory_id` 与非空父 `remote_fs_id`；文件人工处置 `resolve` 纳入 `gdrive`；`gdrive` 目录人工确认成功强制校验并写入 `remote_fs_id` |
| [leases.py](../../src/upload_platform/execution/leases.py) · [execution/runtime.py](../../src/upload_platform/execution/runtime.py) | `read_result`、`execute`、`execute_directory` 及目录收尾直接调用百度协议的 `verify_result` / `validate_baidu_receipt`（强校验 `remote_fs_id` 为正整数 `^[1-9][0-9]*$`） | 按适配器平台分发结果与回执校验器：百度保持正整数 `fs_id` 校验，`gdrive` 校验非空 URL 安全字符串 ID（`^[A-Za-z0-9_-]{3,256}$`）与对应 `source` |
| [remote_queries.py](../../src/upload_platform/application/remote_queries.py) | 仅允许 `bilibili`/`baidu` 发起查询，且写死 `type(item.get("fs_id")) is not int` | 纳入 `gdrive` 任务与目录查询，按字符串 `remote_fs_id`（或已绑定的 `preallocated_file_id`）校验并写入 `last_observation` |
| [accounts.py](../../src/upload_platform/application/accounts.py) | `schedule_renewal` 仅对 `platform == "baidu"` 跳过自动创建无交互 `renew` 维护项 | 将 `gdrive` 纳入同一分支（引擎内部自动处理短期 `access_token` 续期，上报 `CREDENTIAL_INVALID` 即代表 `refresh_token` 已失效需人工重登） |

---

## 5. 测试与验收

严格遵循[测试规范](../测试/README.md)与[测试运行入口](../../tests/README.md)，优先复用既有两大最高层测试接缝，不新增内部 Mock 接缝：

### 5.1 两大高层自动化接缝

1. **主仓受监督引擎可执行文件接缝（`fileUploadPlatform`）**：
   - 新增或扩展受监督网盘协议夹具子进程（不访问外网），覆盖：`gdrive` 平台注册与能力校验、`oauth_url` 登录会话与 `https://accounts.google.com/` 域名白名单校验、重登 `UID_MISMATCH` 拦截、`parent_folder_id` 从父 `DirectoryOperation.remote_fs_id` 到子目录/子文件 `Task` 的直传（含普通提交终态目录复用与重提核验）、单并发名额防父目录死锁、同名文件 `fail` 与多同名目录 `AMBIGUOUS_REMOTE_DIRECTORY` 级联阻塞、分片期取消、成品窗口 `probe-operation`（`200 / 308 / 404 / 409`）保守判定与文件/目录 `UNCERTAIN` 人工处置、Schema `v7 → v8` 升级/中断恢复/回退、三引擎 `EngineIsolation` 单端故障隔离（锁住 `gdrive` 不影响 `bilibili` 与 `baidu`）。
2. **跨仓真实 Rust 引擎 + 本机回环模拟 Google 服务接缝（`../gdrive-upload-engine`）**：
   - 沿用 `protocol-fixture` 编译特性（生产构建禁止启用），连接本机 `127.0.0.1` 模拟 OAuth / Drive API v3 HTTP 服务（同时验证显式本机回环 HTTP 代理转发与 `.no_proxy()` 忽略环境变量代理行为！）：
   - 端到端覆盖：PKCE `S256` 挑战校验与随机回环端口回调、`access_token` 临近过期与中途 `401` 自动 `refresh_token` 静默续期、`invalid_grant` 转 `CREDENTIAL_INVALID`、ID 池“先扣减刷盘再绑定”顺序与手写多层基准目录分段 `segments` 恢复、按名查重 `pageSize=2` + `nextPageToken` 少返续翻与 `ownedByMe` / `canAddChildren` 拦截、0 字节单请求创建、大文件 `256 KiB` 倍数分块流式上传（核验不对上传文件调用 SHA-256）、`Session URI` 落盘与进程强杀后 `308` `Range` 跨进程续传、源文件 `size` 或 `mtime` 变更拒绝续传、成品阶段 `200 / 308 / 404 / 409` 分支判定、日志与 `stderr` 凭据/`session_uri` 脱敏。

### 5.2 关键验收场景矩阵

| 编号 | 场景 | 入口与操作 | 可判定预期结果 | 验证层级 |
| --- | --- | --- | --- | --- |
| G01 | 显式代理生效且忽略环境变量 | 环境变量注入伪造错误 `HTTPS_PROXY`，配置文件设有效本地代理（或反向对照）并发起登录/查询 | 引擎仅走配置文件 `proxy_url`，完全不受环境变量影响；未配或代理不通时仅 Google 端报明确网络错误，百度与 B 站正常 | 引擎单测 + 跨仓集成 |
| G02 | OAuth PKCE `S256` 浏览器绑定与重登防串号 | 面板「账号」页启动 Google Drive 登录，完成回环回调；再对已有账号用另一 `permissionId` 重登 | 首次绑定成功落盘版本化凭据并展示账号；换号重登报 `UID_MISMATCH`，原凭据与原可用状态完好无损 | 跨仓集成 + Playwright E2E + 真实账号 |
| G03 | 短期令牌自动刷新、配置错误隔离与吊销阻塞 | 模拟① `access_token` 过期回 `401` 后 `refresh_token` 成功；② `oauth_client_file` 错误（`invalid_client`）或代理断开；③ `invalid_grant` 令牌吊销 | ①无感刷新完成上传；②报配置/网络错误但**不把账号标为 `credential_invalid`**；③明确吊销时写入 `credential_invalid` 暂停新领取并提示重登 | 跨仓集成 + 恢复测试 |
| G04 | 分页浏览、归属/可写校验、多层新基准目录分段恢复与父 ID 直传 | ①面板分页展开目录并测试他人共享/只读目录拦截；②手写 3 层全新 `remote_directory` 在第 2 层建完后强杀恢复；③上传含空目录、0 字节文件与普通文件的多层目录 | ①非本人拥有或只读目录明确拒绝；②3 层分段各自独立预绑定 ID，恢复后复用前层已建 ID 完成第 3 层；③父 `remote_fs_id` 直传子项，空目录与 0 字节文件原样存在 | 跨仓集成 + 恢复测试 + Playwright E2E + 真实账号 |
| G05 | 同名查重续翻、重名防歧义、普通提交目录复用与人工处置 | ①模拟 `files.list` 首页少返带 `nextPageToken` 的同名查重；②2 个同名子文件夹按纯路径 vs 点选 `folder_id`；③普通提交复用缺/漂移 ID 目录；④对 `UNCERTAIN` 目录与文件执行人工处置 | ①自动续翻检出同名冲突（`REMOTE_FILE_EXISTS` / `AMBIGUOUS_REMOTE_DIRECTORY`）；②点选 `folder_id` 精准命中；③目录 ID 漂移或缺失拒绝静默复用；④目录确认成功强制补写 `remote_fs_id` 后子文件正常落位，文件任务 `resolve` 正常落库 | 跨仓集成 + 恢复测试 + 真实账号 |
| G06 | 分片期取消、跨进程续传与同大小改 `mtime` 拦截 | 上传多块大文件，中途测试①尾块前点击取消、②强杀子进程后自动重领续传、③强杀后用同字节大小但不同 `mtime` 文件替换原件再恢复 | ①停止后续分块并断开连接后安全记 `CANCELLED`（不依赖远端 `DELETE` 返回码），远端无可见文件；②经 `308` 探针从断点偏移续传且保持同一预绑定 `fileId`（零文件 SHA-256、零预扫盘）；③检出 `mtime` 变化放弃旧会话并报 `SOURCE_FILE_CHANGED` | 跨仓恢复测试 + 真实账号 |
| G07 | 预绑定 ID 池落盘顺序与成品窗口 `200 / 308 / 404 / 409` 保守恢复 | 核验 ID 池先扣减刷盘再绑定及批量开销；在创建/尾块进入 `finalize_intent` 后拦截响应并强杀：① `files.get` 回 `200` 匹配；② `Session URI` 探针回 `308`；③ `files.get` 回 `404` 且无 `308`；④ 收到 `409` 后查属性匹配 vs 不匹配 | ①自动确证恢复为 `SUCCEEDED`；②凭 `308` 安全从断点补传尾块完成；③**严格保留 `UNCERTAIN`** 释放名额，绝不凭 `404` 自动重传；④ `409` 须经 `files.get` 属性匹配才成功，不符或 `404` 保留 `UNCERTAIN` | 跨仓恢复测试 + 真实账号 |
| G08 | Schema `v7 → v8` 升级回退与三引擎隔离 | 用 v7 库副本（含 B 站与百度历史数据）执行升级与回退；锁住 `gdrive-upload-engine.exe` 启动便携包 | 升级后历史账号/批次/回执/幂等查回 100% 保留，回退 fail-closed 可靠；锁住 Google 引擎时 B 站与百度正常启动执行，解锁后 Google 自动恢复 | 迁移集成 + P5 便携包 E2E |

> **真实平台验收边界**：自动化测试均在仓外临时目录（`../fileUploadPlatform_tmp/` 或 `D:\tmp\fileUploadPlatform\`）使用合成最小字节与本地模拟服务执行；真实 Google Drive 验收须在隔离实例 A 中，使用用户明确授权的 Google 账号、自建桌面 OAuth 凭据、本机代理与专属测试目录开展，逐项记录实测账号标识摘要、时间窗口与远端 `fileId` 证据。

---

## 6. 范围外事项

- **企业共享云端硬盘（Shared Drives / Team Drives）与“与我共享”目录写入**：首版仅面向账号个人“我的云端硬盘（My Drive，`root`）”，不引入多共享盘空间选择器与 `driveId` 权限模型。
- **Google 在线文档格式转换**：所有文件均按原始二进制字节原样备份上传，不把 `.docx` / `.xlsx` / `.md` 自动转换成 Google Docs / Sheets 在线文档格式。
- **冲突覆盖、自动改名与双向同步**：首版冲突策略与百度网盘一致固定为 `fail`；不做本地目录监听、持续同步、远端多余文件清理，也不删除或移动调用方本地原件（维持 [R02](../需求说明.md#r02-文件交接与归属) 与 [ADR 0001](../adr/0001-reference-local-upload-files.md)）。
- **网页端在线修改 OAuth 客户端密钥或代理地址**：为防止跨站或同机未授权页面读取/篡改出站代理与客户端密钥，`oauth_client_file` 与 `proxy_url` 仅由本机私有配置文件维护，不在 Web API 暴露读写接口。
- **文件级 SHA-256 与 MuMu 仓库改造**：严禁对上传文件计算 SHA-256；本轮不修改 MuMu 仓库代码。

---

## 7. 补充说明

### 7.1 待确认细项（建议采用默认推荐）

1. **私有配置文件维护方式（推荐采用）**：如第 4.1 与第 6 节所述，Google 桌面应用的 `oauth_client_file`（可直接指向从 Google Cloud 控制台下载的标准桌面客户端 JSON 文件）与本机 `proxy_url` 统一通过仓外私有引擎配置文件指定，面板仅只读展示“引擎就绪 / 缺少 OAuth 客户端配置 / 代理连接失败”状态提示，并在 `docs/operations/` 新增配套的 Google Cloud 建应用与点击「Publish App（In Production）」免 7 天过期图文步骤说明。
2. **实施节奏（推荐采用 P0 探针先行）**：与[百度网盘实施方案](20261123-百度网盘接入与第二平台扩展实施方案.md)一致，在获准开工后先在 `../gdrive-upload-engine` 完成 P0 最小协议探针并在隔离测试目录实证本机代理、PKCE `S256` 回环授权、`permissionId` 提取、`files.generateIds` 批量池化（实测文件锁与 `fsync` 延迟开销以确定最终批量大小）与同 ID `409` 行为、0 字节文件、同名查重分页续翻与 `ownedByMe`/`canAddChildren` 字段、主动 `DELETE <session_uri>` 真实响应表现及跨进程 `Session URI` `308` 续传，确认无环境或协议阻断后再推进主仓 Schema v8、Adapter 与面板集成。

### 7.2 定向自审与文档检查记录（2026-12-30）

- **能否实施（核查通过）**：已逐一对照主仓 [config.py](../../src/upload_platform/config.py)、[contracts.py](../../src/upload_platform/application/contracts.py)、[service.py](../../src/upload_platform/application/service.py)、[registry.py](../../src/upload_platform/adapters/registry.py)、[login_sessions.py](../../src/upload_platform/application/login_sessions.py)、[accounts.py](../../src/upload_platform/application/accounts.py)、[remote_queries.py](../../src/upload_platform/application/remote_queries.py)、[drafts.py](../../src/upload_platform/application/drafts.py)、[manifest.py](../../src/upload_platform/application/manifest.py)、[leases.py](../../src/upload_platform/execution/leases.py)、[execution/runtime.py](../../src/upload_platform/execution/runtime.py)、[database.py](../../src/upload_platform/infrastructure/database.py)、[migration.py](../../src/upload_platform/infrastructure/migration.py)、[engine_isolation.py](../../src/upload_platform/infrastructure/engine_isolation.py)、[portable.py](../../src/upload_platform/portable.py)、[web.py](../../src/upload_platform/api/web.py) 与前端 [LoginPanel.vue](../../web/src/platforms/LoginPanel.vue)、[BaiduUpload.vue](../../web/src/features/upload/BaiduUpload.vue)。已补齐主仓百度硬编码位置（含 `service.py` 第 1051 行普通提交终态目录复用核验与第 1590 行文件任务人工处置 `resolve`）、手写多层基准目录 `segments` 分段绑定 ID，以及 `UNCERTAIN` 目录人工确认补写 `remote_fs_id`。
- **能否简化（核查通过）**：
  1. 零新增数据库业务表，直接复用 `directory_operations.remote_fs_id` 直传 `parent_folder_id`，同层查重采用精确名称过滤 + `pageSize=2` + `nextPageToken` 按需续翻（带齐 `ownedByMe` 与 `canAddChildren`），**明确拒绝跨子进程父目录列表缓存**；
  2. `files.generateIds` 采用引擎私有单文件按批预领（初始候选 `count=50`，先扣减池并 `fsync` 落稳再绑定至操作记录，实际磁盘锁开销留待 P0 实测验证），不引入数据库表；
  3. 仅在同会话断点续传时复用已打开文件句柄同次 `metadata()` 取得的 `size + mtime_ns` 拦截原件被替换，零额外系统调用、零文件预扫盘哈希、零文件全量入内存，严格限定 SHA-256 仅用于登录 PKCE `S256`；
  4. 取消安全性由尾块 `create_intent` 前停止本地分块发送保证，不依赖 Google Drive 未承诺的 `DELETE 499` 契约；成品窗口恢复严格遵守 [R06](../需求说明.md#r06-执行监督与恢复)，不将 `404` 误判为未上传、不将 `409` 未经 `files.get` 核验直接认定成功。
- **能否验收（核查通过）**：G01–G08 完整覆盖代理忽略环境变量、配置错误不误废账号、多层新基准目录分段恢复、查重少返续翻与个人盘归属校验、ID 池落盘顺序、成品阶段 `200 / 308 / 404 / 409` 保守判定、同大小改 `mtime` 续传拦截、文件与目录 `UNCERTAIN` 人工处置、Schema `v7 → v8` 升级回退及三引擎隔离。
- **纯文档静态检查（2026-12-30 二次修订后复验通过）**：覆盖修订后的方案正文、`docs/方案/README.md` 与 `docs/待办.md`；执行 `python -B tools/check_docs.py` 检查仓内链接、Markdown 标题锚点及两份方案索引，0 处错误。

### 7.3 第一阶段 P0 独立引擎本地实施、回环测试与双轴审查记录（2026-12-30）

- **环境与范围边界**：
  - 在同级目录新建独立仓库 `../gdrive-upload-engine`（Apache-2.0，Rust 2021 Workspace：`gdrive-core` + `gdrive-upload-engine`，构建标识 `gdu-0.1.0` / `gdu-0.1.0-fixture`）；本仓 `fileUploadPlatform` 基准 `HEAD = 549e4074dd2501875a2f16aebf6dddaeabfbab17`，P0 阶段未修改主仓任何 Python/Vue 产品代码或数据库结构，完整保留工作树既有无关改动。
  - 编译与测试临时产物全程定向至非 C 盘隔离目录 `../fileUploadPlatform_tmp/`（使用 `--no-modify-path` 隔离便携版 `rustc 1.101.0`，零修改 Windows 系统/用户环境变量）。
- **核心落实与双轴代码审查修复（13/13 项全部闭环）**：
  - 严格执行 TDD 先红后绿，完成后启动并行独立只读双轴审查（`Standards` 检出 6 项、`Spec` 检出 7 项），已全数修复并复测通过：
    1. **安全与配置边界**：`sha2::Sha256` 物理隔离于 `crates/gdrive-core/src/pkce.rs` 单一函数且设静态源码守门；出站客户端统一 `.no_proxy().http1_only()` 仅挂载显式 `proxy_url`；`OAuthClientConfig::load_from_file` 强制要求本机绝对路径并拒绝相对路径、UNC、NTFS ADS 与重解析点（`<= 64 KiB`）；为 `OAuthClientConfig`、`StoredCredentials`、`UploadCheckpoint` 及含 `proxy_url` 的参数结构手写脱敏 `Debug`。
    2. **并发锁、代次栅栏与资源效率**：跨进程锁升级为 Windows 内核独占句柄 `share_mode(0)` + `FILE_FLAG_DELETE_ON_CLOSE`（配合异步非阻塞等锁），强杀子进程瞬间由内核 0 延迟释放，彻底消除僵尸锁与删锁竞态；新增 `save_checkpoint_fenced` 与 `save_op_and_checkpoint_fenced` 将断点文件纳入同一把操作锁与 `(generation, execution_id)` 代次栅栏；分块流式读取直接转为引用计数 `Bytes` 消除双倍分块内存拷贝，进程内缓存有效期充足的凭据并复用单个 `reqwest::Client` 消除每块重复读盘与新建连接开销。
    3. **协议精确对齐与保守恢复**：补齐 `supervised-validate` 返回 `credential_reference`；成品提交（目录创建、0 字节创建、尾块提交）前先行核验/静默刷新令牌，遇明确 HTTP `401` 拒绝未执行时安全回滚刚置位的意图标记；`find_same_name_entries` 翻页未耗尽达上限时 fail-closed 报错；`DriveItemMeta` 对缺失 `canAddChildren` 默认 `false` fail-closed；`directory_operation` 强制显式校验 `has_parent_operation` 杜绝子目录漏传 `parent_folder_id` 时回退 `"root"`；`308` 续传直接复用前置探针 `confirmed_offset` 免除二次 HTTP 探针。
- **本地验证结果（全部通过，真实平台待执行）**：
  - `RUSTFLAGS="-D warnings" cargo test --locked --features protocol-fixture`：7 组测试（`t01`–`t04` 能力诚实声明、RFC 7636 PKCE 向量与静态无文件 SHA-256/无环境变量/脱敏守门、显式代理转发且忽略死端口环境变量、OAuth PKCE 登录/防串号/静默刷新/`invalid_client` 与 `invalid_grant` 隔离/`state` 校验与两步注册握手；`t05`–`t08` 目录分页/个人盘归属与只读拦截/少返 `nextPageToken` 续翻/手写 3 层基准目录断连恢复免文件夹 `size` 核对、0 字节传 `"root"` 真实 ID 映射与 ID 池扣减顺序、非尾块实时取消、强杀后 `inspect-operation` 脱敏与 `308` 跨进程续传、同大小改 `mtime` 拦截、中途 `401` 无感刷新、成品窗口 `200 / 308 / 404 / 409` 保守恢复及受监督 NDJSON `history` 序号不变量）**全部通过，0 警告**。
  - `RUSTFLAGS="-D warnings" cargo test --locked` 与 `cargo build --release --locked -p gdrive-upload-engine`：正式生产构建（不含 `protocol-fixture` 与 `--fixture-url`，`engine_build_id = "gdu-0.1.0"`，全部 `verified_* = false`）**编译与测试通过，0 警告**。
  - **未验证项说明**：主仓 Python/Vue/Schema v8 集成与三引擎便携包联调（G08 及主仓 Gate 1 全应用联调）属下一阶段工作，故正式引擎 `capabilities` 中 `verified_supervised_exec` 仍诚实保持 `false`，其余 6 项 P0 已实证能力在正式构建中标记为 `true`（`protocol-fixture` 构建保持全 `false`）。

### 7.4 第一阶段 P0 真实 Google Drive 账号云盘试传记录（2026-12-30）

- **实测时间窗口与隔离范围**：
  - 时间窗口：`2026-12-30 18:37–18:41 +08:00`；
  - 产物版本：`gdrive-upload-engine.exe` 正式优化构建（`engine_build_id = "gdu-0.1.0"`，`fixture_mode = false`）；
  - 账号与环境：用户本人已切至 `In Production` 的自建桌面 OAuth 客户端（项目 `double-dolphin-513912-p6`）、实测绑定账号稳定标识 `permissionId = "16789980335158611646"`（20 位无符号大整数字符串，超出有符号 64 位整数上限，实证字符串 `remote_user_id` 设计的必要性）、解析真实根目录 `root_folder_id = "0AOzBZ1waaQj1Uk9PVA"`；显式本机代理 `http://127.0.0.1:17891`；
  - 云盘操作边界：严格限制在新建专用隔离目录 `/upload_platform_p0_test/run_20261230`（`folderId = "1xAoxNRr7hzRDebpphmJe5QKKSX3K4Rlj"`）内，未触碰用户云盘任何既有文件。
- **逐项实测证据（全部一次通过）**：
  1. **G01 显式代理忽略毒化环境变量**：向进程注入死端口 `HTTP_PROXY=http://127.0.0.1:1`、`HTTPS_PROXY=http://127.0.0.1:1`、`ALL_PROXY=http://127.0.0.1:1`，凭显式 `proxy_url="http://127.0.0.1:17891"` 执行 `supervised-validate`，`994 ms` 返回 `outcome = "succeeded"`。
  2. **G02 / G03 OAuth PKCE `S256` 登录与真实 `refresh_token` 静默续期**：本机回环随机端口 `127.0.0.1:50980` 接收浏览器授权回调并落盘版本化凭据；在隔离凭据副本将 `expires_at` 置 `0` 触发静默刷新，`1,349 ms` 向 `oauth2.googleapis.com/token` 成功换发新 `access_token` 并通过 `about.get` 核验。
  3. **G04 多层基准目录、`files.generateIds` 池开销、空目录与无 `size` 目录查询**：创建 `/upload_platform_p0_test/run_20261230` 自动触发 `files.generateIds?count=50&space=drive` 补池并按顺序扣减 2 个 ID（池余 `48` 个，总耗时 `4,501 ms`）；随后直传 `parent_folder_id` 新建空子目录 `empty_sub`（`folderId = "1A8VYN3xhBXK5e6ramuRocwPqqjB66VRd"`）直接命中本地 ID 池（零额外申请往返，含内核锁与 `fsync` 总耗时 `2,190 ms`，确认 `count=50` 批量大小合理）；`supervised-list-dir` 与 `supervised-stat` 正确解析无 `size` 字段的真实文件夹且 `writable = true`。
  4. **G04 / G05 / G07 0 字节文件、同名冲突拒绝、预绑定 ID 查回与真实 `409` 状态码**：上传 0 字节 `empty.txt` 成功（`fileId = "1rSan3T9hBskzEn8nk7nK86iDQRt47zzU"`，`source = "zero_byte_create"`，`size = 0`）；二次同名任务提交在 `1,034 ms` 准确拦截为 `permanent` / `REMOTE_FILE_EXISTS`；模拟丢回执后 `probe-operation` 在 `940 ms` 经 `files.get` 准确恢复回执；向 Google Drive 重复提交该已用 `fileId` 实测返回 **HTTP `409 Conflict`（`reason = "fileIdInUse"`）**，与方案预期完全一致。
  5. **G06 多分块强杀跨进程 `308 Range` 断点续传与中途取消**：上传 `768 KiB`（`3 × 256 KiB`）样本文件 `resume_test.bin`（本地 MD5 `0791083cb15d6f8f36fc4868efabb7a8`），第 1 块进度返回后立即强杀引擎进程；`inspect-operation` 验证 `has_session_uri = true`、`finalize_intent = false` 且彻底脱敏 `session_uri`；启动全新进程（`generation = 2`）经真实 `Session URI` 0 字节探针收到 `308` + `Range` 自动对齐已收到的前 2 块（`resumed_chunks = 2`），仅补传最后 1 块（`uploaded_chunks = 1`，`2,395 ms`）完成提交，保持同一预绑定 `fileId = "1g0Rncq_wuPiGpHNfrnuUOzdoB9cVLgGE"`，且 Google 服务端返回的 `md5Checksum` 与本地原件 **100% 字节级吻合**；另对 `cancelled_never_visible.bin` 在第 1 块后发 `cancel` 安全返回 `cancelled`，按预绑定 ID 核验云盘无可见残留文件（额外实测对未完结 `Session URI` 发 `DELETE` 真实返回 HTTP `499`）。

### 7.5 第二阶段主仓集成、Schema v8 迁移、三引擎隔离与双轴审查记录（2026-12-30）

- **主仓交付范围（`HEAD = 549e4074dd2501875a2f16aebf6dddaeabfbab17` 之上工作区落地，保留既有无关未提交改动）**：
  1. **数据库 Schema `v7 → v8` 与历史库一步迁移回滚**：冻结 `tests/fixtures/schema-v7.sql` 与 `migration.py:_build_v7_metadata()`，将 `database.py:SCHEMA_VERSION` 升至 `8`，扩展 `accounts`（`concurrency_limit = 1`、非空 `1..128` 字符 `remote_user_id`）、`account_maintenance`、`engine_operations` 纳入 `'gdrive'`；支持 `v7`、`v6`、`v5` 一步原子升级至 `v8`、SQL 提交后断电恢复收尾、便携同级 `gdrive-engine.json` / `gdrive-private` / `runtime-config.json` 快照备份重绑及写后防误回退（`rollback_blocked`）。
  2. **Python `adapters/gdrive`、公共网盘监督层与百度硬编码全量泛化**：抽取 `adapters/_cloud_supervised.py` 共用有界 JSON 读取、操作查回、短查询与两阶段监督循环（百度适配器净减 300+ 行重复代码）；落地 `adapters/gdrive/{config,protocol,runtime}.py` 并注册至 `adapters/registry.py`；泛化 `contracts.py`（`GDriveOptions`、`GDriveTarget`、`DirectoryResolutionRequest.remote_fs_id`）、`service.py`（`engine_operations`、普通提交与 `_matching_parent` 的 `remote_directory_id` 漂移/缺失 `remote_fs_id` 拦截、文件 `resolve` 及目录 `UNCERTAIN` 人工确认实时 `stat` 核验补写 `remote_fs_id`）、`leases.py` / `execution/runtime.py` / `job_observer.py`（`308` 未完成证明安全转 `RETRY_WAIT`、`404` 保守留 `UNCERTAIN`、命名 Job 跨 Worker 存活观察）、`accounts.py` / `login_sessions.py`（`oauth_url` 白名单挑战、配置/暂态故障自动退避复核且绝不误废正常账号）、`remote_queries.py`、`drafts.py`、`portable.py` 与 `engine_isolation.py`，并经 `tools/export_contracts.py` 重新导出 `schemas/`。
  3. **Vue 前端 7 栏目无感扩展**：保持主导航 7 栏目与既有百度/B 站选择器完全兼容，新增 `web/src/platforms/gdrive/{Login,Result}.vue`，扩展 `LoginPanel.vue`、`Accounts.vue`、`accountState.ts`、`Settings.vue`、`BatchDetail.vue`（目录人工核验 `remote_fs_id` 输入框）、`useBaiduAccounts.ts` 与 `BaiduUpload.vue`（Google Drive 账号自动切换标题、分页浏览、只读目录置灰、重名 `folder_id` 精确绑定与手改输入框自动清旧 ID），完成 `npm --prefix web run build`。
  4. **长期与运维文档同步**：新增 [Google Drive 本机运行与操作](../operations/gdrive.md)，同步更新 [根 README](../../README.md)、[需求说明](../需求说明.md)、[设计说明](../设计说明.md)、[MuMu 控制说明](../operations/mumu-control.md)、[公开契约说明](../../schemas/README.md) 与[测试运行入口](../../tests/README.md)。
- **并行双轴独立代码审查闭环（全数修复并补齐回归断言）**：
  - `Standards`（检出 1 High / 4 Medium / 3 Low）与 `Spec`（检出 3 High / 3 Medium / 1 Low）并行只读审查的问题已一次性全部修复：
    - 彻底剥离 `remote_queries.execution["request"]` 与 `accounts.start` 落库/HTTP 响应中的 `state_root`、`oauth_client_file` 与 `proxy_url`（仅在写子进程 stdin 时内存注入，并在 `api/web.py` 与 `client_maintenance` 双重加固，`diagnostics.py` URL 脱敏补齐 `(?i)` 大小写无关）；
    - `JobObserver` 纳入 `config.gdrive` 与 `adapter in ("baidu", "gdrive")`，消除每次 Google 任务启动 1 秒等待超时并打通 Worker 崩溃跨进程接管；
    - 前后端双重封堵未绑定 `parent_id` 的非根路径目录浏览（前端无 `remoteDirectoryId` 固定从 `/` 起步且请求成功后再提交导航栈，后端对 `parent_id in (None, "root") and dir != "/"` 直接拒绝 `422 invalid_path`）；前端 `LoginPanel.vue` 改用 `new URL()` 严格解析白名单并按 `-fixture` 开关控制回环地址；
    - `accounts.py` / `login_sessions.py` 对齐引擎 `NETWORK_RETRYABLE`、`RATE_LIMITED`、`LOGIN_ACCESS_DENIED`、`LOGIN_STATE_MISMATCH` 错误码并为启动自动核验暂态/配置故障补齐 `_retry_validation` 退避复核；
    - `GDriveEngineConfig`、`registry.py` 与 `portable.py` 将 `oauth_client_invalid` 与 `oauth_client_not_configured` 同等隔离，保证客户端凭据文件损坏或超限绝不拖停三引擎包中的 B 站与百度；
    - `_verify_gdrive_directory_resolution` 移除历史 `last_observation` 缓存旁路，强制每次人工核验实时执行 `stat_remote_file`；`_cloud_supervised.py` 与 `gdrive/runtime.py` 将 `create_intent` / `mkdir_intent` 设为单向不可逆成品屏障；`migration.py` 补入便携同级 `runtime-config.json` 快照回退；主仓集成测试移除 `monkeypatch.setenv` 改为真实回环 HTTP 认证转发代理。
- **本机验证证据（全部通过）**：
  - 静态与契约检查：`ruff check src tests tools`（0 错误）、`ruff format --check src tests tools`（135 文件合规）、`npm --prefix web run build`（`vue-tsc --noEmit && vite build` 0 错误）、`python -B tools/check_docs.py`（1320 处链接及两份方案索引 0 错误）。
  - 自动化测试：单元（含无环境变量 AST 守门、零主仓 SHA-256、平台注册表、配置与脱敏）、契约（OpenAPI / JSON Schema 一致性）、Schema v8 迁移与三引擎 `Portable` 隔离/升级/回退集成（`tests/integration/test_schema_v8_and_migration.py`）、跨仓真实 Rust 引擎 + 本机回环认证代理与模拟 Google 服务集成恢复（`tests/integration/test_gdrive_real_engine_and_recovery.py`）以及真实 Chrome 浏览器 Playwright E2E（`test_dashboard_gdrive.py`、`test_dashboard.py`、`test_dashboard_works.py`、`test_dashboard_bilibili.py`、`test_dashboard_perf_ux.py`、`test_full_embed.py` 共 19 项浏览器 E2E）均实跑通过。
  - **待真机收口项**：在用户授权的隔离实例 A 用正式 `gdu-0.1.0` 引擎通过网页面板走一次真实 Google Drive 账号冒烟上传后，将引擎 `verified_supervised_exec` 标为 `true`，并在获准窗口完成日常工作区 `v7 → v8` 升级演练。
