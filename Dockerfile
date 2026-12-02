FROM python:3.11-slim-bookworm

LABEL org.opencontainers.image.title="workbuddy-signin-web" \
      org.opencontainers.image.description="WorkBuddy 签到与成长中心的 Web 控制台，支持定时、多账号与多渠道通知" \
      org.opencontainers.image.source="https://github.com/IceNoproblem/workbuddy-signin-web" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    APP_DIR=/app \
    DATA_DIR=/app/data \
    XDG_DATA_HOME=/app/data/xdg \
    CODEBUDDY_BIN=/usr/local/bin/codebuddy \
    WEB_PORT=8080 \
    LOG_RETENTION_DAYS=30 \
    TZ=Asia/Shanghai

# node 运行时、CodeBuddy CLI、下载工具、清理全部放进同一层：
# 分层文件系统下只有同层删除才真正省空间，跨层 rm 只是打白洞。
ARG TARGETARCH=amd64
ARG NODE_VERSION=22.14.0
ARG NODE_MIRROR=https://npmmirror.com/mirrors/node
ARG CODEBUDDY_VERSION=latest
ARG NPM_REGISTRY=https://registry.npmjs.org
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates tzdata curl xz-utils; \
    case "${TARGETARCH}" in \
      amd64) NODE_ARCH=x64 ;; \
      arm64) NODE_ARCH=arm64 ;; \
      *) NODE_ARCH="${TARGETARCH}" ;; \
    esac; \
    curl -fsSL "${NODE_MIRROR}/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${NODE_ARCH}.tar.xz" -o /tmp/node.tar.xz; \
    tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1; \
    rm -f /tmp/node.tar.xz; \
    npm install -g --no-fund --no-audit --registry=${NPM_REGISTRY} \
        @tencent-ai/codebuddy-code@${CODEBUDDY_VERSION}; \
    ln -sf ../lib/node_modules/@tencent-ai/codebuddy-code/bin/codebuddy /usr/local/bin/codebuddy; \
    ln -sf ../lib/node_modules/@tencent-ai/codebuddy-code/bin/codebuddy /usr/local/bin/cbc; \
    CLI_DIR=/usr/local/lib/node_modules/@tencent-ai/codebuddy-code; \
    rm -rf /root/.npm /tmp/* /usr/local/include \
           /usr/local/lib/node_modules/npm /usr/local/bin/npm /usr/local/bin/npx \
           /usr/local/lib/node_modules/corepack /usr/local/bin/corepack \
           ${CLI_DIR}/CHANGELOG.md \
           ${CLI_DIR}/dist-server \
           ${CLI_DIR}/dist/web-ui \
           ${CLI_DIR}/vendor/genie-trash \
           ${CLI_DIR}/vendor/turing \
           ${CLI_DIR}/vendor/ripgrep/*-darwin \
           ${CLI_DIR}/vendor/ripgrep/*-win32 \
           ${CLI_DIR}/node_modules/@tencent-ai/sandbox-cli-* \
           ${CLI_DIR}/node_modules/@tencent-ai/sandbox-*-darwin-* ; \
    apt-get purge -y curl xz-utils; \
    apt-get autoremove -y; \
    rm -rf /var/lib/apt/lists/*; \
    codebuddy --version

WORKDIR /app
COPY requirements.txt /app/requirements.txt
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir -i ${PIP_INDEX_URL} -r /app/requirements.txt

COPY signin.py /app/signin.py
COPY app.py /app/app.py
COPY static /app/static

VOLUME ["/app/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=4)" || exit 1

CMD ["python3", "/app/app.py"]
