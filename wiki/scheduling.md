# 调度与兜底

> 一句话定位：这是本项目最核心的机制 —— 一次请求从上到下有多层「还有谁能试」的兜底，只有全部用尽才返回 503。目标是把「上游偶发限流/额度窗口滚动/网络抖动」这些噪音吸收掉，不让客户端看见。

相关页面：[architecture.md](architecture.md)（数据流）· [gateway-api.md](gateway-api.md)（503 是什么）· [troubleshooting.md](troubleshooting.md)（一直 429 怎么办）

**代码位置**：`backend/app/relay/balancer.py`（选 key + 状态机，11643 字符）· `backend/app/relay/gateway.py`（HTTP 编排，29151 字符）· `backend/app/relay/token_bucket.py`（事前限速）· `backend/app/relay/errors.py`（错误分类）

---

## 1. 概念：Tier 与虚拟模型

一个**虚拟模型**（`channels.virtual_model`）就是一个对外暴露的模型名，它下面挂着一串**Tier**（`channel_tiers`），Tier 之间是**兜底关系**：

```
virtual_model = "deepseek-v4-flash"        ← 客户端填这个
   │
   ├─ T0  order=0  provider=A  ──< 密钥池 { key1(weight=3), key2(weight=1) }   ← 主池
   ├─ T1  order=1  provider=B  ──< 密钥池 { key5, key6 }                     ← 跨供应商兜底
   └─ T2  order=2  provider=C  ──< 密钥池 { key9 }                            ← 再兜一层
```

- **Tier 之间**：按 `order` 升序尝试。T0 只要能给出可试的 key，就**永不**碰 T1。
- **Tier 之内**：按策略排序（`round_robin` / `weighted` / `priority`），叠加**缓存亲和哈希**。
- **跨供应商**：靠 `model_mappings` 把虚拟模型名翻译成各供应商的原生模型名（`deepseek-v4-flash` → A 家叫 `deepseek-v4-flash`、B 家叫 `glm-5.2`）。

`channel.max_retries` 是**每层的尝试上限**（`max(1, max_retries)`），圈定该层最多试几把 key，防止一个池子很大时打光所有重试预算。

## 2. 候选队列（`_build_attempts`）—— 四层是怎么拼出来的

`gateway._build_attempts()` 按顺序做四件事，每一件对应一级兜底：

```
① 正常路径
   for tier in sorted(tiers, key=order):
       if tier_is_rate_limited(tier.id):  continue        ← 整层 TPM 冷却 → 跳过
       native = resolve_native(virtual, tier.provider_id)
       keys   = ordered_keys(tier, strategy, affinity, model_name=native)
       for k in keys[:max_retries]:
           if model_quota_is_limited(k.id, virtual):  continue   ← 模型池冷却 → 跳过
           attempts.append((tier, k))

② 全池 exhausted 兜底
   for tier in tiers:
       if tier_is_rate_limited(tier.id):  continue
       for k in last_resort_keys(tier, max_retries):   ← 最久未测的 exhausted 密钥
           attempts.append((tier, k))

③ 全池模型池冷却兜底（仅当 ① + ② 产出空 attempts 时）
   for tier in tiers:
       if tier_is_rate_limited(tier.id):  continue
       for k in keys[:max_retries]:
           if model_quota_is_limited(k.id, virtual):
               attempts.append((tier, k))              ← 明知在冷却也塞进来

④ tier TPM 最终兜底（仅当上面仍为空时）
   for tier in tiers:                                   ← 注意：不再判 tier_is_rate_limited
       for k in final_resort_keys(tier, max_retries):
           attempts.append((tier, k))

⑤ 排队等槽位（在尝试循环之前，2026-11-28 重构）
   全部候选被账号冷却/模型池冷却/RPM 桶/TPM 窗口挡住时：
   网关内轮询等最早恢复的槽位（预算 ≤ MTT_RELAY_QUEUE_WAIT_BUDGET，默认 25s）
   拿到槽位 → 进 for 循环；预算耗尽 → 429 + Retry-After（剩余等待秒数）
```

