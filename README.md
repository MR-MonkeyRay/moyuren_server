# Moyuren Server

基于 FastAPI + Playwright 的摸鱼日历图片生成服务。定时汇总每日新闻、日历节气、节假日倒计时、大盘行情、金价与趣味文案，渲染为高分辨率日历长图并提供 API、RSS 与 Webhook 推送。

在线体验：https://api.monkeyray.net/api/v1/moyuren

| 杂志风格版（`template=moyuren`） | 棉花糖波普版（`template=moyuren_cute`） |
| :---: | :---: |
| <img src="example/moyuren_example.jpg" alt="杂志风格版摸鱼日历预览" width="380"> | <img src="example/moyuren_cute_example.jpg" alt="棉花糖波普版摸鱼日历预览" width="380"> |

## 核心特性与数据源

- **自动生成与多规格输出**：支持每小时（`hourly`）或每日定点（`daily`）定时渲染，也可通过 API 按需生成；支持多套 HTML 模板热加载，自动输出 JPEG、WebP 及指定宽度的缩略变体。
- **本土化日历与倒计时**：内置农历、二十四节气、法定调休补班识别、下班倒计时、可选发薪日倒计时及周/月/年进度条，自动随节日与四季切换配色主题。
- **多级容错与离线兜底**：内置本地子集字体，外部接口异常时自动切换公共实例、静态镜像或回退本地旧缓存，并在图片和 JSON 中如实标记数据新鲜度。
- **多渠道分发与运维能力**：提供统一查询 API、静态图片托管、RSS 2.0 订阅源、[Cloudflare Pages 静态发布](#静态发布)、5 类平台生成通知（企业微信 / 飞书 / 钉钉 / Telegram / 通用 Webhook）及 Prometheus 监控指标。

| 内容模块 | 数据来源与容错回退 |
| --- | --- |
| 每日新闻 | [60s-api](https://60s.viki.moe) → [60s 公共实例](https://docs.60s-api.viki.moe/7306811m0) → 静态镜像（含 `network.ghproxy_urls` 加速），按内容日期保留较新数据 |
| 趣味文案、疯狂星期四、金价 | [60s-api](https://60s.viki.moe) → [60s 公共实例](https://docs.60s-api.viki.moe/7306811m0) → 本地日缓存降级 |
| 农历、节气、黄历宜忌 | [tyme4py](https://github.com/6tail/tyme4py)（纯本地计算） |
| 法定节假日与调休补班 | [holiday-cn](https://github.com/NateScarlet/holiday-cn) 年度数据缓存，结合公历/农历常见节日合并倒计时 |
| 大盘指数 | [东方财富](https://www.eastmoney.com) 行情接口 + [exchange_calendars](https://github.com/gerrymanoim/exchange_calendars) 交易日历判定 |
| 每日英语 | [ECDICT](https://github.com/skywind3000/ECDICT) 本地 SQLite 词典 + `random-word-api.herokuapp.com`（接口连续失败后自动改由本地词典抽词） |

## 快速开始

### Docker Compose 部署（推荐）

在仓库根目录启动（自动读取根目录 `.env` 并将缓存挂载到 `./cache`）：

```bash
docker compose --project-directory . -f deploy/compose.yaml up -d
```

> 后续执行 `pull`、`logs`、`down` 时同样建议带上 `--project-directory . -f deploy/compose.yaml`，确保路径与项目名一致。

无需改动 `compose.yaml`，在仓库根目录新建 `.env` 即可调整最常用的运行参数：

| `.env` 变量 | Compose 默认值 | 用途说明 |
| --- | --- | --- |
| `SERVER_PORT` | `8000` | 服务监听端口与宿主机映射端口 |
| `SERVER_HOST` | `0.0.0.0` | 容器内监听地址 |
| `SERVER_BASE_DOMAIN` | `http://127.0.0.1:8000` | 生成图片 URL、RSS 链接与 Webhook 推送使用的外部访问根地址 |
| `SCHEDULER_MODE` | `hourly` | 定时生成模式：`hourly`（每小时）或 `daily`（按固定时刻） |
| `SCHEDULER_MINUTE_OF_HOUR` | `0` | `hourly` 模式下每小时触发的分钟数（`0`–`59`） |
| `SCHEDULER_DAILY_TIMES` | `["06:00"]` | `daily` 模式下的每日触发时刻（JSON 数组，按业务时区计算） |
| `CACHE_RETAIN_DAYS` | `30` | 历史图片与数据文件保留天数 |
| `OPS_API_KEY` | 空（禁用） | 运维接口 Bearer 密钥；留空时所有 `/api/v1/ops/*` 请求返回 `401` |
| `LOGGING_LEVEL` | `INFO` | 日志级别（`DEBUG` / `INFO` / `WARNING` / `ERROR` / `CRITICAL`） |
| `LOGGING_FILE` | 空（仅标准输出） | 容器内日志文件路径；默认留空，直接通过 `docker logs` 查看 |

如需调整数据源、渲染质量或开启 Webhook 通知，可取消 `deploy/compose.yaml` 中 `./config.yaml:/app/config.yaml:ro` 的挂载注释，或在 `environment` 下补充任意 `MOYUREN_<组>_<字段>` 环境变量。

**容器权限与本地构建说明**：
- 容器默认由 `tini` 引导入口脚本以 `root` 启动，自动修正 `/app/cache` 与 `/app/logs` 属主后通过 `gosu` 降权至 `appuser`（默认 UID/GID `1000:1000`，构建时可通过 `--build-arg UID=... --build-arg GID=...` 修改）运行。
- 若显式传入 `--user` 以非 root 身份直接启动容器，入口脚本会跳过 `chown`，请提前在宿主机执行 `mkdir -p cache logs && sudo chown -R <UID>:<GID> cache logs`。
- 本地构建镜像：`docker build -f docker/Dockerfile -t moyuren-server:local .`

### 本地源码运行

环境要求：Python >= 3.12（CI 与官方镜像使用 Python 3.14 / Debian trixie）及 Playwright Chromium 系统依赖。

```bash
# 请在仓库根目录执行（config.yaml 与 templates/ 默认基于当前工作目录解析）
pip install -r requirements.txt
playwright install chromium
uvicorn app.main:app --reload
```

启动后默认访问地址：`http://127.0.0.1:8000`（交互式接口文档见 `/docs`）。

## API 使用指南

### 接口一览

| 方法 | 路径 | 鉴权 | 说明 |
| --- | --- | --- | --- |
| `GET` / `HEAD` | `/api/v1/moyuren` | 无 | 核心接口：获取摸鱼日历图片、图片链接、JSON 元数据/详情或纯文本摘要 |
| `GET` | `/api/v1/templates` | 无 | 获取可用模板列表及当日对应图片 URL |
| `GET` / `HEAD` | `/api/v1/feed.xml` | 无 | 最近每日日历图片的 RSS 2.0 订阅源（`feed.enabled=true` 时开启） |
| `GET` / `HEAD` | `/static/{filename}` | 无 | 直接访问生成的静态图片与缩略变体文件 |
| `POST` | `/api/v1/ops/generate` | Bearer | 手动触发全模板生成 |
| `POST` | `/api/v1/ops/cache/clean` | Bearer | 手动清理过期数据、图片与渲染资源缓存 |
| `POST` | `/api/v1/ops/templates/preview` | Bearer | 模板开发预览（直接返回 JPEG 字节流，不污染线上缓存） |
| `GET` / `HEAD` | `/healthz` | 无 | 存活探针，固定返回 `{"status": "ok"}` |
| `GET` / `HEAD` | `/readyz` | 无 | 就绪探针，返回 `{"status": "ready"\|"degraded"\|"not_ready", "checks": {...}}` |
| `GET` / `HEAD` | `/metrics` | 可选 Bearer | Prometheus 指标（`metrics.enabled=true` 时启用，不在 OpenAPI 中公开） |
| `GET` | `/docs`、`/redoc`、`/openapi.json` | 无 | Swagger UI、ReDoc 与 OpenAPI 规范文档 |

### 获取摸鱼日历（`GET /api/v1/moyuren`）

| 查询参数 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `encode` | string | `json` | 返回类型：`json`（元数据/详情）、`image`（图片二进制）、`url`（纯文本图片地址）、`text`、`markdown` |
| `date` | string | 业务时区今天 | 指定日期 `YYYY-MM-DD`；当天数据缺失时自动按需生成，历史日期只读不补图 |
| `template` | string | 当日首项 | 模板名称；未传时取该日 `images` 映射首项（不受 `templates.default` 影响，切换模板请显式传参） |
| `detail` | boolean | `false` | 仅 `encode=json` 有效；设为 `true` 返回完整日历、新闻、行情、英语等业务数据 |
| `format` | `jpeg` / `webp` | `jpeg` | 仅 `encode=image` 或 `url` 有效；目标格式须已在 `templates.config.output_formats` 中启用 |
| `width` | 正整数 | 原图宽度 | 仅 `encode=image` 或 `url` 有效；从原图与已配置宽度中选取不小于该值的最小宽度（不放大原图） |

常用调用方式：

```bash
# 直接获取今日日历原图（嵌入网页 <img> 或机器人发图最常用）
curl -L "http://127.0.0.1:8000/api/v1/moyuren?encode=image" -o moyuren.jpg

# 获取指定模板的 WebP 缩略图地址（需先在配置中开启 webp 与对应 output_widths）
curl "http://127.0.0.1:8000/api/v1/moyuren?encode=url&template=moyuren_cute&format=webp&width=1200"

# 获取包含完整业务字段与数据新鲜度的详情 JSON
curl "http://127.0.0.1:8000/api/v1/moyuren?detail=true"
```

**响应结构要点**：
- **精简模式（默认 `encode=json`）**：返回 `date`、`updated`（显示时区写入时间 `YYYY/MM/DD HH:MM:SS`）、`updated_at`（毫秒时间戳）、`image`（主图 URL）及 `variants`（可用格式与像素宽度列表）。
- **详情模式（`encode=json&detail=true`）**：在精简字段基础上增加日历黄历、周末与节气信息、节假日倒计时、新闻、趣味文案、KFC 文案、`stock_indices`（行情全部获取失败且无缓存时返回 `items=[]`、`is_data_missing=true` 的占位对象，数据源禁用时为 `null`）、`gold_price`（含 `today_price`、`sell_price`、`unit` 及可选 `change_pct`、`yesterday_price`，不可用时为 `null`）、`daily_english`（或 `null`）、`payday`（未启用时为 `null`）以及数据新鲜度标记：
  - `is_stale`：新闻源日期早于生成业务日，或任一数据源回退了过期缓存时为 `true`（图片底部也会同步提示）。
  - `source_date`：新闻源自身标注的日期（`YYYY-MM-DD`，未知时为 `null`）。
  - 完整字段定义见 [`MoyurenDetailResponse`](app/models/schemas.py)，真实返回样例可参考 `example/detail_*.json`。
- **文本与图片变体说明**：API 的 `encode=text` / `markdown` 返回日期、更新时间与图片链接三行摘要；`format` / `width` 传给非 `image`/`url` 模式会返回 `400 API_7003`；请求历史日期的 `image`/`url` 时若磁盘原图已清理则返回 `404 STORAGE_4003`。

### 模板列表与 RSS 订阅

- **`GET /api/v1/templates`**：返回 `{"data": [...]}`，每项包含模板 `name`、`description`、当日已生成的 `image` URL（未生成时为 `null`，不触发渲染）、`show_daily_english` 和 `show_news`。
- **`GET /api/v1/feed.xml`**：按日期倒序输出每日日历图片的 RSS 2.0 订阅源。
  - `template`：默认取 `templates.default`（未配置时回退首个模板），未知模板返回 `404 API_7004`。
  - `limit`：返回条数（`1`–`feed.max_items`，默认 `feed.max_items`）。
  - 仅收录当日数据中含有该模板记录的日期；若磁盘原图缺失仍保留文字条目（省略 `<enclosure>`）。

### 运维与模板预览接口（`POST /api/v1/ops/*`）

所有运维接口仅接受 `POST`，需携带请求头 `Authorization: Bearer <ops.api_key>`（`ops.api_key` 为空时统一返回 `401 AUTH_6001`），响应均带 `Cache-Control: no-store`：

- **手动触发生成 `POST /api/v1/ops/generate`**：无参数，执行全模板生成并返回 `{"data": {"date", "results", "total_templates", "images"}}`。部分模板失败仍返回 `200`，全部失败返回 `500 GENERATION_5001`。
- **清理过期缓存 `POST /api/v1/ops/cache/clean`**：可选查询参数 `?keep_days=30`（正整数，默认取 `cache.retain_days`），清理 `data/`、`images/`、`render_resources/` 下的过期文件与超额同日旧图，返回 `{"data": {"deleted_files", "freed_bytes", "oldest_kept", "pruned_images"}}`。
- **模板实时预览 `POST /api/v1/ops/templates/preview`**：专为编写/调试模板设计，直接返回 `image/jpeg`，**不发起外部数据请求、不改写线上缓存或每日 JSON、不触发通知**：
  - `template`（必填）：已发现的模板名称。
  - `date`（可选）：`YYYY-MM-DD`，默认业务时区今天，固定按该日 `09:00` 计算下班倒计时与进度。
  - `data`（可选）：`cached`（默认，只读本地磁盘日缓存：新闻要求缓存日期与预览日一致，节假日按预览日重算倒计时，其余日缓存复用最近落盘值；缺失项与股票行情回退内置样例）或 `sample`（完全使用与日期绑定的确定性离线样例数据）。

```bash
curl -X POST http://127.0.0.1:8000/api/v1/ops/templates/preview \
  -H "Authorization: Bearer $MOYUREN_OPS_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"template":"moyuren","data":"sample","date":"2026-10-29"}' \
  --output /tmp/moyuren-preview.jpg
```

<details>
<summary>HTTP 缓存机制、就绪探针、Prometheus 指标与错误码参考</summary>

#### HTTP 缓存与条件请求
- `/api/v1/moyuren` 当天响应头为 `public, max-age=300, must-revalidate`，历史日期为 `public, max-age=31536000, immutable`；`/api/v1/feed.xml` 与 `/api/v1/templates` 为 `public, max-age=300, must-revalidate`。
- `/api/v1/moyuren`（当天与历史日期）与 `/api/v1/feed.xml` 均返回 `ETag` 与 `Last-Modified` 并支持 `304 Not Modified`；其中 `/api/v1/moyuren` 的 `encode=image` / `url` 请求在 `ETag` 中编码了图片格式与实际输出宽度，仅响应 `If-None-Match`（忽略单独携带的 `If-Modified-Since`，防止不同规格变体串用缓存）。
- 当天按需生成等待跨进程锁超过 5 秒、等待共享任务超过 90 秒、命中最近一次生成失败的冷却期（`templates.config.generation_failure_cooldown_sec`，默认 60 秒），或并发预览等待超过 `ops.preview_wait_timeout_sec`（默认 2 秒）时，返回 `503 GENERATION_5002` 并附带 `Retry-After` 响应头。

#### 就绪探针 `GET /readyz`
检查 `config`、`cache_dir`、`startup`（后台预热状态）、`today_data` 与 `browser` 五项：启动未完成或配置/目录异常时返回 `503 not_ready`；启动任务结束后即使预热失败或浏览器尚未拉起也返回 `200 degraded`（避免外部数据源波动导致容器被编排器摘除，后续请求仍可按需生成自愈）；全部就绪返回 `200 ready`。

#### Prometheus 指标（`GET /metrics`）
指标在进程内始终采集，开启 `metrics.enabled=true` 后暴露 `/metrics`（若配置 `metrics.auth_token` 则需 `Authorization: Bearer <token>`）：

| 指标名 | 标签 | 含义 |
| --- | --- | --- |
| `moyuren_generation_duration_seconds` | `result=success\|partial\|failure` | 单次共享生成任务总耗时（部分模板成功记 `partial`） |
| `moyuren_render_duration_seconds` | `template` | 单个模板渲染耗时（含失败尝试） |
| `moyuren_source_fetch_total` | `source`, `result=cache\|fresh\|stale\|failed` | 各数据源命中有效缓存、成功拉新、旧缓存降级、失败/占位计数 |
| `moyuren_notify_total` | `webhook`, `result=success\|failure\|skipped` | 各 Webhook 推送结果计数（重试不重复累加） |
| `moyuren_instance_consecutive_failures` | `endpoint` | 公共实例（仅保留 `scheme://host[:port]`）当前连续失败次数 |
| `moyuren_instance_cooling_down` | `endpoint` | 公共实例是否处于冷却降级期（`0` / `1`） |
| `moyuren_build_info` | `version` | `version` 标签为应用版本号（如 `0.18.3`），指标值恒为 `1` |

#### 错误响应与常见错误码
业务异常统一返回 `{"error": {"code": "...", "message": "..."}}`；参数类型/范围校验失败返回 FastAPI 标准 `422 {"detail": [...]}`；未启用端点（`/metrics`、`/api/v1/feed.xml`）或不存在的路由/静态文件返回 `404 {"detail": "..."}`。

| HTTP 状态码 | 错误码 | 触发场景 |
| --- | --- | --- |
| `400` | `API_7001` | `date` 日期格式非法 |
| `400` | `API_7002` | `encode` 参数取值不支持 |
| `400` | `API_7003` | 请求参数组合非法（如非图片模式传 `format`/`width`、请求未启用的图片格式、`keep_days <= 0`） |
| `401` | `AUTH_6001` | 缺少 Bearer 令牌、密钥不匹配或 `ops.api_key` 未配置 |
| `404` | `API_7004` | 指定的模板不存在 |
| `404` | `API_7005` | 请求的历史或未来日期无对应数据文件 |
| `404` | `STORAGE_4003` | 当天无可用模板图片，或请求历史 `image`/`url` 时磁盘原图已缺失 |
| `400` / `500` | `STORAGE_4002` | 图片文件名路径非法（`400`），或每日 JSON 读取/结构校验失败（`500`） |
| `500` | `RENDER_3003` | 无法解析原图尺寸以生成缩略变体 |
| `500` | `GENERATION_5001` | 图片生成或模板预览渲染失败 |
| `500` | `OPS_8001` | 缓存清理执行异常 |
| `500` | `INTERNAL_9001` | 未捕获的服务端内部异常 |
| `503` | `GENERATION_5002` | 生成锁/预览锁繁忙，或按需生成处于失败冷却期（`Retry-After`：锁繁忙时查询接口 5s、手动生成 10s、模板预览 2s；失败冷却时为剩余冷却秒数向上取整且至少 1s） |

</details>

## 配置指南

主配置文件为 [`config.yaml`](config.yaml)，完整校验规则见 `app/core/config.py`。

### 环境变量覆盖规则与示例

1. **生效优先级**：进程环境变量 > 工作目录 `.env` > `config.yaml` > 模型默认值。
2. **命名映射**：统一使用 `MOYUREN_<配置组>_<字段名>`（不区分大小写，仅按组名后的第一个 `_` 切分，例如 `MOYUREN_CACHE_MAX_IMAGES_PER_TEMPLATE_PER_DAY`）。
3. **复杂类型写法**：嵌套对象与列表传 JSON 字符串（对象合并字段，列表整体替换），例如覆盖定时策略、运维密钥与多规格输出：

```bash
export MOYUREN_SCHEDULER_MODE=daily
export MOYUREN_SCHEDULER_DAILY_TIMES='["06:00","18:00"]'
export MOYUREN_OPS_API_KEY='replace-with-your-secret-key'
export MOYUREN_TEMPLATES_CONFIG='{"output_formats":["jpeg","webp"],"output_widths":[800,1200],"payday":{"enabled":true,"day_of_month":15}}'
uvicorn app.main:app
```

### 生成成功通知（Webhook）

将 `notify.enabled` 设为 `true` 并配置 `notify.webhooks` 后，每次实际生成出新图片会在后台推送到对应平台（复用缓存或共享任务搭车请求不会重复推送，推送失败不影响主流程）。

> **注意**：请确保 `server.base_domain` 已设为外部接收端可访问的公网地址（推送消息中的图片链接由 `server.base_domain + /static/<filename>` 拼接）。此外，只要 `notify.webhooks` 中配置了条目，其 `url_env` / `secret_env` 指定的**进程环境变量**（不从 `.env` 文件读取）在服务启动时就会强制校验，即使 `notify.enabled=false` 也必须已导出。

| 平台 / `type` | `url_env` 地址格式示例 | 推送样式与签名支持 |
| --- | --- | --- |
| 企业微信 / `wecom` | `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=<key>` | 图文卡片（标题、农历/过期摘要与日历大图），无签名字段 |
| 飞书 / `feishu` | `https://open.feishu.cn/open-apis/bot/v2/hook/<token>` | 富文本卡片与图片链接；可选 `secret` / `secret_env` 开启 HMAC 签名校验 |
| 钉钉 / `dingtalk` | `https://oapi.dingtalk.com/robot/send?access_token=<token>` | Markdown 消息内嵌日历图片；可选 `secret` / `secret_env` 自动拼接 URL 时间戳签名 |
| Telegram / `telegram` | `https://api.telegram.org/bot<token>` | 调用 `/sendPhoto` 发送图片与说明文字（必填 `chat_id`，支持数字 ID 或 `@channel`） |
| 通用 Webhook / `generic` | `https://hooks.example.com/moyuren` | POST JSON（`event`、`date`、`template`、`image_url`、`updated_at`、`is_stale`）；配置密钥时附带 `X-Moyuren-Timestamp` 与 `X-Moyuren-Signature: sha256=<HMAC(timestamp.body)>` |

- **去重与重试**：`notify.once_per_day=true`（默认）时按“业务日期 + Webhook 名称 + 模板”记录到 `<cache_dir>/notify_state.json`，同一天发成功过便不再重发；网络传输异常（含超时）或 HTTP 5xx 自动重试一次，日志与异常信息自动脱敏隐藏 Token 与密钥。

<details>
<summary>完整配置参考（核心参数、渲染与主题、数据源、白名单与缓存目录）</summary>

#### 1. 顶层配置项（`config.yaml` 中 `server`、`paths`、`scheduler`、`cache`、`templates`、`data_sources`、`logging` 为必填段）

| 配置项 | 模型默认值（YAML 差异注明） | 环境变量 | 说明 |
| --- | --- | --- | --- |
| `server.host` | 必填（YAML: `0.0.0.0`） | `MOYUREN_SERVER_HOST` | 供 `docker-entrypoint.sh` 读取；本地直接运行 `uvicorn` 时以命令行 `--host` 为准 |
| `server.port` | 必填（YAML: `8000`） | `MOYUREN_SERVER_PORT` | 同上，本地运行以 `uvicorn --port` 为准 |
| `server.base_domain` | 必填（YAML: `http://127.0.0.1:8000`） | `MOYUREN_SERVER_BASE_DOMAIN` | 图片链接、RSS 与 Webhook 通知的公开 URL 前缀 |
| `paths.cache_dir` | `cache` | `MOYUREN_PATHS_CACHE_DIR` | 缓存与生成产物根目录 |
| `scheduler.mode` | `daily`（YAML: `hourly`） | `MOYUREN_SCHEDULER_MODE` | `hourly`（按整点分钟触发）或 `daily`（按 `daily_times` 触发）；均基于 `timezone.business`，允许 300 秒迟到容忍且同任务单实例运行 |
| `scheduler.daily_times` | `["06:00"]` | `MOYUREN_SCHEDULER_DAILY_TIMES` | `daily` 模式触发时刻列表（`HH:MM`），不能为空 |
| `scheduler.minute_of_hour` | `0` | `MOYUREN_SCHEDULER_MINUTE_OF_HOUR` | `hourly` 模式触发分钟数（`0`–`59`） |
| `cache.retain_days` | `30` | `MOYUREN_CACHE_RETAIN_DAYS` | 历史数据与图片保留天数（正整数） |
| `cache.max_images_per_template_per_day` | `3` | `MOYUREN_CACHE_MAX_IMAGES_PER_TEMPLATE_PER_DAY` | 单模板单日最多保留的原始 JPEG 组数（当日 JSON 正在引用的图片优先保留） |
| `ops.api_key` | `""` | `MOYUREN_OPS_API_KEY` | 运维接口密钥；留空禁用全部 `/api/v1/ops/*` 端点 |
| `ops.preview_wait_timeout_sec` | `2.0` | `MOYUREN_OPS_PREVIEW_WAIT_TIMEOUT_SEC` | 模板预览单进程串行锁最大等待秒数 |
| `metrics.enabled` | `false` | `MOYUREN_METRICS_ENABLED` | 是否注册 `/metrics` 端点 |
| `metrics.auth_token` | `""` | `MOYUREN_METRICS_AUTH_TOKEN` | 非空时访问 `/metrics` 须携带 `Authorization: Bearer <token>` |
| `feed.enabled` | `true` | `MOYUREN_FEED_ENABLED` | 是否启用 `/api/v1/feed.xml`（关闭时返回 `404`） |
| `feed.max_items` | `7` | `MOYUREN_FEED_MAX_ITEMS` | RSS 最大条目数（`1`–`60`） |
| `notify.enabled` | `false` | `MOYUREN_NOTIFY_ENABLED` | 是否启用生成成功通知（需同时配置非空 `webhooks`） |
| `notify.once_per_day` | `true` | `MOYUREN_NOTIFY_ONCE_PER_DAY` | 同一业务日内同一 Webhook + 模板仅推送一次 |
| `notify.triggers` | `["scheduled"]` | `MOYUREN_NOTIFY_TRIGGERS` | 允许触发通知的来源列表：`scheduled`、`manual`（手动/按需）、`startup` |
| `notify.timeout_sec` | `10.0` | `MOYUREN_NOTIFY_TIMEOUT_SEC` | 单次 Webhook 请求超时秒数 |
| `notify.webhooks` | `[]` | `MOYUREN_NOTIFY_WEBHOOKS` | Webhook 目标列表（含 `name`、`type`、`url`/`url_env`、`secret`/`secret_env`、`chat_id`、`templates`） |
| `logging.level` | `INFO` | `MOYUREN_LOGGING_LEVEL` | 日志级别（同时接管 `uvicorn` 日志输出） |
| `logging.file` | `""`（YAML: `logs/app.log`） | `MOYUREN_LOGGING_FILE` | 日志文件路径；空字符串表示仅输出到标准输出 |
| `logging.max_bytes` | `10485760` | `MOYUREN_LOGGING_MAX_BYTES` | 单个日志文件轮转体积上限（默认 10 MiB，正整数） |
| `logging.backup_count` | `5` | `MOYUREN_LOGGING_BACKUP_COUNT` | 保留的历史滚动日志文件数（`>= 0`） |
| `timezone.business` | `Asia/Shanghai` | `MOYUREN_TIMEZONE_BUSINESS` | 业务日期判定与定时调度时区（支持 IANA 名称或 `UTC+8` 偏移） |
| `timezone.display` | `local` | `MOYUREN_TIMEZONE_DISPLAY` | `updated` 等展示时间所使用的时区（额外支持 `local` 宿主本地时区） |
| `network.proxy_url` | `null` | `MOYUREN_NETWORK_PROXY_URL` | HTTPX 与 Chromium 共用出站代理；仅支持 `http://[user:pass@]host[:port]` 或无认证 `socks5://host[:port]`（不支持 `https://` 代理协议或带路径/参数） |
| `network.ghproxy_urls` | `[]`（YAML: `["https://ghfast.top/"]`） | `MOYUREN_NETWORK_GHPROXY_URLS` | GitHub 资源加速前缀列表（无 query/fragment 的 HTTP(S) URL） |
| `instances.list_url` | `null`（YAML 启用官方列表） | `MOYUREN_INSTANCES_LIST_URL` | 60s 公共实例 Markdown 在线发现文档地址（6 小时缓存，`null` 关闭自动发现） |
| `instances.urls` | `null` | `MOYUREN_INSTANCES_URLS` | 手动指定的优先实例基地址列表（优先于自动发现结果） |
| `instances.allowlist` | `null` | `MOYUREN_INSTANCES_ALLOWLIST` | 自动发现实例域名白名单（裸域名精确匹配自身，`*.example.com` 匹配子域名；`null` 不过滤，`[]` 全部拒绝） |
| `templates.default` | `null`（YAML: `moyuren`） | `MOYUREN_TEMPLATES_DEFAULT` | 渲染兜底与 RSS 默认模板（注意 `/api/v1/moyuren` 未传参时取当日 `images` 首项） |
| `templates.dir` | `templates` | `MOYUREN_TEMPLATES_DIR` | HTML 模板所在目录 |
| `templates.hot_reload` | `true` | `MOYUREN_TEMPLATES_HOT_RELOAD` | 是否自动监测模板目录文件变更并热更新列表 |
| `templates.hot_reload_interval_sec` | `5.0` | `MOYUREN_TEMPLATES_HOT_RELOAD_INTERVAL_SEC` | 热加载目录检查节流间隔（秒） |
| `templates.config` | 见下表 | `MOYUREN_TEMPLATES_CONFIG` | 全局渲染、字体、主题、发薪日与文本长度限制配置对象 |
| `data_sources` | 必填列表 | `MOYUREN_DATA_SOURCES` | 数据源配置列表（同 `type` 不可重复；未配置 `holiday` 时自动补入默认节假日源） |

#### 2. 渲染、主题与文本限制（`templates.config.*`）

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `device_scale_factor` / `jpeg_quality` | `3` / `100` | 渲染像素缩放倍数与 JPEG 质量（`1`–`100`），可被单个模板的 HTML meta 覆盖 |
| `max_concurrent_renders` | `2` | 多模板生成时的最大并发渲染页面数（`1`–`8`） |
| `generation_failure_cooldown_sec` | `60` | 按需生成失败后的单模板冷却秒数（`0`–`3600`，`0` 表示禁用；定时、启动与 ops 手动触发不受限） |
| `output_formats` / `output_widths` / `webp_quality` | `["jpeg"]` / `[]` / `85` | 图片输出格式（必含 `jpeg`，可选 `webp`）、额外缩略宽度（绝对像素，仅生成小于原图的尺寸）及 WebP 质量 |
| `local_fonts_dir` / `remote_font_fallback` / `use_china_cdn` | `"templates/fonts"` / `true` / `true` | 本地 WOFF2 字体目录、缺字时是否回退加载 Google Fonts，以及是否优先使用大陆字体镜像 |
| `work_end_time` | `"18:00"` | 下班倒计时目标时刻（`HH:MM`，按生成当时的业务时间快照计算） |
| `payday.{enabled,day_of_month,shift_weekend}` | `false` / `15` / `"before"` | 发薪日倒计时开关、每月发薪日（`1`–`31`，短月自动取月末）及遇周末调整策略（`before` 提前至周五 / `after` 顺延至周一 / `none`） |
| `themes.{enabled,festival_themes,season_themes}` | `true` / 春节·中秋·国庆映射 / `true` | 主题匹配优先级：法定休假区间 → 当日农/公历节日 → 除夕至元宵春节期 → 当前节气季节 → `default` |
| `remote_resource_cache_enabled` / `remote_resource_cache_ttl_sec` | `true` / `604800` | 远程渲染资源（如回退字体）磁盘缓存开关及有效期（秒） |
| `remote_resource_timeout_sec` / `page_load_timeout_sec` / `font_ready_timeout_sec` | `5.0` / `10.0` / `2.0` | 远程资源下载、页面加载与截图、字体就绪等待各自的超时上限（`(0, 60]` 秒） |
| `render_timeout_sec` | `60.0` | 每个模板从创建页面到 JPEG 编码完成的总预算（`(0, 300]` 秒），正式生成和预览均适用。应大于各分项超时，并为重试留出余量；超时后的页面清理另计。 |
| `remote_resource_max_size_kb` / `remote_resource_max_redirects` | `5120` / `5` | 单个远程资源体积上限（`1`–`51200` KB）与最大重定向跳数（`0`–`20`，逐跳校验域名白名单） |
| `allowed_resource_hosts` | Google Fonts 四域名 | 允许加载远程 HTTP(S) 资源的裸域名白名单（自动放行其子域名；`[]` 禁用一切远程 HTTP(S) 资源，`data:`/`blob:` 不受限） |
| `text_limits.{news_item,news_items,fun_content,kfc_text,daily_english_definition,daily_english_translation,holiday_name}` | `120` / `15` / `300` / `300` / `200` / `200` / `20` | 外部文本截断字符上限（含末尾 `…`）与新闻最大条数，渲染与每日落盘 JSON 共用 |

#### 3. 数据源配置（`data_sources[]`）
每个数据源均支持 `enabled`（默认 `true`）与 `timeout_sec`（默认 `10` 秒，仓库 `config.yaml` 将趣味文案、KFC、股票、金价设为 `5` 秒）：
- `news`：`url`（必填）、`params`（可选查询参数字典）。
- `fun_content`：`endpoints` 非空列表，每项含 `name`（小写标识符）、`url`、`data_path`（点分取值路径）、`display_title`。
- `crazy_thursday` / `gold_price`：`url`（必填接口地址）。
- `holiday`：无需额外字段，自动拉取并缓存去年、当年与次年法定节假日安排。
- `stock_index`：`quote_url`、`fallback_quote_url`（主源失败时改用的腾讯行情接口，默认 `https://qt.gtimg.cn/q=`，留空禁用）、`secids`（含 `secid` 如 `"1.000001"`、`name`、`market` 及可选 `fallback_symbol`，`code` 由 `secid` 自动提取且不可重复；沪深指数、恒生与道琼斯自动对应备用源代码，其他境外指数需以 `fallback_symbol` 指定）、`market_timezones`（市场到时区映射）、`cache_ttl_sec`（内存缓存秒数，默认 `60`）。
- `daily_english`：`word_api_url`、`difficulty_range`（默认 `[3, 5]` 柯林斯星级）、`max_retries`（默认 `10`）、`api_failure_threshold`（默认 `3`，连续失败后直接从本地词典选词）及 `backend`（`type="sqlite"`、`db_path` 相对 `cache_dir` 拼接、`download_url`、可选 `checksum_sha256`）。

#### 4. 缓存目录结构与清理范围

```text
cache/
├── data/               # YYYY-MM-DD.json 每日汇总数据（随 retain_days 自动清理）
├── images/             # 各模板原始 JPEG 与缩略/WebP 变体（随 retain_days 与单日配额自动清理）
├── render_resources/   # 远程字体等渲染资源缓存（超 TTL 自动刷新，随 retain_days 自动清理）
├── daily/              # 新闻、趣味、KFC、金价、英语、节假日日级缓存与最近一次成功的股指行情（常驻复用，不随清理删除）
├── holidays/           # YYYY.json 法定节假日原始年度数据（常驻复用）
├── ecdict/             # ECDICT SQLite 词典数据库及初始化锁（常驻复用）
├── notify_state.json   # Webhook 每日去重记录与 .notify_state.lock（常驻复用）
└── .generation.lock    # 跨进程图片生成互斥锁
```

</details>

## 静态发布

仓库内置 GitHub Actions 工作流（`.github/workflows/publish-static.yml`），每 30 分钟运行 `scripts/publish_static.py` 生成默认 `moyuren` 模板的静态产物并推送到 [moyuren-pages](https://github.com/monkeyray/moyuren-pages)，由 Cloudflare Pages 托管于 https://moyuren.pages.dev：

| 站点路径 | 内容说明 |
| --- | --- |
| `/latest.{json,jpg,txt,md}` | 最新一期的完整数据、主图（含已启用变体）及带完整新闻/假期正文的纯文本与 Markdown |
| `/history.json` | 由发布工作流维护的可用历史日期倒序列表（默认保留最近 `KEEP_DAYS=30` 个日期目录） |
| `/{date}/data.{json,txt,md}`、`/{date}/moyuren.jpg` | 指定日期归档的数据与图片（变体以 `moyuren.*` 命名，并在 JSON 的 `image_variants` 字段列出） |

本地生成静态站点产物可执行：`python scripts/publish_static.py --output /tmp/moyuren-static --base-url https://moyuren.pages.dev`。

## 添加新模板

在 `templates/` 目录下新建文件名仅含字母、数字、下划线或连字符的 `.html` 文件，并在文件前 16,384 个字符的 `<head>` 内通过 `<meta>` 声明模板参数（省略项自动继承全局配置或默认开启）：

```html
<meta name="moyuren:description" content="清爽紧凑版摸鱼日历">
<meta name="moyuren:viewport-width" content="794">
<meta name="moyuren:viewport-height" content="1123">
<meta name="moyuren:device-scale-factor" content="3">
<meta name="moyuren:jpeg-quality" content="95">
<meta name="moyuren:show-kfc" content="true">
<meta name="moyuren:show-stock" content="true">
<meta name="moyuren:show-daily-english" content="true">
<meta name="moyuren:show-news" content="true">
```

模板使用 Jinja2 语法渲染，上下文字段可直接参考 `templates/moyuren.html` 与 `templates/moyuren_cute.html`。开启 `templates.hot_reload`（默认开启，每 5 秒检查一次目录变更）后，新增或修改模板无需重启服务，直接调用前文 `POST /api/v1/ops/templates/preview` 的 `sample` 模式即可秒级出图调试（若模板存在 meta 配置或编码错误，热加载会自动保留上一份正常模板列表）。

### 字体许可与重建

`templates/fonts/` 下的本地 WOFF2 子集字体均采用 SIL Open Font License 1.1（许可证全文见 `templates/fonts/licenses/`）。当模板新增了静态生僻字符或需更新子集范围时，可在安装开发依赖（含 `fonttools[woff]`）后执行：

```bash
python scripts/build_fonts.py --src /path/to/font-sources --out templates/fonts
```

## 开发与测试

代码架构与修改规范见 [AGENTS.md](AGENTS.md)。安装开发依赖后可在仓库根目录运行全套静态检查与单元测试：

```bash
pip install -r requirements.txt -r requirements-dev.txt
ruff check app tests scripts
mypy app scripts
coverage run -m pytest -m "not e2e" --tb=short
coverage report --fail-under=75
```

常用本地辅助脚本（位于 `scripts/`）：
- `python scripts/render_once.py`：拉取真实数据源并渲染全部已发现模板，更新本地 `cache/`（适合上线前真实出图验收）。
- `python scripts/render_test_scenarios.py --list` / `--scenario <名称>` / `--all`：基于真实底稿叠加构造覆盖项，渲染周末、节气、调休补班、假期、行情休市、疯狂星期四、降级模式等 11 类版式测试图（输出至 `cache/images/moyuren_test_*.jpg`，不改写每日 JSON）。
- `python scripts/publish_static.py --output <目录> --base-url <URL>`：本地生成静态站点目录结构。
- `python scripts/build_fonts.py --src <源字体目录> --out templates/fonts`：按模板与日历词表重新生成 WOFF2 子集字体与 `fonts.css`。

## 许可证

AGPL-3.0
