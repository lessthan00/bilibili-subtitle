# 项目交接文档（HANDOFF）

> 本文档面向接手本仓库的后续开发者与 AI 助手。文中**不包含**任何个人域名、内网 IP、账号、Cookie 或本地绝对路径。
> 版本：`0.1.0` | 状态：可运行、已通过 mock 自动化测试与真实 B 站合集端到端验证。

---

## 1. 项目定位与当前状态

`bilibili-subtitle` 是一个轻量级 **B 站合集 / 系列 / 单视频多 P 字幕批量提取 Web 服务**。

- **技术栈**：Python `>=3.11`（测试环境 `3.12.16`）、`uv`、FastAPI、Uvicorn、HTTPX、SQLite（WAL 模式）、零构建原生静态前端（HTML/CSS/JS）。
- **核心边界**：
  - 首版**仅提取 B 站官方 / 人工 / AI 字幕**，**不**下载音视频、**不**内置本地 ASR 转写。
  - 首版**不支持**收藏夹（`favlist` / `medialist`）、UP 主全部投稿（`space/{mid}/video`）、番剧（`bangumi`）与课堂（`cheese`）。
  - **合规底线**：绝不绕过验证码、滑块、登录墙、`412`/`429` 或风控限制。
- **已验证状态**：
  - `uv run pytest -v`：**39/39 通过**（含纯核心单测与全流程 mock API 测试）。
  - `node --check static/app.js`：通过；代码零 `innerHTML` / `outerHTML` / `document.write`。
  - 真实 B 站合集端到端验证：在配置有效登录 Cookie 后，某包含 8 集视频的合集已成功提取 **8/8 集、共 48 条字幕轨**（含中文 AI 字幕）。

---

## 2. 目录结构与模块职责

```text
bilibili-subtitle/
├── README.md                    # 对外说明与快速启动
├── HANDOFF.md                   # 本文档（面向后续开发/AI 交接）
├── pyproject.toml               # uv 依赖与 pytest 配置（pythonpath = ["."]）
├── uv.lock                      # 锁文件
├── .gitignore                   # 忽略 data/, DESIGN.md, *.db*, .env, *cookie*, *state*.json 等
├── deploy/
│   └── bilibili-subtitle.service  # systemd --user 服务模板（使用 %h，无硬编码用户名）
├── app/
│   ├── __init__.py              # __version__ = "0.1.0"
│   ├── config.py                # Settings、环境变量读取、0700 目录与 0600 Cookie 原子读写
│   ├── db.py                    # SQLite WAL 建表、CRUD、字幕全文检索、job_events 回放
│   ├── worker.py                # 串行单并发任务队列、抖动限速、取消/暂停、SSE 广播
│   ├── main.py                  # FastAPI 路由、安全响应头 middleware、SSE、ZIP 导出、静态托管
│   ├── core/                    # 【纯计算、无 IO、零第三方依赖】
│   │   ├── __init__.py
│   │   ├── url_parser.py        # 链接分类、ID 提取、分享文本识别与 SSRF 白名单判定
│   │   ├── cookie_parser.py     # 5 格式 Cookie 解析、字段校验、SHA-256 指纹、脱敏与日志打码
│   │   └── subtitle_format.py   # AI 轨识别、轨道优先级排序、归一化与多格式渲染/文件名清洗
│   └── bilibili/
│       ├── __init__.py
│       ├── wbi.py               # WBI mixin_key 置换表、enc_wbi 签名与 TTL 异步锁缓存
│       ├── client.py            # 原生 API 客户端（短链逐跳解析、nav、合集/系列/视频、player/wbi/v2）
│       └── ytdlp_fallback.py    # yt-dlp -J --skip-download 元数据兜底（临时 0600 cookies 文件）
├── static/
│   ├── index.html               # 无内联脚本/样式页面骨架
│   ├── styles.css               # 响应式双栏布局样式
│   └── app.js                   # 纯 DOM API 状态管理、SSE 监听、预览切轨与 Cookie 弹窗
└── tests/
    ├── test_core_url.py         # URL 分类、边界与 SSRF 防护测试
    ├── test_core_cookie.py      # 5 格式 Cookie 解析、超限/空字节/HTML 拒绝、脱敏测试
    ├── test_core_subtitle.py    # 时间戳、轨道排序、格式渲染、文件名清洗与 00-index.md 测试
    └── test_api_mock.py         # 完整流程、短链 SSRF、multipart 上传、Last-Event-ID、fallback、auth/412 暂停、ai-zh 默认轨测试
```

