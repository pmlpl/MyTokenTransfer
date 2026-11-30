# 网关 API（对外 `/v1/*`）

> 一句话定位：只做 OpenAI 兼容的四个端点，让任意「OpenAI 兼容客户端」零改造接入。所有端点合用一个令牌 `GATEWAY_TOKEN`。

相关页面：[api-reference.md](api-reference.md)（管理台端点清单）· [scheduling.md](scheduling.md)（失败后怎么兜底）· [billing-and-usage.md](billing-and-usage.md)（成本怎么算）

---

## 1. 接入信息

```
Base URL : http://<host>:<WEB_PORT>/v1        # 默认 8080；本仓库当前 8085
           本地后端直连：http://127.0.0.1:8082/v1
API Key  : <GATEWAY_TOKEN>                    # 根 .env，或管理台 Playground 页查看
Auth     : Authorization: Bearer <GATEWAY_TOKEN>
```

管理台 Playground 页会给出两个地址：

| 标签 | 取值 | 用途 |
| --- | --- | --- |
| 固定地址 | `http://<Tailscale-IP>:<WEB_PORT>/v1` | 跨网络可用，不随物理网络变化（推荐） |
| 本机地址 | `window.location.origin` + `/v1` | 跟随浏览器访问来源（dev = Vite 5175，prod = nginx 端口） |

## 2. 鉴权

| 项 | 说明 |
| --- | --- |
| 依赖 | `core/deps.py: require_gateway`，挂在整个 `/v1` 路由上（`/v1/messages*` 除外，见第 8 节） |
| 头 | `Authorization: Bearer <GATEWAY_TOKEN>` |
| 缺失 | `401 Missing gateway token` |
| 不匹配 | `401 Invalid gateway token`（`hmac.compare_digest` 常数时间比对） |
| 与管理台鉴权的关系 | **完全独立**。管理台用 `Bearer <session-token>`（`require_auth`）。网关令牌错**不会**登出管理台会话 —— 前端 `api/client.ts` 里有专门判断：URL 含 `/v1/` 的 401 不触发 logout。 |

## 3. 端点总览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/v1/chat/completions` | 对话补全（支持 `stream`）；生图渠道会自动分发到生图接口（消息带参考图 → 图生图，纯文本 → 文生图） |
| `POST` | `/v1/embeddings` | 向量嵌入 |
| `POST` | `/v1/images/generations` | 生图（文生图） |
| `POST` | `/v1/images/edits` | 生图（图生图/改图，参考图 + 编辑指令） |
| `GET` | `/v1/models` | 列出所有启用通道对应的虚拟模型（附 `context_length`） |
| `POST` | `/v1/messages` | **Anthropic Messages 兼容**（支持 `stream`）；边缘翻译层转 OpenAI 格式走同一套管线，见第 8 节 |
| `POST` | `/v1/messages/count_tokens` | Anthropic token 计数（粗略估算值） |

前四个端点有共同的**前置校验**（`api/relay.py`）：

1. 请求体必须能解析为 JSON —— 否则 `400 请求体不是合法 JSON`
2. 必须有 `model` 字段 —— 否则 `400 缺少 model 字段`
3. `model` 必须是某个 `is_active=true` 的通道的 `virtual_model` —— 否则 `404 未找到 model '<model>' 对应的通道`

> `model` 填的是**虚拟模型名**（通道名），不是上游的原生模型名。**一个虚拟模型 = 一个通道 = 一套 Tier 结构**，所以换上游只需改管理台，客户端不动。

---

## 4. `POST /v1/chat/completions`

### 请求

标准 OpenAI 请求体，原样透传（除 `model` 会被替换成上游原生模型名）。

```json
{
  "model": "<通道虚拟模型名>",
  "messages": [
    {"role": "system", "content": "You are a helpful assistant."},
    {"role": "user", "content": "用一句话介绍你自己"}
  ],
  "temperature": 0.7,
  "stream": false
}
```

| 字段 | 必填 | 说明 |
| --- | :---: | --- |
| `model` | ✅ | 虚拟模型名 |
| `messages` | ✅ | 原样透传 |
| `stream` | ⬜ | `true` 时走 SSE |
| 其它 | ⬜ | `temperature` / `max_tokens` / `tools` 等一律原样透传，网关不做字段白名单 |

