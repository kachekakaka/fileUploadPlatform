# Bilibili 本机运行与操作

本机普通入口支持 Bilibili 单 P 与多 P 的公开、仅自己可见和个人空间列表隐藏设置，以及扫码登录、主动稿件查询和按名称归入合集。业务边界见[需求 R08](../需求说明.md#r08-bilibili)，进程监督与恢复设计见[设计 D05](../设计说明.md#d05-worker执行宿主与恢复)，各阶段实测记录见[归档入口](../../archive/README.md)。

## 部署边界

独立上传引擎源码维护在私有仓库 [bilibili-upload-engine](https://github.com/kachekakaka/bilibili-upload-engine)。生产构建使用 `cargo build --locked -p bilibili-upload-engine`（不含 `protocol-fixture` feature，测试构建不得用于真实账号），固定版本目录存放可执行文件与其 `capabilities` 原始输出。运行中不要覆盖在用目录，升级请使用新版本目录并核对排队任务兼容性。

含正式引擎的 Windows 便携包由启动器自动生成部署配置（见[便携版说明](dashboard.md#windows-便携版)）。从源码分角色手动运行时，沿用[Core 安装说明](core-mvp.md#安装与启动)并在运行配置 JSON 中设置 `bilibili_config` 指向仓外引擎配置（以下路径和构建号请替换为本机实际值）：

```json
{
  "executable": "D:/runtime/engines/<引擎构建号>/bilibili-upload-engine.exe",
  "build_id": "<引擎构建号>",
  "state_root": "D:/runtime/bilibili-private",
  "capabilities_file": "D:/runtime/engines/<引擎构建号>/capabilities.json",
  "allow_self_only": true,
  "allow_hide_in_space": true
}
```

`allow_self_only` 与 `allow_hide_in_space` 显式放行引擎支持的私密和空间隐藏选项（省略时沿用引擎已验证声明）。Server 与 Worker 须读取同一份配置，变更后重启相关进程。

`state_root` 必须位于 Core 数据目录之外并由本机所有 Worker/维护入口共用；引擎会为其设置受限 Windows ACL，凭据按 MID 与操作 UUID 保存为独立版本，Core 只保存版本引用而不读取或记录 Cookie。备份时须同时包含数据库、维护记录与其引用的凭据版本（暂不提供自动凭据清理）。

## 指定合集和分 P 标题

本节为合集配置与补办操作的唯一运维正文。在作品 `upload.yaml` 的 `work` 下填写 `collection_name`，并在各视频的 `metadata.title` 填写分 P 显示标题（局部示例）：

```yaml
work:
  collection_name: "某平台 · 某主播的回放"
assets:
  videos:
    - id: part1
      path: part1.mp4
      metadata:
        title: "22:15–23:30"
    - id: part2
      path: part2.mp4
      metadata:
        title: "23:30–次日 00:10"
```

- **匹配与归集规则**：在本次投稿账号下精确匹配名称；完整读取列表无同名时新建；有多个同名时选 B 站返回的第一个，并在结果中返回同名数量与选中编号。多 P 以整份稿件归集，独立投稿逐份归集。省略 `collection_name` 走普通投稿；省略分 P 标题回退文件名。
- **失败补办与人工核实**：任务详情分别展示投稿回执与归集状态。归集失败后可点「重试加入合集」（复用原稿件，不重传视频）；创建或加稿回包不明时后台先查远端。人工确认成功仅提供证据引用时，可在任务详情补充原稿件 AID，经引擎核验账号与视频键后继续归集。
- **加稿可能已发出的人工补办**：当后台提示加稿可能已发出时，普通空重试只查合集成员。请用投稿账号在创作中心核实页面列出的稿件与合集编号，确认未加入后点击「我已核实未加入，补办原稿件」（后台补办前会再次复查成员）。经管理 API 操作时，读取任务详情中的 `available_actions["collection/retry"].confirmation_sequence`，作为 `confirmed_absent_at_sequence` 提交到 `POST /api/v1/tasks/{task_id}/collection/retry`（同一次补办重发沿用同一幂等键；返回 `collection_changed` 时重新读取确认）。

合集需要支持 `collection` 命令的引擎。合集表自数据库格式 v5 引入，当前代码基线使用格式 v7（支持从 v6 或原 0.2.0 v5 一步升级）。升级换包见[升级与回退](baidu.md#从格式-v6-或-020格式-v5一步升级与回退)。提交方按原请求键查回进度见[程序和网页投稿](dashboard.md#程序和网页投稿)，真实账号归集结果见[合集实施方案](../方案/20261130-B站按名称归入合集实施方案.md#实际验收记录)。

## 使用成品登录

日常登录优先在 Dashboard「账号」页或 MuMu 主播设置的「自动投稿 → 管理投稿账号」发起图形扫码。[面板操作](dashboard.md#面板操作)

### 终端登录

按 [Core 启动说明](core-mvp.md#安装与启动)激活虚拟环境，将 `$configPath` 设为本机 Server 和 Worker 使用的同一份 JSON 配置文件绝对路径。将尖括号及其中的文字替换为实际值。二维码仅显示在当前终端，不写入普通日志。

```text
upload-platform --config $configPath account login
upload-platform --config $configPath account list
upload-platform --config $configPath account validate <account-id>
upload-platform --config $configPath account login --account-id <account-id>
upload-platform --config $configPath account login --import-file <绝对路径的凭据JSON>
upload-platform --config $configPath account renew <account-id>
upload-platform --config $configPath account disable <account-id>
upload-platform --config $configPath account enable <account-id>
upload-platform --config $configPath account resume <operation-id>
```

`--import-file` 仅接受与引擎 `LoginInfo` 相容的完整 JSON（不接受零散浏览器 Cookie 字符串），引擎仍会独立核验 MID。Worker 启动时安排只读核验。身份查询暂时失败时，保持 Worker 运行即可等它自动复核，等待期间也可主动重登。上传报告凭据失效时沿用一次非交互续期。登录会暂停该账号新领取并等待在途上传、查询与归集退出。登录过程被中断后可用 `account resume <operation-id>` 继续核验原操作。

## 界面扫码接口（Core / 引擎侧）

独立 Dashboard 与 MuMu 内嵌账号页均从面板自身同源发起扫码：先调用 `GET /api/v1/dashboard/session` 取得令牌，写操作携带 `X-Upload-Platform-CSRF`、UUID 幂等键和 JSON 正文。本机 CLI 使用 `X-Upload-Platform-Client: cli-v1`；旧版非浏览器桥接 `gui-bridge-v1` 仍保留兼容（仅限扫码会话接口及健康、能力、账号摘要查询，拒绝携带 `Origin` 或 `Sec-Fetch-*` 的请求）。请求与响应字段全集以 [schemas](../../schemas/README.md) 为准。

图形扫码要求引擎能力声明 `login_interaction.version=1`、`terminal/machine` 模式和 `image/png`。常用接口（相对 `/api/v1`）：

| 操作 | 接口 |
| --- | --- |
| 查询兼容能力 | `GET /system/capabilities` |
| 新登记或重登 | `POST /account-login-sessions`（重登传 `account_id`） |
| 查询 / 找回会话 | `GET /account-login-sessions/{id}`；`GET /account-login-sessions?active=true` |
| 读取二维码 PNG | `GET` 状态返回的 `challenge.image_path`（未就绪 409，失效 410，`no-store`） |
| 请求取消 / 恢复 | `POST /account-login-sessions/{id}/cancel`；`POST /account-login-sessions/{id}/resume` |
| 刷新账号摘要 | `GET /accounts?view=summary` |

扫码无需 Worker 在线，关闭页面不取消会话、重开可找回；客户端不得落盘或缓存 PNG 与扫码 URL，180 秒为本机超时而非平台撤销保证。低层维护端点不允许推进托管扫码会话；服务重启后可经原操作恢复已发布凭据，身份不明时保守停在 `recovering`。

## 投稿配置与查询

Bilibili Target 须显式填写 `platform: bilibili`、`account: bilibili:<MID>` 及 `category_id`、`copyright`、`publish_mode`（`public` 或 `self_only`）；转载稿（`copyright=2`）须填写非空 `source`，自制稿留空；`options.hide_in_space: true` 控制个人空间投稿列表隐藏（默认关闭，与 `publish_mode` 独立）。Core 拒绝字幕引用、未知选项和超限字段。

```text
upload-platform --config $configPath task query <task-id>
upload-platform --config $configPath task queries <task-id>
upload-platform --config $configPath task status <task-id>
```

- **主动查询与 `601` 提示**：主动查询刷新审核状态与查询时间，查询失败保留上次可靠状态；`UNCERTAIN` 可发起有界查询（无稿件号时按时间窗查候选，最多 3 页、20 候选、90 秒），无记录或多候选均不能证明未投稿。当终稿返回业务码 `601` 且任务处于 `UNCERTAIN` 时，面板会提示先查回原任务、可能需要本人验证，请勿直接重投。
- **取消与人工处置**：交接前可取消，交接后返回 `409 cancellation_not_supported_after_handoff`。确认旧进程树退出后，可用 `upload-platform --config $configPath task resolve <task-id> --conclusion failed --reason ... --evidence ...` 人工确认未投稿，再通过 `upload-platform --config $configPath task reupload <task-id>` 显式重投。

## 日志和故障记录

- **查询中断收尾**：API 或 Worker 重启会自动收尾已有退出证明的查询；结果缺失或无效时记录 `query_invalid_or_unavailable` 并保留上次可靠审核态。尚无退出证明时，用 CLI 返回的 `request_id` 执行 `upload-platform --config $configPath request resume <request-id>` 核验。
- **引擎临时被占用**。Windows 错误 32/33 导致进程未创建时，`attempt.error` 为 `engine_unavailable`。还有尝试次数时任务进入 `RETRY_WAIT`，解除占用后等原单自动继续。次数耗尽才转为 `FAILED`。
- **确认未启动且已失败**。`invalid_engine_command` 需核对路径与参数，`engine_invalid_executable_format:193` 或 `:216` 需更换兼容引擎并重启服务。占用或配置问题解除、名额已释放后，可用 `upload-platform --config $configPath task reupload <原任务编号>` 显式重投。若为 `UNCERTAIN`，按上文先核对原稿件和退出证据，不能直接重投。
- **诊断与分 P 错误码**：非交互运行不落盘原始敏感 stderr，具体错误看 `upload-platform --config $configPath --json task status <task-id>` 的 `attempt.result.error.code`（其中 `P2` 按快照顺序指第 2 P，`PREUPLOAD_FAILED` 指申请上传，`VIDEO_UPLOAD_FAILED` 后缀 `INIT`/`READ`/`CHUNK`/`COMPLETE` 分别对应初始化、读流、传片、确认完成，末尾为安全错误分类）。请保留失败现场，不要删除执行目录、旧凭据或旧库来尝试恢复。
