# MuMu 上传后台命令（Windows x64）

用户从 MuMu 网页进入「上传平台」。关闭浏览器后后台继续执行任务；明确退出时由 MuMu 调用本命令收尾。本文件同时作为便携 ZIP 根目录的独立 `README.md`，与包内 `schemas/` 配套使用。

## 调用

程序目录为解压后含 `release.json` 的上传包根目录，数据目录为当前工作区专用的绝对路径。MuMu 应在同一 Windows 用户下调用，沿用同一 `LOCALAPPDATA`。以下 Python 示例捕获 UTF-8 JSON，命令及其后台进程均无控制台窗口：

```python
import json
import subprocess
from pathlib import Path

def upload_control(action, bundle, data, deployment=None):
    args = [str(Path(bundle) / "runtime/python.exe"), "-B", "-X", "utf8",
            "-m", "upload_platform.portable_control", action,
            "--bundle", str(bundle), "--data-dir", str(data)]
    if deployment is not None:
        args += ["--expected-deployment", deployment]
    completed = subprocess.run(args, creationflags=subprocess.CREATE_NO_WINDOW,
                               stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8")
    return completed.returncode, json.loads(completed.stdout)
```

首次启动调用 `upload_control("start", bundle, data)` 并保存返回的 `deployment_id`。已有绑定时传入 `deployment`。退出调用 `upload_control("stop", bundle, data, deployment)`；命令会等待在途任务与归集收尾后再返回，调用方应在后台等待。切换版本请解压到新的程序目录。

## 首次启动与换包

本包使用数据库结构版本 5。首次集成请提供独立的空数据目录，保存启动返回的 `deployment_id`，并在新部署的面板「账号」页配置投稿账号。

- **跨数据库格式换包**：先用旧包、原数据目录和原 `deployment_id` 正常退出并保留原目录；将新包解压到新程序目录，提供新的空数据目录按首次启动取得新编号。新包指向不兼容旧格式目录时会拒绝启动并保留原库。如需查阅旧任务，先正常退出新包，再用旧包、原目录和原编号启动。
- **同格式换包**：先用原绑定正常退出旧后台，再用新包解压目录、原数据目录和原 `deployment_id` 启动。

## 接入可选的 B 站合集

普通投稿可省略 `work.collection_name`。如需按名称归入合集，在 `upload.yaml` 的 `work` 下增加 `collection_name`，各视频的分 P 标题继续写在 `assets.videos[].metadata.title`（省略时沿用文件名）。

提交方保存统一投稿时的 UUIDv4 `Idempotency-Key`：调用 `GET /api/v1/submissions/result` 查回原始受理回执，调用 `GET /api/v1/submissions/status` 查看各原任务的 `posting`（投稿状态）与 `collection`（归集状态、同名 `notice`、选中 `season_id` 及 `error`）。投稿已受理而归集失败时可在面板原任务页补办归集。完整接口与清单结构见包内 `schemas/openapi.json` 与 `schemas/manifest-v1.json`。

## 返回约定

标准输出为单行 JSON，包含 `version: 1`、`ok`、`status`、中文 `message`、`data_dir`、`log_dir` 与命令日志 `control_log`（目录不可解析或不可写时对应项可为 `null`）。后台日志位于数据目录下的 `logs/server.log` 与 `logs/worker.log`。

| 退出码 | 处理 |
| --- | --- |
| 0 | 成功。启动返回 `started`（两角色新建）、`reused`（两角色复用）或 `repaired`（补齐缺失角色），`started_roles` 列出本次启动的 `server`/`worker`；退出返回 `stopped` 或 `already_stopped`。 |
| 1 | 启停失败，查看 `code`、中文原因及日志，保留原绑定。 |
| 2 | 参数错误，包括退出时缺失或传入无效的部署编号。 |
| 3 | 预期部署编号与原数据库不符，原绑定须保留。 |
| 4 | 端口或运行归属冲突；可核验运行记录时 `conflict` 提供占用方的 `data_dir`、`bundle`、`deployment_id`，未知占用方仅报端口冲突。 |
| 5 | 存在并发启停操作或角色锁占用，请稍后重试。 |

同一整合启动首次收到 `started` 时可登记由本次负责收尾；后续查询返回 `reused` 时保留既有归属，首次即收到 `reused`/`repaired` 则按外部已有服务处理，避免误停他人进程。错误统一返回 `ok: false`、`status: "error"` 与稳定 `code`，不要依据冲突信息自动替换工作区绑定或强杀占用方。

遇到短暂状态文件占用时命令会自动重试；若返回退出码 1 且 `code: "portable_state_file"`，直接展示 `message` 中的操作、路径、Windows 错误与重试次数（原状态文件不会被破坏），排查占用后沿用同一绑定重试。

完整嵌入页面入口为 `http://127.0.0.1:8765/embed/app/overview?deployment=<工作区保存的部署编号>`，使用 `upload-platform-embed` 第 1 版消息协议。