---

## 3. 核心架构与数据流

### 3.1 两步抓取工作流

1. **解析选集（`POST /api/resolve`）**
   - `app.core.url_parser.parse_bilibili_input` 识别输入（支持直接粘贴分享文本、`BV` / `av`、`b23.tv`、`space.bilibili.com/{mid}/lists/{id}?type=season|series`、`collectiondetail`、`seriesdetail`、`www.bilibili.com/list/{mid}?sid={id}`）。
   - 若为 `b23.tv` 短链，`BilibiliClient.resolve_short_link` 以 `follow_redirects=False` 逐跳解析（最多 5 跳），每一跳都用 `is_allowed_bili_page_url` 校验域名白名单，命中非短链 B 站 URL 即停止。
   - 调用对应 API：
     - `season`：`GET /x/polymer/web-space/seasons_archives_list`（WBI 签名，分页 `page_size=30`）
     - `series`：`GET /x/series/series`（取标题）+ `GET /x/series/archives`（分页 `ps=30`, `sort=asc`）
     - `video`：`GET /x/web-interface/view`（展开全部 `pages[]`；若响应含 `ugc_season`，写入 `season_info` 供前端展示「一键展开整套合集」按钮）
   - 写入/更新 SQLite（保留已抓到的字幕，避免刷新选集覆盖历史成果）。

2. **后台串行抓取（`POST /api/jobs` + `GET /api/jobs/{id}/events`）**
   - `JobWorker` 使用单个 `asyncio.Task` + `asyncio.Queue` 严格串行（并发度 `1`），条目间等待 `random.uniform(min_delay_sec, max_delay_sec)`（默认 `0.8–1.8s`）。
   - 对每条视频调用 `client.fetch_video_subtitles(bvid, aid, cid)`：
     - 若 `cid <= 0`（合集/系列列表接口常不返回 `cid`），先调 `/x/web-interface/view` 补齐 `cid` 并回写数据库。
     - 调用 `/x/player/wbi/v2`（WBI 签名）；若遇 `code=-403` 自动强制刷新 WBI 密钥重试 1 次。
     - 遇 `AuthRequiredError` / `RateLimitError` **立即暂停任务**并写入 `paused_auth` / `paused_rate_limit`，绝不降级重试或调用 `yt-dlp`。
     - 若原生 API 返回空轨道或遭遇非认证/非风控的 `BiliError`，且 `enable_ytdlp_fallback=True`，尝试 `fetch_subtitles_via_ytdlp` 兜底；若兜底仍抛出认证/风控异常则立即暂停任务。
   - 所有事件同步写入 `job_events` 并推送给在线订阅队列；SSE 端点先订阅再回放 DB 历史事件（支持 `Last-Event-ID` Header 与 `?last_event_id=` 查询参数），杜绝丢事件与竞态。

3. **预览与导出**
   - 所有轨道按 `人工中字 (0) > AI 中字 (1) > 人工英文 (2) > AI 英文 (3) > 其他人工 (4) > 其他 AI (5)` 排序并保存，`is_default=1` 指向最高优先级轨道。
   - 支持单条导出（`srt` / `vtt` / `txt` / `md` / `json`）及合集 ZIP 流式导出（`SpooledTemporaryFile(max_size=16MB)` + `00-index.md` 统计汇总表 + 去重防冲突文件名 + RFC 5987 `Content-Disposition`）。

---

## 4. 关键协议坑与已修复问题（必读）

以下是实际联调中踩过并已验证的关键细节，后续修改切勿回退：