四层都空 → 直接返回 `503`：

```json
{"error": {"message": "无可用密钥（全部失效/限流）", "type": "no_available_key"}}
```

### 为什么「明知在冷却还要试」

②③④ 三层的共同逻辑是：**额度窗口 / 积分池是按时间窗口滚动的，恢复往往快于冷却期**。

- 试一次的代价：一次快速的 429（几乎不消耗时间与额度）。
- 不试的代价：直接 503，客户端看到失败。

所以在「别无选择」时，宁可赌一把。**这三层只在前面无人可试时才启用，正常路径零影响** —— 这是这套设计的核心取舍。

> ⚠️ **⑤ 演进史**：最早是「对每把冷却中的 key 串行发 doomed 请求」（429 又重置冷却 → 死循环）；2026-09-24 改成冷却短路直接 429；之后又改成「剩余冷却 ≤ 等待上限就原地等掉再发」。2026-11-28 起，这一段连同 TPM 预检、循环后冷却等待**统一收编为单一排队阶段**（`_wait_for_slot`）：全部候选被挡住时在网关内轮询等最早恢复的槽位（**流式与非流式一律生效，且必须发生在开流之前**——SSE 无法透明重试，立即 429 对流式调用等于必失败）。一个 deadline（`MTT_RELAY_QUEUE_WAIT_BUDGET`，默认 25 秒）钳住本请求的全部等待；预算耗尽立即 429 + `Retry-After`（整数秒，指向最早可用槽位）；排队容量另有 `MTT_RELAY_QUEUE_MAX` 上限防客户端堆积雪崩。

### 守卫豁免（`_cooldown_exemptions`）

兜底塞进来的组合带着冷却标记，正常路径的守卫会跳过它们。所以 `route_chat_completions` 在进入尝试循环前先算两个豁免位：

```python
allow_quota_limited = attempts 非空 and 所有 attempt 都处于模型池冷却
allow_tier_limited  = attempts 非空 and 所有 attempt 都处于 tier TPM 冷却
```

- 全部带冷却 → 豁免守卫（否则兜底白加）。
- 只有部分冷却 → 不豁免，冷却中的照旧跳过（避免浪费重试次数）。

## 3. 尝试循环里发生了什么

进入 `for tier, key in attempts:` 之后，每个候选按顺序做这些检查，任一失败就 `continue` 换下一个：

| 顺 | 检查 | 不通过时 |
| :---: | --- | --- |
| 1 | `tier_is_rate_limited(tier.id)` 且未豁免 | 跳过 |
| 2 | `model_quota_is_limited(key.id, virtual)` 且未豁免 | 跳过 |
| 3 | `resolve_native()` 取原生模型名 | — |
| 4 | **`acquire_rpm(key.id, native)` + `tpm_reserve(账号, native, est)`** | RPM 桶空 → 换下一把 key；TPM 预算不够 → 记下等待秒数、换下一把；全部被挡则在循环外统一等待或 429 |
| 5 | `base_url_for(tier.provider)` 非空 | 记 `供应商 X 缺少 base_url`，跳过 |
| 6 | `decrypt_value(key.key_value)` 解密钥 | **把 key 标 `invalid`**（"密文解密失败"），跳过 |
| 7 | 发请求（`_send_with_retry`） | 见下 |

### 请求构造的两个细节

```python
_build_payload(body, native, stream):
    payload = dict(body)                 # 原样透传
    payload["model"]  = native_model     # 覆盖为原生模型名
    payload["stream"] = stream
    _normalize_thinking(payload)         # 修正 thinking / reasoning_effort 矛盾组合
    if stream and "stream_options" not in payload:
        payload["stream_options"] = {"include_usage": True}   # 流式也要拿到 usage
```

