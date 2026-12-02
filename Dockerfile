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

# curl 和 xz 用来装 node，装完不删包也可以，体积影响很小
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates tzdata curl xz-utils \
 && rm -rf /var/lib/apt/lists/*

# node 只是 CodeBuddy CLI 的运行时，直接从镜像源取官方二进制，比拉 node 基础镜像稳
ARG TARGETARCH=amd64
ARG NODE_VERSION=22.14.0
ARG NODE_MIRROR=https://npmmirror.com/mirrors/node
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) NODE_ARCH=x64 ;; \
      arm64) NODE_ARCH=arm64 ;; \
      *) NODE_ARCH="${TARGETARCH}" ;; \
    esac; \
    curl -fsSL "${NODE_MIRROR}/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${NODE_ARCH}.tar.xz" -o /tmp/node.tar.xz; \
    tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1; \
    rm -f /tmp/node.tar.xz; \
    node --version; npm --version

# CodeBuddy CLI 是公开 npm 包，镜像里不放任何预编译二进制
ARG CODEBUDDY_VERSION=latest
ARG NPM_REGISTRY=https://registry.npmjs.org
RUN npm install -g --no-fund --no-audit --registry=${NPM_REGISTRY} \
        @tencent-ai/codebuddy-code@${CODEBUDDY_VERSION} \
 && ln -sf ../lib/node_modules/@tencent-ai/codebuddy-code/bin/codebuddy /usr/local/bin/codebuddy \
 && ln -sf ../lib/node_modules/@tencent-ai/codebuddy-code/bin/codebuddy /usr/local/bin/cbc \
 && codebuddy --version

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