1. **`need_login_subtitle` 在 `data` 顶层，不在 `data.subtitle` 内！**
   - 真实 `/x/player/wbi/v2` 未登录响应形状为：
     ```json
     {
       "code": 0,
       "data": {
         "need_login_subtitle": true,
         "subtitle": { "subtitles": [], ... }
       }
     }
     ```
   - 早期版本仅检查 `data.subtitle.need_login_subtitle`，导致未配置 Cookie 时所有有 AI 字幕的视频被误标为 `no_subtitle`。
   - **当前实现**（`app/bilibili/client.py`）：同时检查 `data.get("need_login_subtitle") or subtitle_block.get("need_login_subtitle")`，在 `raw_tracks` 为空且 `need_login` 为真时直接抛出 `AuthRequiredError` 并区分「未导入 Cookie」与「Cookie 过期/缺 `SESSDATA`」。

2. **B 站未登录请求会隐藏 AI 字幕**
   - 实测匿名请求（即使通过 `/x/frontend/finger/spi` 带上 `buvid3` / `buvid4`，或调用非 WBI 的 `/x/player/v2`、`yt-dlp`），返回均为 `subtitles: []` + `need_login_subtitle: true`。
   - 需要包含有效 `SESSDATA` 的登录 Cookie 才能拿到中文 AI 字幕（`ai-zh`）。

3. **未登录 `nav` 接口返回 `code=-101` 但仍包含 `wbi_img`**
   - `BilibiliClient._fetch_nav_payload` 特意不对 `code=-101` 抛异常，确保游客态也能提取 WBI 密钥以完成合集/视频元信息解析。

4. **字幕 CDN 下载不得携带用户 Cookie**
   - `subtitle_url` 常见为协议相对地址 `//aisubtitle.hdslb.com/...`，需通过 `normalize_subtitle_url` 升级为 `https://` 并校验 `*.hdslb.com` / `*.bilibili.com` 白名单，且请求头**严禁**携带 `Cookie`。

5. **`yt-dlp` 传递 Cookie 不得走命令行参数**
   - `ytdlp_fallback.py` 在 `0700` 临时目录生成 `0600` Netscape `cookies.txt`，通过 `--cookies <path>` 传入并随 `TemporaryDirectory` 自动销毁，避免 `SESSDATA` 暴露在 `/proc/<pid>/cmdline`。
   - 诊断风控错误时匹配精确词（如 `http error 412`、`status 412`、`http error 429`），避免裸字符串 `"412"` 误伤视频编号。

6. **Cookie 变更时需失效 WBI 缓存**
   - `BilibiliClient._active_cookie()` 会比较 Cookie 内容是否变化，变化时自动 `self._wbi_cache.invalidate()`。

7. **`pytest` 模块导入路径**
   - `pyproject.toml` 已配置 `pythonpath = ["."]`，直接运行 `uv run pytest -v` 即可。

---

## 5. 纯核心层契约（`app/core/`）

`app/core/` 三个模块严格保持**无文件/网络/数据库 IO、无第三方依赖**：