- **`_normalize_thinking`**：智谱 API 要求 `reasoning_effort=none` 时 `thinking=disabled`，反之 `enabled`。部分客户端（如 zcode）会发矛盾组合导致上游 `400 invalid thinking type`，这里自动对齐。
- **超时**：`httpx.Timeout(600.0, connect=10.0)` —— 总 600 s，建连 10 s（长响应/长思考模型友好）。

### 网络层重试（`_send_with_retry`）

```python
_NETWORK_RETRY   = 3
_NETWORK_BACKOFF = 1.0   # 秒
```

- **只在连接/发送阶段抛异常时触发**（流未打开、请求未发出）。
- **不换 key**，原地重试 —— 因为同一池子的所有 key 指向同一上游域名，换 key 没有意义。典型场景：SNI 阻断、NAT 抖动导致 TLS 握手被掐 / 连接重置。
- **HTTP 状态码一律不在这里重试**，交给 `classify_error` 分类。

### 上游网关 `read body failed` 原地重试

```
_GATEWAY_READ_BODY_ERRORS = ("read body failed", "read_body_failed", "reading request body")
```

实测某上游网关对 **> 1MB 请求体**偶发返回 `400001 read body failed`。这不是密钥状态问题，同一上游换 key 无意义，所以**在流式路径上原地重试 1 次**（`same_key_retry < 1`），`await asyncio.sleep(3)` 后重发。

## 4. 失败分类与状态标记

### 分类（`relay/errors.py: classify_error(status_code, err_text)`）

返回 `(retry, mark, msg)` 三元组：是否换 key 重试、标记成什么状态、给用户的消息。

> ⚠️ 关键规则：**速率关键词优先于额度关键词**。429 响应体里常常同时出现「rate limit」和「quota」字样，误判成额度耗尽（`exhausted`）会让密钥被长时间冷落，实际只是瞬时限流。

### 标记路径（三条分支，粒度不同）

```python
if mark == rate_limited:
    mark_account_rate_limited(key.provider_id, account_label)  # 账号级 60 s 冷却（同账号共享 TPM）
    mark_key_model_status(..., model_name=native)         # 同时记 (key, 模型) 状态

elif mark == exhausted and is_model_pool_quota(err_text):
    mark_model_quota_limited(key.id, virtual)             # 只冷却 (key, 模型) 300 s
    mark_key_model_status(..., model_name=native)         # 不标死整把 key

elif mark == invalid and "no access to model" in err_text:
    mark_key_model_status(..., model_name=native)         # 密钥有效，只是没这个模型的权限

else:
    mark_key(key, mark)                                   # 整把 key 标这个状态
```

| 上游情况 | 标记范围 | 理由 |
| --- | --- | --- |
| 429 限流 | **账号级** + (key,模型) | 同账号的 key 共享上游 TPM 池，一个限流全限流；按 `(provider_id, account_label)` 标记 |
| 429 且是模型池级额度耗尽 | **(key, 模型)** | 只是该模型的积分池空了，同 key 其它模型还能用 |
| 401/403 且 `no access to model` | **(key, 模型)** | 密钥本身有效，只是该模型无权限 |
| 401/403 其它 | 整把 key → `invalid` | 密钥真失效 |
| 密文解不开 | 整把 key → `invalid` | 换过 `SECRET_KEY`，只能人工重录 |
| 其它可重试错误 | 按 `mark` | — |

`is_model_pool_quota()` 还会识别 `entitlement` 关键词（如 SenseNova 的 token plan）。

## 5. 五级兜底总表（就是 README 里那张，带参数）

