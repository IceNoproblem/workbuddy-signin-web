# WorkBuddy 签到控制台

给 [workbuddy-auto-signin](https://github.com/88lin/workbuddy-auto-signin) 套一个网页：登录、签到、成长中心、定时、日志、多账号、多渠道通知，全在浏览器里点。

签到脚本本身跑在容器里，你的 Mac 和 Windows 不用开机。数据只有一份，落在 `./data`，换镜像、升版本都不丢。

[![Docker Image](https://img.shields.io/badge/docker-icenoproblem%2Fworkbuddy--signin--web-2496ED?logo=docker&logoColor=white)](https://hub.docker.com/r/icenoproblem/workbuddy-signin-web)
[![License: MIT](https://img.shields.io/badge/License-MIT-8B5CF6)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-amd64-0EA5E9)]()

## 目录

- [它做什么](#它做什么)
- [部署前准备](#部署前准备)
- [Docker Compose 部署](#docker-compose-部署)
- [首次使用](#首次使用)
- [定时与通知](#定时与通知)
- [环境变量](#环境变量)
- [数据、备份与升级](#数据备份与升级)
- [从源码构建](#从源码构建)
- [反向代理与安全](#反向代理与安全)
- [常见问题](#常见问题)
- [HTTP 接口](#http-接口)
- [致谢与许可](#致谢与许可)

## 它做什么

| 功能 | 说明 |
| --- | --- |
| 扫码登录 | 容器内驱动 CodeBuddy CLI 登录，网页直接出二维码，凭据写进数据卷 |
| 每日签到 | 签到、礼物、补登、连登兑换、抽奖、Buddy 一轮做完 |
| 成长中心 | 能量、连签天数、积分余额、待完成任务一屏看完 |
| 定时调度 | 每天固定时间跑一次，另按间隔轮询补签，空跑不留垃圾日志 |
| 九种命令 | 一键触发任意子命令，输出是中文字句，不是 JSON |
| 多账号 | 绑定、切换、解绑多个账号，逐个执行 |
| 多渠道通知 | 企业微信、邮箱、Server酱、钉钉、Bark、Telegram、自定义 Webhook |
| 日志 | 按天分文件，页面筛选、关键字搜索、整份下载 |
| 失效告警 | 未登录、凭据过期、网络异常一定推送，标题直接写「签到异常」 |

## 部署前准备

- 一台常年开机的机器：NAS、软路由、小主机、云服务器都行
- Docker 20.10 以上，Docker Compose v2（`docker compose version` 能看到 v2.x）
- 能访问 `registry.npmjs.org`、`pypi.org` 和腾讯的登录域名（构建镜像时需要）
- 一个 WorkBuddy 账号，手机微信或浏览器能扫码

确认环境：

```bash
docker --version
docker compose version
```

## Docker Compose 部署

### 第一步：建目录

```bash
mkdir -p ~/workbuddy-signin && cd ~/workbuddy-signin
```

### 第二步：写 compose 文件

新建 `docker-compose.yml`：

```yaml
services:
  signin-web:
    image: icenoproblem/workbuddy-signin-web:latest
    container_name: workbuddy-signin-web
    restart: unless-stopped
    ports:
      - "18765:8080"
    volumes:
      - ./data:/app/data
    environment:
      TZ: Asia/Shanghai
      WEB_PORT: "8080"
      LOG_RETENTION_DAYS: "30"
      CONSOLE_URL: "http://192.168.1.10:18765"
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=4)"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 40s
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
```

三处按自己的情况改：

| 位置 | 说明 |
| --- | --- |
| `18765:8080` | 左边是宿主机端口，被占用就换一个，右边不要动 |
| `CONSOLE_URL` | 换成你实际访问的地址，登录失效时推送里会带上这个链接 |
| `LOG_RETENTION_DAYS` | 日志保留天数，`0` 表示永不清理 |

### 第三步：启动

```bash
docker compose up -d
```

第一次会拉镜像，约 450MB，网络慢就等几分钟。常用 tag：`latest` 完整版、`lite` 精简版（146MB，见文末问答）、`1.5.0` 锁版本。看状态：

```bash
docker compose ps
docker compose logs -f
```

`STATUS` 出现 `healthy` 就绪。日志会打印一段启动信息，凭据、密码、定时、通知四项状态一眼可见：

```
====================================================
WorkBuddy 签到控制台已启动
数据目录：/app/data
登录凭据：缺失，请在网页完成登录
访问密码：未设置，首次访问需初始化
定时任务：每日 00:05 开启，轮询 4 小时 开启
通知推送：关闭，已启用通道 无
监听端口：8080
日志保留：30 天
====================================================
```

### 第四步：打开网页

浏览器访问 `http://你的机器IP:18765`，例如 `http://192.168.1.10:18765`。

> 起完容器打不开，先在宿主机上 `curl http://127.0.0.1:18765/api/health`。返回 JSON 说明服务正常，问题在网络或防火墙，不是容器。

## 首次使用

### 1. 设访问密码

第一次打开会要求设密码，至少 6 位。这个密码只保护网页，和 WorkBuddy 账号无关，存在 `data/config.json` 的哈希里。

项目没有默认密码，也没有后门账号。密码忘了就删掉 `data/config.json` 里的 `password_hash` 字段重启容器，重新设一个。

### 2. 扫码登录

进「登录与凭据」页，点「发起登录」。容器会拉起 CodeBuddy CLI，几秒后页面出现二维码和一条授权链接。

- 手机微信扫码，或者把链接复制到浏览器打开
- 授权完成，页面显示「登录成功，凭据已写入」
- 凭据落在 `data/xdg/CodeBuddyExtension/Data/Public/auth/`，有效期一般 28 天

凭据剩余天数在仪表盘和本页都会显示，少于 7 天变黄提醒。

### 3. 跑一次

回「概览」页，点「签到 + 成长中心」。等十几秒，页面会给中文结果：

```
今日已签
今日已签过（今日 +100，连续 58 天，累计 5800）
```

「概览」页同时显示成长中心的能量、连签、积分余额和待完成任务。

### 4. 确认定时生效

「定时」页默认已经开着：

- 每日 `00:05` 跑一次完整签到
- 每 `4` 小时轮询一次，没签就补

两个时间都能改，改完点保存即时生效，不用重启容器。容器重启后配置还在。

## 定时与通知

### 通知通道

「通知」页有七个通道，勾选「启用」并填好参数即可，可以同时开多个，一条消息并行发。

| 通道 | 需要填什么 | 去哪拿 |
| --- | --- | --- |
| 企业微信 | 群机器人 Webhook 地址 | 群设置 → 群机器人 → 添加 → 复制 Webhook |
| 邮箱 | SMTP 服务器、端口、账号、授权码、收件人 | QQ 邮箱用 `smtp.qq.com:465`，授权码不是登录密码 |
| Server酱 | SendKey | [sct.ftqq.com](https://sct.ftqq.com) 微信扫码生成 |
| 钉钉 | 机器人 Webhook，可选加签密钥 | 群设置 → 智能群助手 → 自定义机器人 |
| Bark | 设备 Key，自建可改服务器地址 | Bark App 首页那串 Key |
| Telegram | Bot Token、Chat ID | 找 @BotFather 建机器人 |
| 自定义 Webhook | 一个能收 POST 的地址 | 自建服务、n8n、Node-RED 都行 |

自定义 Webhook 收到的是：

```json
{"title": "WorkBuddy 签到日报 12-02", "content": "结果：签到成功\n详情：..."}
```

### 推送规则

- 每日定时那次，成功失败都推一条日报
- 轮询默认不推，避免一天好几条
- 出现未登录、凭据过期、网络错误，一律推，标题变成「WorkBuddy 签到异常」
- 同一个问题 12 小时内只提醒一次，恢复后自动解除
- 手动点按钮执行是否推送，单独一个开关

> Server酱 免费版每天 5 条。告警去重的 12 小时窗口就是为它设的，别关。

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `WEB_PORT` | `8080` | 容器内监听端口，改它要同步改 compose 的映射 |
| `LOG_RETENTION_DAYS` | `30` | 日志保留天数，`0` 不清理 |
| `CONSOLE_URL` | 空 | 告警推送里带上的控制台地址 |
| `TZ` | `Asia/Shanghai` | 时区，调度按这个走 |
| `DATA_DIR` | `/app/data` | 数据目录，一般不用改 |

## 数据、备份与升级

`./data` 里是全部家当：

```
data/
├── config.json          # 密码哈希、定时、通知配置（含密钥，600 权限）
├── state.json           # 上次运行时间、告警抑制状态
├── logs/                # 按天的 jsonl 日志
├── auth/                # 手工导入的凭据
└── xdg/                 # CLI 登录态
```

备份就是打包这个目录：

```bash
tar czf workbuddy-backup-$(date +%F).tar.gz data/
```

迁移到另一台机器：把 `data/` 拷过去，compose 文件照抄，`docker compose up -d`，密码、凭据、配置全在。

升级：

```bash
docker compose pull
docker compose up -d
```

数据卷不动，升级只换镜像。想锁定版本就把 `:latest` 换成 `:1.5.0` 这样的具体 tag。

回滚：

```bash
docker compose down
sed -i 's/:latest/:1.2.0/' docker-compose.yml
docker compose up -d
```

## 从源码构建

不想用现成镜像，或者要改代码：

```bash
git clone https://github.com/IceNoproblem/workbuddy-signin-web.git
cd workbuddy-signin-web
docker compose build
docker compose up -d
```

国内网络加两个参数，构建快很多：

```bash
docker compose build \
  --build-arg NPM_REGISTRY=https://registry.npmmirror.com \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
```

Dockerfile 只有一个阶段：先按 CPU 架构从镜像站取官方 node 二进制，再用 npm 装 `@tencent-ai/codebuddy-code`，最后装 Python 依赖。镜像里不预置任何二进制文件，CLI 版本用 `CODEBUDDY_VERSION` 指定：

```bash
docker compose build --build-arg CODEBUDDY_VERSION=2.188.1
```

CLI 升级了但旧版还能用，就不用动。腾讯改了接口导致签到失败时，先试最新版：

```bash
docker compose build --no-cache --build-arg CODEBUDDY_VERSION=latest
docker compose up -d
```

## 反向代理与安全

默认只监听 HTTP，设计给局域网。要放到公网，至少做这三件事：

1. 反代加 HTTPS，Nginx Proxy Manager、Caddy、雷池都行
2. 反代透传 `X-Forwarded-For`，否则登录限速会把所有人当成同一个 IP
3. 密码换成长的随机串，别用 `123456`

Nginx 片段：

```nginx
location / {
    proxy_pass http://127.0.0.1:18765;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}
```

内置的防护：

- 页面和全部接口都要登录，未登录一律 401
- 密码用 werkzeug 哈希存储，配置文件 600 权限
- 登录失败 5 次锁 5 分钟，按来源 IP 计
- 日志下载的文件名做白名单校验，挡住路径穿越
- 通知密钥在页面上只显示尾号，掩码不会覆盖真值

容器内以 root 运行，因为 CLI 要写全局目录。它是单用户工具，别把 8080 直接暴露到公网。

## 常见问题

**容器起来了但页面打不开**

先 `curl http://127.0.0.1:18765/api/health`。通就是防火墙或端口映射问题，不通看 `docker compose logs`。

**登录二维码一直不出来**

CLI 首次运行要下依赖，慢一点正常，等 30 秒。还是不行看日志里 CLI 有没有报错，多半是机器访问不了腾讯的登录域名。

**提示未登录或凭据过期**

凭据一般 28 天到期。进「登录与凭据」重新扫码，旧的会被覆盖。到期前 7 天页面会变黄，开了通知也会推提醒。

**Server酱 收到的标题是「设备通知」**

微信服务号模板消息的卡片标题是固定文案，所有接 Server酱 的都一样。真实标题要点进详情才看到。想标题正常，换企业微信、邮件、Bark 或 Telegram。

**今天没签到，日志里也没有记录**

检查「定时」页两个开关是否打开，宿主机时区是否对。容器固定按北京时间调度，宿主机时区不影响。

**多个容器同时跑同一个账号**

不行。两份凭据会互相把对方的 token 踢下线，表现是随机一天签到失败。只留一个容器。

**镜像多大，为什么这么大**

`latest` 约 445MB，拆开看：

| 组成 | 体积 | 干什么用 |
| --- | --- | --- |
| 本项目代码（app.py、signin.py、前端） | 0.25MB | 签到、界面、通知，全部逻辑都在这 |
| Python 3.11 基础镜像 | 约 130MB | 运行环境 |
| node 运行时 | 约 150MB | 只用来跑 CodeBuddy CLI |
| CodeBuddy CLI（腾讯官方 npm 包，已修剪） | 约 165MB | 只在「扫码登录」时用 |

签到、成长中心、通知全是 Python 直接打 HTTPS 接口，不经过 CLI。CLI 唯一的作用是在容器里生成那张登录二维码，没有它就只能在别处登录再导入凭据。

原包 342MB，构建时删掉了跟登录无关的部分：web-ui 资源、dist-server、sandbox 二进制、非 Linux 平台的 ripgrep、npm 缓存、node 头文件。再往下删就要动登录流程本身了。

**想更小：精简版 146MB**

```bash
docker pull icenoproblem/workbuddy-signin-web:lite
```

没有 node 和 CLI，其余功能完全一样。代价是容器内不能扫码，凭据要在「登录与凭据」页面导入：在任意一台装了 WorkBuddy 或 CodeBuddy 的机器上登录一次，把 `Tencent-Cloud.coding-copilot.info` 复制过来粘进去即可。凭据 28 天到期，到期后还得再导入一次。

一句话：想省 300MB 就换 lite，想省事就用 `latest`。

**支持 arm64 吗**

源码支持，仓库里的 GitHub Actions 也是按 amd64 + arm64 双架构写的。Docker Hub 上现成的 `latest` 和 `lite` 是 amd64 单架构，arm 机器（群晖、树莓派、M 系列 Mac）要么自己构建，要么等有人在 arm 机器上推一份：

```bash
docker buildx build --platform linux/arm64 -t 你的名字/workbuddy-signin-web:arm64 --push .
```

想让我这边也出 arm64，需要一台能跑 arm 构建的机器或者配好 QEMU 的环境。

## HTTP 接口

页面用到的接口，需要的话可以自己接监控：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查，不需要登录 |
| POST | `/api/login` | 登录 |
| GET | `/api/state` | 概览数据 |
| POST | `/api/run` | 触发一次命令，返回 task_id |
| GET | `/api/task/<id>` | 查任务结果 |
| GET | `/api/logs` | 按天读日志 |
| POST | `/api/notify/test` | 给已启用通道发测试消息 |
| GET | `/api/auth/status` | 凭据状态与剩余天数 |

## 致谢与许可

签到与成长中心的接口调用来自 [88lin/workbuddy-auto-signin](https://github.com/88lin/workbuddy-auto-signin)，这个项目只做了容器化和网页外壳。原作者更新很勤，接口失效先去那边看。

本项目以 MIT 许可发布，详见 [LICENSE](LICENSE)。

仅供个人学习与自用。接口来自桌面端逆向，腾讯随时可能改，账号风险自负。
