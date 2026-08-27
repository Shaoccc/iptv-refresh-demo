# IPTV 自动刷新服务

该服务通过 Chromium 按网页真实操作链路进入频道页并点击“🔗 M3U接口”，把接口返回的成功结果缓存到本地，并向 APTV 提供永久不变的订阅地址。“M3U下载”附件按钮不用于刷新。

## 启动

```powershell
Copy-Item .env.example .env
docker compose up -d --build
```

浏览器打开 `http://127.0.0.1:8088/` 可查看状态并手动刷新。

如果状态显示 `verification_required`，打开 `http://127.0.0.1:6080/vnc.html`，点击 Connect，在容器浏览器中完成站点验证，然后返回 8088 页面点击“立即获取最新地址”。6080 默认只绑定本机，不会暴露到局域网。

APTV 导入地址：

```text
http://你的电脑局域网IP:8088/playlist.m3u
```

如果 APTV 与 Docker 在同一台机器，也可使用 `http://127.0.0.1:8088/playlist.m3u`。

## 配置

编辑 `.env` 后执行 `docker compose up -d`：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `HTTP_PORT` | `8088` | 本地服务端口 |
| `NOVNC_PORT` | `6080` | 仅本机可访问的浏览器验证端口 |
| `REFRESH_INTERVAL_MINUTES` | `360` | 自动刷新周期（分钟） |
| `PAGE_TIMEOUT_SECONDS` | `60` | 网页操作超时（秒） |
| `SOURCE_URL` | 天津、全部类型、6 条 | IPTV 列表页地址 |

## 手动刷新和状态

```powershell
Invoke-RestMethod -Method Post http://127.0.0.1:8088/api/refresh
Invoke-RestMethod http://127.0.0.1:8088/api/status
Invoke-RestMethod http://127.0.0.1:8088/api/history
```

历史 M3U 地址保存在 `data/history.json`。相同地址会合并并累计成功次数；默认最多保留 100 条，可通过 `.env` 中的 `HISTORY_LIMIT` 调整。

服务只在新内容通过 M3U 校验后覆盖缓存。上游临时不可用或安全校验失败时，`playlist.m3u` 仍返回最后一次成功结果。若站点明确显示人工验证码，服务不会绕过验证码，状态接口会记录错误原因。