| 级别 | 触发条件 | 做什么 | 关键参数 |
| :---: | --- | --- | --- |
| **1** | 常规 | `active` 密钥参与调度；限流冷却到期的直接视为可用 | — |
| **2** | 全池 `exhausted` | 追加**最久未测**的 `exhausted` 密钥，赌额度窗口已滚动恢复 | `exhausted` 复测周期 **10 分钟** |
| **3** | 所有 key 的 `(key, 模型)` 积分池同时冷却 | 追加冷却中的组合做最后尝试，不再 503 | 模型池冷却 **300 秒** |
| **4** | 所有 tier 都在 TPM 冷却 | 无视冷却标记，取层内密钥试最后一轮 | tier TPM 冷却 **60 秒** |
| **5** | ④ 构建后全部候选被冷却/预算挡住 | **网关内排队等槽位**（流式/非流式一律生效，开流之前完成），预算耗尽才 429 + Retry-After（2026-11-28 重构，见 §2 ⑤） | `MTT_RELAY_QUEUE_WAIT_BUDGET = 25` s，`MTT_RELAY_QUEUE_MAX = 32` |

> ⚠️ **⑤ 演进史**：doomed 请求 → 冷却短路直接 429（2026-09-24）→ 原地等掉短冷却（多段等待，可叠加到 90s+）→ **统一排队阶段**（2026-11-28）。最后一个版本把 TPM 预检、全池冷却等待、循环后冷却等待收编进 `_wait_for_slot`，一个 deadline 钳住全部等待；超预算立即 429 且**必带** `Retry-After`，排队容量超限也立即 429。

### per-model rate_limited 快速恢复（2026-09-24 新增）

429 时网关只写 `key_model_statuses.status = rate_limited`（per-model），不改密钥全局状态。`ordered_keys` 此前对 `kms.status != active` 无条件跳过——不看 `rate_limited_until` 是否过期，导致冷却 60 秒过期后仍要等 10 分钟巡检才回 `active`。

现在 per-model 也有 fast-path（与密钥级同理）：`kms.status == rate_limited` 且 `rate_limited_until` 已过期 → 当可用，直接回 L1 调度。**免费 key 被限流后 60 秒自动回池**，不再多走 10 分钟付费兜底。

### 成功时的额外收益

```python
async def _revive_if_exhausted(key, db):
    if key.status == KeyStatus.exhausted:
        await mark_key(key, KeyStatus.active, db, message="真实请求成功，自动恢复")
```

最后一次尝试拿到 **200** 说明额度窗口确实恢复了 —— 直接把这把 key 拉回 `active`，比等探针复测（最长 10 分钟巡检）快得多，且告警随 `mark_key` 自动 resolve。

### 流式路径的特殊性

```
200 到手 → 流已打开 → 故障转移窗口关闭
```

一旦拿到 200，即使**流中途出错也不再切换 key**（已经吐了一部分内容给客户端，换 key 会导致响应内容错乱）。stream 上出现的异常只记日志，不会重试。

## 6. 限速：RPM 桶 + TPM 滚动窗口（`relay/token_bucket.py`）

与「事后冷却」互补，目标是从**源头**减少 429：

| 机制 | 时机 | 粒度 | 行为 |
| --- | --- | --- | --- |
| 事后冷却 | 已被上游 429 **之后** | (key,模型) / 账号 | 冷却期内跳过 |
| **RPM 桶** | 请求发出**之前** | (key, 原生模型) | 每次扣 1，无令牌 → 换下一把 key；速率自学习 |
| **TPM 预算** | 请求发出**之前** | (账号, 原生模型) | 滚动 60 秒窗口记账，放不下则短暂等待或 429 |

> **RPM 与 TPM 是两个独立维度**：RPM 限「一分钟几条请求」，TPM 限「一分钟多少 token」。
> 一条 agent 请求通常是 RPM 花 1 次、TPM 只花几千（99% 命中前缀缓存），所以真实
> 瓶颈往往在 RPM——只看 token 量会得出错误结论。

### 为什么 TPM 不是令牌桶

早期版本用经典令牌桶（TPM=30000，burst 比例 0.5 → 容量 15000）。实测单次 agent 请求平均 **33.6 万 prompt tokens**（长会话把整段历史每次全带上，最大 96 万），**比桶容量大 20 倍**——`try_consume` 永远失败，`any_tpm_headroom` 永远为 False，于是每个请求都走「顾问放行」，TPM 只剩事后补扣，把桶打成深负值，**事前控速彻底失效**。