| 模块 | 主要函数 | 关键不变量 |
| --- | --- | --- |
| `url_parser.py` | `parse_bilibili_input`, `is_allowed_bili_host`, `is_allowed_bili_page_url`, `is_allowed_short_link_url`, `normalize_subtitle_url` | 总函数不抛异常；`BV` 符合 `^BV[0-9A-Za-z]{10}$`；拒绝 `evilbilibili.com` / `bilibili.com.evil.com` / userinfo / 非 80/443 端口 / `file:` 等协议 |
| `cookie_parser.py` | `parse_cookie_file_bytes`, `parse_cookie_text`, `parse_cookie_header_pairs`, `inspect_cookie_metadata`, `compute_cookie_fingerprint`, `mask_cookie_preview`, `mask_nickname`, `redact_secrets` | 输入上限 `2 MB`、拒 NUL 字节与 HTML；键名满足 RFC token；后出现覆盖前者并保留首次出现顺序；脱敏输出绝不含原始值 |
| `subtitle_format.py` | `normalize_cues`, `is_ai_track`, `track_priority_key`, `sort_tracks`, `select_default_track_index`, `format_timestamp_ms`, `render_{srt,vtt,txt,markdown,json,index_markdown}`, `sanitize_filename`, `build_export_filename`, `make_snippet` | 恒有 `from >= 0`、`to >= from`、非空 `content`、无 NUL/CR；SRT 序号从 1 严格递增；文件名无 `/`, `\`, `..`, 控制字符且避开 Windows 保留名 |

> 若后续想对无 IO 纯函数做形式化验证或差分测试，可直接以 `app/core/` 为实验输入边界，无需改动 Web 层。

---

## 6. SQLite 数据模型

文件默认位于 `data/bilibili_subtitle.db`（父目录 `0700`，数据库文件及 `-wal`/`-shm` 每次连接结束收紧为 `0600`）：

- `collections`：`id`, `source_type` (`season`/`series`/`video`), `source_url`, `title`, `owner_mid`, `owner_name`, `external_id`, `total_videos`, `season_info_json`, `created_at`, `updated_at`
- `videos`：`id`, `collection_id`, `order_index`, `bvid`, `aid`, `cid`, `page_num`, `part_title`, `video_title`, `duration_sec`, `status` (`pending`/`fetched`/`no_subtitle`/`failed`/`skipped`), `error_message`, `selected_track_id`, `fetched_at` — `UNIQUE(collection_id, bvid, cid)`
- `subtitles`：`id`, `video_id`, `lan`, `lan_doc`, `is_ai`, `is_default`, `source` (`api`/`ytdlp`), `body_json` (`[{"from": float, "to": float, "content": str}]`), `plain_text`, `created_at` — `UNIQUE(video_id, lan)`
- `jobs`：`id`, `collection_id`, `status` (`queued`/`running`/`paused_auth`/`paused_rate_limit`/`cancelled`/`completed`/`failed`), `video_ids_json`, `total_count`, `done_count`, `success_count`, `no_subtitle_count`, `failed_count`, `last_error`, `created_at`, `updated_at`
- `job_events`：`id`, `job_id`, `event_type`, `payload_json`, `created_at`

服务启动时，`Database.init()` 会把因异常重启遗留为 `queued`/`running` 的任务自动置为 `cancelled`。

---

## 7. API 契约总览

| 方法与路径 | 功能 | 备注 |
| --- | --- | --- |
| `GET /api/health` | 健康检查 `{"status": "ok", "version": "..."}` | 反代 SSO 应豁免此路径 |
| `GET /api/cookie/status` | Cookie 配置状态、来源、指纹、脱敏预览、4 个认证字段完备度 | 绝不返回 Cookie 原值 |
| `POST /api/cookie` | 导入 Cookie（JSON `{"cookie_text": ...}` 或 multipart `file` ≤ 2 MB） | 自动识别 5 种格式并原子写 `0600` |
| `POST /api/cookie/verify` | 调用 `/x/web-interface/nav` 校验登录态 | 昵称脱敏返回（`uname_masked`） |
| `DELETE /api/cookie` | 删除本地 Cookie 文件 | 不影响只读 env 变量 `BILIBILI_COOKIE` |
| `POST /api/resolve` | `{"url": "..."}` 解析并入库 | 返回含 `videos[]` 与可选 `season_info` 的合集详情 |
| `GET /api/collections?q=` | 历史合集列表及统计 | 支持标题/UP/external_id 模糊过滤 |
| `GET /api/collections/{id}` | 合集详情、视频列表、轨道摘要、`latest_job` | — |
| `DELETE /api/collections/{id}` | 级联删除合集及其视频/字幕/任务 | — |
| `GET /api/videos/{id}` | 单视频详情与全部可用字幕轨完整内容 | 默认轨排首位 |
| `GET /api/search?q=&limit=` | 历史字幕全文与标题搜索 | 返回 `match_type` 与 `snippet` |
| `POST /api/jobs` | `{"collection_id", "video_ids?", "only_failed?"}` 发起抓取 | 返回 `201` 与任务对象 |
| `GET /api/jobs/{id}` | 查询任务状态 | — |
| `POST /api/jobs/{id}/cancel` | 请求温和取消 | 立即打断抖动睡眠 |
| `GET /api/jobs/{id}/events` | SSE 实时进度流 | 支持 `Last-Event-ID` / `?last_event_id=`；事件类型：`started`, `item_started`, `item_done`, `auth_required`, `rate_limited`, `cancelled`, `completed`, `failed` |
| `GET /api/videos/{id}/export?format=&lan=` | 单条下载 | `format`: `srt`/`vtt`/`txt`/`md`/`json` |
| `GET /api/collections/{id}/export.zip?format=&lan=` | 合集 ZIP 打包 | `format`: `srt`/`vtt`/`txt`/`md`/`json`/`all`，必含 `00-index.md` |

---

## 8. 环境变量与部署注意点

完整环境变量列表见 [README.md](README.md)。补充部署要点：

1. **反向代理 SSE**：务必禁用缓冲（Caddy：`flush_interval -1`；Nginx：`proxy_buffering off` + 长 `proxy_read_timeout`），响应头已自带 `X-Accel-Buffering: no`。
2. **公网访问鉴权**：应用本身**无内建登录鉴权**。任何能访问该页面的用户都可以操作已保存的 B 站 Cookie 状态与历史字幕，公网部署**必须**放在 SSO / 反向代理认证之后（仅放行 `/api/health`）。
3. **测试隔离**：`create_app(settings=..., client=..., fallback_fetcher=...)` 支持完整依赖注入，测试无需访问外网或污染 `data/`。
4. **安全响应头**：中间件对所有响应统一注入 `X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`X-Frame-Options: DENY` 及严格 `Content-Security-Policy`（无内联脚本与样式）。

