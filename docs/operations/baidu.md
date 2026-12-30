# 百度网盘本机运行与操作

通过面板选择本机文件或文件夹，扫码登录后可上传到有写入权限的网盘目录，按批次查看结果。业务范围见[需求 R09](../需求说明.md#r09-百度网盘)，原件与协议读取边界见[文件交接决定](../adr/0001-reference-local-upload-files.md)。

## 部署边界

独立百度上传引擎源码维护在同级仓库 `baidu-upload-engine`（固定上游 `BaiduPCS-Rust v2.4.1` 裁剪自维护）。生产构建使用 `cargo build --release --locked -p baidu-upload-engine`（不含 `protocol-fixture` feature，测试构建不得用于真实账号），固定版本目录存放 `baidu-upload-engine.exe` 与其 `capabilities` 原始输出 `capabilities.json`。运行中不要覆盖在用目录。

含正式百度引擎的 Windows 便携包由启动器自动生成 `baidu-engine.json` 与 `runtime-config.json` 并按三目录隔离运行。从源码分角色手动运行时，沿用[Core 安装说明](core-mvp.md#安装与启动)并在运行配置 JSON 中设置 `baidu_config` 指向仓外引擎配置（以下路径和构建号请替换为本机实际值）：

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
2. 文件上传与目录创建共用该账号的一个名额。重新授权要等待在途操作收尾并核对同一 UID。凭据已失效时用原账号重新扫码，百度首版不支持导入凭据或无交互续期。
3. 在账号页设置默认目录、最近目录偏好及手动启停。手动停用后须先启用才能交单。已启用账号在维护、待核验或登录失效期间，可手填网盘目录，先预览和提交。等待期间不能浏览网盘或开始新上传，**请保留本机原件**。身份查询暂时失败时，保持 Worker 运行即可等它自动复核。登录失效时按上一步重扫。恢复后原任务继续排队，无需重新提交。

## 网页手动上传与不可变批次

1. 在独立面板或 [MuMu 完整嵌入面板](dashboard.md#mumu-的-iframe-入口)点「网盘上传」，进入「百度网盘手动上传」草稿页。选择本机文件或文件夹、百度账号和网盘父目录。
2. 点「生成私有草稿并预览文件树」。大目录会先显示已发现和已初检的项数，再显示文件检查进度。即使文件已全部检查，仍需等目录和目标核对完成。[等待与停止预览](dashboard.md#面板操作)。清单位于 Core 数据目录的 `drafts/<草稿编号>/upload.yaml`，原目录不会写入配置。预览只读取文件元信息。
3. 核对目标层级、数量、空目录和 0 字节文件，点「确认冻结清单并提交上传」。在「受理批次详情」查看各文件和目录状态。等待账号恢复时，按提示点「查看账号」处理。等待数量只计已到执行时间的受阻项，等待父目录的子项另列。断线后页面会自动重试读取，也可点「刷新」。

**选择限制**。同一草稿共用一个素材根，输入须在同一盘符。一次最多直接选择 500 个路径，展开后文件与目录合计最多 5,000 项。生成的 YAML 还受清单大小上限约束（默认 `5 MiB`，可通过运行配置 JSON 或便携包 `release.json` 的 `max_manifest_bytes` 调整，硬上限 `16 MiB`），路径极长时可能先达到字节上限。跨盘请分开选择，超限时按子目录分批预览，逐批确认目标层级。

| 遇到的情况 | 处理方式 |
| --- | --- |
| 交单前需要重登 | 在同一标签页点「查看账号」，处理后点「网盘上传」返回。已选路径、输入和仍有效的预览会保留。刷新或关闭标签页会丢失未交单的输入。 |
| 确认提交后没收到回执 | 在原部署点「按原键查回结果」。账号或平台列表读取失败仍可查。暂未查到时保留原单，仍要提交才点「按原请求重放」。可以同时编辑新内容，下一次预览会另建草稿。提示部署切换时先回到原实例。 |
| 同名冲突 | 文件报冲突，不覆盖、不改名。已有同名目录可复用，结果会注明来源。 |
| 引擎临时被占用 | Windows 错误 32/33 导致进程未创建时，执行记录为 `engine_unavailable`。还有尝试次数时进入 `RETRY_WAIT`，解除占用后等原单自动继续。父目录在等待重试时，子项继续等待。 |
| 引擎未启动且已失败 | 尝试次数耗尽（包括只允许尝试一次）会转为 `FAILED`。若是 `invalid_engine_command`，检查引擎路径和参数。若是 `engine_invalid_executable_format`，更换兼容程序。确认故障解除后，仅定向重提失败项。父目录已失败时，按下方「父目录受阻」处理依赖项。 |
| 部分失败 | 对本批次拥有且可重提的项点「定向重提」或「重提目录」，再点「查看新批次」。其他成功文件即使已移走也无需放回。所选原件和必需目录要可读，目标账号与父目录要匹配。改过目标位置时先重新预览并核对提示中的目录。 |
| 父目录受阻 | 先核对并处理父目录。等待依赖的子项可继续排队，已是 `BLOCKED` 的子项需在父目录可用后单独重提。 |
| 结果待核验 `UNCERTAIN` | 先查回原操作并核对远端证据。只读查验会追加观察，保留历史回执。确认旧执行退出并按[人工处置规则](../需求说明.md#r06-执行监督与恢复)确认未成功后才可显式重提。 |
| 等待恢复 `RECOVERY_PENDING` | 查看 Worker 心跳和执行记录。日常实例若缺 Worker，保持同一 API 运行，按[原绑定补起](mumu-control.md#调用)。新 Worker 会在租期到期后接管。若退出证明尚未保存且最后一个 Job 句柄已丢失，仍会报 `job_exit_unconfirmed`，保留账号名额并间隔复查。保留现场，勿另建一单或手工清租约。副本演练保持无 Worker。 |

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

## 从格式 v6 或 0.2.0（格式 v5）一步升级与回退

v5、v6 库可一步升至 v7，保留原部署编号、账号与凭据引用、历史业务和请求记录。原 v5 的 `INACTIVE` 账号按停用处理。直接 `start` 会返回 `portable_database` 并保留原库。使用过 `20261219.1` 的失败副本先看[旧演练例外](mumu-control.md#v5-或-v6-升级与回退)，勿直接执行下列命令。

**先在隔离副本演练。** 使用一致的 SQLite 副本及配套私有文件，核对副本配置指向独立目录，避免引用日常私有根。副本沿用源库的部署编号，配置名和端口独立。以下命令均针对同一个已停止的副本。

1. 在同一个 PowerShell 窗口设置副本参数，用新版便携包执行 `upgrade`。该命令备份数据库、配置和私有文件，迁移后检查结构、外键与完整性。

```powershell
$bundle = '<新版便携包目录>'
$control = Join-Path $bundle 'runtime/python.exe'
$copyArgs = @(
  '--bundle', $bundle,
  '--data-dir', '<私有副本数据目录>',
  '--profile', 'b-rehearsal',
  '--api-url', 'http://127.0.0.1:18766',
  '--expected-deployment', '<原部署deployment_id>'
)
& $control -B -X utf8 -m upload_platform.portable_control upgrade @copyArgs
```

2. 升级中断时，`migration_incomplete` 会阻止启动。可用原参数重跑 `upgrade` 收尾，或在满足回退条件时恢复。升级成功后，副本 **`start` 必须带 `--no-worker`**，仅启动 API，避免副本派发真实任务。核对历史任务、合集、原请求重放和查回。副本缺少对应记录时，注明该项未在此副本验证。

```powershell
& $control -B -X utf8 -m upload_platform.portable_control start @copyArgs --no-worker
```

3. 核验结束后用相同绑定停止副本。确认停服成功且升级后没有新增或变更记录，再演练回退并核对原库（v6 或 v5）及配套文件。遇到 `rollback_blocked` 或 `migration_wal_unclean` 时保留现有数据，排查升级后的写入或未收尾 WAL，避免覆盖新记录。

```powershell
& $control -B -X utf8 -m upload_platform.portable_control stop @copyArgs
if ($LASTEXITCODE -eq 0) {
  & $control -B -X utf8 -m upload_platform.portable_control rollback @copyArgs
}
```

**正式库仍为 v5 或 v6 时**。完成副本和回退验收、获得切换授权后，用旧包、原目录和原部署编号正常停止日常后台，确认在途执行已收尾。再用新版对正式目录执行 `upgrade`，沿用原编号及日常配置（默认 `--profile MuMu`、`--api-url http://127.0.0.1:8765`）完整 `start`。正式启动不带 `--no-worker`。已使用 v7 的工作区见[同格式换包与恢复](mumu-control.md#首次启动与换包)。

## 验收进度参考

真实账号和 Worker 中断见[百度方案第 16 节](../方案/20261123-百度网盘接入与第二平台扩展实施方案.md#16-当前状态与修订记录)。v6 副本回退和日常升级见 [v7 换版记录](../../archive/方案/20261219-Schema-v7索引与冗余表治理实施方案.md#后续换版验收)。