### 响应（非流式）

上游 JSON 原样返回，含 `usage`（`prompt_tokens` / `completion_tokens` / `total_tokens`，以及可能的缓存命中计数，见 [billing-and-usage.md](billing-and-usage.md)）。

### 响应（流式 `stream=true`）

- `Content-Type: text/event-stream`，逐块透传上游 `data:` 行，以 `data: [DONE]` 结束。
- 链路各层都为流式做过配置：
  - nginx：`proxy_buffering off`、`proxy_cache off`、`proxy_read_timeout 900s`、`chunked_transfer_encoding on`
  - Vite dev proxy：`proxy.on('proxyRes')` 里删掉 `content-encoding`，不缓冲
  - `accounting.py` 用**独立 DB 会话**写日志 —— 客户端中途断开、主会话已关也能落库

### 429 与排队等槽位（限流行为）

上游账号全部限流时，网关**不会立即** 429：请求先在网关内排队（预算默认 25 秒，0.5 秒一轮轮询等最早恢复的账号），拿到槽位再转发；预算耗尽或排队已满才返回：

```
HTTP/1.1 429
Retry-After: 20

{"error": {"message": "上游账号均已限流，请 20 秒后重试", "type": "rate_limited"}}
```

- **`Retry-After` 必带**（整数秒）：能算出剩余等待就按剩余给（指向最早可用的槽位），算不出填 20。客户端按这个头定重试节奏即可，无需自己猜退避。
- **响应体结构不变**：`{error:{message,type}}`，`type` 恒为 `rate_limited`；`message` 会说明被什么挡住（账号限流 / 模型额度 / 请求条数 / token 预算 / 排队已满）。
- **流式调用同样生效**：`stream=true` 要么等待后正常出流，要么在开流**之前** 429 + `Retry-After`——绝不会「先 200 开流再中途断流」。
- 429 的全部触发：排队预算耗尽（`MTT_RELAY_QUEUE_WAIT_BUDGET`，默认 25s）、同时排队超上限（`MTT_RELAY_QUEUE_MAX`，默认 32）、TPM/RPM 事前预算等不到。机制细节见 [scheduling.md](scheduling.md) §2 ⑤。

### 生图渠道自动分发（本项目特有的行为）

如果该通道的 `virtual_model` 或 `name` 含生图特征词，`/v1/chat/completions` **不会**报错，而是自动改走生图接口，并把图片 URL 包装成聊天响应返回。**消息带参考图（多模态 `image_url` 段）→ `images/edits`（图生图），纯文本 → `images/generations`（文生图）**：

```python
# app/relay/capabilities.py —— 唯一事实源，relay 与 health_check 共用
IMAGE_MODEL_HINTS = (
    "image", "img", "t2i", "dall-e", "sora", "flux", "midjourney",   # 通用
    "sensenova-u", "seedream", "seededit", "cogview", "kolors",     # 各家自研
    "hidream", "imagen", "nano-banana", "stable-diffusion", "sdxl",
)
```

设计意图：很多 agent 客户端只会调 `/chat/completions`，遇到生图模型却不知道要换端点。网关替它们识别并分发，**客户端无需改任何配置**；发多模态消息（文本 + 图片）就自动图生图。

⚠️ 判定是**子串启发式**，不是权限表。如果虚拟模型名不含任何特征词（如把通道命名成 `sensenova-u1.6-lite` 但特征词表里没有 `sensenova-u`），`/chat/completions` 会把它当普通对话模型转发，上游会回 400。两个解法：往特征词表补该家族，或**直接调 `/v1/images/generations`**（该端点不做判定）。

对应地，健康探测也会识别生图模型名并改走「列模型接口」验证密钥（生图模型对 chat 请求会回 400）。

```bash
curl http://127.0.0.1:8085/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model":"agnes-image-2.5-flash","messages":[{"role":"user","content":"画一只猫"}]}'
# → 自动走 images/generations，返回里带图片 URL
```

---

## 5. `POST /v1/embeddings`

```bash
curl http://127.0.0.1:8085/v1/embeddings \
  -H "Authorization: Bearer $GATEWAY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model":"<embedding 虚拟模型名>","input":["hello","world"]}'
```

请求体原样透传（`input` 可为字符串或字符串数组）。同样要求 `model` 是已启用通道。