现在改为**滚动 60 秒窗口**：窗口里存 `(时间戳, token 数)`，只保留最近 60 秒，窗口和为「本分钟已用」。

准入判定：
- `已用 + 预估 ≤ 预算` → 放行，并记入窗口
- 放不下 → 返回还需等待的秒数（最老条目滚出窗口所需时间）
- **单条请求比整个预算还大** → 窗口为空时放行一次（否则这条请求永远发不出去）

gateway 侧：全部候选都不放行时，进入**排队阶段**轮询等待（见 §2 ⑤）——等待预算由 `MTT_RELAY_QUEUE_WAIT_BUDGET`（默认 25 秒）统一钳制，预算耗尽返回 **429 + 精确 `Retry-After`**。（原 `TPM_MAX_WAIT` 的「≤8 秒才等、否则 429」已被排队阶段取代。）

### 自适应预算（AIMD）

预算不是写死的，由上游反馈学习（SenseNova 的 TPM 上限未公开）：

| 事件 | 动作 |
| --- | --- |
| 初始化 | `budget = 种子`（默认 **15 万**，实测上游真实边界约 15.6 万/分钟/key，可按模型覆盖） |
| 请求成功 | `budget = max(budget, actual × 1.15)` —— 能成功说明预算至少这么大 |
| 每 10 次成功 | `budget ×= 1.02` 慢速探测上调 |
| 429 且窗口消耗 ≥ 预算 × 0.5 | `budget = min(budget × 0.6, est × 0.9)`，**每 30 秒最多降一次** |
| 429 但窗口消耗很低 | 不降 —— 大概率是并发/RPM 限制，误降会震荡 |

钳制：`floor = max(TPM_MIN, 种子 × 0.1)`，`ceil = TPM_MAX`。

### 计费口径：只算未命中缓存的部分

上游（SenseNova）的 TPM 只算**未命中前缀缓存的输入 + 输出**，缓存命中部分几乎不占配额。实测依据：同一段 48k 文本连发，命中后不再计入限流额度；用户侧统计也印证——日用量 5500 万 token 里 5400 万是「输入（命中）」，全程未触发限流。

因此网关用 `billable_tokens()` 记账：`(prompt_tokens - cached_tokens) + completion_tokens`。**不这么做会把自己限得比上游还死**——一条 70k prompt / 69k 命中的真实 agent 请求，对上游只占约 1k，按全额记账却要吃掉整个分钟预算。

### 结算与退款

- 成功有 `usage` → `tpm_settle(预留, billable_tokens(usage))` 覆盖窗口里的预估值
- 请求失败（网络异常 / 非 200 / 解密失败）→ `tpm_release(预留)` 退回，失败不该白占预算

### 预估校准

`_estimate_tokens` 用 `prompt 字符数 ÷ 3 + max_tokens`，对中文是明显低估（一个汉字约 1 token）。按原生模型维护 `actual / 预估` 的 EMA（钳制 0.5–5.0），下次预估乘上它。

### 参数

