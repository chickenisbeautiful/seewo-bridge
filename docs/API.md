# HTTP API 参考

除 `GET /`（网页面板）与 `GET /healthz` 外，所有接口都需要：

```http
Authorization: Bearer <ACCESS_KEY>
```

默认端口 8787（容器内 8080）。错误统一返回：

```json
{"error":{"code":"...","message":"...","detail":{...}}}
```

| HTTP 状态 | 含义 |
|---|---|
| 400 | 参数错误 |
| 401 | 密钥错误 |
| 403 | 未允许（`ALLOW_SEND=false` 或未带 `allowSend=true`） |
| 409 | 还没有会话 / 没有可上报的留言 |
| 413 | 请求过大 |
| 429 | 发送过快（最小间隔 2 秒） |
| 502 / 504 | 上游失败（`code=seewo_auth` 表示登录态失效） |

会话状态 `state`：`no_session` 尚无会话；`starting` 正在验证；`ok` 正常；`needs_relogin` 希沃拒绝了 token（需要在微信里重新打开小程序换证）；`error` 网络或上游临时故障，会自动重试。

## 1. 基础接口

| 方法与路径 | 说明 |
|---|---|
| `GET /healthz` | 健康检查，无需密钥，返回 200 |
| `GET /api/status` | 会话状态、孩子姓名（从留言推断）、最近同步/检查时间、最近错误、是否允许发送 |
| `POST /api/session` | 推送会话（登录器使用）；内容未变时只当心跳，不触发上游请求 |
| `DELETE /api/session` | 清除服务端保存的会话 |
| `POST /api/probe` | 立即检查一次会话 |
| `GET /api/messages` | 读留言，见下 |
| `POST /api/send` | 发送留言，见下 |
| `GET /api/emoji` | 24 个内置表情的 id、名称与本地 URL |
| `GET /api/settings` / `POST /api/settings` | 读取/局部更新 AI 与 OneBot 设置（密钥不回显） |
| `POST /api/settings/test/ai` | 向配置的 OpenAI 兼容端点发一条极小请求并返回模型与延迟 |
| `POST /api/settings/test/onebot` | 调用 OneBot v11 `get_status`（失败再试 `get_login_info`） |
| `POST /api/ai/generate` | 用最近留言生成一句回复文本，**只返回文本，绝不自动发送** |
| `POST /api/onebot/report` | 把最新一条孩子留言推给 OneBot（`http_api` / `astrbot` 模式） |

### 读取留言 `GET /api/messages`

查询参数：

- `page`：页码（默认 1；上游语义 `page=1` 是最新一页）
- `pageSize`：每页条数（默认 20）
- `content=1`：返回正文、发送者姓名与资源链接；不传时**只返回元数据**
- `refresh=1`：跳过 15 秒缓存强制刷新

上游 `totalCount` 不可靠：请逐页读取直到某页为空，并按 `Id` 去重。

```bash
curl -H "Authorization: Bearer $ACCESS_KEY" "http://127.0.0.1:8787/api/messages?pageSize=20"
curl -H "Authorization: Bearer $ACCESS_KEY" "http://127.0.0.1:8787/api/messages?content=1&refresh=1"
```

### 发送留言 `POST /api/send`

- 文字 / 内置表情：`Content-Type: application/json`

```json
{"type":"text","text":"你好","allowSend":true}
```

```json
{"type":"emoji","emojiId":"1","allowSend":true}
```

- 图片 / 贺卡：`multipart/form-data`
  - 字段 `type=image|card`、`allowSend=true`、可选 `cardText`（贺卡正文）、文件字段 `file`（PNG/JPEG，按文件头校验，最大 20 MB）

约束：必须同时满足服务端 `ALLOW_SEND=true` 与请求里的 `allowSend=true`，否则 403；两次发送至少间隔 2 秒（否则 429）；文字与贺卡正文最长 200 字。

```bash
curl -H "Authorization: Bearer $ACCESS_KEY" -H "Content-Type: application/json" \
  -d '{"type":"text","text":"测试消息，请忽略","allowSend":true}' \
  http://127.0.0.1:8787/api/send

curl -H "Authorization: Bearer $ACCESS_KEY" \
  -F "type=image" -F "allowSend=true" -F "file=@test.png" \
  http://127.0.0.1:8787/api/send
```

### 设置 `POST /api/settings`

局部更新 `{"ai":{...},"onebot":{...}}`：

- 密钥字段省略 = 保持不变；`null` 或 `""` = 清除。
- 接口只回显 `hasApiKey` / `hasAccessToken`，**永不返回密钥明文**。
- 加密保存在 `data/settings.seal`（600 权限），与 `session.seal` 使用同一把主密钥。
- `OneBot 对接方式` 三种：`http_api`、`astrbot`、`ws_client`（详见 [工作原理](工作原理.md#4-onebot-v11-适配)）。

## 2. OpenAI 兼容接口（`/v1/*`）

- `base_url`：`http://<主机>:8787/v1`
- `api_key`：与 `ACCESS_KEY` 相同（同一个 `Authorization: Bearer`）

| 方法与路径 | 说明 |
|---|---|
| `GET /v1/models` | 列出 `seewo-notes`（默认，只给元数据）与 `seewo-notes-content`（显式要看正文） |
| `POST /v1/chat/completions` | 返回当前与孩子的对话记录（不是 LLM 生成的内容）；支持 `stream: true` 真 SSE 与 `stream_options.include_usage` |

请求体可选扩展字段（OpenAI SDK 用 `extra_body`）：

| 字段 | 说明 |
|---|---|
| `seewo_content` | 等价于选 `seewo-notes-content`，返回正文 |
| `seewo_page_size` | 每页读取条数 |
| `seewo_max_items` | 最多返回条数 |
| `seewo_refresh` | 强制刷新上游缓存 |
| `seewo_send` | 把最后一条 user 消息作为文字留言发送（仍需 `ALLOW_SEND=true`） |

```bash
curl -H "Authorization: Bearer $ACCESS_KEY" http://127.0.0.1:8787/v1/models

curl -H "Authorization: Bearer $ACCESS_KEY" -H "Content-Type: application/json" \
  -d '{"model":"seewo-notes-content","messages":[{"role":"user","content":"看看最近的留言"}]}' \
  http://127.0.0.1:8787/v1/chat/completions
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

## 3. OneBot v11 兼容端点

同一端口提供标准 OneBot v11 HTTP API（`access_token` 用 `ACCESS_KEY`，即 `Authorization: Bearer`）：

`get_status`、`get_login_info`、`get_version_info`、`get_friend_list`、`can_send_image`、`can_send_record`、`send_msg`、`send_private_msg`。

- `send_msg` 支持字符串或文本段数组，映射到文字留言发送（同样受 `ALLOW_SEND=true` 与频率限制约束）。
- UID 是字符串，`user_id` 用其 SHA-256 前 14 位十六进制转换成数值。
- `GET` 也可用于只读动作；响应形状为 `{"status":"ok","retcode":0,"data":{...},"message":""}`。
- `can_send_image` / `can_send_record` 固定为 false。
- 消息同步规则与三种对接模式详见 [工作原理](工作原理.md#4-onebot-v11-适配)。
