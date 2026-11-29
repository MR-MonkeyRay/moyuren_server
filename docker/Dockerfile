# ============================================
# 多阶段构建 - 依赖安装阶段
# ============================================
FROM python:3.12-slim-bookworm AS builder

WORKDIR /app

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# 复制依赖文件
COPY requirements.txt .

# 安装 Python 依赖到虚拟环境
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# ============================================
# 运行阶段
# ============================================
FROM python:3.12-slim-bookworm

# 支持自定义 UID/GID 以匹配宿主机用户（解决 bind mount 权限问题）
ARG UID=1000
ARG GID=1000

# Python 运行时优化（容器默认仅输出日志到 stdout，避免写满可写层及非默认 UID 权限异常）
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH="/opt/venv/bin:$PATH" \
    PLAYWRIGHT_BROWSERS_PATH=/app/.playwright \
    MOYUREN_LOGGING_FILE="" \
    TZ=Asia/Shanghai

# 创建用户 + 安装运行时依赖（合并为单层，预装 libatomic1 供 Playwright Node 驱动加载，引入 tini 回收僵尸子进程）
# hadolint ignore=DL3008
RUN set -eux; \
    (getent group ${GID} || groupadd -g ${GID} appuser); \
    useradd -l -u ${UID} -g ${GID} -m appuser; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        tini \
        ca-certificates \
        gosu \
        libatomic1 \
        procps \
        tzdata \
        fonts-dejavu-core \
        fonts-noto-color-emoji; \
    ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime; \
    echo "Asia/Shanghai" > /etc/timezone; \
    rm -rf /var/lib/apt/lists/*

# 设置工作目录
WORKDIR /app

# 从 builder 阶段复制虚拟环境
COPY --from=builder /opt/venv /opt/venv

# 安装 Playwright 浏览器及其系统依赖（放在 COPY 代码之前，提升缓存命中）
RUN playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*

# 复制启动脚本
COPY --chown=appuser:appuser docker/docker-entrypoint.sh /app/
RUN chmod +x /app/docker-entrypoint.sh

# 复制应用代码（使用 --chown 替代后续 chown -R）
COPY --chown=appuser:appuser . /app

# 创建挂载目录（entrypoint 会在运行时处理权限）
RUN mkdir -p /app/cache/data /app/cache/images /app/cache/holidays /app/cache/daily /app/cache/ecdict /app/logs /app/templates \
    && chown -R appuser:appuser /app/cache /app/logs /app/templates

# 暴露端口
EXPOSE 8000

# 健康检查（绕过环境代理，统一按 MOYUREN_SERVER_PORT -> SERVER_PORT -> 8000 解析端口）
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD python -c "import os,urllib.request; p=os.getenv('MOYUREN_SERVER_PORT') or os.getenv('SERVER_PORT') or '8000'; opener=urllib.request.build_opener(urllib.request.ProxyHandler({})); opener.open(f'http://127.0.0.1:{p}/healthz', timeout=5)" || exit 1

# 使用 tini 作为 PID 1 初始化进程引导启动脚本
ENTRYPOINT ["/usr/bin/tini", "-s", "--", "/app/docker-entrypoint.sh"]
