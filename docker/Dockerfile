# ============================================
# 阶段 1：构建 Python 依赖虚拟环境
# ============================================
FROM python:3.14-slim-trixie AS builder

WORKDIR /app

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

COPY requirements.txt .

RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# ============================================
# 阶段 2：生成精简运行镜像
# ============================================
FROM python:3.14-slim-trixie

# 默认运行用户 UID/GID（可通过 --build-arg 调整以对齐宿主机挂载目录属主）
ARG UID=1000
ARG GID=1000

# 容器默认置空 MOYUREN_LOGGING_FILE，仅向 stdout 输出日志，避免撑满容器可写层或遇到挂载目录权限问题
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH="/opt/venv/bin:$PATH" \
    PLAYWRIGHT_BROWSERS_PATH=/app/.playwright \
    MOYUREN_LOGGING_FILE="" \
    TZ=Asia/Shanghai

# 创建运行账号并安装基础依赖：
# - tini：作为 PID 1 转发信号并回收 Chromium 子进程
# - gosu：在入口脚本修正挂载卷权限后安全降权至 appuser
# - libatomic1：Playwright 内置 Node 驱动运行必需库
# - fonts-dejavu-core / fonts-noto-color-emoji：基础西文兜底与彩色 Emoji 字体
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

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv

# 先安装 Chromium 及系统图形依赖，再复制业务代码，充分利用 Docker 构建层缓存
# 构建期禁用 Node V8 JIT 与 OpenSSL ARM 硬件指令探测，避免 QEMU arm64 跨架构构建触发 SIGILL
RUN NODE_OPTIONS="--jitless" OPENSSL_armcap=0 playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*

COPY --chown=appuser:appuser docker/docker-entrypoint.sh /app/
RUN chmod +x /app/docker-entrypoint.sh

COPY --chown=appuser:appuser . /app

# 预建运行时目录并赋权（挂载宿主机空目录时，入口脚本会在启动阶段再次修正属主）
RUN mkdir -p /app/cache/data /app/cache/images /app/cache/holidays /app/cache/daily /app/cache/ecdict /app/logs /app/templates \
    && chown -R appuser:appuser /app/cache /app/logs /app/templates

EXPOSE 8000

# 容器健康检查：显式绕过环境变量代理直连本机 /healthz，端口优先级与入口脚本一致
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD python -c "import os,urllib.request; p=os.getenv('MOYUREN_SERVER_PORT') or os.getenv('SERVER_PORT') or '8000'; opener=urllib.request.build_opener(urllib.request.ProxyHandler({})); opener.open(f'http://127.0.0.1:{p}/healthz', timeout=5)" || exit 1

# 由 tini 作为 PID 1 启动入口脚本（默认 root 修正目录属主后降权至 appuser 运行）
ENTRYPOINT ["/usr/bin/tini", "-s", "--", "/app/docker-entrypoint.sh"]
