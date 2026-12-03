# 文件上传平台

目标是独立运行的上传应用，提供 REST API、Python SDK、CLI 和 Web Dashboard，首批支持 Bilibili 与百度网盘。

当前已实现 Windows 本机 Core、Dashboard 六个页面及统一投稿 API。Dashboard 支持独立访问、iframe 接入、本机作品登记、任务操作和每日/每周定时规则，投稿方可按原请求键查回。0.2.0 Windows 联调包和 MuMu 整场自动私密投稿已经实测。相关入口见 [Dashboard 操作说明](docs/operations/dashboard.md)、[0.2.0 交付与验收](archive/方案/20261120-fileUploadPlatform-Dashboard与统一提交实施方案.md#17-归档结论)和 [Core MVP 方案](archive/方案/20261116-Core-MVP实施方案.md#产品实施结果)。

MuMu 用 Windows x64 配套包内置 Dashboard 和正式 B 站引擎。MuMu 可无窗口启动和退出上传后台，用户在录播控制台网页内操作。调用方按每笔任务指定清单和素材。[MuMu 启停命令](docs/operations/mumu-control.md) · [便携版构建](docs/operations/dashboard.md#mumu-便携版候选) · [按任务读取验收](archive/方案/20261122-按任务读取投稿清单和素材.md#台式机成品验收)

Bilibili 普通入口支持单 P 和多 P 的公开、仅自己可见和空间列表隐藏设置。Fake 回执为模拟结果。百度网盘、SDK、网页文件接收和 Cron 仍在后续范围。[Bilibili 普通入口开启记录](archive/方案/20261116-Bilibili集成与自维护方案-v1.2.md#普通投稿开放私密和空间列表隐藏) · [Bilibili 操作说明](docs/operations/bilibili.md)

## 按任务查阅

| 需要处理的事情 | 当前入口 |
| --- | --- |
| 从源码启动 Core、Worker 或浏览器面板 | [Core 安装与启动](docs/operations/core-mvp.md#安装与启动) · [Dashboard 构建与启动](docs/operations/dashboard.md#从源码构建与启动) |
| 用 MuMu 启动、退出后台或更换便携包 | [无窗口启停命令](docs/operations/mumu-control.md#调用) · [首次启动与换包](docs/operations/mumu-control.md#首次启动与换包) |
| 在面板投稿，或让其他程序、网页交单并查回 | [面板操作](docs/operations/dashboard.md#面板操作) · [公开投稿和查询](docs/operations/dashboard.md#程序和网页投稿) |
| 管理 B 站账号、指定合集、补办归集 | [扫码登录](docs/operations/bilibili.md#界面扫码接口core--引擎侧) · [合集和分 P](docs/operations/bilibili.md#指定合集和分-p-标题) |
| 查 MuMu 配套包的交付版本和已验场景 | [各版交付记录](archive/README.md#已归档文档) · [第 9 版交单与换包验收](archive/方案/20261202-Windows验包与协作工作流改进方案.md#实施和验收结果) |
| 查 2026 年 11 月 B18 真实试投、历次失败与补测 | [B18 归档结论](archive/方案/20261116-Bilibili集成与自维护方案-v1.2.md#24-归档结论) · [私密试投记录](archive/方案/20261119-B18仅自己可见验收.md) |
| 协作、授权、工具和数据红线 | [AGENTS.md](AGENTS.md) |
| 确认当前产品范围、业务规则与验收目标 | [需求说明](docs/需求说明.md) |
| 理解模块职责、关键流程和设计边界 | [设计说明](docs/设计说明.md) |
| 新增或更新文档、判断事实放在哪里 | [文档职责与生命周期](docs/README.md) |
| 编写方案、确认状态、实施依据和归档 | [实施方案入口](docs/方案/README.md) |
| 理解业务概念及容易混淆的关系 | [CONTEXT.md](CONTEXT.md) |
| 理解本地文件和网页文件的交接取舍 | [文件交接决定](docs/adr/0001-reference-local-upload-files.md) |
| 设计和选择测试、报告结果、判断是否需要完整测试 | [测试规范与设计入口](docs/测试/README.md) |
| 查实际测试环境、夹具和运行命令 | [测试运行入口](tests/README.md) |
| 查看尚待处理或由用户后续安排的事项 | [待办](docs/待办.md) |
| 编写方案时查阅初始依据 | [初始任务书](依据/upload-platform-implementation-taskbook-v1.md)、[原始资料 ZIP](依据/Architecture-Design-v1.0-rc2-package.zip) |
| 查已完成方案和讨论记录 | [归档入口](archive/README.md) |

## 仓库与当前范围

仓库根目录为 `D:\Projects\litleTools\fileUploadPlatform`，远程为 [kachekakaka/fileUploadPlatform](https://github.com/kachekakaka/fileUploadPlatform)。不再嵌套一个同名项目目录。

项目在本地执行检查。数据库支持空库初始化，也可重开版本与结构匹配的原库。百度日常交付的迁移范围和待确认起点见[待办](docs/待办.md)。安装、配置和操作见[本机运行说明](docs/operations/core-mvp.md)，测试环境和命令见[测试运行入口](tests/README.md)，公开契约见 [schemas](schemas/README.md)。项目不配置 CI。

后续改动先依据现行需求和设计编写具体方案，再按用户明确的实施指令执行；完成实施、必要验证和文档同步后归档。

## 初始依据资料

根目录 `依据/` 只保留初始任务书 Markdown 和用户提供的原始 ZIP。**这两份都是参考资料**，编写具体方案时按需要查阅；其中的目录示例、任务、字段、算法、迁移和验证要求不自动成为现行约束、实施授权或通过结论。仅核对本次决定采用的内容，与当前需求、设计及用户已确认决定对齐后写入方案，不要求完整处理参考包，也不直接按任务书批次或 ZIP 样例开工。

初始 Markdown 与 ZIP 保留原样，现行文档结构以本 README 和 docs 入口为准。需要查阅包内资料时临时读取或展开到本任务的仓外临时目录，不在“依据”中长期保留第二套展开副本。

## 文件存放约定

| 位置 | 用途与边界 |
| --- | --- |
| 本仓库 | 源码、工程配置、契约、长期文档及经审查的合成或脱敏最小样本 |
| `依据/` | 只保存初始任务书 Markdown 和原始 ZIP；编写方案时按需参考 |
| `archive/` | 已完成方案、讨论记录等历史文档 |
| `../fileUploadPlatform_datas/` | 运行配置、数据库、执行结果、请求日志及长期私有材料；后续凭据、平台接收文件与备份也放仓外；不进入 Git |
| `../fileUploadPlatform_tmp/` | 隔离环境、测试轮次、临时脚本、完整日志、截图及可重建中间产物；不进入 Git |
| 调用方原文件所在位置 | 本地成片原件；平台引用不等于取得移动、覆盖或删除权限 |

运行目录由配置明确指定；本轮验证仅在任务专属的仓外测试目录创建合成文件、数据库和进程日志，未搬迁已有运行数据。真实失败现场、凭据及唯一原件不能只因放在 tmp 中就被删除；清理须核对归属、用途和现有授权。产品实现不硬编码这台机器的路径，不默认复制或删除调用方素材。
