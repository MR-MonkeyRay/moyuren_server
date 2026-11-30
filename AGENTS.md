# 项目开发指引

摸鱼日历图片生成服务，要求 Python >= 3.12（CI 与容器镜像使用 Python 3.14），核心技术栈为 FastAPI、Playwright 与 Jinja2。
部署方式、API 用法与完整配置说明见 [README.md](README.md)；配置模型定义在 `app/core/config.py`（及 `config_*.py` 子模块），默认运行配置见 `config.yaml`。

## 代码结构与主流程

- **应用入口与依赖组装**：`app/main.py` 负责生命周期、探针、异常拦截与路由挂载；`app/core/bootstrap.py` 构建服务实例、注册定时任务并执行后台预热；`app/core/services.py` 提供 `app.state.services` 类型化依赖容器。
- **HTTP 接口层**：`app/api/v1/` 提供日历获取（`moyuren.py`）、RSS 订阅（`feed.py`）、模板列表（`templates.py`）与运维预览接口（`ops.py`）；`app/api/metrics.py` 按配置暴露 `/metrics`。新增路由统一在 `app/main.py` 注册。
- **数据计算与渲染链路**：外部数据源与缓存服务（`app/services/`）→ `compute.py` / `compute_helpers.py` 汇总业务数据并适配模板上下文 → `generator.py` 在单飞任务与跨进程文件锁内编排生成 → `renderer.py` 调用 Playwright 截图并由 `variants.py` 生成多规格变体；农历、节气、时区换算统一复用 `calendar.py`。
- **模板、脚本与测试**：`templates/` 存放 HTML 模板与本地 WOFF2 子集字体；`scripts/` 提供单次渲染、多场景版式测试、静态站点构建与字体子集生成脚本；`tests/` 按模块组织单元、集成与 E2E 测试。

## 代码与文档约定

- **类型与异常**：所有函数须具备完整类型注解；业务错误统一抛出 `app/core/errors.py` 中定义的异常子类，由全局异常处理器转换为标准响应。
- **配置读取**：新增可调参数统一收敛到 `app/core/config*.py`，禁止硬编码。环境变量使用 `MOYUREN_` 前缀，优先级为：进程环境变量 > `.env` > `config.yaml` > 模型默认值。
- **日志规范**：使用注入的 `logger`（禁止 `print`），格式化统一采用 `%` 惰性占位符（满足 Ruff `G004`），并对外部 Webhook URL、Bot Token 与密钥脱敏。
- **注释与文案语言**：代码注释、docstring、OpenAPI 描述与 CLI 帮助使用自然简明的中文，保留技术术语及 `Args:`、`Returns:`、`Raises:`、`Side Effects:`、`Attributes:` 英文段落标题。
- **Git 提交规范**：所有 commit message（含标题与正文）须使用英文并遵循 Conventional Commits（如 `feat(scope): ...`、`docs: ...`），跨模块或大范围改动应按职责拆分为独立的原子子提交。
- **字体子集字符边界**：`scripts/build_fonts.py` 会扫描 `templates/*.html` 全文（含 HTML/CSS 注释）、`app/services/calendar.py` 中的全部字符串字面量（含 docstring，不含 `#` 注释）及脚本内置 `_CALENDAR_NAMES` 来生成字体子集；改动上述位置的非 ASCII 字符会改变字体子集内容。
- **单一事实来源**：变更接口行为或配置项时，同步更新调用方、测试与 `README.md`；不在本文件中重复维护接口参数或配置默认值表。

## 核心业务不变量

- **时间快照与原子持久化**：单次生成流程共享同一个业务时间快照 `now`，严格区分业务时区（`timezone.business`）与展示时区（`timezone.display`），如实标记 `is_stale` / `source_date`；所有缓存与每日 JSON 必须经过跨进程锁保护与临时文件原子替换落盘。
- **运维与预览隔离**：`/api/v1/ops/*` 仅开放 `POST` 并强制 Bearer 鉴权。模板预览（`/api/v1/ops/templates/preview`）严禁发起外部数据请求、改写正式缓存/每日 JSON、触发通知、计入正式生成指标或抢占正式生成锁。
- **局部故障降级**：单个模板渲染失败、图片变体生成失败或 Webhook 推送失败不得阻断其余模板生成与主流程落盘；历史图片与每日 JSON 的兼容读取能力须保持向后兼容。
- **计算入口同步与视觉可访问性**：主题判定复用 `CalendarService`；修改 `DataComputer` 初始化参数时，须同步更新 `app/core/bootstrap.py`、`scripts/render_once.py`、`scripts/publish_static.py` 与 `scripts/render_test_scenarios.py` 四个入口。涨跌配色固定红涨绿跌，未知主题回退默认外观，新增主题配色须通过 WCAG AA 对比度测试。
- **时间格式约定**：API JSON 中的 `updated` 格式为 `YYYY/MM/DD HH:MM:SS`；HTML 模板内统一通过 `format_datetime` 过滤器渲染为 `YYYY-MM-DD HH:MM`。

## 本地验证

在仓库根目录安装运行与开发依赖后执行：

```bash
ruff check app tests scripts
mypy app scripts
coverage run -m pytest -m "not e2e" --tb=short
coverage report --fail-under=75
node --test .github/scripts/verify-ci-status.test.js
```

- 修改渲染管线或 HTML 模板后，额外运行 `python scripts/render_once.py` 或 `python scripts/render_test_scenarios.py --all` 人工核验出图效果；CI 端到端渲染门禁见 `.github/workflows/render-smoke.yml`。
- 模板 `<meta>` 声明与热加载机制见 [添加新模板](README.md#添加新模板)。
- 本地字体许可证与子集重建方式见 [字体许可与重建](README.md#字体许可与重建)，仅在确需扩充字符集时重建字体。