---

## 6. `POST /v1/images/generations`

```bash
curl http://127.0.0.1:8085/v1/images/generations \
  -H "Authorization: Bearer $GATEWAY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model":"<生图虚拟模型名>","prompt":"一只戴宇航头盔的柴犬","n":1}'
```

与 chat 端点的区别：**不做生图特征词判断**，直接按生图路径转发（因为调用方已经明确知道这是生图端点）。

上游只需要 `base_url` 是 OpenAI 兼容基址（含版本段），网关拼 `/images/generations`。以商汤日日新为例（`base_url = https://token.sensenova.cn/v1`）：

```bash
curl http://127.0.0.1:8085/v1/images/generations \
  -H "Authorization: Bearer $GATEWAY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model":"sensenova-u1.6-lite","prompt":"一位气质温婉的年轻女孩","size":"2048x2048","response_format":"url"}'
# → 网关转发到 https://token.sensenova.cn/v1/images/generations
```

上游约束（网关不代改的项，客户端需自己守）：

| 项 | 说明 |
|---|---|
| `n` | 商汤 U 系列**只支持 1**；网关仅在缺省时补 `1`，传大于 1 由上游回 400 |
| `response_format` | 商汤默认 `b64_json`；要 URL 必须显式传 `url`（有效期 24h，不落库）。**经 chat 入口分发时网关会自动补 `url`**，直连本端点则不改写 |
| 超时 | 网关硬编码 120s；4K + `self_correction=true` 接近上限，超时会切下一把 key 而非重试成功 |
| 计费 | 商汤生图响应带 `usage`（`input_tokens`/`output_tokens`），网关折成 `prompt_tokens`/`completion_tokens` 写 `CallLog` 记账（其他家上游不回 usage 则记 0） |

**网关代补的商汤默认值**（仅客户端**没显式传**时生效，传了以客户端为准；只对商汤生图渠道生效，补给别家会吃 400）：

- `watermark`：官方默认 `true`（打日日新 Logo 水印），但这是商汤私有参数，标准 OpenAI 客户端（第三方生图 App 等）没有地方传，永远只能拿到带水印的图。网关默认补 `SENSENOVA_IMAGE_WATERMARK`（默认 `false` = 无水印）。无水印公测期免费、官方声明将来转付费，届时在 `.env` 改回 `true` 即可恢复官方默认。

验证路径有两条，别只看一条：

- **Playground 页**（管理台 → Playground）：选中生图模型后会出现参数面板（尺寸 / 张数 / 商汤专用的格式、水印、润色、自修正 + **参考图上传**，上传后即图生图），并可在「images/generations」与「chat 自动分发」两个端点间切换 —— 前者验端点，后者验分发。结果直接渲染成图并可下载。
- **curl 直连 `/v1/images/generations`**：验证的是**端点本身**，能带全参数。两条都通才算链路没问题。

---

## 6.2 `POST /v1/images/edits`（图生图/改图）

参考图 + 编辑指令 → 改图。首个上游是商汤日日新 U 系列（如 `sensenova-u1.6-lite`），走其 OpenAI 兼容基址下的 `POST {base_url}/images/edits`。

```bash
curl http://127.0.0.1:8085/v1/images/edits \
  -H "Authorization: Bearer $GATEWAY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model":"sensenova-u1.6-lite","prompt":"把背景换成雪山","images":[{"image_url":"https://example.com/a.png"}]}'
```

请求体（JSON，**不是** OpenAI 官方 edits 的 multipart —— 商汤这个端点是 JSON 形状，网关对齐商汤）：

| 字段 | 说明 |
|---|---|
| `model` | 生图虚拟模型名（必填） |
| `prompt` | 编辑指令（必填；也支持文字描述区域定位式改图） |
| `images` | 参考图数组（必填），每项 `{"image_url": "..."}`：**公网 URL** 或**完整 Data URL**（`data:image/png;base64,...`，裸 base64 不认）。**最多 5 张，第 1 张为主编辑图** |
| 其余 | 与 `/v1/images/generations` 相同（`size` 默认 `auto` = 自动适配主图、`response_format`、`output_format`、`watermark`、`prompt_extend`、`self_correction`） |

行为要点：

