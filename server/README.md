# seewo-bridge 服务端

希沃云班「亲情留言」桥接服务：持有一份由 Windows 登录器推送的会话，代替你在局域网/本机读取和发送亲情留言，并提供一个网页面板和一组 HTTP API。**只依赖 Python 标准库**，容器镜像构建时不需要任何包索引。

它只能读取/发送**本人已登录账号**的留言；发送功能默认关闭，且每次发送都要显式确认。

## 1. Docker 部署（目标形态）

```sh
cd server
cp .env.example .env          # 填写 ACCESS_KEY（至少 16 个随机字符）
docker compose up -d --build
```

- 面板：`http://<主机>:8787/`；健康检查：`http://<主机>:8787/healthz`
- 日志：`docker compose logs -f`；停止：`docker compose down`（数据保留）
- 会话与密钥存放在项目目录下的 `data/`（bind mount），重建容器不会丢；数据跟着项目所在的卷走。容器以 UID 10001 运行，部署前需 `sudo chown 10001:10001 data && sudo chmod 700 data`
- 容器以非 root 运行，根文件系统只读，丢弃全部 capabilities

本地无法直连 Docker Hub 时，可在 `.env` 里设置镜像源，例如 `BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim`，并先 `sudo docker pull` 该镜像；基础镜像自带 CA 证书，构建阶段不需要外网。

`BIND` 决定发布到哪个地址（默认 `0.0.0.0`，即整个局域网可达，API 受 `ACCESS_KEY` 保护）。

## 2. 没有 Docker 时：在 Windows 上原生运行

WSL 2 / Docker Desktop 还没就绪时，同一份代码可以直接在 Windows 上跑：

```powershell
cd server
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -InstallPython   # 首次：下载 python.org 的嵌入式 Python
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -Start
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -Status
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run-local.ps1 -Stop
```

