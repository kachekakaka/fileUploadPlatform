# Google Drive 本机运行与操作

通过面板完成 Google 账号系统浏览器授权（OAuth 2.0 + PKCE `S256`）后，可选择本机文件或文件夹直传至个人云盘（My Drive）下的可写目录，并按不可变批次查看进度与处置结果。原件交接边界见[文件交接决定](../adr/0001-reference-local-upload-files.md)，显式文件配置约束见 [ADR 0004](../adr/0004-file-based-configuration-no-env-vars.md)。

## 部署与私有配置边界

独立 Google Drive 上传引擎源码维护在同级仓库 `gdrive-upload-engine`。生产构建使用 `cargo build --release --locked -p gdrive-upload-engine`（不含 `protocol-fixture` feature，测试构建严禁用于真实账号），固定版本目录存放 `gdrive-upload-engine.exe` 与其 `capabilities` 原始输出 `capabilities.json`。

遵循 [ADR 0004](../adr/0004-file-based-configuration-no-env-vars.md)，系统不读取也不修改任何环境变量（含 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`），也不提供网页接口读写客户端密钥文件或代理口令。所有平台私有参数均通过仓外 JSON 配置文件显式指定：

1. **准备自建 Google Cloud OAuth 桌面客户端凭据 JSON**：
   - 在 Google Cloud Console 创建项目并启用 **Google Drive API**。
   - 在 OAuth 权限请求页面（目标对象）将发布状态切换为 **In Production（正式版）**（自建个人应用无需提交 Google 商业审核；首次浏览器登录点左下角「高级 → 继续前往」即可完成绑定，避免 Testing 模式下 Refresh Token 7 天过期）。
   - 创建类型为 **桌面应用（Desktop app）** 的 OAuth 2.0 客户端 ID，下载其 `client_secret_*.json` 保存在仓外私有目录（如 `D:/runtime/secrets/gdrive_oauth_client.json`，文件上限 `64 KiB`）。
2. **编写仓外 `gdrive-engine.json`**：
   - 在运行配置 JSON 中设置 `gdrive_config` 指向该文件（便携包包含 `gdrive-upload-engine.exe` 时由启动器在数据目录自动生成骨架并保留用户填入的 `oauth_client_file` 与 `proxy_url`）：

```json
{
  "executable": "D:/runtime/engines/<Google引擎构建号>/gdrive-upload-engine.exe",
  "build_id": "<Google引擎构建号>",
  "state_root": "D:/runtime/gdrive-private",
  "capabilities_file": "D:/runtime/engines/<Google引擎构建号>/capabilities.json",
  "oauth_client_file": "D:/runtime/secrets/gdrive_oauth_client.json",
  "proxy_url": "http://127.0.0.1:7897"
}
```

- `state_root` 必须与 Core 数据目录、Bilibili 私有根、百度网盘私有根四者两两独立、互不包含。
- `proxy_url` 仅接受 `http://`、`https://`、`socks5://` 或 `socks5h://`（直连环境可填 `null`）。日志与错误输出会自动脱敏代理 URL 中的账号口令。

## 浏览器授权登录与故障隔离

1. 打开面板「账号」页，点击「添加 Google Drive 账号」，在弹窗点击「在浏览器中打开 Google 授权页」（或复制授权链接）打开系统浏览器完成登录。引擎在本机 `127.0.0.1` 随机空闲端口接收一次性回调并校验 `state` 与 `S256` PKCE，随后读取 `about.get` 的数字 `permissionId` 作为稳定账号标识。
2. 单账号并发固定为 `1`（目录创建与文件上传共享同一租约槽位）。对已有账号点击「重新授权」时，系统强制核对 `permissionId` 一致，防止误绑到其他 Google 账号。
3. **凭据失效与配置故障严格分离**：
   - 若 `oauth_client_file` 缺失、损坏或客户端密钥被停用，仅在平台状态提示 `oauth_client_not_configured` / `oauth_client_invalid` 或记为配置/暂态故障，**不会**把已绑定的正常账号误标为失效。
   - 仅当 Google 明确返回 `invalid_grant`（用户在 Google 安全设置撤回授权或长期令牌失效）时，账号才会进入 `credential_invalid` 受阻状态，使用原 Google 账号重新授权即可恢复。

## 网页手动上传、同名目录防串写与人工核验

1. 在「网盘上传」页选择 Google Drive 账号后，页面自动切换为「Google Drive 手动上传」。
2. **目录选择与 `folder_id` 精确锚定**：
   - Google Drive 允许同一父目录下存在多个同名文件夹。点击「浏览网盘目录」仅展示个人云盘（`ownedByMe = true` 且非共享云端硬盘）下的未删除文件夹，支持「加载更多」续翻与只读目录置灰拦截。
   - 从目录浏览器选中目标目录时，草稿会同时绑定人类可读路径 `remote_directory` 与精确 `remote_directory_id`（`folder_id`），彻底避免同名文件夹歧义；若手动改写目录输入框，系统会自动清除旧 `remote_directory_id` 并按路径逐级解析（遇到同名多目录歧义时拒绝盲写并提示改用目录浏览器选定）。
3. **流式分块直传与跨进程断点续传**：
   - 非空文件采用 `8 MiB` 固定窗口顺序流式直传与 Google Resumable Session `308 Resume Incomplete` 服务端真实偏移续传，全程无需预读整文件哈希，原件被修改（大小或 `mtime` 变化）时自动阻断续传以防拼装损坏文件。
   - 空目录创建真实云端文件夹，0 字节文件创建真实 0 字节对象；同名文件冲突固定按 `fail` 拒绝覆盖，不自动改名。
4. **`UNCERTAIN` 目录与文件人工核验**：
   - 若尾块提交窗口发生断电/断网且远端既无 `200` 成品也无 `308` 未完成会话证明，任务或目录会保守停在 `UNCERTAIN`（绝不把 `404` 盲判为未上传重传）。
   - 在「受理批次详情」对 `UNCERTAIN` 的 Google Drive 目录执行「人工核验 → 已确认目录存在（succeeded）」时，必须填入远端真实文件夹 `folder_id`；后台会实时核验该 ID 在当前账号个人云盘下确实存在、未入回收站、可写且名称与父目录完全吻合后才落库放行，随后即可定向重提被阻塞的子文件任务。

完整实施与真号验收记录见 [Google Drive 实施方案](../方案/20261230-Google-Drive接入与第三平台扩展实施方案.md)。