- **载荷归一**：`images` 每项会被归一成 `{"image_url": ...}`；缺图 / 空 / 超 5 张 / 形状不对一律 400，不烧上游调用
- **chat / Anthropic 入口智能分发**：`/v1/chat/completions` 与 `/v1/messages` 的消息里带 `image_url` 段（Anthropic image block 在边缘翻译层折成该形态）→ 自动改投本端点；纯文本消息仍走 `images/generations`（行为不变）
- **无 strength/mask**：U 系列是原生多模态自回归路线（不是扩散模型套壳），编辑力度全靠文字指令描述
- 认证、Tier fallback、key 池、错误分类、`watermark` 默认值等与 `/v1/images/generations` 完全一致（同一套编排，仅 URL 与载荷构造不同）

---

## 6.1 `GET /v1/images/download`

把上游图片取回并以附件形式返回。**不是给普通客户端用的**，只为解决"浏览器下载不了"。

```bash
curl -OJ "http://127.0.0.1:8085/v1/images/download?url=<urlencoded 图片地址>" \
  -H "Authorization: Bearer $GATEWAY_TOKEN"
# → Content-Type: image/png
# → Content-Disposition: attachment; filename="xxx.png"
```

存在理由：生图 CDN（如商汤的 `*.sensecoreapi-oss.cn`）**不返回 CORS 头**，浏览器里 `fetch` 拿不到字节，`<a download>` 对跨域链接又会被忽略 —— 只能右键另存。要给出真正的下载按钮，必须由后端代取一次。

安全边界（`app/relay/image_fetch.py`）：

| 约束 | 说明 |
|---|---|
| 仅 `https` | 拒绝 http 与 `file:` / `ftp:` 等 scheme |
| 解析目标域名 | 任一 IP 落在私网 / 回环 / 链路本地 / 保留段 → 400 |
| 不跟随重定向 | 重定向目标没经过 IP 校验，直接 502 |
| `Content-Type` 必须是 `image/*` | 否则 415 |
| 单张上限 40MB | 否则 413 |

---

## 7. `GET /v1/models`

```bash
curl http://127.0.0.1:8085/v1/models -H "Authorization: Bearer $GATEWAY_TOKEN"
```

响应结构（OpenAI 兼容 + 一个网关自有字段）：

```json
{
  "object": "list",
  "data": [
    {
      "id": "<虚拟模型名>",
      "object": "model",
      "owned_by": "mytokentransfer",
      "type": "image",
      "context_length": 1000000
    }
  ]
}
```

- 数据来源：`channels` 表中 `is_active=true` 的记录，按 `id` 升序。
- `context_length` 从 `model_pricings` 表按模型名取；定价表里没有该模型时为 `0`。
- `type` 是网关加的非标准字段（OpenAI 客户端会忽略未知字段），取值 `chat` / `image`，与生图自动分发用的是同一套判定（`relay/capabilities.py`）。前端靠它决定是否显示生图参数面板，**不再抄第二份特征词表**。

---

## 8. `POST /v1/messages`（Anthropic Messages 兼容）

**边缘适配层**：Anthropic 请求 → 翻译成 OpenAI 格式 → 走**现有的** chat completions 管线（渠道调度 / key 池 / RPM·TPM 令牌桶 / 排队 / 五级降级 / ModelMapping / 用量统计全部照常生效）→ OpenAI 响应 → 翻译回 Anthropic 格式。协议翻译在 `relay/anthropic_translate.py`，端点在 `api/anthropic.py`。

路径必须是 `/v1/messages`：anthropic SDK 在 base_url 后直接拼这个路径。**`ANTHROPIC_BASE_URL` 结尾不要带 `/v1`**。

### 鉴权（与其它 `/v1/*` 不同）

`x-api-key: <GATEWAY_TOKEN>`（anthropic SDK 默认）与 `Authorization: Bearer <GATEWAY_TOKEN>`（Claude Code 的 AUTH_TOKEN 模式）**两种头都收**，校验同一个网关令牌；错误一律返回 Anthropic 错误壳的 401。

### 请求翻译（Anthropic → OpenAI）

