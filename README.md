# Bilibili Subtitle Extractor

轻量级 B 站合集 / 系列 / 多 P 视频字幕批量提取 Web 服务。采用 **FastAPI + SQLite (WAL) + 零构建原生前端**，支持自动 WBI 签名、`yt-dlp` 元数据兜底、5 格式 Cookie 导入、多轨道切换与单条/ZIP 多格式导出。

> 仅供个人学习与资料整理使用。服务默认串行低频抓取，遇到 `412`/`429`/风控码或登录失效时立即暂停，绝不绕过验证码、登录墙或频率限制。

## 核心特性

- **多类型链接解析**：合集（`season`）、系列（`series`）、单视频/多 P（`BV` / `av`）及 `b23.tv` 短链（含分享文本自动提取）；单视频若隶属 `ugc_season`，支持一键展开整套合集。
- **两步稳妥交互**：先解析选集并勾选目标视频 → 串行低频随机抖动抓取（默认 `0.8–1.8s` 间隔）→ SSE 实时进度流（支持 `Last-Event-ID` 断线回放）、取消与失败重试。
- **完整多轨道保留**：保留 B 站返回的全部可用语言轨（含人工/官方字幕与 AI 字幕），默认优先级：`人工中字 > AI 中字 > 英文 > 其他`。
- **5 格式 Cookie 管理**：支持粘贴或上传（≤ 2 MB）Header 字符串、原始 HTTP 请求头、cURL 命令、Netscape `cookies.txt`（含 `#HttpOnly_`）、JSON / Playwright `storage_state`；原子写入本地 `0600` 文件，**永不明文回显**，支持在线校验登录态与清除，兼容 `BILIBILI_COOKIE` 环境变量兜底。
- **多格式预览与导出**：在线预览、切换语言轨、关键词筛选与复制；支持单条及合集 ZIP 导出 `Markdown`（含 `00-index.md` 索引）、`SRT`、`VTT`、`TXT`、`JSON` 或打包全部格式。
- **历史持久化与检索**：SQLite WAL 本地保存历史合集与字幕全文，支持标题与字幕正文关键词检索。
- **纯核心分层**：`app/core/` 仅包含纯计算、无 IO、零第三方依赖的核心逻辑，便于单元测试与独立复用。

## 快速开始

### 环境要求

- Python `>= 3.11`（推荐搭配 [uv](https://github.com/astral-sh/uv)）
- 可选：`yt-dlp`（用于原生 API 无字幕或结构异常时的元数据兜底）

### 安装与运行

```bash
uv sync
uv run uvicorn app.main:app --host 127.0.0.1 --port 8960
```

打开浏览器访问 `http://127.0.0.1:8960`。

### 使用提示

1. **配置登录 Cookie**：B 站对未登录请求通常会隐藏 AI 字幕与部分官方字幕（`need_login_subtitle: true`）。请在页面右上角「Cookie 管理」导入包含 `SESSDATA` 的 B 站 Cookie，并点击「验证登录态」。
2. **公网部署务必加鉴权**：本服务本身不包含用户登录系统。若通过反向代理暴露到公网，务必在代理层配置 SSO / Basic Auth / 访问控制（可豁免 `/api/health`），并关闭 SSE 响应缓冲（如 Caddy `flush_interval -1` 或 Nginx `proxy_buffering off`）。

## 运行测试

```bash
uv run pytest -v
node --check static/app.js
```

## 常用环境变量

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `BILI_SUB_HOST` | `127.0.0.1` | 监听地址 |
| `BILI_SUB_PORT` | `8960` | 监听端口 |
| `BILI_SUB_DATA_DIR` | `./data` | 运行态数据目录（自动设为 `0700`） |
| `BILI_SUB_DB_PATH` | `<DATA_DIR>/bilibili_subtitle.db` | SQLite 数据库路径（`0600`） |
| `BILI_SUB_COOKIE_FILE` | `<DATA_DIR>/bilibili_cookie.txt` | 本地 Cookie 文件路径（`0600`） |
| `BILIBILI_COOKIE` | 空 | 本地 Cookie 文件不存在时的只读环境变量回退 |
| `BILI_SUB_MIN_DELAY` / `BILI_SUB_MAX_DELAY` | `0.8` / `1.8` | 串行抓取条目间的随机抖动秒数 |
| `BILI_SUB_ENABLE_YTDLP` | `1` | 是否启用 `yt-dlp` 兜底通道 |
| `BILI_SUB_TIMEOUT` | `20` | 单次 HTTP 请求超时（秒） |
| `BILI_SUB_WBI_TTL` | `21600` | WBI 密钥内存缓存时间（秒） |

## 部署参考（systemd 用户服务）

仓库提供了使用 `%h` 通配主目录的模板 [deploy/bilibili-subtitle.service](deploy/bilibili-subtitle.service)：

```bash
cp deploy/bilibili-subtitle.service ~/.config/systemd/user/bilibili-subtitle.service
systemctl --user daemon-reload
systemctl --user enable --now bilibili-subtitle.service
```

## 安全说明

- `data/`、`*.db*`、`.env`、`*cookie*`、`*state*.json` 均已加入 `.gitignore`，严禁提交任何凭证或用户数据。
- 前端严格禁用 `innerHTML` / `outerHTML` / `document.write`，统一使用 `document.createElement` + `textContent`，并启用严格 CSP（无内联脚本与样式）。
- 短链展开与字幕 CDN 下载均执行严格域名白名单校验（`bilibili.com` / `*.bilibili.com` / `b23.tv` / `*.hdslb.com`），且下载字幕 JSON 时不附带用户 Cookie。
- 项目交接与架构细节请参阅 [HANDOFF.md](HANDOFF.md)。
