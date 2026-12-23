---
status: accepted
date: 2026-12-23
---

# 业务配置统一采用显式 JSON 配置文件，禁止读写环境变量

本项目在 Windows 本机面向多工作区与多实例隔离运行。决定彻底移除全部 `UPLOAD_PLATFORM_*` 业务环境变量（删除 `Config.from_env()` 与 `manifest_limit_from_env()`），改为统一使用结构化 JSON 配置文件与显式 `--config <绝对路径>` 入口（`Config.from_file(path)`）。便携启动器在数据目录自动生成 `runtime-config.json`（引用既有 `engine.json` / `baidu-engine.json`）并以命令行参数传给后台 `server`/`worker`，不再经由环境变量向子进程传递业务配置，便携版也不另设手工超时覆盖层。同时确立长期禁令：**严禁写入或修改 Windows 系统/用户环境变量**，并通过仓内静态守门测试扫描 `src/upload_platform/` 与 `tools/` 强制约束，仅保留三项绝不改写宿主机系统的最小技术例外：

1. 便携启动器拉起内置 `runtime/python.exe` 子进程时，仅在单次子进程环境内过滤宿主机可能携带的 `PYTHON*` 等干扰变量，防止宿主机环境破坏便携运行时；
2. 便携控制入口仅只读 Windows 自带的 `LOCALAPPDATA` 定位 `%LOCALAPPDATA%\fileUploadPlatform\<profile>`；
3. `tests/` 中 pytest 夹具用于定位本机 Chrome、跨仓引擎测试构建与临时根目录的路径变量（测试启动本仓 `server`/`worker`/`cli` 仍须统一走配置文件）。

## 被拒绝的替代方案

- **继续使用 `UPLOAD_PLATFORM_*` 环境变量或仅在便携 `release.json` 中逐项叠加透传**：终端会话残留容易造成多部署串参，且便携 `process_env` 屏蔽外部变量后会导致同一套配置在源码运行与便携运行之间行为割裂。
- **省略 `--config` 时按当前工作目录或固定默认路径自动查找配置文件**：隐式猜目录容易在切换工作区时误开或串库，与本项目始终要求明确本机绝对路径的安全边界相冲突。
- **连同只读 `LOCALAPPDATA` 与测试夹具路径变量一并禁用**：收益有限，但会无谓增加便携测试隔离改造面和跨仓外部工具接入成本。

## 影响与代价

- **入口切换成本**：源码启动、CLI 业务命令（`work prepare`/`ready` 等纯本地文件命令除外）、`tools/export_contracts.py`、`tools/windows_start.ps1` 与相关仓内测试须统一切换为显式配置文件路径，不再保留 `UPLOAD_PLATFORM_*` 兼容读取。
- **零跨仓改动**：`mumu_lbcut_tool` 仅通过 `upload_platform.portable_control` 命令行参数调用，且 `bilibili-upload-engine` 与 `baidu-upload-engine` 均不依赖 `UPLOAD_PLATFORM_*`，其他仓库代码零改动。
- **长期约束防回流**：后续新增超时、限额或运行参数统一进入 JSON 配置模型，由仓内静态守门测试及项目协作约束持续拦截回流环境变量的实现。

关联文档：[设计 D01](../设计说明.md#d01-模块与入口边界) · [Core 本机运行](../operations/core-mvp.md) · [MuMu 后台命令](../operations/mumu-control.md) · [归档实施方案](../../archive/方案/20261223-配置去环境变量与Windows高负载容错治理实施方案.md#归档结论)