---

## 9. 已知小瑕疵与后续可演进方向

- `HEAD /` 返回 `405`（FastAPI 默认仅给 `@app.get("/")` 注册 `GET`），不影响浏览器；可按需改用 `api_route("/", methods=["GET", "HEAD"])`。
- 浏览器访问 `/favicon.ico` 会产生 `404` 日志，可添加本地 SVG favicon 或 `data:` icon（当前 CSP `img-src 'self' data:` 已放行）。
- Starlette 测试客户端有一条关于 `httpx` 的弃用提示（`httpx2`），暂不影响功能。
- 可选扩展（均不在首版范围内）：
  - 对确认无官方/AI 字幕的条目，由用户手动触发调用外部 ASR CLI 转写。
  - 导出支持指定「仅双语/全部可用轨道」打包（目前每条视频在 ZIP 中导出选中轨或默认最佳轨）。
  - 对单条视频提供手动「单条重抓 / 强制覆盖」按钮。
  - 长列表搜索改为 SQLite FTS5 索引（当前为 `LIKE '%q%'`，个人百级合集量级足够快）。
  - 给 `static/app.js` 的 SSE / Cookie 流程补 Playwright 浏览器级 UI 冒烟测试。

---

## 10. 给下一个 AI 的硬性约束清单

修改本仓库时务必遵守：

1. **隐私与凭证红线**：绝不提交 `data/`、`*.db*`、`*cookie*`、`*state*.json`、`.env` 或含个人域名/路径的内部文档（如本地 `DESIGN.md`）；绝不在日志、异常消息、API 响应中回显 Cookie 原值或 `SESSDATA` 片段。
2. **前端 XSS 红线**：`static/app.js` 严禁引入 `innerHTML`、`outerHTML`、`document.write` 或内联事件处理器，所有动态节点统一使用 `el()` / `textContent`。改动后必须跑 `node --check static/app.js`。
3. **SSRF 与风控红线**：不要放宽 `app/core/url_parser.py` 的域名/端口/协议白名单；不要给字幕 CDN 请求附带 `Cookie`；不要移除 `412`/`429`/`-412`/`-352`/`-101`/`v_voucher`/`need_login_subtitle` 的立即暂停机制。
4. **分层边界**：不要在 `app/core/` 引入任何 IO 或第三方包导入。
5. **回归验证**：每次修改后运行 `uv run pytest -v && node --check static/app.js`，并确认没有意外泄露敏感信息。
