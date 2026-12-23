# 文件上传平台 Windows x64

包内含后端、Python 运行环境、已构建的 Dashboard 和 `schemas/openapi.json`。

## 分角色联调和排查

需要手动分角色运行时，以下 `Start.ps1` 用法需要 PowerShell 7。

在解压目录下打开 PowerShell 7。为联调选择新的绝对数据目录。

```powershell
.\Start.ps1 server -DataDirectory 'D:\UploadPlatformData\integration'
```

在另一个 PowerShell 7 窗口中，从同一个解压目录启动 Worker。两个进程必须使用同一个数据目录。

```powershell
.\Start.ps1 worker -DataDirectory 'D:\UploadPlatformData\integration'
```

打开 `http://127.0.0.1:8765/`。MuMu 使用同一个地址连接 API，通过 `GET /api/v1/system/health` 获取数据库对应的 `deployment_id`。预览、提交、查回等 API 可带 `X-Upload-Platform-Deployment` 校验部署。两窗口可用 Ctrl+C 退出。

包使用上传平台数据库结构版本 7。为联调选择新的数据目录，旧运行目录保留在原处。分角色启用 Bilibili 或百度网盘时，可通过 `-BilibiliConfig` / `-BaiduConfig`（或直接提供统一 JSON 配置文件 `-ConfigPath`）传给两个进程。基础链路可以用内置 Fake 执行。

预览和自动投稿由调用方提供本次 `manifest_path` 和 `asset_root`。清单可与素材分开保存，素材路径相对于该根目录。浏览器作品页把本次投稿的原请求与幂等键保存在本机浏览器中。回包丢失后，返回作品页即可选择「查回原请求」，确需重试时选择「重试原请求」。
