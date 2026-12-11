# 百度网盘本机运行与操作

本机普通入口支持百度网盘扫码登录、单文件与多层文件夹树上传（含空目录与 0 字节文件）、不可变批次追踪、只读远端查验、开发测试 A/B 隔离实例，以及从 0.2.0 正式版（数据库格式 v5）一步升级至新版（格式 v6）与安全回退。业务边界见[需求 R09](../需求说明.md#r09-百度网盘)，文件交接与协议读取范围见[文件交接决定](../adr/0001-reference-local-upload-files.md)，引擎与批次决定见 [ADR 0002](../adr/0002-baidu-self-maintained-rust-engine.md) 与 [ADR 0003](../adr/0003-baidu-file-tasks-directory-operations-and-immutable-batch.md)。

## 部署边界

独立百度上传引擎源码维护在同级仓库 `baidu-upload-engine`（固定上游 `BaiduPCS-Rust v2.4.1` 裁剪自维护）。生产构建使用 `cargo build --release --locked -p baidu-upload-engine`（不含 `protocol-fixture` feature，测试构建不得用于真实账号），固定版本目录存放 `baidu-upload-engine.exe` 与其 `capabilities` 原始输出 `capabilities.json`。运行中不要覆盖在用目录。

含正式百度引擎的 Windows 便携包由启动器自动生成 `baidu-engine.json` 并按三目录隔离运行。从源码分角色手动运行时，沿用[Core 安装说明](core-mvp.md#安装与启动)并设置 `UPLOAD_PLATFORM_BAIDU_CONFIG` 指向仓外 JSON（以下路径和构建号请替换为本机实际值）：

```json
{
  "executable": "D:/runtime/engines/<百度引擎构建号>/baidu-upload-engine.exe",
  "build_id": "<百度引擎构建号>",
  "state_root": "D:/runtime/baidu-private",
  "capabilities_file": "D:/runtime/engines/<百度引擎构建号>/capabilities.json"
}
```

`state_root` 必须与 Core 数据目录及 Bilibili 私有根三者严格分离、互不包含；引擎负责私有凭据（版本化文件）与分片检查点持久化，Core 只保存凭据版本引用而不读取或落盘 Cookie/BDUSS。备份时须同时包含数据库、Core 请求记录与各平台私有根。

## 扫码登录与账号管理

1. 在独立 Dashboard 打开「账号」页，点击「添加百度网盘账号」，使用百度网盘 App 扫码完成授权（二维码 PNG 通过同源接口临时读取，不落盘、不写日志，刷新页面可找回进行中的会话）。
2. 首版每个百度网盘账号固定并发名额为 `1`，文件上传任务（Task）与目录创建操作（DirectoryOperation）共享同一账号名额；重新授权时严格校验同 UID（`expected_uid`），扫入其他账号会被拒绝。
3. 可在账号卡片设置默认远端上传目录与最近目录偏好，并按需手动启停账号。

## 网页手动上传与不可变批次

1. 在独立 Dashboard 打开「网盘上传」页（MuMu 嵌入面板 `/embed/app/*` 保持原有 6 栏导航，不承接本页）。
2. 选择本机文件或文件夹、目标百度账号与远端父目录，点击「预览上传清单」：平台只在 Core 私有草稿区（`upload_drafts`）生成固定清单，**不向用户原目录写入任何配置文件，也不在预览阶段读取原文件内容**。
3. 预览展示自然相对路径、文件数量、空目录、0 字节文件与路径碰撞检查；确认后点击「统一提交」生成不可变批次（Batch），跳转「批次详情」查看每个文件与目录的独立状态。
4. **冲突与局部恢复规则**：
   - 文件冲突策略固定为 `fail`（远端已有同名文件时不覆盖、不改名、不误标成功）；目录已存在时按「已存在且可用」安全复用。
   - 批次部分失败或待核验（`UNCERTAIN`）时，仅对失败项/待核验项执行只读远端查验、人工处置或显式重提，不重传已成功文件。
   - 远端只读查验只新增远端观察，不篡改历史成功回执，也不自动将 `UNCERTAIN` 转为成功或自动重投。

## A/B 固定隔离运行（候选测试实例 A 与日常部署 B 并存）

便携控制命令支持 `--profile` 与 `--api-url` 参数（省略时默认 `--profile MuMu` 与 `--api-url http://127.0.0.1:8765`，完全兼容既有 MuMu 绑定）。测试候选版本（实例 A）时必须使用独立的配置名、空闲端口与数据目录，与日常部署（实例 B）彻底隔离：

```powershell
# 启动独立测试实例 A（绝不共用 MuMu 的 home、8765 端口或日常数据目录）
& "<候选包目录>\runtime\python.exe" -B -X utf8 -m upload_platform.portable_control start `
  --bundle "<候选包目录>" `
  --data-dir "<独立测试数据目录A>" `
  --profile "baidu-dev-a" `
  --api-url "http://127.0.0.1:18765"

# 浏览器访问 http://127.0.0.1:18765/ 进行测试；结束后仅停止实例 A
& "<候选包目录>\runtime\python.exe" -B -X utf8 -m upload_platform.portable_control stop `
  --bundle "<候选包目录>" `
  --data-dir "<独立测试数据目录A>" `
  --profile "baidu-dev-a" `
  --api-url "http://127.0.0.1:18765" `
  --expected-deployment "<实例A返回的deployment_id>"
```

> [!IMPORTANT]
> 实例 A 从空数据库与空提交台账开始，不知道日常部署 B 曾提交过的历史任务或幂等键。在实例 A 中重新读取旧 `upload.yaml` 或重新配置旧定时规则可能触发新的上传任务，远端 `fail` 不能替代本地历史台账。实例 A 与 B 均不会移动或删除用户本地原件或已有远端文件。

## 从 0.2.0（格式 v5）一步升级与回退

新版使用数据库结构版本 6，并在升级时一并移除废弃的 `accounts.status` 列（原 `INACTIVE` 记录保守折叠为 `enabled = 0`），完整保留 `deployment_id`、B 站账号与凭据、历史任务/回执、`collection_jobs`/`collection_creations`、定时规则、事件及旧 `Idempotency-Key` 原始记录。

**未升级的 0.2.0（v5）库直接执行 `start` 会被拒绝（`code: "portable_database"`），原库零修改。** 正式升级前必须先对日常目录制作私有副本完成演练：

1. **正常停止旧版 0.2.0 后台**，确认无残留 Server/Worker 进程占用。
2. **执行一步升级**（自动完成 SQLite 一致备份、配套配置与私有目录快照、`v5 → v6` 事务迁移、配套引擎配置更新与全量外键/完整性核验）：

```powershell
& "<新版便携包目录>\runtime\python.exe" -B -X utf8 -m upload_platform.portable_control upgrade `
  --bundle "<新版便携包目录>" `
  --data-dir "<目标部署数据目录或私有副本>" `
  --profile "<配置名，日常B为MuMu，副本演练用独立名>" `
  --api-url "<服务地址，副本演练用独立空闲端口>" `
  --expected-deployment "<原部署deployment_id>"
```

3. 若升级过程中发生异常中断，数据库状态标记为未收尾时 `start` 会以 `migration_incomplete` 阻止启动 Worker；重新运行同一 `upgrade` 命令可幂等收尾，或运行 `rollback` 原子恢复到升级前的 v5 备份。
4. **安全回退**（仅在升级后尚未产生任何新版写入记录前允许；一旦新版产生新业务或运行记录，命令返回 `rollback_blocked` 防止静默丢数据）：

```powershell
& "<新版便携包目录>\runtime\python.exe" -B -X utf8 -m upload_platform.portable_control rollback `
  --bundle "<新版便携包目录>" `
  --data-dir "<目标部署数据目录或私有副本>" `
  --profile "<配置名>" `
  --api-url "<服务地址>" `
  --expected-deployment "<原部署deployment_id>"
```

5. **按阶段区分启动方式**：
   - **私有副本演练（严禁启动 Worker 或定时自动派发）**：使用独立 `--profile`、空闲 `--api-url` 并**必须附加 `--no-worker`**，仅启动 API Server 核验历史任务、合集记录与原键重放/查回，避免副本用复制出的真实凭据自动派发任务：

```powershell
& "<新版便携包目录>\runtime\python.exe" -B -X utf8 -m upload_platform.portable_control start `
  --bundle "<新版便携包目录>" `
  --data-dir "<私有副本数据目录>" `
  --profile "b-rehearsal" `
  --api-url "http://127.0.0.1:18766" `
  --expected-deployment "<原部署deployment_id>" `
  --no-worker
```

   - **正式日常 B 切换**：副本演练与回退验证全部通过、且确认旧 0.2.0 后台已完全退出后，再对正式目录执行 `upgrade`，随后沿用日常默认配置（`--profile MuMu`、`--api-url http://127.0.0.1:8765`，不带 `--no-worker`）和原 `deployment_id` 正常 `start`。

## 验收进度参考

当前各工作包验收结果、引擎真号实证状态（`verified_supervised_exec`）与日常 0.2.0 升级门禁进度统一以[百度网盘接入实施方案](../方案/20261123-百度网盘接入与第二平台扩展实施方案.md#16-当前状态与修订记录)及[待办](../待办.md)为准。
