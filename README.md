# 文件上传平台

目标是独立运行的上传应用，提供 REST API、Python SDK、CLI 和 Web Dashboard，首批支持 Bilibili 与百度网盘。

当前已落地 Windows 本机 Core（数据库格式 v6）、Dashboard 独立面板与 MuMu 嵌入六栏视图、统一投稿 API、MuMu 无窗口配套启停与 0.2.0（v5）→ v6 一步升级/回退引导，并已交付 0.2.0 Windows x64 便携正式包（见[0.2.0 正式版归档](archive/方案/20261210-Bilibili-0.2.0正式版打包与验收方案.md#归档结论)与[便携版说明](docs/operations/dashboard.md#windows-便携版)）。Bilibili 普通入口支持单 P 与多 P 的公开、仅自己可见和空间列表隐藏设置，以及扫码登录、主动审核查询和按名称归入合集（真实账号合集创建待验证）；百度网盘已实现独立 Rust 引擎（`baidu-upload-engine`）、受监督执行/恢复协议、网页手动文件与文件夹上传、不可变批次与 A/B 隔离便携运行，并已通过完整应用真实百度账号 `/upload_platform_test` 端到端实证（含扫码登录、目录树/空目录/0 字节、同名 `fail`、只读远端查验、28 MiB 引擎强杀续传与 48 MiB Worker 崩溃命名 Job 接管续传；待异机生产环境日常 0.2.0 部署 B 成品打包与真实副本升级切换后闭环）；Fake 回执为模拟结果。Python SDK、网页文件接收、Cron 与远程认证部署仍在后续范围。各阶段验收记录见[归档入口](archive/README.md)。

## 按任务查阅

| 需要处理的事情 | 当前入口 |
| --- | --- |
| 从源码启动 Core、Worker 或浏览器面板 | [Core 安装与启动](docs/operations/core-mvp.md#安装与启动) · [Dashboard 构建与启动](docs/operations/dashboard.md#从源码构建与启动) |
| 用 MuMu 启动、退出后台或更换便携包 | [无窗口启停命令](docs/operations/mumu-control.md#调用) · [首次启动与换包](docs/operations/mumu-control.md#首次启动与换包) |
| 在面板投稿，或让其他程序、网页交单并查回 | [面板操作](docs/operations/dashboard.md#面板操作) · [公开投稿和查询](docs/operations/dashboard.md#程序和网页投稿) |
| 管理 B 站账号、指定合集、补办归集 | [扫码登录](docs/operations/bilibili.md#界面扫码接口core--引擎侧) · [合集和分 P](docs/operations/bilibili.md#指定合集和分-p-标题) |
| 管理百度网盘账号、手动上传、A/B 隔离与 0.2.0 升级回退 | [百度网盘运行与操作](docs/operations/baidu.md#扫码登录与账号管理) · [一步升级与回退](docs/operations/baidu.md#从-020格式-v5一步升级与回退) |
| 协作、授权、工具和数据红线 | [AGENTS.md](AGENTS.md) |
| 确认当前产品范围、业务规则与验收目标 | [需求说明](docs/需求说明.md) |
| 理解模块职责、关键流程和设计边界 | [设计说明](docs/设计说明.md) |
| 理解业务概念及容易混淆的关系 | [CONTEXT.md](CONTEXT.md) |
| 理解本地文件和网页文件的交接取舍 | [文件交接决定](docs/adr/0001-reference-local-upload-files.md) |
| 新增或更新文档、判断事实放在哪里 | [文档职责与生命周期](docs/README.md) |
| 编写方案、确认状态、实施依据和归档 | [实施方案入口](docs/方案/README.md) |
| 设计和选择测试、报告结果、判断是否需要完整测试 | [测试规范与设计入口](docs/测试/README.md) |
| 查实际测试环境、夹具和运行命令 | [测试运行入口](tests/README.md) |
| 查看尚待处理或跨任务承接的事项 | [待办](docs/待办.md) |
| 查看公开接口与宿主协议模型 | [schemas](schemas/README.md) |
| 编写方案时按需查阅初始依据 | [初始任务书](依据/upload-platform-implementation-taskbook-v1.md) · [原始资料 ZIP](依据/Architecture-Design-v1.0-rc2-package.zip) |
| 查历史方案、试投经过与各版交付记录 | [归档入口](archive/README.md) |

## 仓库与当前范围

仓库根目录为 `D:\Projects\litleTools\fileUploadPlatform`，远程为 [kachekakaka/fileUploadPlatform](https://github.com/kachekakaka/fileUploadPlatform)。项目在本地执行检查，不配置 CI。数据库支持空库初始化与版本/结构匹配的既有库重开；百度日常交付的迁移起点与范围见[待办 DB-MIGRATION](docs/待办.md)。

后续改动先依据现行需求与设计编写实施方案，取得明确实施指令后执行，完成必要验证与文档同步后归档（流程见[文档规范](docs/README.md)）。

## 初始依据资料

根目录 `依据/` 仅保留初始任务书 Markdown 与原始 ZIP 两份参考资料，不直接作为现行约束、实施授权或通过结论；编写具体方案时按需查阅并临时展开到仓外临时目录，不在仓库内保留第二套副本。

## 文件存放约定

| 位置 | 用途与边界 |
| --- | --- |
| 本仓库 | 源码、工程配置、契约、长期文档及经审查的合成或脱敏最小样本 |
| `依据/` | 只保存初始任务书 Markdown 和原始 ZIP；编写方案时按需参考 |
| `archive/` | 已完成、已转交、已替代或已取消的历史方案与文档 |
| `../fileUploadPlatform_datas/` | 运行配置、数据库、执行结果、请求日志、凭据与长期私有材料；不进入 Git |
| `../fileUploadPlatform_tmp/` | 隔离环境、测试轮次、临时脚本、完整日志、截图及可重建中间产物；不进入 Git |
| 调用方原文件所在位置 | 本地成片原件；平台引用不等于取得移动、覆盖或删除权限 |

运行目录由配置明确指定；真实失败现场、凭据及唯一原件不能仅因位于临时目录就被删除，清理前须核对归属、用途与授权。产品实现不硬编码机器专属路径，不默认复制或删除调用方素材。
