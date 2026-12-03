# MuMu 上传后台命令（Windows x64）

用户双击整合包的「启动MuMu.cmd」，从 MuMu 网页进入「上传平台」。关闭浏览器后后台继续执行任务。整合包明确退出时由 MuMu 收尾。

## 调用

程序目录为解压后含 `release.json` 的上传包根目录，数据目录为当前工作区专用的绝对路径。MuMu 应在同一 Windows 用户下调用，沿用同一 `LOCALAPPDATA`。下面的 Python 示例捕获 UTF-8 JSON，命令及其后台进程均无控制台窗口。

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

首次启动用 `upload_control("start", bundle, data)`。成功后保存返回的 `deployment_id`。已有绑定时传 `upload_control("start", bundle, data, deployment)`。退出使用 `upload_control("stop", bundle, data, deployment)`。命令在收尾完成后返回，正在上传时可能耗时较长，调用方应在后台等待。切换版本请解压到新目录。

## 首次启动与换包

本包使用数据库格式 5。首次集成时给上传后台独立的空数据目录，保存启动返回的部署编号，并在新部署中配置投稿账号。

从格式 4 换到格式 5（例如 `workspace-test.4` 换 `workspace-test.9`）时，先用旧包、原数据目录和原部署编号正常退出。保留原目录，将新包解压到另一个程序目录。给新包一个新的空数据目录，按首次启动取得新编号。新包指向格式 4 的目录会提示拒绝。以后如需查看旧任务，先正常退出新包，再用旧包、原目录和原编号启动。

已验过的同格式旧窗口组合是 `workspace-test.2` 换 `workspace-test.3`，两者都用格式 4。旧窗口关闭后，同一用户可用原目录和部署编号调用 `.3` 的 `stop`，等旧 Worker 收尾和 API 退出。

## 接入可选的 B 站合集

普通投稿可继续发送原有 YAML，省略 `work.collection_name` 即可。若要归集，在原清单相应位置填写以下字段（局部示例）：

```yaml
work:
  collection_name: "平台 · 主播回放"
assets:
  videos:
    - id: part1
      path: part1.mp4
      metadata:
        title: "20:00–21:00"
    - id: part2
      path: part2.mp4
      metadata:
        title: "21:00–22:00"
```

提交方保存统一投稿时的 UUIDv4 请求键。用同一个 `Idempotency-Key` 请求 `GET /api/v1/submissions/result` 取得原始受理回执，或请求 `GET /api/v1/submissions/status` 查看各原任务的最新进度。后者的 `tasks[].posting` 表示投稿状态，`tasks[].collection` 表示归集状态。同名时看 `notice` 和选中的 `season_id`，失败时看 `error`。已投稿的任务可从面板只补办归集。接口模型见包内 `schemas/openapi.json`，清单模型见 `schemas/manifest-v1.json`。

普通投稿已通过本地真实引擎与受控服务联调。按名称归集已通过本地联调，测试账号在真实 B 站创建合集时收到 `20082`，真实加入合集仍待验证。

## 返回约定

标准输出为一条 JSON。所有响应带 `version: 1`、`ok`、`status`、中文 `message`、请求的 `data_dir`、后台日志目录 `log_dir` 与命令日志文件 `control_log`。若请求目录无法解析或命令日志不可写，对应位置可为 null。系统日志为数据目录下的 `logs/server.log` 与 `logs/worker.log`。绑定或端口错误可能发生在创建后台日志之前。

| 退出码 | 处理 |
| --- | --- |
| 0 | 成功。启动时 `started` 表示两个角色均由本次启动，`reused` 表示两者均复用，`repaired` 表示补齐缺失角色。`started_roles` 精确列出本次创建的 `server`、`worker`。退出返回 `stopped` 或 `already_stopped`。 |
| 1 | 启停失败，查看 `code`、中文原因及日志，保留绑定。 |
| 2 | 参数错误，包括退出时缺失或传入无效的部署编号。 |
| 3 | 预期编号与原数据库不符，原绑定须保留。 |
| 4 | 端口或运行归属冲突。能核验运行记录时，`conflict` 提供占用方的 `data_dir`、`bundle`、`deployment_id`。未知占用方只报告端口冲突。 |
| 5 | 有其他启停操作或角色锁正在使用，请稍后重试。 |

同一次整合启动首次收到 `started` 时，可记为本次负责收尾；后续查询或重试返回 `reused` 时保留已有归属。若首次就是 `reused` 或 `repaired`，按已有服务处理，避免自动停止原有进程。错误统一返回 `ok: false`、`status: "error"` 及稳定的 `code`。冲突信息只供提示，不要用它自动替换工作区绑定或停止占用方。

遇到短暂文件占用时，命令自动重试。若返回退出码 1、`code: "portable_state_file"`，可直接显示 `message` 中的操作、文件路径、Windows 错误和重试次数。原子替换失败时原状态文件保留。查看 `control_log`，子进程发布失败时也可查看对应的 `server.log` 或 `worker.log`。解除占用后按同一工作区绑定重试。

完整网页入口为 `http://127.0.0.1:8765/embed/app/overview?deployment=<工作区保存的部署编号>`，继续使用 upload-platform-embed 第 1 版。