| 环境变量 | 默认 | 说明 |
| --- | :---: | --- |
| `MTT_TOKEN_BUCKET_RPM` | `5` | RPM **初始种子**（自学习起点，非硬上限） |
| `MTT_TOKEN_BUCKET_RPM_MIN` / `_MAX` | `1` / `60` | RPM 自适应上下限 |
| `MTT_TOKEN_BUCKET_BURST` | `10` | RPM 突发容量**上限**；实际容量 = `min(BURST, 学习到的 rpm)` |
| `MTT_TOKEN_BUCKET_MODEL_RPM` | 空 | 按原生模型名指定**初始种子**（仍会继续自适应），格式 `deepseek-flash:5` |
| `MTT_TOKEN_BUCKET_RPM_EVIDENCE_TTL` | `900` | 「撞 429 时的速率」这条上限证据的保质期（秒） |
| `MTT_TOKEN_BUCKET_TPM` | `150000` | TPM 预算种子（自适应起点，非硬上限；`0`=关闭 TPM）。实测上游真实边界约 15.6 万/分钟/key |
| `MTT_TOKEN_BUCKET_TPM_MIN` | `50000` | 预算下限 |
| `MTT_TOKEN_BUCKET_TPM_MAX` | `600000` | 预算上限 |
| `MTT_TOKEN_BUCKET_TPM_MAX_WAIT` | `8` | **已退役**：等待统一由排队阶段预算（`MTT_RELAY_QUEUE_WAIT_BUDGET`）钳制，此变量不再被网关读取 |
| `MTT_TOKEN_BUCKET_MODEL_TPM` | 空 | 按原生模型名覆盖预算种子，格式 `glm-5.2:800000` |
| `MTT_RELAY_QUEUE_WAIT_BUDGET` | `25` | **网关内排队等待预算（秒）**：本请求等待槽位的总上限（含亲和等待与重试轮），超预算立即 429 + Retry-After。不要配到 30 以上（下游 45s 量级单步超时） |
| `MTT_RELAY_QUEUE_POLL_INTERVAL` | `0.5` | 排队轮询间隔（秒）：重扫候选可用性的节奏，建议 0.5~1 |
| `MTT_RELAY_QUEUE_MAX` | `32` | 同时排队的请求数上限：超限立即 429 + Retry-After，防客户端堆积雪崩 |
| `MTT_RELAY_SHORT_COOLDOWN_WAIT` | `25` | 亲和等待阈值（秒）：会话首选 key 短冷却不超过此值时等它而不是换 key（保前缀缓存） |

RPM 种子取 5（原为 20）的理由：上游从不公开每模型的 RPM，各模型还不一样（实测
glm-5.2 约 4–5 次/分、glm-5.3 约 6 次/分）。**20 是真实上限的 3–5 倍**——放行 20 次、
上游只收 4–6 次，其余必然 429。种子的作用只是自学习起点，取保守值以免一上来就打墙，
随后由 AIMD 上调回到真实余量。

### RPM 自学习（AIMD）

RPM 不再是写死的常量，由上游反馈学习——这样**新增模型不必再手工标定**。

| 事件 | 动作 |
| --- | --- |
| 初始化 | `rpm = 种子`（默认 5；`MODEL_RPM` 可作为该模型的种子） |
| 每 8 次成功 | `rpm ×= 1.05` 慢速探测上调，且**不越过新鲜的上限证据** |
| 429（且判定为条数超限） | `rpm ×= 0.6`，并把当时的 rpm 记为「上限证据」，30 秒内最多降一次 |
| 成功 | 连续成功计数 +1 |

为什么不直接配准：上游不公开各模型的 RPM，靠人填就必然"换个模型撞一次墙"。
自学习让它自己收敛，代价是冷启动期按种子保守发。

**关键约束——只在「条数超限」时下调。** 一条大 prompt 打满 TPM 并不说明请求条数
超了，压 RPM 会误伤吞吐。判定用 `errors.is_rpm_limited()`，按结构化 code 优先
（`EndpointRPMExceeded` → 是；`EndpointTPMExceeded` → 否）。线上真实正文是
`"inference exceeds tpm/rpm limit"` 这种混合形态，光看关键词会判错。

**容量必须对齐「一分钟额度」。** 曾经把 `BURST` 收到 1 想让限速更严格，结果空闲
攒下的额度被丢弃——用完一格要干等 `60/rpm` 秒，等于把「每分钟 N 次」砍成 1 次
（15 并发实测仅 1 个 200）。现在容量 = `min(BURST, 学习到的 rpm)`，且随学习结果
同步调整。

**RPM 桶全空时返回 429 而非 502。** 这类请求一次上游都没发，若落到 502 客户端会
当成网关故障猛重试，反而加剧限流。

### 三条设计原则（代码注释原文摘要）