设置同样读自 `server\.env`。原生模式默认只监听 `127.0.0.1`（需要让局域网访问时在 `.env` 设 `LOCAL_BIND=0.0.0.0`）。日志在 `%LOCALAPPDATA%\SeewoBridge\logs\`。

## 3. 配置项

| 变量 | 默认 | 说明 |
|---|---|---|
| `ACCESS_KEY` | 必填 | 保护面板与 API 的访问密钥，登录器要用同一个值 |
| `ALLOW_SEND` | `false` | 是否允许发送留言；关闭时发送接口一律返回 403 |
| `PROBE_INTERVAL` | `600` | 自动检查会话的间隔（秒）；网络类错误会更快重试 |
| `SESSION_KEY` | 自动生成 | 加密会话文件的密钥（base64，至少 16 字节）；不提供时在数据目录生成一次 |
| `PORT` / `HOST` / `DATA_DIR` | `8080` / `0.0.0.0` / `/data` | 监听端口、地址与数据目录 |
| `SEEWO_PROXY` | 无 | 访问希沃接口时经过的 HTTP(S) 代理；默认直连 |
| `LOG_LEVEL` | `INFO` | 日志级别 |
| `AI_BASE_URL` / `AI_API_KEY` / `AI_MODEL` | 空 | AI 设置卡片的初始值（仅在首次生成 `data/settings.seal` 时生效） |
| `ONEBOT_API_URL` / `ONEBOT_ACCESS_TOKEN` | 空 | OneBot 设置卡片的初始值 |

Compose 专用：`BIND`、`PORT`（发布到宿主机）、`BASE_IMAGE`。原生运行专用：`LOCAL_BIND`。

## 3.1 面板布局

按「左侧大聊天区 + 右栏状态/发送 + 右上角设置」的两栏布局：

- **聊天区**（左，占约 2/3 宽）：接口每页按时间从旧到新返回（第 1 页是最新的 20 条），面板据此把消息排成气泡、家长靠右、孩子靠左，**最新一条在最下方**并自动滚到底；「加载更早的留言」是吸顶按钮，向上翻页时保持当前位置。顶部「显示正文」**默认勾选**（即默认显式请求 `content=1` 显示原文），取消后只读取元数据、不显示正文。
- **状态显示**（右上）：会话状态徽标、孩子姓名/UID、同步与检查时间等小卡片，以及检查/刷新按钮。
- **发送框**（右下）：文字输入、表情大图预览、24 个内置表情选择（可折叠）、AI 生成回复、图片/贺卡发送。
- **设置**（顶栏右上 ⚙）：点开右侧抽屉，里面是「AI 设置」「OneBot v11 设置」两张卡片；点遮罩、✕ 或 Esc 关闭。未连接时按钮不显示。

适配深色/浅色系统主题，窄屏自动改为单栏；所有样式与脚本均为同源静态文件，不加载任何外部资源。

## 4. HTTP API

除 `GET /`（面板）和 `GET /healthz` 外，所有接口都需要 `Authorization: Bearer <ACCESS_KEY>`。

| 方法与路径 | 说明 |
|---|---|
| `GET /api/status` | 会话状态、孩子姓名（从留言推断）、最近同步/检查时间、最近错误、是否允许发送 |
| `POST /api/session` | 推送会话（登录器使用）；内容未变时只当心跳，不触发任何上游请求 |
| `DELETE /api/session` | 清除服务端保存的会话 |
| `POST /api/probe` | 立即检查一次会话 |
| `GET /api/messages?page=1&pageSize=20&content=1&refresh=1` | 读留言。`page` 是页码（上游语义如此，且 `totalCount` 不可靠，请逐页读取直到某页为空并按 `Id` 去重）；默认**只返回元数据**，`content=1` 才返回正文、发送者姓名与资源链接；相同请求 15 秒内走缓存，`refresh=1` 强制刷新 |
| `POST /api/send` | 发送留言，见下 |

`POST /api/send`：

- 文字 / 内置表情：`Content-Type: application/json`
  `{"type":"text","text":"你好","allowSend":true}`、`{"type":"emoji","emojiId":"1","allowSend":true}`
- 图片 / 贺卡：`multipart/form-data`，字段 `type=image|card`、`allowSend=true`、可选 `cardText`（贺卡正文，必填项为 `card`），文件字段 `file`（PNG/JPEG，按文件头校验，最大 20 MB）

必须同时满足 `ALLOW_SEND=true` 与请求里的 `allowSend=true`，否则 403；两次发送至少间隔 2 秒（否则 429）；文字与贺卡正文最长 200 字。

错误返回统一为 `{"error":{"code":"...","message":"...","detail":{...}}}`：400 参数错误，401 密钥错误，403 未允许，409 还没有会话，413 过大，429 过快，502/504 上游失败（`code=seewo_auth` 表示登录态失效）。

会话状态（`state`）：`no_session` 尚无会话；`starting` 正在验证；`ok` 正常；`needs_relogin` 希沃拒绝了 token——需要在微信里打开「希沃云班」小程序换证，登录器会自动同步；`error` 网络或服务端临时故障，会自动重试。

示例：

```sh
curl -s -H "Authorization: Bearer $ACCESS_KEY" http://127.0.0.1:8787/api/status
curl -s -H "Authorization: Bearer $ACCESS_KEY" "http://127.0.0.1:8787/api/messages?pageSize=20"
```

## 4.1 OpenAI 兼容 API（AI 联调）

同一端口上另有一组 `/v1/*` 接口，**只是新增通道，不影响 OneBot v11 链路**：服务器原有的 onebot 相关服务、以及 `/api/*` 全部原语（OneBot v11 适配所需的轮询、发送、状态）都保持原样。用途是把希沃留言桥接伪装成一个 OpenAI 兼容的"模型"，让任何支持 OpenAI API 的 AI 客户端 / 框架（OpenAI SDK、Cherry Studio、Open WebUI、LangChain、AstrBot 等）把 `base_url` 指过来就能联调。

- `base_url`：`http://<主机>:8787/v1`，`api_key` = `ACCESS_KEY`（同一个 `Authorization: Bearer`）
- `GET /v1/models`：列出 `seewo-notes`（默认，**只给元数据**）和 `seewo-notes-content`（显式要看正文）
- `POST /v1/chat/completions`：标准 Chat Completions 请求；返回的 `choices[0].message.content` 是**当前与孩子的对话记录**（状态、孩子姓名、每条留言的时间/方向/类型、正文按模型决定是否显示），而不是 LLM 生成的内容
- 支持 `stream: true`（真·chunked SSE，标准 `chat.completion.chunk` + `data: [DONE]`）与 `stream_options.include_usage`；响应带 `usage` 和自定义 `seewo` 字段（state、childName、returnedCount、contentShown、cached、sent）
- 错误体是 OpenAI 风格：`{"error":{"message":...,"type":...,"code":...}}`；401/403/409/429/502 分别对应密钥、未允许发送、还没有会话、频率限制、上游失败

```sh
curl -s -H "Authorization: Bearer $ACCESS_KEY" http://127.0.0.1:8787/v1/models
curl -s -H "Authorization: Bearer $ACCESS_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"seewo-notes-content","messages":[{"role":"user","content":"看看最近的留言"}]}' \
  http://127.0.0.1:8787/v1/chat/completions
```

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="<ACCESS_KEY>")
print(client.chat.completions.create(model="seewo-notes-content",
      messages=[{"role": "user", "content": "看看最近的留言"}]).choices[0].message.content)
```

可选的 `seewo_*` 扩展字段（OpenAI SDK 用 `extra_body={...}` 传）：`seewo_content`（等同选 `-content` 模型）、`seewo_page_size`、`seewo_max_items`、`seewo_refresh`、`seewo_send`。`seewo_send=true` 时把 `messages` 里**最后一条 user 消息**作为文字留言发到希沃，仍需服务端 `ALLOW_SEND=true`，并遵守 200 字上限与 2 秒间隔；默认不发送任何东西。正文默认隐藏、不写日志、不落盘的原则同样适用：只有显式选 `seewo-notes-content` 或 `seewo_content` 才返回正文。

## 4.2 面板里的 AI / OneBot 设置

WebUI 的「AI 设置」「OneBot v11 设置」两张卡片由 `GET/POST /api/settings` 支撑，密钥与 token 用会话同一把主密钥加密存在 `data/settings.seal`（与 `session.seal` 同目录，600 权限）；接口只回显 `hasApiKey` / `hasAccessToken`，**永不返回密钥明文**。`.env` 里的 `AI_*` / `ONEBOT_*` 只作为首次生成设置文件的初始值，之后以面板保存为准。

| 方法与路径 | 说明 |
|---|---|
| `GET /api/settings` | 当前设置（密钥已掩码）、最近一次测试/上报结果、是否已就绪 |
| `POST /api/settings` | 局部更新 `{"ai":{...},"onebot":{...}}`；密钥字段省略=保持不变，`null`/`""`=清除 |
| `POST /api/settings/test/ai` | 向配置的 OpenAI 兼容端点发一条极小的 chat completion，返回模型与延迟 |
| `POST /api/settings/test/onebot` | 调用 OneBot v11 `get_status`（失败再试 `get_login_info`） |
| `POST /api/ai/generate` | 用最近留言（显式读取正文）生成一句回复文本，**只填进发送框，绝不自动发送** |
| `POST /api/onebot/report` | 显式把最新一条孩子留言以 `[希沃留言] …` 推给 `send_msg`；AstrBot 模式改为 POST 一条 OneBot v11 私聊事件；需开启「允许上报」并填 user_id（HTTP API 模式） |
| `GET /api/emoji` | 24 个内置表情的 id、名称与本地 URL |

`AI 设置`填 `baseUrl`（如 `https://api.openai.com/v1`）、`model`、可选 `apiKey` 与系统提示词；`OneBot 设置`选对接方式后填 HTTP API 地址（如 `http://127.0.0.1:3000`）、可选 Access Token、上报目标 `user_id`。两者都由服务端发请求，浏览器不接触第三方密钥，也不受 CSP/CORS 限制。

`对接方式`有三种：

- **OneBot v11 HTTP API**（默认）：把设置当成标准 OneBot 客户端，调用 `<apiUrl>/get_status`、`<apiUrl>/send_msg`；需要填上报目标 `user_id`。
- **AstrBot（aiocqhttp 事件上报）**：把留言包装成 OneBot v11 私聊消息事件 POST 到 `<apiUrl>/`（带 `X-Self-ID`），对应 AstrBot `aiocqhttp` 适配器的 HTTP POST 上报端点；`Self ID` 填机器人自身 QQ 号（留空自动生成），`事件 user_id` 是虚拟发送者的数值 ID（留空自动生成）。该端点不校验签名；「测试连接」只发一个 lifecycle 元事件，不触发大模型、不发消息。
- **AstrBot OneBot 反向 WebSocket（`ws_client`）**：桥内置 OneBot v11 实现端（`onebot_ws.py`），主动连接 AstrBot 里新建的普通 OneBot（aiocqhttp）机器人：`apiUrl` 填 `ws://主机:端口/ws`，`Access Token` 填该机器人的反向 WebSocket Token，`Self ID`/`事件 user_id` 留空自动生成。连接头带 `X-Self-ID`、`X-Client-Role: Universal`、`Authorization: Bearer <token>`；连上先发 `meta_event.lifecycle.connect`，每 5 秒读一次留言（首次只建基线、不回复历史），把**孩子新**发的文字留言按 OneBot v11 私聊事件推送（表情转占位文本，无正文的图片/贺卡跳过，家长自己的消息不推），并应答 AstrBot 的 `get_status`、`get_login_info`、`get_friend_list`、`get_version_info`、`send_private_msg`、`send_msg` 等动作（回复文本经 `POST /api/send` 发回希沃，仍受 2 秒频控与 200 字限制）；响应原样带回 `echo`。断线自动重连（1→15 秒退避），设置变更自动重连，「测试连接」只做一次握手（用不同的 X-Self-ID，不占用在线连接槽位）；该模式下「立即上报最新留言」按钮禁用（新留言会自动推送）。

演示时也可以把 AI 卡片的 Base URL 指向**本服务自己**的 `/v1` 接口（模型填 `seewo-notes`），这样不需要外部账号也能体验联调；接入真实大模型时把 Base URL / 模型 / API Key 换成对方的即可。

与 AstrBot 的绑定**不需要任何 AstrBot 插件**：在 AstrBot 的机器人列表里新增一个普通的 **OneBot（aiocqhttp）机器人**（`type=aiocqhttp`，设置反向 WebSocket 监听地址、端口与独立 Token），然后在桥的 OneBot 设置卡片选择 `ws_client` 模式，API 地址填 `ws://<主机>:<端口>/ws`、Access Token 填同一个 Token 即可。连接成功后 AstrBot 日志会出现 `Loading IM platform adapter aiocqhttp(...)` 与 `aiocqhttp(OneBot v11) 适配器已连接。`。Token 加密保存在 `data/settings.seal`，不会返回浏览器。

## 4.3 OneBot v11 兼容端点

同一端口还提供标准 OneBot v11 HTTP API（`access_token` 用 `ACCESS_KEY`，即 `Authorization: Bearer`）：`get_status`、`get_login_info`、`get_version_info`、`get_friend_list`、`can_send_image`、`can_send_record`、`send_msg`、`send_private_msg`。`send_msg` 支持字符串或文本段数组，映射到 `/api/send` 的文字发送（同样受 `ALLOW_SEND` 与频率限制约束）；UID 是字符串，因此 `user_id` 用其 SHA-256 前 14 位十六进制转换成数值。`GET` 也可用于只读动作。响应形状为 `{"status":"ok","retcode":0,"data":{...},"message":""}`。

### 4.3.1 消息同步规则

**没有自动同步/事件上报**：服务端不会轮询希沃留言再主动推给 OneBot，也不提供 WebSocket/事件流。`PROBE_INTERVAL` 只检查会话是否有效；WebUI 每 30 秒轮询 `/api/status` 与 `/api/messages?page=1` 只是刷新自己的聊天区。目前有两条独立链路：

| 方向 | 触发方式 | 规则 |
|---|---|---|
| OneBot → 希沃（**入站**） | 外部 OneBot 客户端调用 `/send_msg` 或 `/send_private_msg` | 只取 `message`（字符串或纯文本段数组），忽略 `user_id` / `message_type`，一律作为**文字留言发给绑定的孩子**；需服务端 `ALLOW_SEND=true`，两秒内重复调用返回 `retcode=429`；文字上限 200 字；返回的 `message_id` 是发送时间戳（毫秒）。`get_status.online` 只在会话 `state=ok` 时为 true，`get_friend_list` 返回孩子（数值 ID + 姓名）。`can_send_image` / `can_send_record` 固定为 false |
| 希沃 → OneBot（**出站**） | 面板「立即上报最新留言」或 `POST /api/onebot/report` | 需 `enabled=true` + `apiUrl` + `reportEnabled=true`；以 `refresh=true` 强制刷新并显式读取正文，取**第 1 页（最新 20 条）里最新一条孩子发的文字留言**，组装 `[希沃留言] <孩子姓名>：<正文>`（截断到 500 字）。`http_api` 模式调用对端 `send_msg`（还需 `reportUserId`）；`astrbot` 模式把同一段文本包装成 OneBot v11 私聊事件 POST 给 AstrBot 的 aiocqhttp 端点（`POST /` + `X-Self-ID`）。结果记入 `lastReport`，响应不回显正文。没有符合条件的留言返回 409 `no_message` |

要点：出站是**手动、单条、不去重**（每次点都发同一条最新留言），只上报文字留言（图片/表情/贺卡不报），只上报孩子发的（家长自己发的不报）；第三方 Access Token 只放在服务端请求头，绝不返回浏览器。要做自动同步，可在外部用 `GET /api/messages`（按 `Id` 去重后作为消息事件）配合 `POST /api/send` 自行实现轮询，服务端目前不内置该循环。

使用 `ws_client` 模式接入 AstrBot 时，桥内置的反向 WS 客户端按 `Id` 去重并把孩子的新留言作为 OneBot 事件推送，AstrBot 的 `send_private_msg`/`send_msg` 调用再经 `POST /api/send` 发回希沃。本节的手动上报（HTTP API / `astrbot` 事件上报模式）仍保留，但 `ws_client` 模式下按钮禁用。

## 4.4 内置表情文件

`app/seewo_bridge/static/emoji/1.png … 24.png` 是小程序 `emojiList` 里 24 张内置表情图（从 `https://m-campus.seewo.com/class/static/images/*.png` 下载，共约 0.5 MB），随镜像一起发布，由 `GET /emoji/<id>.png` 提供（同源、无需密钥、缓存一天）。面板发送区有表情选择网格与预览，勾选「显示正文」后留言里的表情消息也直接显示对应图片，不依赖外部网络。

## 5. 它如何处理登录态

- 请求希沃接口时只带 `x-auth-token=<token>` 这一个 Cookie，外加登录器同步过来的、尚未过期的其它 Cookie。
- 实测：只要 token 有效，仅凭 token 就能读写；换证接口 `/class/x-cookie` 可以用 token 换新 Cookie，且不会让旧 Cookie 失效。服务端把它作为遇到 WAF 拦截页（非 JSON 响应）时的兜底：换一次新 Cookie 后重试一次。
- token 本身的寿命未知（小程序本地按 7 天处理）。**以 401 为准**：收到 401 即进入 `needs_relogin`。
- 会话文件用 HKDF-SHA256 派生的两把密钥加密并认证（加密后 MAC），磁盘上没有明文 token。

## 6. 安全边界

- 请只在可信局域网使用；面板和 API 都要密钥，**接口**默认只返回元数据（`content=1` 才给正文），正文不写日志、不落盘；面板按需求默认勾选「显示正文」，取消勾选后不再请求正文。
- 发送是对方可见的操作，所以默认关闭（`ALLOW_SEND=true` 才开启）且需要显式确认，并受频率限制。
- 会话 token 等同于你的登录凭证：数据卷、`.env`、登录器配置目录都不要外传。
- 这是对微信小程序的逆向使用，可能违反服务条款并带来账号风险；请只用于本人账号并自行评估。

## 7. 测试

```sh
python run-tests.py     # 在 server 目录下；只访问本地回环假服务，不触碰真实接口
```

## 8. 后续

OneBot v11 适配（本仓库内）现已提供标准 HTTP 端点（见 4.3），服务器上既有的 OneBot v11 链路保持不变、无需改动；面板里还能配置它去连已有的 OneBot 实现并手动上报留言。这个服务已提供所需的全部原语：轮询 `GET /api/messages`（按 `Id` 去重后作为消息事件上报）、用 `POST /api/send` 发送回复、用 `GET /api/status` 的 `needs_relogin` 产生离线/重新登录提示。想快速给 AI 应用联调时，可直接使用 4.1 的 OpenAI 兼容接口，两者互不干扰。