| Anthropic | OpenAI |
| --- | --- |
| `system`（字符串或 blocks 数组，blocks 取文本拼接） | 一条 `{role:"system"}` 消息（置首） |
| 字符串 content / text block | 原样文本 |
| assistant 的 `tool_use` block | `tool_calls:[{id, type:"function", function:{name, arguments: JSON.stringify(input)}}]` |
| user 的 `tool_result` block | `{role:"tool", tool_call_id, content}`（多个 tool_result 各自一条，先于正文 user 消息） |
| `image` block（base64 source） | `{type:"image_url", image_url:{url:"data:<media_type>;base64,<data>"}}` |
| `tools: [{name, description, input_schema}]` | `[{type:"function", function:{name, description, parameters: input_schema}}]` |
| `tool_choice: {type:"auto"/"any"/"none"/"tool", name}` | `"auto"` / `"required"` / `"none"` / `{type:"function", function:{name}}` |
| `max_tokens`（**必填**，缺失/非整数 400；`0` 合法——预热 prompt cache 用） | `max_tokens` |
| `temperature` / `top_p` / `stop_sequences` | 原样 / 原样 / `stop` |
| `stream: true` | `stream: true` |
| `cache_control` / `metadata` / `top_k` 等专有字段 | **丢弃**，不透传上游 |

### 响应翻译（OpenAI → Anthropic，非流式）

- `choices[0].message.content` → `[{type:"text", text}]`；`tool_calls` → `[{type:"tool_use", id, name, input}]`（与 text 并存时 text 块在前）
- `finish_reason` 映射：`stop→end_turn`、`length→max_tokens`、`tool_calls→tool_use`、`content_filter→refusal`、其它→`end_turn`
- `usage`：`prompt_tokens→input_tokens`、`completion_tokens→output_tokens`
- `model` 回填客户端请求的**虚拟模型名**

### 流式翻译（OpenAI SSE → Anthropic 事件流，边收边翻不缓存）

- 首 chunk → `message_start`（带 `input_tokens`，首 chunk 没 usage 时先 0，末尾 `message_delta` 补 `output_tokens`）+ `ping`
- `delta.content` 首片段 → `content_block_start {type:"text"}`，后续 → `content_block_delta {type:"text_delta"}`
- `delta.tool_calls[i]` 首片段（含 id/name）→ `content_block_start {type:"tool_use", id, name}`，后续 arguments 增量 → `content_block_delta {type:"input_json_delta", partial_json}`
- `[DONE]` → 依次 `content_block_stop`（每个已开块）→ `message_delta {stop_reason, usage:{output_tokens}}` → `message_stop`
- 事件格式 `event: <name>\ndata: <json>\n\n`，块 index 从 0 递增（按首次出现顺序）
- 上游吐 `{"error":...}` → `event: error` 后终止
- 生图渠道 + `stream:true`（上游无流式）：完整消息合成合法事件流一次性吐出

### 错误映射

统一外壳 `{"type":"error","error":{"type","message"}}`：`400 invalid_request_error` / `401 authentication_error` / `402 billing_error` / `403 permission_error` / `404 not_found_error`（含未知模型）/ `409 conflict_error` / `413 request_too_large` / `429 rate_limit_error` / `500 api_error` / `502·503·529 overloaded_error` / `504 timeout_error`。网关的 429 排队响应**保留 `Retry-After` 头**。

### `POST /v1/messages/count_tokens`

Claude Code 会调；上游没有对应接口，返回粗略估算值（`{input_tokens: N}`，按字符数/3 + 每条消息 4 token + 工具 schema 折算），不查渠道配置。

---

## 9. 客户端接入示例

### curl

```bash
export GATEWAY_TOKEN=<你的令牌>
export BASE=http://127.0.0.1:8085/v1

curl $BASE/models -H "Authorization: Bearer $GATEWAY_TOKEN"

curl $BASE/chat/completions \
  -H "Authorization: Bearer $GATEWAY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model":"<虚拟模型名>","messages":[{"role":"user","content":"你好"}]}'
```

### Python（openai SDK）

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8085/v1", api_key="<GATEWAY_TOKEN>")

# 非流式
r = client.chat.completions.create(
    model="<虚拟模型名>",
    messages=[{"role": "user", "content": "你好"}],
)
print(r.choices[0].message.content, r.usage)