1. **单进程 uvicorn，无锁** —— 事件循环内不存在 `await` 的算术操作没有竞态。
2. **不硬阻** —— 预算不够先短暂等待，等不及才 429（带真实秒数），不再无脑放行。
3. **速率可按模型覆盖** —— 不同模型配额不同。

> 这三条也解释了为什么多副本部署不成立：窗口和预算是**进程内全局**的，两个副本就是两份额度账本。

## 7. 缓存亲和路由

```python
_AFFINITY_PREFIX_BUDGET = 4096          # 字符预算
affinity = routing_affinity(virtual, body)
```

- 取 `虚拟模型 + 消息稳定前缀`（预算 4096 字符）做哈希。
- 同一会话随历史增长，**前缀不变** → 哈希稳定 → 固定同一把上游 key → **复用该 key 在上游的前缀缓存**，命中率与成本都受益。
- 共享同一 `system` + 开头消息的会话会得到**相同哈希** → 聚到同一 key，最大化共享前缀缓存。
- 与 `model_pool` / `exhausted` 的亲和：同池但被冷却时，亲和不再强制，交给正常调度。

## 8. 定时任务（`core/scheduler.py`）

APScheduler（`AsyncIOScheduler`），随 FastAPI `lifespan` 启动与关闭：

| 任务 | 周期 | 行为 |
| --- | --- | --- |
| `sweep_degraded_keys` 巡检 | **每 10 分钟** | 重测所有非 `active` 且非 `disabled` 的密钥，成功则转回 `active`；其中 `exhausted` 的距上次测试不足 **10 分钟**则跳过（避免频繁命中上游 429 quota） |
| 用量 rollup | **每日 02:30** | `CallLog` → `DailyUsage` 预聚合 |
| 启动回填 | 启动时一次 | 回填近 **60 天** 用量 |

### 探测保护期

```python
_DEGRADED_PROBE_GRACE_MINUTES = 5      # health_check.py
_DEGRADED_PROBE_GRACE_MINUTES = 5
_DEGRADED_PROBE_GRACE_MINUTES             # 非 active 密钥探测成功后的保护期
_DEGRADED_PROBE_GRACE_MINUTES
```

1-token 探针太轻量：刚被判 degraded 的 key 可能「小请求能过、大请求仍限流」，探测成功就恢复 `active` 会让状态来回横跳。保护期内探测成功**不恢复**。

### 探测自身的重试与并发

| 常量 | 值 | 说明 |
| --- | :---: | --- |
| `_PROBE_ATTEMPTS` | `3` | 网络层瞬时故障重试次数 |
| `_RETRY_BACKOFF` | `1.0` s | 退避间隔 |
| `_BATCH_CONCURRENCY` | `5` | 批量测试并发度 |

## 9. 全部常量速查

