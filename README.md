# 希沃云班「亲情留言」桥接工具

把**本人已登录**的希沃云班小程序会话桥接到本机或局域网：读取和发送亲情留言（文字、内置表情、图片、自定义贺卡），提供网页面板、HTTP API、OpenAI 兼容接口与 OneBot v11 适配，可与 AstrBot 等机器人 / AI 框架联动。

> ⚠️ 本项目仅用于本人已登录账号的学习与联调，属于对微信小程序的逆向使用，**可能违反服务条款并带来账号风险**；请自行评估并仅在可信网络中部署。详见 [安全与隐私](#安全与隐私)。

![面板预览](assets/panel-preview.png)

![AI 与 OneBot 设置](assets/panel-integrations.png)

## 功能特性

- **登录器**：从本机微信「希沃云班」小程序的加密 MMKV 存储中**只读**提取当前登录会话，持续监听变化并推送给服务端；不修改小程序存储，token 不写文件、不写日志。
- **服务端**：纯 Python 标准库实现，单个 Docker 容器（非 root、只读根文件系统），会话与设置用 HKDF-SHA256 派生密钥加密保存。
- **网页面板**：聊天气泡（最新消息在最下方）、「显示正文」开关、文字 / 24 个内置表情 / 图片 / 贺卡发送、AI 生成回复、AI 与 OneBot 设置抽屉，支持深浅色主题与窄屏。
- **HTTP API**：默认只返回留言元数据，`content=1` 才返回正文；发送默认关闭（`ALLOW_SEND=false`），发送需要显式确认，并受 2 秒频控与 200 字上限约束。
- **OpenAI 兼容接口**：`/v1/models`、`/v1/chat/completions`（含 SSE 流式），把与孩子的对话记录作为“模型输出”接入任意 OpenAI 兼容客户端。
- **OneBot v11 适配**：标准 HTTP 端点 + 内置反向 WebSocket 客户端（对接 AstrBot 自带的 OneBot / aiocqhttp 机器人，无需安装 AstrBot 插件）。
- **值守脚本（watchdog）**：定时巡检服务健康、会话状态、登录器进程，记录报告并可选自动修复。

## 项目组成

| 部分 | 作用 |
|---|---|
| `Test-SeewoChat.ps1` + `tools/` | 单机验证脚本：直接读取本机小程序存储并请求接口，验证消息读取及文字、表情、图片、贺卡发送 |
| `server/` | **seewo-bridge 服务端**：网页面板 + HTTP API + OpenAI 兼容接口 + OneBot v11 适配。详见 [server/README.md](server/README.md) |
| `win-login/` | **Windows 登录器**：把本机微信里的登录会话同步给服务端，失效时在托盘提醒换证。详见 [win-login/README.md](win-login/README.md) |
| `watchdog/` | 可选的值守脚本：定时巡检、健康检查与消息确认 |
| `extracted/` | 分析阶段从微信小程序包提取的业务代码（仅供查阅接口定义） |

数据流：

```text
微信小程序存储 ──(只读提取)──> win-login 登录器 ──(HTTPS 推送会话)──> seewo-bridge 服务端 ──> 希沃接口
                                                                  │
                                        网页面板 / HTTP API / OpenAI /v1 / OneBot v11
                                                                  │
                                                         AstrBot 等机器人 / AI 客户端
```

## 快速开始

### 前置条件

- 一台安装了微信并已登录「希沃云班」小程序的 Windows 电脑（用于登录器）
- 服务端：Docker + Docker Compose，或直接在 Windows 上用 PowerShell 运行
- 微信中已在首页选中要验证的孩子

### 方式 A：Docker 部署（推荐）

```sh
cd server
cp .env.example .env          # 至少填写 ACCESS_KEY（16 位以上随机字符）；按需设置 ALLOW_SEND=true
mkdir -p data && sudo chown 10001:10001 data && sudo chmod 700 data
docker compose up -d --build
```

- 面板：`http://<主机>:8787/`；健康检查：`http://<主机>:8787/healthz`
- 日志：`docker compose logs -f`；停止：`docker compose down`（数据保留）
- 拉不到 Docker Hub 时，可在 `.env` 中设置镜像源，例如 `BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim`，并先 `docker pull` 该镜像

### 方式 B：Windows 原生运行（没有 Docker / WSL 2 时）

```powershell
cd server
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -InstallPython   # 首次：下载嵌入式 Python
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -Start
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -Status
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -Stop
```

配置同样读自 `server/.env`。原生模式默认只监听 `127.0.0.1`；需要局域网访问时在 `.env` 设置 `LOCAL_BIND=0.0.0.0`。日志位于 `%LOCALAPPDATA%\SeewoBridge\logs\`。

### 配置 Windows 登录器

```powershell
cd win-login
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\SeewoLogin.ps1 -Configure -ServerUrl http://127.0.0.1:8787
.\Start-SeewoLogin.cmd
```

- 按提示输入 `server/.env` 中的 `ACCESS_KEY`（访问密钥用 DPAPI 加密保存在本机 `%LOCALAPPDATA%\SeewoBridge\login-tool.json`）
- 登录器在通知区托盘运行：蓝色 = 正常，黄色 = 无会话 / 连接失败，红色 = 需要重新登录
- 左键单击托盘图标打开网页面板（自动带入访问密钥）；右键可立即同步、查看状态与日志
- 可选开机自启：`Install-Autostart.ps1`（`-Remove` 取消）

### 最小验证

```sh
curl -s http://127.0.0.1:8787/healthz
curl -s -H "Authorization: Bearer $ACCESS_KEY" http://127.0.0.1:8787/api/status
```

发送功能默认关闭：在 `server/.env` 设置 `ALLOW_SEND=true` 后，网页端每次发送仍需确认，API 需同时携带 `allowSend=true`。

### 可选：接入 AI 与 OneBot

打开面板右上角 ⚙ 设置抽屉，填写「AI 设置」与「OneBot v11 设置」两张卡片即可。OneBot 支持三种对接方式：HTTP API、AstrBot（aiocqhttp 事件上报）、AstrBot（反向 WebSocket）。详见 [server/README.md](server/README.md) 4.2 节。

## 工作原理

### 1. 会话提取与同步

- `tools/Unpack-Wxapkg.ps1` 解包 PC 微信的 `V1MMWX` 小程序包；`extracted/` 即一次提取产物，用于查阅接口定义。
- `tools/WxaStorage.ps1` 离线只读解析小程序加密的 MMKV 存储（兼容空域名 WAF Cookie 项），无需重启或注入微信。
- `win-login/SeewoLogin.ps1` 监听存储文件变化，写入稳定后重新读取；**只有会话内容确实变化才推送**（`POST /api/session`），否则仅按心跳与轮询服务端状态运行。只发送 `token`、家长/孩子标识与未过期 Cookie；token 只存在于内存和网络传输中。
- 服务端用 HKDF-SHA256 派生的两把密钥对会话文件加密并认证（加密后 MAC），磁盘上没有明文 token；会话与设置文件位于 `data/` 目录。

### 2. 留言读取

- 服务端持会话请求希沃接口，只带 `x-auth-token` 等 Cookie；`GET /api/messages` 默认只返回元数据，`content=1` 才返回正文、发送者与资源链接；相同请求 15 秒内走缓存。
- 上游分页语义为 `page=1` 是最新一页，`totalCount` 不可靠：逐页读取直到某页为空，并按 `Id` 去重。
- 实测只要 token 有效，仅凭 token 就能读写；遇到 WAF 拦截页（非 JSON 响应）时，服务端会用换证接口 `/class/x-cookie` 换取新 Cookie 后重试一次。
- 收到 401 即进入 `needs_relogin`：登录器提醒重新打开小程序换证，换证后自动同步新会话；网络类错误进入 `error` 并自动重试。

### 3. 留言发送

- 支持文字、内置表情（ID `1`–`24`）、PNG/JPEG 图片（最大 20 MB，按文件头校验）和自定义贺卡（含图片、`resConfig` 与正文）。
- 必须同时满足服务端 `ALLOW_SEND=true` 与请求中的 `allowSend=true`（或 `seewo_send=true`），两次发送至少间隔 2 秒，文字与贺卡正文最长 200 字。
- 图片与贺卡共用一次上传结果，可以先上传图片再发送消息。

### 4. OneBot v11 适配

- **标准 HTTP 端点**（与 `/api/*` 同端口，`access_token` 为 `ACCESS_KEY`）：`get_status`、`get_login_info`、`get_version_info`、`get_friend_list`、`can_send_image`、`can_send_record`、`send_msg`、`send_private_msg`。UID 是字符串，`user_id` 用其 SHA-256 前 14 位十六进制转换成数值。
- **反向 WebSocket 客户端**（`ws_client`）：桥主动连接 AstrBot 的 OneBot（aiocqhttp）机器人，每 5 秒读取一次留言；首次只建基线，之后把孩子**新**发的文字留言作为 OneBot 私聊事件推送，并应答 `send_private_msg` / `send_msg` 等动作把回复经 `/api/send` 发回希沃；断线按 1→15 秒退避重连。
- **手动上报**：面板「立即上报最新留言」或 `POST /api/onebot/report`，支持 OneBot HTTP API 与 AstrBot 事件上报两种模式。

### 5. OpenAI 兼容接口

- `GET /v1/models` 列出 `seewo-notes`（默认，只给元数据）与 `seewo-notes-content`（显式要看正文）。
- `POST /v1/chat/completions` 返回**当前与孩子的对话记录**（不是 LLM 生成内容），支持 `stream: true` 真 SSE 流式与 `stream_options.include_usage`，并附带 `usage` 与自定义 `seewo` 字段。
- 扩展字段 `seewo_content`、`seewo_page_size`、`seewo_max_items`、`seewo_refresh`、`seewo_send` 通过请求体传入；`seewo_send=true` 时把最后一条 user 消息作为文字留言发出，默认不发送任何内容。

### 6. 值守脚本（watchdog）

- `watchdog/watch.py` 由计划任务定时运行：检查 bridge 健康状态、OneBot WebSocket 握手与端口、登录器进程，记录巡检状态与报告，可选自动修复和定时关机。服务端地址与 AstrBot 主机通过环境变量 `SEEWO_WATCHDOG_BRIDGE`（默认 `http://127.0.0.1:8787`）和 `SEEWO_WATCHDOG_ASTRBOT_HOST`（默认 `127.0.0.1`）配置。
- `watchdog/remote.ps1` 通过 plink 远程检查或重启服务，需要设置环境变量 `SEEWO_WATCHDOG_SSH_TARGET`（`user@host`）、`SEEWO_WATCHDOG_HOSTKEY`（主机指纹），可选 `SEEWO_WATCHDOG_COMPOSE_DIR`（默认 `/opt/seewo-bridge`）。SSH 密码经 DPAPI 加密保存在本机。
- 运行产物（`state.json`、`report.md`）不随仓库分发，已加入 `.gitignore`。

## 网页面板

- 左侧聊天区（约占 2/3 宽）：按时间从旧到新排列，家长靠右、孩子靠左，最新消息在最下方；「显示正文」默认勾选，取消后只读取元数据、不显示正文。
- 右上状态区：会话状态徽标、孩子姓名 / UID、同步与检查时间等。
- 右下发送区：文字输入、AI 生成回复、24 个内置表情选择与预览、图片 / 贺卡发送。
- 设置抽屉：AI 设置与 OneBot v11 设置；密钥只保存不显示，接口仅回显 `hasApiKey` / `hasAccessToken`。
- 适配深色 / 浅色系统主题与窄屏单栏；样式与脚本均为同源静态文件，不加载任何外部资源。

## 配置说明

### 服务端环境变量（`server/.env`，模板见 `server/.env.example`）

| 变量 | 默认 | 说明 |
|---|---|---|
| `ACCESS_KEY` | 必填 | 保护面板、`/api/*` 与 `/v1/*` 的访问密钥，登录器使用同一个值 |
| `ALLOW_SEND` | `false` | 是否允许发送留言；关闭时发送接口一律返回 403 |
| `PROBE_INTERVAL` | `600` | 自动检查会话的间隔（秒） |
| `SESSION_KEY` | 自动生成 | 加密会话文件的密钥（base64，至少 16 字节） |
| `PORT` / `HOST` / `DATA_DIR` | `8080` / `0.0.0.0` / `/data` | 监听端口、地址与数据目录 |
| `SEEWO_PROXY` | 无 | 访问希沃接口时经过的 HTTP(S) 代理 |
| `LOG_LEVEL` | `INFO` | 日志级别 |
| `AI_BASE_URL` / `AI_API_KEY` / `AI_MODEL` | 空 | AI 设置卡片的初始值（仅在首次生成 `data/settings.seal` 时生效） |
| `ONEBOT_API_URL` / `ONEBOT_ACCESS_TOKEN` | 空 | OneBot 设置卡片的初始值 |
| `BIND` / `PORT` | `0.0.0.0` / `8787` | Compose 发布到宿主机的地址与端口 |
| `BASE_IMAGE` | `python:3.12-slim` | 自定义基础镜像（镜像源） |
| `LOCAL_BIND` | `127.0.0.1` | 仅 `run-local.ps1` 原生运行使用 |

### 面板设置

- `GET/POST /api/settings`：AI 与 OneBot 设置；密钥、token 用会话同一把主密钥加密保存在 `data/settings.seal`，接口永不返回明文。
- `POST /api/settings/test/ai`、`POST /api/settings/test/onebot`：测试外部 AI / OneBot 连接。
- `POST /api/ai/generate`：用最近留言生成一句回复文本，**只填入发送框，绝不自动发送**。

## HTTP API 一览

除 `GET /`（面板）与 `GET /healthz` 外，所有接口都需要 `Authorization: Bearer <ACCESS_KEY>`。

| 方法与路径 | 说明 |
|---|---|
| `GET /api/status` | 会话状态、孩子姓名、最近同步 / 检查时间、最近错误、是否允许发送 |
| `POST /api/session` | 推送会话（登录器使用）；内容未变时只当心跳 |
| `DELETE /api/session` | 清除服务端保存的会话 |
| `POST /api/probe` | 立即检查一次会话 |
| `GET /api/messages?page=1&pageSize=20&content=1&refresh=1` | 读留言；默认只返回元数据 |
| `POST /api/send` | 发送留言（文字 / 表情用 JSON；图片 / 贺卡用 multipart） |
| `GET /api/emoji` | 24 个内置表情的 id、名称与本地 URL |
| `POST /api/onebot/report` | 上报最新一条孩子留言给 OneBot |
| `GET /v1/models`、`POST /v1/chat/completions` | OpenAI 兼容接口（`api_key` = `ACCESS_KEY`） |
| OneBot 动作端点 | `get_status`、`send_msg`、`send_private_msg` 等（见上） |

错误统一返回 `{"error":{"code":"...","message":"...","detail":{...}}}`：400 参数错误、401 密钥错误、403 未允许、409 还没有会话、413 过大、429 过快、502/504 上游失败（`code=seewo_auth` 表示登录态失效）。

示例：

```sh
curl -s -H "Authorization: Bearer $ACCESS_KEY" http://127.0.0.1:8787/api/status
curl -s -H "Authorization: Bearer $ACCESS_KEY" "http://127.0.0.1:8787/api/messages?pageSize=20"
curl -s -H "Authorization: Bearer $ACCESS_KEY" http://127.0.0.1:8787/v1/models
```

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="<ACCESS_KEY>")
resp = client.chat.completions.create(
    model="seewo-notes-content",
    messages=[{"role": "user", "content": "看看最近的留言"}],
)
print(resp.choices[0].message.content)
```

更多细节（配置项、三种 OneBot 模式、消息同步规则、OpenAI 扩展字段）见 [server/README.md](server/README.md)。

## 单机验证脚本（可选）

`Test-SeewoChat.ps1` 不依赖服务端和 Docker，只用于验证本人账号的消息读取与发送。需在微信中登录希沃云班并选中孩子。

```powershell
# 只读验证（默认最多 20 条，-ShowContent 才显示正文）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Test-SeewoChat.ps1

# 发送文字（必须同时提供 -SendText 和 -AllowSend）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Test-SeewoChat.ps1 -SendText '桥接测试消息' -AllowSend

# 发送内置表情（ID 1–24）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Test-SeewoChat.ps1 -EmojiId 1 -AllowSend

# 发送图片（PNG/JPEG，最大 20 MB）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Test-SeewoChat.ps1 -SendImage -ImagePath '.\assets\seewo-test.png' -AllowSend

# 发送自定义贺卡
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Test-SeewoChat.ps1 -SendGreetingCard -ImagePath '.\assets\seewo-test.png' -CardText '测试贺卡，请忽略' -AllowSend
```

脚本只读取微信文件，不修改小程序存储；登录令牌和聊天正文仅在使用时存在于内存。

## 安全与隐私

- **仅限可信局域网**：面板与 API 都受 `ACCESS_KEY` 保护，请使用 16 位以上随机密钥；不要把服务直接暴露到公网。
- **最小化数据**：API 默认只返回元数据；正文不写日志、不落盘；面板默认勾选「显示正文」属于显式请求，可随时取消。
- **发送保护**：发送默认关闭（`ALLOW_SEND=false`），开启后每次发送仍需显式确认，并受频率限制。
- **凭证保护**：会话 token 等同于登录凭证；服务端 `data/`、`server/.env`、登录器配置目录都不要外传。仓库已忽略这些运行时文件。
- **风险提示**：本项目是对微信小程序的逆向使用，可能违反服务条款并带来账号风险；请只用于本人账号并自行评估。

## 目录结构

```text
.
├── README.md                   # 本文件
├── Test-SeewoChat.ps1          # 单机验证脚本
├── assets/                     # 文档截图与测试图片
├── extracted/                  # 小程序包提取产物（分析用）
├── server/                     # seewo-bridge 服务端
│   ├── app/seewo_bridge/       # 服务端源码与静态面板资源
│   ├── tests/                  # 单元测试（仅本地回环假服务）
│   ├── compose.yaml            # Docker Compose
│   ├── Dockerfile
│   ├── .env.example            # 环境变量模板
│   ├── run-local.ps1           # Windows 原生运行脚本
│   └── run-tests.py            # 测试入口
├── tools/
│   ├── Unpack-Wxapkg.ps1       # V1MMWX 小程序包解包
│   └── WxaStorage.ps1          # MMKV 存储只读解密与解析
├── win-login/                  # Windows 登录器与托盘启动器
│   ├── SeewoLogin.ps1
│   ├── Start-SeewoLogin.cmd
│   └── Install-Autostart.ps1
└── watchdog/                   # 可选值守脚本
    ├── watch.py
    └── remote.ps1
```

## 测试

```sh
cd server
python run-tests.py           # 只访问本地回环假服务，不触碰真实接口
```

## 已知限制与排错

- **登录态失效**：token 寿命有限，失效后需要重新在微信里打开一次「希沃云班」小程序换证；登录器会自动同步新会话并在托盘中提醒。
- **仅支持本人账号**：无法、也不会绕过登录或越权读取他人留言。
- **图片格式**：仅支持 PNG / JPEG，最大 20 MB。
- **分页**：上游 `totalCount` 不可靠，请逐页读取直到某页为空并按 `Id` 去重。
- **Docker 镜像**：无法直连 Docker Hub 时配置 `BASE_IMAGE` 镜像源。
- **登录器找不到存储**：先在微信中打开「希沃云班」小程序并登录；仍失败时可用 `-StorageDirectory` 手动指定。
- **脚本编码**：`SeewoLogin.ps1` 等含中文的 PowerShell 脚本需保存为带 BOM 的 UTF-8（Windows PowerShell 5.1）。

## 免责声明

本项目仅供学习、研究与本人账号的自动化联调使用。使用者应自行遵守相关服务条款与法律法规，因使用本项目产生的任何后果由使用者自行承担。
