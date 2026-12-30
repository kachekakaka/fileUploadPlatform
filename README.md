# 文件上传平台

Windows 本机可通过 REST API、CLI 和 Web 面板提交任务、查看进度与回执。MuMu 可启动配套后台并[嵌入完整面板](docs/operations/dashboard.md#mumu-的-iframe-入口)。Fake 仅提供模拟结果。

- **Bilibili** 支持扫码、单 P 和多 P 投稿、公开或仅自己可见、空间列表隐藏与主动审核查询。按名称归入合集已实现，[真实账号归集仍待验证](docs/方案/20261130-B站按名称归入合集实施方案.md#实际验收记录)。
- **百度网盘** 可在独立面板和 MuMu 完整面板扫码、上传本机文件或文件夹、按批次查看结果。默认配置下按原绑定补起 Worker 后，已实测可接续断传或查回原结果，见[真实验收记录](docs/方案/20261123-百度网盘接入与第二平台扩展实施方案.md#16-当前状态与修订记录)。
- **Google Drive** 支持自建桌面 OAuth 客户端系统浏览器授权（PKCE `S256`）、显式代理配置、按 `folder_id` 分页浏览个人云盘目录、流式分块直传与 `308` 跨进程断点续传，见[运行说明](docs/operations/gdrive.md)与[实施方案](docs/方案/20261230-Google-Drive接入与第三平台扩展实施方案.md)。
- **便携包** 当前数据库格式为 v8。已有 v5、v6 或 v7 库须先升级，同格式可直接换包。[换包与恢复](docs/operations/mumu-control.md#首次启动与换包) · [日常升级与副本回退验收](archive/方案/20261219-Schema-v7索引与冗余表治理实施方案.md#后续换版验收)

Python SDK、其他电脑通过网页传入文件、Cron 和远程认证部署仍在后续范围。

## 按任务查阅

| 需要处理的事情 | 当前入口 |
| --- | --- |
| 从源码启动 Core、Worker 或浏览器面板 | [Core 安装与启动](docs/operations/core-mvp.md#安装与启动) · [Dashboard 构建与启动](docs/operations/dashboard.md#从源码构建与启动) |
| 用 MuMu 启动、退出后台或更换便携包 | [无窗口启停命令](docs/operations/mumu-control.md#调用) · [首次启动与换包](docs/operations/mumu-control.md#首次启动与换包) |
| 在面板投稿，或让其他程序、网页交单并查回 | [面板操作](docs/operations/dashboard.md#面板操作) · [公开投稿和查询](docs/operations/dashboard.md#程序和网页投稿) |
| 管理 B 站账号、指定合集、补办归集 | [扫码登录](docs/operations/bilibili.md#界面扫码接口core--引擎侧) · [合集和分 P](docs/operations/bilibili.md#指定合集和分-p-标题) |
| 管理百度网盘账号、手动上传、A/B 隔离与数据库升级回退 | [百度网盘运行与操作](docs/operations/baidu.md#扫码登录与账号管理) · [一步升级与回退](docs/operations/baidu.md#从格式-v6-或-020格式-v5一步升级与回退) |
| 配置 Google Drive 桌面 OAuth 与显式代理、授权登录及手动上传 | [Google Drive 本机运行与操作](docs/operations/gdrive.md) |
| 项目授权、故障隔离和数据保护 | [AGENTS.md](AGENTS.md) |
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

[项目仓库](https://github.com/kachekakaka/fileUploadPlatform)在本地执行检查，不配置 CI。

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