| 常量 | 值 | 位置 | 含义 |
| --- | :---: | --- | --- |
| `_RATE_LIMIT_COOLDOWN` | `60` s | `balancer.py` / `health_check.py` | 429 限流冷却 |
| `_MODEL_QUOTA_COOLDOWN` | `300` s | `balancer.py` | (key, 模型) 积分池冷却 |
| `_AFFINITY_PREFIX_BUDGET` | `4096` 字符 | `balancer.py` | 缓存亲和前缀预算 |
| `_NETWORK_RETRY` | `3` | `gateway.py` | 网络层原地重试次数 |
| `_NETWORK_BACKOFF` | `1.0` s | `gateway.py` | 网络层退避 |
| HTTP 超时 | `600` s 总 / `10` s 建连 | `gateway.py` | httpx Timeout |
| `same_key_retry` 上限 | `1`（sleep 3 s） | `gateway.py` | 上游 read body failed 原地重试 |
| `SWEEP_INTERVAL_MINUTES` | `10` | `scheduler.py` | 劣化密钥巡检间隔 |
| `EXHAUSTED_RETEST_MINUTES` | `10` | `scheduler.py` | exhausted 最小复测间隔 |
| `_DEGRADED_PROBE_GRACE_MINUTES` | `5` | `health_check.py` | 探测成功保护期 |
| `_PROBE_ATTEMPTS` / `_RETRY_BACKOFF` | `3` / `1.0` s | `health_check.py` | 探测重试 |
| `_BATCH_CONCURRENCY` | `5` | `health_check.py` | 批量探测并发 |
| `MTT_TOKEN_BUCKET_RPM` | `5` | `token_bucket.py` | RPM 初始种子（自学习起点，非硬上限） |
| `MTT_TOKEN_BUCKET_RPM_MIN` / `_MAX` | `1` / `60` | `token_bucket.py` | RPM 自适应上下限 |
| `MTT_TOKEN_BUCKET_BURST` | `10` | `token_bucket.py` | 突发容量上限（实际 = min(BURST, 学习到的 rpm)） |
| `MTT_TOKEN_BUCKET_TPM` | `150000` | `token_bucket.py` | TPM 预算种子（0=关闭），实测上游约 15.6 万/分钟 |
| `MTT_TOKEN_BUCKET_TPM_MIN` / `_MAX` | `50000` / `600000` | `token_bucket.py` | 自适应预算上下限 |
| `MTT_TOKEN_BUCKET_TPM_MAX_WAIT` | `8` s | `token_bucket.py` | **已退役**（网关不再读取；等待由排队预算统一钳制） |
| `_BACKOFF_STEPS` | `(20,40,60)` | `balancer.py` | 账号连续限流退避阶梯，封顶 ≤ TPM 窗口(60s) |
| `_QUEUE_WAIT_BUDGET` | `25` s | `gateway.py` | 排队等待预算（env `MTT_RELAY_QUEUE_WAIT_BUDGET`），超预算 429 + Retry-After |
| `_QUEUE_POLL_INTERVAL` | `0.5` s | `gateway.py` | 排队轮询间隔（env `MTT_RELAY_QUEUE_POLL_INTERVAL`） |
| `_QUEUE_MAX_WAITERS` | `32` | `gateway.py` | 排队容量上限（env `MTT_RELAY_QUEUE_MAX`），超限立即 429 |
| `_RETRY_AFTER_FALLBACK` | `20` s | `gateway.py` | 算不出剩余冷却时 Retry-After 的兜底值 |
| `_SHORT_COOLDOWN_WAIT` | `25` s | `gateway.py` | 亲和等待阈值（首选 key 短冷却 ≤ 此值就等它，保前缀缓存） |

## 10. 回归测试

改这一层之前先看测试，改完必须跑：

```bash
cd backend && python -m pytest tests/ -v
```

| 文件 | 用例 | 覆盖 |
| --- | :---: | --- |
| `test_balancer.py` | 24 | Tier 调度、三种策略、状态机标记 |
| `test_fallback_chain.py` | 12 | **四级兜底尝试序列**（核心回归防线） |
| `test_slot_queue.py` | 23 | **网关内排队等槽位**：扫描归因、预算超时、队列上限、Retry-After、流式不开半截流 |
| `test_upstream_limits.py` | 34 | 限流口径：冷却阶梯、TPM 种子/预算、缓存折算、Retry-After 指向最早恢复 key |
| `test_alert_auto_resolve.py` | 10 | 告警自动 resolve |
| `test_classify_error.py` | 19 | 错误分类（速率 vs 额度优先级） |
| `test_health_classify.py` | 6 | 探测结果分类 |

> 测试跑在内存 SQLite 上，`conftest.py` 里有 autouse 夹具会**清空 balancer 的进程内冷却状态** —— 否则用例之间会互相污染。

## 相关页面

- [architecture.md](architecture.md) —— 这些逻辑在整体链路中的位置
- [billing-and-usage.md](billing-and-usage.md) —— 成本与用量
- [troubleshooting.md](troubleshooting.md) —— 一直 429 / 一直 503 怎么查
- [api-reference.md](api-reference.md) —— 查看密钥状态与告警的接口