# 流式
for chunk in client.chat.completions.create(
    model="<虚拟模型名>",
    messages=[{"role": "user", "content": "讲个冷笑话"}],
    stream=True,
):
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="", flush=True)
```

### 其它 OpenAI 兼容客户端

因为只依赖 `/v1` 标准路径，以下都只需填 `Base URL` + `API Key` + `Model` 三项：Cline、Cursor、Continue、Dify、LangChain 的 `ChatOpenAI`、自研 Agent。

```
API Base / Base URL : http://<host>:<WEB_PORT>/v1
API Key             : <GATEWAY_TOKEN>
Model               : <通道虚拟模型名>
```

### Anthropic 客户端（anthropic SDK / Claude Code）

```python
from anthropic import Anthropic

client = Anthropic(
    base_url="http://<host>:<WEB_PORT>",   # 结尾不要带 /v1，SDK 自己拼 /v1/messages
    api_key="<GATEWAY_TOKEN>",
)
msg = client.messages.create(
    model="<通道虚拟模型名>",
    max_tokens=1024,
    messages=[{"role": "user", "content": "你好"}],
)
print(msg.content[0].text)
```

环境变量口径（Claude Code 同款）：

```
ANTHROPIC_BASE_URL=http://<host>:<WEB_PORT>   # 结尾不要带 /v1
ANTHROPIC_API_KEY=<GATEWAY_TOKEN>
MODEL_ID=<通道虚拟模型名>
```

Claude Code 可直接接入：`x-api-key` 与 `Authorization: Bearer` 两种鉴权头都收（见第 8 节）。

### 跨设备 / 远程

配 Tailscale 之类的虚拟组网，让接入地址不随物理网络（WiFi / 热点）变化：

```
http://<Tailscale-IP>:<WEB_PORT>/v1
```

前提：宿主机 `WEB_PORT` 可被组网内设备访问（nginx 绑 `0.0.0.0`），且该设备已加入同一组网。

---

## 10. 端到端配置流程

网关不会自动认识任何模型，先把数据配进去。全部在管理台 Web UI 完成：

```
① 密钥页      录入多账号 Key（可批量）→ 点「测试」确认可用
                 ↓ provider_id
② 供应商页    新建供应商：base_url + 探测方式 + 模型列表
                 ↓
③ 转发通道页  建通道：
                · virtual_model = 对外暴露的虚拟模型名（客户端就填这个）
                · 把 ① 的 key 组成池挂到 T0 主池，选策略
                  round_robin / weighted / priority
                · 可选再加 T1+ 跨供应商兜底层
                · 配置模型映射：虚拟模型 → 各供应商原生模型名
                 ↓
④ 定价页      给模型填价格 → 用量页才有成本数据
                 ↓
⑤ Playground  核对地址 + 令牌，做端到端调试
```

配好后客户端只需统一地址 + 统一令牌，**换上游改管理台即可，客户端零改动**。

---

## 11. 错误码对照

| HTTP | 报错文本 | 触发点 | 处理 |
| --- | --- | --- | --- |
| `400` | `请求体不是合法 JSON` | `api/relay.py` | 检查 Content-Type 与 body |
| `400` | `缺少 model 字段` | `api/relay.py` | 加 `model` |
| `401` | `Missing gateway token` | `require_gateway` | 加 `Authorization` 头 |
| `401` | `Invalid gateway token` | `require_gateway` | 令牌对不上根 `.env` 的 `GATEWAY_TOKEN` |
| `404` | `未找到 model '<x>' 对应的通道` | `_load_channel` | 通道未建 / `is_active=false` / 名字不一致 |
| 同上全部 | `/v1/messages` 的 400/401/404 等 | `api/anthropic.py` | 同名报错但外壳是 Anthropic 格式 `{"type":"error","error":{...}}`，见第 8 节 |
| `503` | 上游全部候选耗尽 | `relay/gateway.py` | 五级兜底全试过，见 [scheduling.md](scheduling.md)；查告警与日志页 |
| 上游原样 | 上游 4xx/5xx 响应体 | 单次尝试失败但整体成功时不会暴露 | 见调用日志 |

## 相关页面

- [scheduling.md](scheduling.md) —— 503 之前网关都做了什么
- [billing-and-usage.md](billing-and-usage.md) —— `usage` 里的 token 怎么变成钱
- [troubleshooting.md](troubleshooting.md) —— 接入不通的排查顺序
