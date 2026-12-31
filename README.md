# 希沃云班「亲情留言」桥接工具

把**本人已登录**的希沃云班小程序会话桥接到本机或局域网：读写希沃「亲情留言」（文字、内置表情、图片、自定义贺卡），并提供网页面板、HTTP API、OpenAI 兼容接口与 OneBot v11 适配，可接入 AstrBot 等机器人与 AI 框架。

> ⚠️ 本项目仅用于**本人已登录账号**的学习与联调，属于对微信小程序的逆向使用，可能违反服务条款并带来账号风险。请自行评估，详见 [安全与隐私](#安全与隐私)。

![面板预览](assets/panel-preview.png)

![AI 与 OneBot 设置](assets/panel-integrations.png)

## 一句话部署

把下面这段话复制发给你的 AI Agent（需要能执行本机命令，如 OpenCode / Claude Code 等），它会按仓库文档完成部署、验证并汇报访问信息：

```text
请阅读并按照 https://github.com/chickenisbeautiful/seewo-bridge 的 README 帮我在本机部署 seewo-bridge（希沃云班亲情留言桥接）：优先使用 Docker 镜像 ghcr.io/chickenisbeautiful/seewo-bridge:1.0.0（拉取失败则从该仓库 Releases 下载 seewo-bridge-1.0.0-docker.tar.gz 并执行 docker load -i），用容器名 seewo-bridge、端口 8787:8080、数据卷 seewo-bridge-data:/data 启动，随机生成至少 16 位的 ACCESS_KEY，ALLOW_SEND 先设为 false；等待 http://127.0.0.1:8787/healthz 返回 200 后用该密钥验证 /api/status，最后把面板地址、ACCESS_KEY、查看日志的命令以及下一步操作（Windows 上安装 SeewoBridge-Setup-1.0.0.exe 登录器并在微信里登录希沃云班小程序）告诉我。如果你运行在 Windows 且本机没有 Docker，则直接下载 Release 中的 SeewoBridge-Setup-1.0.0.exe，用 /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /CURRENTUSER 静默安装，确认 http://127.0.0.1:8787/healthz 返回 200 并告诉我如何打开面板。
```

> 手动部署（Docker 命令、Windows 安装包步骤）见下方「快速开始」。

## 快速开始

### 方式一：Windows 一键安装包（推荐给有微信的电脑）

适用场景：在一台登录了微信的 Windows 电脑上直接跑起来，不需要 Docker，也不需要手工填任何密钥。

1. 打开 [Releases](https://github.com/chickenisbeautiful/seewo-bridge/releases/latest)，下载 `SeewoBridge-Setup-1.0.0.exe`。
2. 双击运行（按当前用户安装，**不需要管理员权限**，默认装到 `%LOCALAPPDATA%\Programs\SeewoBridge`）。
3. 在「附加任务」页按需勾选：
   - 创建桌面快捷方式（默认勾选）
   - 开机自动启动服务端和托盘登录器（默认勾选）
   - 允许在网页面板发送留言（`ALLOW_SEND=true`，默认不勾选；开启后每次发送仍需页面确认）
4. 点「安装」。安装程序会自动完成：
   - 生成随机访问密钥并写入本地配置；
   - 启动本地服务端（只监听 `127.0.0.1:8787`，不触发防火墙弹窗）；
   - 配置并启动托盘登录器；
   - 安装完成后自动打开网页面板（已自动带入密钥）。
5. 在微信里打开一次「希沃云班」小程序并选中孩子。托盘图标变蓝、面板显示「会话正常」后即可看到留言。
6. 以后随时通过**桌面快捷方式**或**托盘图标左键**打开面板；在「Windows 设置 → 应用」里可卸载，卸载会停止服务并清理本地会话和配置。

托盘图标含义：🟢 蓝色 = 正常；🟡 黄色 = 无会话 / 连接失败；🔴 红色 = 登录失效，需要重新在微信里打开小程序换证。

> 想连接局域网里另一台 Docker 服务端？安装后在本机 PowerShell 执行：
> `powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\Programs\SeewoBridge\win-login\SeewoLogin.ps1" -Configure -ServerUrl http://<服务端IP>:8787 -AccessKey <服务端ACCESS_KEY>`
> 然后重启托盘登录器（任务管理器结束 `SeewoLogin.ps1` 的 PowerShell 进程，重新打开桌面快捷方式或登录器脚本）。

### 方式二：Docker 部署服务端

#### 2.1 一条命令启动（推荐）

```bash
docker run -d --name seewo-bridge --restart unless-stopped \
  -p 8787:8080 \
  -v seewo-bridge-data:/data \
  -e ACCESS_KEY=换成16位以上随机密钥 \
  -e ALLOW_SEND=false \
  ghcr.io/chickenisbeautiful/seewo-bridge:latest
```

- 面板：`http://<主机IP>:8787/`，访问密钥就是上面设置的 `ACCESS_KEY`。
- 数据（加密会话、设置）保存在 Docker 命名卷 `seewo-bridge-data`，重建/升级容器不会丢。
- 只给本机用可把端口改成 `-p 127.0.0.1:8787:8080`；给局域网用保持 `-p 8787:8080`。
- 需要发送留言时把 `ALLOW_SEND=false` 改成 `true`（或 `docker rm -f seewo-bridge` 后用新参数重新 `docker run`，数据卷不会丢）。
- 检查运行状态：`curl http://127.0.0.1:8787/healthz`；查看日志：`docker logs -f seewo-bridge`。

#### 2.2 使用 docker compose（从源码构建）

```bash
git clone https://github.com/chickenisbeautiful/seewo-bridge.git
cd seewo-bridge/server
cp .env.example .env          # 填写 ACCESS_KEY（至少 16 位随机字符）；按需设置 ALLOW_SEND=true
mkdir -p data && sudo chown 10001:10001 data && sudo chmod 700 data
docker compose up -d --build
```

- 日志：`docker compose logs -f`；停止：`docker compose down`（数据保留）。
- 拉不到 Docker Hub 时，在 `.env` 设置镜像源，例如 `BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim`（或先用离线镜像包 `docker load`）。
- 容器以非 root（UID 10001）运行，根文件系统只读，丢弃全部 capabilities。

#### 2.3 没有 Docker：Windows 原生运行源码（可选）

```powershell
git clone https://github.com/chickenisbeautiful/seewo-bridge.git
cd seewo-bridge\server
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -InstallPython   # 首次：下载便携版 Python
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -Start
cd ..\win-login
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\SeewoLogin.ps1 -Configure -ServerUrl http://127.0.0.1:8787
.\Start-SeewoLogin.cmd
```

配置读自 `server\.env`；原生运行默认只监听 `127.0.0.1`（局域网访问设 `LOCAL_BIND=0.0.0.0`），数据与日志在 `%LOCALAPPDATA%\SeewoBridge\`。

### 配置登录器（使用 Docker 服务端时必做）

Windows 登录器负责把本机微信里的小程序登录会话**只读**同步给服务端。

- **图形界面（Windows 安装包）**：见方式一第 4–5 步，自动配置完成。
- **源码运行**：

```powershell
cd win-login
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\SeewoLogin.ps1 -Configure -ServerUrl http://<服务端IP>:8787 -AccessKey <ACCESS_KEY>
.\Start-SeewoLogin.cmd
```

登录器在通知区托盘运行：左键打开网页面板（自动带入密钥）；右键可立即同步、查看状态。可选开机自启：`Install-Autostart.ps1`（`-Remove` 取消）。

### 最小验证

```bash
# 服务端健康检查（无需密钥）
curl http://127.0.0.1:8787/healthz

# 查看会话状态（把 KEY 换成 ACCESS_KEY）
curl -H "Authorization: Bearer KEY" http://127.0.0.1:8787/api/status

# 读取最近留言（默认只返回元数据，不返回正文）
curl -H "Authorization: Bearer KEY" "http://127.0.0.1:8787/api/messages?pageSize=20"
```

面板第一次打开需要点「连接」；由托盘或桌面快捷方式打开会自动带入密钥。

### 发送留言

发送默认关闭（`ALLOW_SEND=false`）。开启后：

- 网页面板：输入文字/选择表情/图片/贺卡，发送前会再次确认。
- HTTP API：`POST /api/send` 需同时带 `"allowSend": true`。
- 两次发送至少间隔 2 秒；文字与贺卡正文最长 200 字；图片支持 PNG/JPEG，最大 20 MB。

### 接入 AI 与 OneBot（可选）

打开面板右上角 ⚙「设置」抽屉：

- **AI 设置**：填任意 OpenAI 兼容的 Base URL、模型、API Key、系统提示词；「AI 生成回复」只把文本填入输入框，**绝不自动发送**。
- **OneBot v11 设置**：支持 OneBot HTTP API、AstrBot（aiocqhttp 事件上报）、AstrBot OneBot 反向 WebSocket 三种方式，无需安装 AstrBot 插件。

详见 [docs/API.md](docs/API.md) 与 [server/README.md](server/README.md)。

## 简单原理

```text
微信小程序存储 ──(只读提取)──> Windows 登录器 ──(推送会话)──> seewo-bridge 服务端 ──(HTTPS)──> 希沃接口
                                                              │
                                    网页面板 / HTTP API / OpenAI 兼容 /v1 / OneBot v11
                                                              │
                                                    AstrBot / AI 客户端 / 其他机器人
```

1. **只读提取**：登录器离线读取本机微信里「希沃云班」小程序的加密 MMKV 存储，拿到当前登录会话；不修改小程序、不写日志、token 不落盘。
2. **加密同步**：登录器监听存储变化，会话变化时推给服务端；服务端用 HKDF-SHA256 派生密钥加密保存会话（`session.seal`）。
3. **读写留言**：服务端持会话直连希沃接口。读取默认只返回元数据（`content=1` 才给正文）；发送默认关闭，需要显式确认并受频率限制。
4. **协议适配**：同一端口额外提供 OpenAI 兼容接口（把对话记录作为“模型输出”）与 OneBot v11 端点/反向 WebSocket 客户端，用于和机器人、AI 框架联动。
5. **登录态**：服务端收到 401 就进入 `needs_relogin`，登录器托盘变红提醒；在微信里重新打开一次小程序完成换证后会自动同步。

详细架构与实现（会话加密、分页去重、OneBot 消息规则、OpenAI 扩展字段、值守脚本等）见 [docs/工作原理.md](docs/工作原理.md)。

## 安全与隐私

- **仅限可信网络**：面板与 API 都由 `ACCESS_KEY` 保护；对外暴露前请使用足够长的随机密钥。
- **最小化数据**：API 默认只返回元数据；正文不写日志、不落盘；发送默认关闭且每次需确认。
- **凭证保护**：会话 token 等同于你的登录凭证。`server/.env`、`data/`、登录器配置都不要外传，仓库已忽略这些文件。
- **风险提示**：逆向使用可能违反服务条款并带来账号风险，请只用于本人账号并自行评估。

## 文档索引

| 文档 | 内容 |
|---|---|
| [docs/工作原理.md](docs/工作原理.md) | 详细原理：会话提取与加密、读取/发送链路、OneBot v11、OpenAI 兼容接口、值守脚本 |
| [docs/API.md](docs/API.md) | 完整 HTTP API、OpenAI 兼容接口、OneBot v11 端点与配置说明 |
| [docs/配置与排错.md](docs/配置与排错.md) | 环境变量、面板设置、登录器参数、常见问题与卸载/重置 |
| [server/README.md](server/README.md) | 服务端详细说明（Docker / 原生运行 / 配置） |
| [win-login/README.md](win-login/README.md) | 登录器详细说明（配置 / 托盘 / 命令行） |
| [installer/build-installer.ps1](installer/build-installer.ps1) | 重新构建 Windows 安装包（Inno Setup） |

## 目录结构

```text
.
├── README.md                   # 本文件（快速开始 + 简单原理）
├── Test-SeewoChat.ps1          # 单机验证脚本（可选）
├── assets/                     # 截图与测试图片
├── docs/                       # 详细文档
├── extracted/                  # 小程序包提取产物（分析用）
├── installer/                  # Windows 安装器源码（Inno Setup）
├── server/                     # seewo-bridge 服务端（Python 标准库）
├── tools/                      # 小程序包解包 / MMKV 存储只读解析
├── win-login/                  # Windows 托盘登录器
└── watchdog/                   # 可选值守脚本
```

## 测试

```bash
cd server
python run-tests.py           # 只访问本地回环假服务，不触碰真实接口
```

## 免责声明

本项目仅供学习、研究与本人账号的自动化联调使用。使用者应自行遵守相关服务条款与法律法规，因使用本项目产生的任何后果由使用者自行承担。
