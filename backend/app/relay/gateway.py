"""转发网关 HTTP 编排层。

把请求拆成有序的 (tier, key) 尝试序列（balancer 负责），逐个发上游，
命中可恢复错误就标状态并换下一个、整池失败沿 Tier 链兜底，
成功/失败都让 accounting 写 CallLog。流式响应中途出错不再切换。

上游全限流时请求在网关内排队等槽位（_wait_for_slot，流式与非流式一律
生效，且必须发生在开流之前），等待预算耗尽才返回 429 + Retry-After。
"""
from __future__ import annotations

import asyncio
import json
import os
import time

import httpx
import structlog
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.security import decrypt_value
from app.models import ApiKey, Channel, ChannelTier, KeyStatus
from app.relay.accounting import write_call_log
from app.relay.balancer import (
    account_is_rate_limited,
    account_rate_limited_remaining,
    base_url_for,
    final_resort_keys,
    last_resort_keys,
    mark_account_rate_limited,
    mark_key,
    mark_key_model_status,
    mark_model_quota_limited,
    model_quota_is_limited,
    model_quota_limited_remaining,
    ordered_keys,
    reset_account_backoff,
    resolve_native,
    routing_affinity,
)
from app.relay.errors import (
    classify_error,
    extract_error_code,
    is_model_pool_quota,
    is_rpm_limited,
)
from app.relay.token_bucket import (
    _env_float,
    _env_int,
    acquire_rpm,
    ceil_div_seconds,
    release_rpm,
    rpm_on_rate_limit,
    rpm_on_success,
    rpm_wait,
    tpm_on_rate_limit,
    tpm_release,
    tpm_reserve,
    tpm_settle,
    tpm_wait,
)
from app.services.health_check import _join

log = structlog.get_logger("relay")


def _normalize_thinking(payload: dict) -> None:
    """修正 thinking 与 reasoning_effort 的组合，避免上游 400 invalid thinking type。

    智谱 API 约束：reasoning_effort=none 时 thinking 必须 disabled；
    reasoning_effort≠none 时 thinking 必须 enabled。部分客户端（如 zcode）
    会发矛盾组合，这里自动对齐。
    """
    thinking = payload.get("thinking")
    if thinking is None:
        return
    effort = payload.get("reasoning_effort")
    effort_is_none = effort is None or str(effort).lower() in ("none", "disabled", "")
    # 归一化 thinking 值：字符串/布尔都接受
    if isinstance(thinking, bool):
        thinking_val = "enabled" if thinking else "disabled"
    else:
        thinking_val = str(thinking).lower()
    if effort_is_none:
        if thinking_val != "disabled":
            payload["thinking"] = "disabled"
    else:
        if thinking_val != "enabled":
            payload["thinking"] = "enabled"


# 支持 thinking/reasoning_effort 的供应商 base_url 关键词
# 仅智谱原生 API（open.bigmodel.cn）支持，其他供应商一律剥离
_THINKING_SUPPORTED_PROVIDERS = ("bigmodel.cn",)


def _strip_unsupported_params(payload: dict, base_url: str) -> None:
    """按供应商剥离不兼容的参数，避免上游 400 invalid arguments。

    ZCode 更新后会发 thinking/reasoning_effort，但转售商（SenseNova 等）
    的 OpenAI 兼容端点不接受这些非标参数，只对智谱原生 API 保留。
    """
    base_lower = (base_url or "").lower()
    if not any(k in base_lower for k in _THINKING_SUPPORTED_PROVIDERS):
        payload.pop("thinking", None)
        payload.pop("reasoning_effort", None)


def _clamp_max_tokens(payload: dict, base_url: str) -> None:
    """按供应商钳制 max_tokens，避免客户端带大 max_tokens 被上游 400。

    ZCode 等客户端会把 max_tokens 随上下文动态调大（glm 上带过 128000），
    商汤平台按模型设上限（flash-lite 实测 [1, 65536]），越界后每笔都 400，
    且换 key / 换层 / 降级都救不了——agent 客户端也没法自救。max_tokens
    是上限不是实际生成量（实际输出远低于 65536），钳到
    SENSENOVA_MAX_TOKENS 不影响实际输出；其它供应商（智谱原生等）不动。
    """
    mt = payload.get("max_tokens")
    if not isinstance(mt, int) or isinstance(mt, bool):
        return
    if "sensenova" not in (base_url or "").lower():
        return
    ceiling = settings.SENSENOVA_MAX_TOKENS
    if mt > ceiling:
        payload["max_tokens"] = ceiling
    elif mt < 1:
        # 上游区间是 [1, N]；0（Anthropic 缓存预热语义）折成最小合法值 1
        payload["max_tokens"] = 1


def _build_payload(body: dict, native_model: str, stream: bool, base_url: str = "") -> dict:
    """构造发给上游的请求体：透传 OpenAI 参数，覆盖 model/stream。"""
    payload = dict(body)
    payload["model"] = native_model
    payload["stream"] = stream
    # 先按供应商剥离不兼容的参数，再修正剩余的 thinking 组合，最后钳 max_tokens
    _strip_unsupported_params(payload, base_url)
    _normalize_thinking(payload)
    _clamp_max_tokens(payload, base_url)
    # 流式时尽量带上 usage 统计
    if stream and "stream_options" not in payload:
        payload["stream_options"] = {"include_usage": True}
    return payload


def _headers(raw_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw_key}", "Content-Type": "application/json"}


# 上游网关读取请求体失败（实测 B.AI 网关对 >1MB 请求体偶发失败，返回
# 400001 "read body failed"；同一上游换 key 无意义，应原地重试一次）。
# 这不是 key 的状态问题，重试成功率高。
_GATEWAY_READ_BODY_ERRORS = ("read body failed", "read_body_failed", "reading request body")


def _is_gateway_read_body_error(err_text: str) -> bool:
    text = (err_text or "").lower()
    return any(m in text for m in _GATEWAY_READ_BODY_ERRORS)


# 网络层瞬时故障重试：上游域名偶发 TLS 握手被掐/连接重置（SNI 阻断、NAT 抖动），
# 同池所有 key 指向同一上游域名，换 key 重试没有意义，原地重试才有用。
# 仅重试连接/发送阶段的异常（流未打开、请求未发出），HTTP 状态码一律交给 classify_error。
_NETWORK_RETRY = 3
_NETWORK_BACKOFF = 1.0  # 秒

# 连接阶段超时（秒）。上游按 SNI 阻断时表现为连不上，而不是连上后报错，
# 所以这个值直接决定"卡住"的时长。原来 10 秒 × 3 次重试 × N 把 key，
# 6 把 key 最坏要 180 秒才返回 502——客户端只会看到长时间无响应后断连。
_NETWORK_CONNECT_TIMEOUT = 5.0

# 域名级熔断：网络层（连接超时/拒绝/TLS 中断）失败是按**域名**发生的，
# 与用哪把 key 无关。一旦某域名的连接失败，同一请求内不再对它换 key 重试，
# 直接整体失败返回 503，让客户端快速重连——比挂着连接干等 3 分钟好得多。
# 熔断时长取 30 秒：覆盖一次典型阻断抖动，又不至于把瞬时抖动放大成长期不可用。
_NETWORK_BREAKER_SEC = 30.0
_domain_blocked_until: dict[str, float] = {}


def _domain_of(url: str) -> str:
    """从 URL 里取 host 作为熔断键。"""
    try:
        return url.split("://", 1)[1].split("/", 1)[0]
    except IndexError:
        return url


def _domain_is_cooling(url: str) -> bool:
    until = _domain_blocked_until.get(_domain_of(url))
    return until is not None and until > time.monotonic()


def _trip_domain_breaker(url: str) -> None:
    host = _domain_of(url)
    _domain_blocked_until[host] = time.monotonic() + _NETWORK_BREAKER_SEC
    log.warning("network_breaker_tripped", host=host,
                cooldown_s=_NETWORK_BREAKER_SEC)

# 亲和等待阈值（秒）：会话首选 key（attempts[0]）短暂冷却不超过此值时，
# 在网关内等它而不是换 key——大 prompt 会话换 key 要重算整段前缀，实测
# 66k prompt 命中 65.8k（实际只占 232 token），换 key 等于把 232 token 的
# 请求变成 66k 冷请求，反过来加剧上游限流。
_SHORT_COOLDOWN_WAIT = float(os.environ.get("MTT_RELAY_SHORT_COOLDOWN_WAIT") or 25.0)

# ── 网关内排队等槽位（2026-11-28）────────────────────────────────────
# 上游账号全部限流时不再立即向客户端甩 429，而是在网关内轮询等一个可用
# 槽位（拿到再转发，流式与非流式一律生效）。动机（实测证据）：池子是
# 「短时抽干、约 20 秒量级自动恢复」——下游同一分钟内一次 2.6s 拿到 429、
# 紧接着一次完全成功；而 429 对流式调用等于必失败（SSE 开流失败/中途失败
# 都不能透明重试）。
#
# 旧的多段原地等待（TPM 预检 ≤ 8s、全池冷却 ≤ inline_wait_ceiling 65s、
# 循环后冷却 ≤ 25s）各自为政、可以叠加到 90s+，且互相不知道对方等了多久。
# 改为**单一排队阶段**：一个 deadline（排队等待预算）钳制本请求的全部等待
# （含亲和等待与重试轮），超预算立即 429 + Retry-After。原 inline_wait_ceiling
# 的 65 秒上限随之退役——下游有 45s 量级单步超时，等 65 秒等于把「客户端
# 重连」换成「客户端超时」，问题只是换了件衣服。

# 排队等待预算（秒）：本请求在网关内等待槽位的总上限。排队+上游响应的
# 总持留要压在 30s 内（下游 45s 单步超时），默认 25 = 留给上游响应余量。
# 不要配到 30 以上。
_QUEUE_WAIT_BUDGET = _env_float("MTT_RELAY_QUEUE_WAIT_BUDGET", 25.0)

# 轮询间隔（秒）：拿不到槽位时每隔这么久重扫一遍候选 key 的可用性。
# 冷却剩余/令牌桶/滚动窗口都在被并发请求改写，醒太迟浪费恢复后的容量，
# 醒太频白烧 CPU。已知可用点更近时就直接睡到那个点（见 _wait_for_slot）。
_QUEUE_POLL_INTERVAL = _env_float("MTT_RELAY_QUEUE_POLL_INTERVAL", 0.5)

# 同时排队的请求数上限：超限立即 429 + Retry-After，防止客户端堆积雪崩
# ——等待也占着连接，无上限的排队把瞬时洪峰变成持久的连接堆积。
_QUEUE_MAX_WAITERS = _env_int("MTT_RELAY_QUEUE_MAX", 32)

# 算不出剩余冷却时 Retry-After 的兜底秒数。实测池子恢复量级约 20 秒，
# 比瞎猜 1 秒或 60 秒都更贴近真实。
_RETRY_AFTER_FALLBACK = 20

# 排队超时 429 的文案按「最早可用槽位被什么挡住」选择，与既有 429 文案
# 对齐（下游按 message/type 解析，文案稳定便于日志检索）。
_SLOT_REASON_MESSAGES = {
    "account": "上游账号均已限流",
    "quota": "模型额度暂时用尽",
    "rpm": "上游请求条数已达上限",
    "tpm": "本分钟 token 预算不足",
}

_queue_waiters = 0  # 正在排队等待的请求数（单进程事件循环，检查+自增之间无 await，无竞态）


def _rate_limited_response(message: str, retry_after: float | None = None) -> JSONResponse:
    """构造 429 响应：Retry-After 头必带（整数秒）。

    能算出剩余等待就按剩余给（向上取整），算不出填 _RETRY_AFTER_FALLBACK。
    守协议的客户端靠这个头定退避节奏，不用瞎猜。响应体保持
    {error:{message,type}} 结构——下游按 message/type 解析，不改字段。
    """
    secs = (
        ceil_div_seconds(retry_after)
        if retry_after is not None and retry_after > 0
        else _RETRY_AFTER_FALLBACK
    )
    return JSONResponse(
        status_code=429,
        headers={"Retry-After": str(secs)},
        content={"error": {"message": message, "type": "rate_limited"}},
    )


def billable_tokens(usage: dict | None) -> int:
    """本次请求实际占用上游配额的 token 数。

    上游（SenseNova）的 TPM 口径只算**未命中前缀缓存**的输入 + 输出：
    实测同一段 48k 文本连发，命中缓存后不再计入限流额度；用户侧统计也
    印证——日用量 5500 万 token 里 5400 万是"输入（命中）"，全程未限流。
    因此把 prompt_tokens 全额计入会把自己限得比上游还死：
    一段 70k prompt / 69k 命中的真实 agent 请求，对上游只占 ~1k，
    按全额记账却要吃掉整个分钟预算。
    """
    if not usage:
        return 0
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    details = usage.get("prompt_tokens_details") or {}
    cached = int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
    return max(0, prompt - cached) + completion


async def _send_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    json: dict,
    stream: bool = False,
):
    for attempt in range(_NETWORK_RETRY):
        try:
            if stream:
                req = client.build_request("POST", url, headers=headers, json=json)
                return await client.send(req, stream=True)
            return await client.post(url, headers=headers, json=json)
        except Exception as e:
            if attempt == _NETWORK_RETRY - 1:
                _trip_domain_breaker(url)
                raise
            log.warning("network_retry", url=url, attempt=attempt + 1,
                        error=f"{type(e).__name__}: {e}")
            await asyncio.sleep(_NETWORK_BACKOFF)


async def _build_attempts(
    channel: Channel, db: AsyncSession, affinity: int = 0
) -> list[tuple[ChannelTier, ApiKey]]:
    """按 Tier 升序，每层取策略排序后的可用 key（受 max_retries 限）。

    affinity 为内容哈希：同一会话固定同一 key，最大化上游前缀缓存命中。
    全部 key 处于 exhausted 时，尾部追加最久未测的 exhausted 密钥做最后
    尝试（额度窗口可能已重置），避免直接 503。
    """
    max_retries = max(1, channel.max_retries)
    tiers = sorted(channel.tiers, key=lambda t: t.order)
    virtual = channel.virtual_model
    attempts: list[tuple[ChannelTier, ApiKey]] = []
    for tier in tiers:
        native = await resolve_native(virtual, tier.provider_id, db)
        keys = await ordered_keys(tier, channel.strategy, db, affinity, model_name=native)
        # 模型池冷却：该 key 上本模型的积分池刚报 429，跳过（其他模型不受影响）
        for k in keys[:max_retries]:
            if account_is_rate_limited(k.provider_id, k.account_label):
                continue  # 账号级短路：同账号密钥共享上游 TPM，一个限流全限流
            if model_quota_is_limited(k.id, virtual):
                continue
            attempts.append((tier, k))
    # 全池耗尽兜底：active 尝试之后再追加最久未测的 exhausted 密钥。
    # 额度窗口可能已滚动重置，试一次的代价是快速 429，收益是少一次 503；
    # 仅在前面的尝试可重试失败后才会轮到，正常路径零影响。
    for tier in tiers:
        for k in await last_resort_keys(tier, db, max_retries):
            if account_is_rate_limited(k.provider_id, k.account_label):
                continue
            attempts.append((tier, k))
    # 全池模型池冷却兜底：小池子（如 deepseek 仅 2 把 key）在所有 key 的
    # (key,模型) 积分池同时进入 300 秒冷却时，上面产出空 attempts 会直接
    # 503。积分池按窗口滚动、恢复常快于冷却期，追加冷却中的组合做最后
    # 尝试，失败代价只是再吃一次快速 429，与 exhausted 兜底同理。
    if not attempts:
        for tier in tiers:
            native = await resolve_native(virtual, tier.provider_id, db)
            keys = await ordered_keys(tier, channel.strategy, db, affinity, model_name=native)
            for k in keys[:max_retries]:
                if model_quota_is_limited(k.id, virtual):
                    if account_is_rate_limited(k.provider_id, k.account_label):
                        continue  # 账号仍在 TPM 冷却：L3 仍守卫，留给 L4 赌
                    attempts.append((tier, k))
    # 最终兜底：所有层都在账号 TPM 冷却时（高并发客户端瞬时打满共享
    # TPM → 同账号 60 秒冷却，各级兜底全被守卫跳过），无视冷却标记取层内
    # 密钥试最后一轮；503 前的最后一搏，窗口滚动后这一把常能成功。
    if not attempts:
        for tier in tiers:
            for k in await final_resort_keys(tier, db, max_retries):
                attempts.append((tier, k))
    if attempts and all(k.status != KeyStatus.active for _, k in attempts):
        log.warning("no_active_key_last_resort", channel_id=channel.id,
                    virtual_model=channel.virtual_model, exhausted_attempts=len(attempts))
    return attempts


def _no_key_response() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"error": {"message": "无可用密钥（全部失效/限流）", "type": "no_available_key"}},
    )


def _cooldown_exemptions(
    attempts: list[tuple[ChannelTier, ApiKey]], virtual: str
) -> tuple[bool, bool]:
    """兜底组合的守卫豁免判定，返回 (allow_quota_limited, allow_account_limited)。

    attempts 全部带着模型池冷却标记时（兜底场景）不跳过，否则兜底白加；
    存在无冷却组合时仍跳过冷却中的，避免浪费重试次数。账号 TPM 冷却同理：
    最终兜底拿到的组合全部处于账号冷却时豁免守卫。
    """
    allow_quota_limited = bool(attempts) and all(
        model_quota_is_limited(k.id, virtual) for _, k in attempts
    )
    allow_account_limited = bool(attempts) and all(
        account_is_rate_limited(k.provider_id, k.account_label) for _, k in attempts
    )
    return allow_quota_limited, allow_account_limited


async def _revive_if_exhausted(key: ApiKey, db: AsyncSession) -> None:
    """最后尝试拿到 200 = 真实流量证明额度窗口已恢复，直接把密钥拉回 active。

    比探针复测（最长等 10 分钟巡检）更快回池；告警随 mark_key 自动 resolve。
    """
    if key.status == KeyStatus.exhausted:
        await mark_key(key, KeyStatus.active, db, message="真实请求成功，自动恢复")


# TPM 控速的输出 token 预估默认值。
#
# 关键：max_tokens 是**上限**，不是实际生成量。ZCode 会照常带
# max_tokens=128000，但一次工具调用实际只吐几百 token。按上限预扣会让
# 每条请求都预占 12.8 万——比整分钟预算还大，直接把每条请求推进
# "超大请求放行一次"分支，事前控速彻底失效（实测诊断日志
# estimate_calc: prompt_est=97298, output_est=128000, reserved=225298）。
#
# 上游 TPM 记的是真实产生的 output，所以预估该用"典型输出量"而不是上限。
# 实测 agent 工具调用步骤多在数百 token 量级，取 1024 作为保守估计；
# 真正生成更多时，结算会用实际 usage 补差。
_DEFAULT_OUTPUT_ESTIMATE = 1024
_MAX_OUTPUT_ESTIMATE_CEIL = 8192


def _estimate_parts(body: dict) -> tuple[int, int]:
    """粗估一次请求的 (prompt token, output token)，用于 TPM 事前控速。

    prompt: 约 3 字符/token（对中英文混合的保守估计），未乘校准系数；
    output: 取 max_tokens 与常见输出量的较小者——max_tokens 只是上限，
            实际生成通常远小于它，按上限预扣会严重超占预算。
    """
    prompt_chars = 0
    for m in body.get("messages") or []:
        if not isinstance(m, dict):
            continue
        content = m.get("content", "")
        if isinstance(content, str):
            prompt_chars += len(content)
        elif isinstance(content, list):
            for seg in content:
                if isinstance(seg, dict):
                    prompt_chars += len(str(seg.get("text", "")))
    prompt_est = max(1, prompt_chars // 3)
    max_output = body.get("max_tokens") or body.get("max_completion_tokens")
    if max_output:
        output_est = min(int(max_output), _MAX_OUTPUT_ESTIMATE_CEIL)
    else:
        output_est = _DEFAULT_OUTPUT_ESTIMATE
    return prompt_est, output_est


# 预估偏差校准：len/3 对中文是明显低估（一个汉字约 1 token，不是 1/3）。
# 按原生模型维护一个 actual/预估 的 EMA，下次预估乘上它，让 TPM 记账贴近真实。
# 钳制在 0.5–5.0，避免单次异常把系数带飞。
_EST_FACTOR: dict[str, float] = {}
_EST_FACTOR_MIN = 0.5
_EST_FACTOR_MAX = 5.0
_EST_FACTOR_ALPHA = 0.3

# 前缀缓存命中率估计：上游 TPM 只算未命中缓存的部分，而网关在**发请求前**
# 根本不知道这次会命中多少（同一段 prompt，前缀没变就几乎全命中）。
# 因此按模型维护一个 cached/prompt 的 EMA，事前预扣时按 (1 - 命中率) 折算。
#
# 不这么做会自锁：真实 ZCode 请求 70k prompt 里 69k 命中，实际只占 1.3k 配额，
# 但事前按 70k 预扣 → 两条就吃满整个分钟预算 → 后续请求被自己的预算挡住
# （实测压测里第 7 条起连续 429「本分钟 token 预算不足」）。
# 从 0 起学（保守先按全额预扣），命中后自然下降。
_CACHE_RATIO: dict[str, float] = {}
_CACHE_RATIO_MAX = 0.98
_CACHE_RATIO_ALPHA = 0.4


def _apply_est_factor(model: str, est: int) -> int:
    factor = _EST_FACTOR.get(model)
    if not factor:
        return est
    return max(1, int(est * factor))


def _reserve_estimate(model: str, prompt_est: int, output_est: int) -> int:
    """事前预扣量：按校准系数放大 prompt，再按(1-缓存命中率)折算，加输出。

    输出 token 不可能命中缓存，必须全额计入。
    """
    scaled_prompt = _apply_est_factor(model, prompt_est)
    ratio = _CACHE_RATIO.get(model, 0.0)
    billable_prompt = int(scaled_prompt * (1.0 - ratio))
    return max(1, billable_prompt + output_est)


def _update_est_factor(model: str, base_est: int, actual: int) -> None:
    """用实际 usage 修正该模型的预估系数（base_est 为未乘系数的原值）。"""
    if base_est <= 0 or actual <= 0:
        return
    ratio = min(_EST_FACTOR_MAX, max(_EST_FACTOR_MIN, actual / base_est))
    prev = _EST_FACTOR.get(model)
    _EST_FACTOR[model] = (
        ratio if prev is None else prev * (1 - _EST_FACTOR_ALPHA) + ratio * _EST_FACTOR_ALPHA
    )


def _update_cache_ratio(model: str, usage: dict | None) -> None:
    """用实际 usage 更新该模型的前缀缓存命中率估计。

    命中率 = cached_tokens / prompt_tokens。冷请求会把它往下拉、热请求往上带，
    EMA 收敛到该会话的真实命中水平；预扣时据此折算，避免按全额预扣把自己锁死。
    """
    if not usage:
        return
    prompt = int(usage.get("prompt_tokens") or 0)
    if prompt <= 0:
        return
    details = usage.get("prompt_tokens_details") or {}
    if not isinstance(details, dict):
        return
    cached = int(details.get("cached_tokens") or 0)
    if cached < 0:
        return
    ratio = min(_CACHE_RATIO_MAX, max(0.0, cached / prompt))
    prev = _CACHE_RATIO.get(model)
    _CACHE_RATIO[model] = (
        ratio if prev is None else prev * (1 - _CACHE_RATIO_ALPHA) + ratio * _CACHE_RATIO_ALPHA
    )


def _refund_budget(key: ApiKey, native: str, reserved: int) -> None:
    """请求没发出去或失败：把 RPM 令牌和 TPM 预留都退回。

    失败请求不应该占用限速预算——否则连续失败会把桶抽干，
    让后续正常请求也被迫排队。
    """
    release_rpm(key.id, native)
    if reserved > 0:
        tpm_release(key.provider_id, key.account_label, native, reserved)


def _scan_slot_waits(
    attempts: list[tuple[ChannelTier, ApiKey]],
    natives: list[str],
    virtual: str,
    *,
    allow_quota_limited: bool,
    prompt_est: int,
    output_est: int,
) -> tuple[list[float], list[str]]:
    """逐 key 估算「距离能发出去还要多少秒」（0 = 现在就能发），与 attempts 对齐。

    每把 key 的等待取其全部阻塞项的**最大值**：账号冷却、模型池冷却、RPM
    令牌、TPM 滚动窗口四个计时器并行流逝，key 变可用的时间点由最长的那项
    决定。返回 (waits, reasons)；reasons 记录每把 key 的主要阻塞原因（等待里
    最长那项的来源），用于挑选 429 文案。

    只读不消耗：RPM 用 rpm_wait 探测、TPM 用 tpm_wait 探测，都不动账本。
    真正的扣减仍发生在主循环（acquire_rpm / tpm_reserve）——并发下谁先
    reserve 到谁先走，scan 与循环之间差出的那一拍由循环守卫兜住。

    账号冷却无论守卫是否豁免都计入等待：豁免场景（final_resort 兜底）明知
    还在冷却就发，只会吃 429 并刷新冷却计时器，把退避阶梯越推越高。模型池
    冷却则与主循环守卫同口径——豁免时不阻塞，保留兜底赌窗口滚动的机会。
    """
    waits: list[float] = []
    reasons: list[str] = []
    for (_tier, key), native in zip(attempts, natives):
        w, reason = 0.0, ""
        acct = account_rate_limited_remaining(key.provider_id, key.account_label)
        if acct > w:
            w, reason = acct, "account"
        if model_quota_is_limited(key.id, virtual) and not allow_quota_limited:
            quota = model_quota_limited_remaining(key.id, virtual)
            if quota > w:
                w, reason = quota, "quota"
        rpm = rpm_wait(key.id, native)
        if rpm > w:
            w, reason = rpm, "rpm"
        tpm = tpm_wait(
            key.provider_id, key.account_label, native,
            _reserve_estimate(native, prompt_est, output_est),
        )
        if tpm > w:
            w, reason = tpm, "tpm"
        waits.append(w)
        reasons.append(reason)
    return waits, reasons


async def _wait_for_slot(
    channel: Channel,
    attempts: list[tuple[ChannelTier, ApiKey]],
    natives: list[str],
    virtual: str,
    *,
    allow_quota_limited: bool,
    prompt_est: int,
    output_est: int,
    deadline: float,
    stream: bool,
) -> JSONResponse | None:
    """账号获取阶段的排队：拿不到槽位就在网关内轮询等待。

    流式与非流式一律生效，且必须在向上游发起请求（尤其是开流）**之前**
    完成——SSE 开流失败/中途失败都不能透明重试，等待的代价必须花在开流
    之前，而不是让客户端吃一个注定失败的立即 429。

    轮询节奏：睡到「已知最早可用点」与「轮询间隔」的较小者。冷却剩余是
    准的，可以整段睡过去；中间醒来的意义是其他并发请求可能提前释放槽位
    （结算/退回会改窗口与桶），醒来重扫一遍就知道。

    返回 None = 有槽位可用（调用方直接进主循环）；返回 JSONResponse = 429
    （预算耗尽或排队已满），必带 Retry-After。每次排队在结束时记一行日志
    （等待 ms、轮询次数、最终选中的账号或 429 原因）。
    """
    global _queue_waiters
    t0 = time.monotonic()
    waits, reasons = _scan_slot_waits(
        attempts, natives, virtual,
        allow_quota_limited=allow_quota_limited,
        prompt_est=prompt_est, output_est=output_est,
    )
    next_wake = min(waits) if waits else 0.0
    if next_wake <= 0.0:
        return None  # 至少一把 key 立即可用，无需排队

    # 排队容量上限：超过就立即拒绝，把退避节奏交给客户端（Retry-After 指向
    # 最早可用槽位），防止瞬时洪峰变成持久的连接堆积。
    if _queue_waiters >= _QUEUE_MAX_WAITERS:
        log.warning("slot_queue_full", channel_id=channel.id, virtual_model=virtual,
                    waiters=_queue_waiters, max_waiters=_QUEUE_MAX_WAITERS,
                    next_wake_s=round(next_wake, 1),
                    blocked_by=reasons[waits.index(next_wake)], stream=stream)
        return _rate_limited_response(
            f"网关排队已满，请 {ceil_div_seconds(next_wake)} 秒后重试", next_wake
        )

    _queue_waiters += 1
    polls = 0
    try:
        while True:
            polls += 1
            if next_wake <= 0.0:
                break  # 有槽位可用（先查就绪再查预算：槽位已到手就不该再 429）
            remaining = deadline - time.monotonic()
            if next_wake > remaining:
                # 已知等不到（预算耗尽，或最早可用点在预算之外）——立即 429，
                # 别让注定失败的请求白占着连接继续轮询。
                wait_ms = int((time.monotonic() - t0) * 1000)
                blocked_by = reasons[waits.index(next_wake)]
                log.info("slot_wait_timeout", channel_id=channel.id,
                         virtual_model=virtual, wait_ms=wait_ms, polls=polls,
                         next_wake_s=round(next_wake, 1), blocked_by=blocked_by,
                         retry_after_s=ceil_div_seconds(next_wake), stream=stream)
                text = _SLOT_REASON_MESSAGES.get(blocked_by, "上游暂无可用槽位")
                return _rate_limited_response(
                    f"{text}，请 {ceil_div_seconds(next_wake)} 秒后重试", next_wake
                )
            await asyncio.sleep(min(next_wake, _QUEUE_POLL_INTERVAL, remaining))
            waits, reasons = _scan_slot_waits(
                attempts, natives, virtual,
                allow_quota_limited=allow_quota_limited,
                prompt_est=prompt_est, output_est=output_est,
            )
            next_wake = min(waits) if waits else 0.0
    finally:
        _queue_waiters -= 1

    ready_idx = next((i for i, w in enumerate(waits) if w <= 0.0), 0)
    _ready_tier, ready_key = attempts[ready_idx]
    log.info("slot_wait_done", channel_id=channel.id, virtual_model=virtual,
             key_id=ready_key.id, provider_id=ready_key.provider_id,
             account_label=ready_key.account_label,
             wait_ms=int((time.monotonic() - t0) * 1000), polls=polls,
             waiters_after=_queue_waiters, stream=stream)
    return None


async def route_chat_completions(
    channel: Channel, body: dict, db: AsyncSession, *,
    _retry_round: int = 0, _deadline: float | None = None,
) -> JSONResponse | StreamingResponse:
    virtual = channel.virtual_model
    stream = bool(body.get("stream"))
    # TPM 事前控速：prompt 与 output 分开估。prompt 会按缓存命中率折算，
    # output 必须全额（不可能命中缓存）。
    prompt_est, output_est = _estimate_parts(body)
    # 缓存亲和：由虚拟模型 + 消息稳定前缀派生路由哈希，同一会话固定同一 key
    affinity = routing_affinity(virtual, body)

    attempts = await _build_attempts(channel, db, affinity)
    if not attempts:
        log.warning("no_available_key", channel_id=channel.id, virtual_model=virtual)
        return _no_key_response()

    last_error = "无可用上游"
    allow_quota_limited, allow_account_limited = _cooldown_exemptions(attempts, virtual)

    # 排队等待预算：本请求在网关内等待槽位的总 deadline。重试轮（_retry_round）
    # 共享同一 deadline，保证「排队+上游响应」的总持留不随轮数叠加。
    deadline = _deadline if _deadline is not None else time.monotonic() + _QUEUE_WAIT_BUDGET
    natives = [await resolve_native(virtual, tier.provider_id, db) for tier, _ in attempts]

    # ── 账号获取阶段排队（流式与非流式一律生效）────────────────────
    # 必须在向上游发起请求（尤其是开流）之前完成：拿不到槽位就在网关内
    # 轮询等待（轮转检查全池，谁先可用谁先发），预算耗尽才 429。
    # 原来的 TPM 预检与全池冷却等待都收编到这里——旧的三段等待各自为政、
    # 可叠加到 90s+，现在一个 deadline 钳住全部。
    slot_resp = await _wait_for_slot(
        channel, attempts, natives, virtual,
        allow_quota_limited=allow_quota_limited,
        prompt_est=prompt_est, output_est=output_est,
        deadline=deadline, stream=stream,
    )
    if slot_resp is not None:
        return slot_resp

    budget_blocked_wait: float | None = None
    rpm_blocked = False  # 本次请求内是否有 key 被 RPM 桶挡下（限速，非故障）
    network_failed = False  # 本次请求内是否发生过网络层失败（域名熔断依据）

    # ── 短冷却优先：等首选 key，别切到冷的 key ──────────────────────
    # 大 prompt 的连续性会话里，首选 key 的缓存前缀命中率最高（实测 66k prompt
    # 命中 65.8k，实际只占 232 token），换 key 要重算整段前缀。首选 key 只是
    # 短暂冷却（≤ MTT_RELAY_SHORT_COOLDOWN_WAIT）时，等它比换一把划算得多。
    # attempts 已按亲和顺序排列，attempts[0] 就是该会话的首选 key。
    # 亲和等待也计入排队预算：剩不下就放弃等它，主循环守卫会跳过仍在冷却的
    # 首选 key，落到排队阶段已确认就绪的后续候选上。
    if attempts:
        _pref_tier, _pref_key = attempts[0]
        _pref_wait = account_rate_limited_remaining(_pref_key.provider_id, _pref_key.account_label)
        _budget_left = deadline - time.monotonic()
        if 0 < _pref_wait <= min(_SHORT_COOLDOWN_WAIT, _budget_left) and not allow_account_limited:
            log.info("affinity_wait_for_key", channel_id=channel.id,
                     key_id=_pref_key.id, wait_s=round(_pref_wait, 1))
            await asyncio.sleep(_pref_wait + 0.1)

    # 429 的扇出次数上限：一次用户请求最多向上游发几次。
    # 每次失败重试都会消耗另一把 key 的 RPM 配额。实测每把 key 每分钟只放行
    # 4–5 次，而一次请求失败会连打 3 把 key——失败本身就在制造新的失败
    # （越 429 越紧张）。限成 2 次：留一次换 key 的机会，又不会把一场
    # 429 放大成三场。
    _MAX_UPSTREAM_ATTEMPTS = 2
    _upstream_calls = 0

    for tier, key in attempts:
        if account_is_rate_limited(key.provider_id, key.account_label) and not allow_account_limited:
            continue  # 同池短路：该层已在本次请求内被标记 TPM 冷却
        if model_quota_is_limited(key.id, virtual) and not allow_quota_limited:
            continue  # 模型池冷却：该 key 上本模型的积分池刚报 429
        native = await resolve_native(virtual, tier.provider_id, db)
        # 令牌桶事前控速：RPM（按 key）+ TPM 预算（按账号×模型）。
        # 预算不够只跳过这把 key；全部跳过时在循环外统一返回 429。
        if not acquire_rpm(key.id, native):
            # RPM 桶空：换下一把，同时记下"被 RPM 挡住及其等待时长"。
            # 必须记录——否则全部 key 都只是被 RPM 挡下时，循环里一次上游
            # 都没发、last_error 仍是初始值、也不在任何账号冷却中，最终会
            # 掉进 502（客户端当网关故障猛重试）。burst 收到 1 之后这条路径
            # 会明显变频繁，所以按"限速"而非"故障"处理。
            rpm_blocked = True
            continue
        reserved = _reserve_estimate(native, prompt_est, output_est)
        if _upstream_calls == 0:
            # 诊断：每次请求只打一条，用来核对预扣是否真的吃到了缓存率折算。
            # ZCode 场景 prompt 动辄 20 万 token 而命中率 99%，预扣若不折算会
            # 直接高于整分钟预算，把每条请求都推到"超大请求放行一次"分支。
            log.info("estimate_calc", channel_id=channel.id, native_model=native,
                     prompt_est=prompt_est, output_est=output_est,
                     est_factor=round(_EST_FACTOR.get(native, 0.0), 3),
                     cache_ratio=round(_CACHE_RATIO.get(native, 0.0), 3),
                     reserved=reserved)
        allowed, wait = tpm_reserve(
            key.provider_id, key.account_label, native, reserved,
        )
        if not allowed:
            release_rpm(key.id, native)  # 预算不足，RPM 令牌退回
            budget_blocked_wait = (
                wait if budget_blocked_wait is None else min(budget_blocked_wait, wait)
            )
            continue
        base = base_url_for(tier.provider)
        if not base:
            last_error = f"供应商 {tier.provider.slug} 缺少 base_url"
            _refund_budget(key, native, reserved)
            continue
        url = _join(base, "chat/completions")
        # 域名熔断：同一域名刚发生过网络层失败，且本次请求已经因为网络问题
        # 失败过 → 换 key 没有意义（同池 key 指向同一域名），立刻整体失败。
        if network_failed and _domain_is_cooling(url):
            _refund_budget(key, native, reserved)
            last_error = "上游域名网络不可达（已熔断）"
            log.warning("network_breaker_skip", channel_id=channel.id,
                        host=_domain_of(url), key_id=key.id)
            break
        try:
            raw = decrypt_value(key.key_value)
        except Exception:
            await mark_key(key, KeyStatus.invalid, db, message="密文解密失败")
            _refund_budget(key, native, reserved)
            continue

        payload = _build_payload(body, native, stream, base_url=base)
        # 扇出上限：本请求此前的尝试已经耗掉别的 key 的配额，再换 key 只会
        # 制造更多 429。到上限就带着已知的 last_error 收尾。
        if _upstream_calls >= _MAX_UPSTREAM_ATTEMPTS:
            _refund_budget(key, native, reserved)
            log.info("upstream_attempt_cap_reached", channel_id=channel.id,
                     virtual_model=virtual, attempts=_upstream_calls,
                     last_error=str(last_error)[:120])
            break
        _upstream_calls += 1
        t0 = time.time()

        if stream:
            client = httpx.AsyncClient(
                timeout=httpx.Timeout(600.0, connect=_NETWORK_CONNECT_TIMEOUT)
            )
            same_key_retry = 0  # 上游网关 read body failed 原地重试计数
            should_continue = False  # 需要换下一个 key 时置 True
            while True:
                try:
                    response = await _send_with_retry(
                        client, url, headers=_headers(raw), json=payload, stream=True
                    )
                except Exception as e:
                    await client.aclose()
                    last_error = f"{type(e).__name__}: {e}"
                    network_failed = True  # 标记：同域名换 key 无意义
                    should_continue = True  # 网络异常不原地重试，走外层换 key
                    _refund_budget(key, native, reserved)
                    break
                if response.status_code != 200:
                    await response.aread()
                    err_text = response.text
                    await response.aclose()
                    # 上游网关读 body 失败（B.AI 对 >1MB 请求体偶发）：
                    # 同一上游换 key 无意义，原地重试一次，成功率高
                    if _is_gateway_read_body_error(err_text) and same_key_retry < 1:
                        same_key_retry += 1
                        log.warning(
                            "gateway_read_body_retry",
                            channel_id=channel.id, key_id=key.id, provider_id=tier.provider_id,
                            virtual_model=virtual, native_model=native,
                            err_text=err_text[:200],
                        )
                        await asyncio.sleep(3)
                        continue
                    await client.aclose()
                    retry, mark, msg = classify_error(response.status_code, err_text)
                    log.info("upstream_error_classified",
                             channel_id=channel.id, key_id=key.id,
                             provider_id=tier.provider_id,
                             virtual_model=virtual, native_model=native,
                             http_status=response.status_code,
                             error_code=extract_error_code(err_text),
                             mark=mark.value if mark else None, retry=retry)
                    _is_model_quota = is_model_pool_quota(err_text) or "entitlement" in (err_text or "").lower()
                    if response.status_code == 429:
                        # 429 说明不是"没发出去"，但也没消耗 token：退回预留，
                        # 同时让自适应预算按 AIMD 下调。
                        tpm_on_rate_limit(key.provider_id, key.account_label, native, reserved)
                        # 只在确实是「请求条数」打满时下调 RPM 速率。
                        # 大 prompt 打满 TPM 不代表条数超了，压 RPM 会误伤吞吐。
                        if is_rpm_limited(err_text):
                            rpm_on_rate_limit(key.id, native)
                        _refund_budget(key, native, reserved)
                    else:
                        _refund_budget(key, native, reserved)
                    if mark == KeyStatus.rate_limited:
                        mark_account_rate_limited(key.provider_id, key.account_label)  # 账号短路：同账号 TPM 冷却
                        await mark_key_model_status(db, key_id=key.id, provider_id=tier.provider_id, model_name=native, status=mark, message=msg)
                    elif mark == KeyStatus.exhausted and _is_model_quota:
                        # 模型池级额度耗尽（含 SenseNova token plan entitlement）：只标记 (key, 模型)，不把整把 key 标死
                        mark_model_quota_limited(key.id, virtual)
                        await mark_key_model_status(db, key_id=key.id, provider_id=tier.provider_id, model_name=native, status=mark, message=msg)
                    elif mark == KeyStatus.invalid and "no access to model" in (err_text or "").lower():
                        # 模型访问权限不足：密钥本身有效，只标记模型级 invalid
                        await mark_key_model_status(db, key_id=key.id, provider_id=tier.provider_id, model_name=native, status=mark, message=msg)
                    else:
                        await mark_key(key, mark, db, message=msg)
                    last_error = msg
                    if retry:
                        should_continue = True  # 换下一个 key（外层 for 继续）
                        break
                    # 400 诊断：记录被拒的 payload keys，定位不兼容参数
                    if response.status_code == 400:
                        log.warning("upstream_400_invalid",
                                    channel_id=channel.id, key_id=key.id,
                                    provider_id=tier.provider_id, slug=tier.provider.slug,
                                    virtual_model=virtual, native_model=native,
                                    payload_keys=list(payload.keys()),
                                    err_text=err_text[:300])
                    await write_call_log(
                        channel_id=channel.id,
                        tier_order=tier.order,
                        provider_id=tier.provider_id,
                        key_id=key.id,
                        virtual_model=virtual,
                        native_model=native,
                        usage=None,
                        latency_ms=int((time.time() - t0) * 1000),
                        status="error",
                        error=msg,
                        stream=True,
                    )
                    return JSONResponse(
                        status_code=response.status_code,
                        content={"error": {"message": msg, "type": "upstream_error"}},
                    )
                # 200：流已打开，退出 while
                break
            if should_continue:
                continue  # 网络异常或可重试错误，换下一个 key
            # 200：流已打开，故障转移窗口关闭
            await _revive_if_exhausted(key, db)
            reset_account_backoff(key.provider_id, key.account_label)
            meta = {
                "channel_id": channel.id,
                "tier_order": tier.order,
                "provider_id": tier.provider_id,
                "key_id": key.id,
                "virtual_model": virtual,
                "native_model": native,
                "t0": t0,
                "account_label": key.account_label,
                "est_tokens": reserved,       # 事前预扣量（已按缓存率折算），结算时原样替换
                "est_base": prompt_est,       # 未乘系数的 prompt 预估，用于校准 len/3 偏差
            }
            return StreamingResponse(
                _stream_passthrough(client, response, meta), media_type="text/event-stream"
            )
        else:
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(600.0, connect=_NETWORK_CONNECT_TIMEOUT)
                ) as client:
                    resp = await _send_with_retry(client, url, headers=_headers(raw), json=payload)
            except Exception as e:
                last_error = f"{type(e).__name__}: {e}"
                network_failed = True  # 标记：同域名换 key 无意义
                _refund_budget(key, native, reserved)
                continue
            latency_ms = int((time.time() - t0) * 1000)
            if resp.status_code == 200:
                data = resp.json()
                await _revive_if_exhausted(key, db)
                reset_account_backoff(key.provider_id, key.account_label)
                # RPM 自学习：成功即证明当前速率可行，慢速探测上调
                rpm_on_success(key.id, native)
                # TPM 结算：把窗口里的预估值替换成实际占用额（只算未命中缓存
                # 的部分）。校准用 prompt 全额对 prompt 预估，缓存率单独学——
                # 两者混在一起会让「命中率高」被误当成「预估高估」。
                _usage = data.get("usage")
                if _usage:
                    tpm_settle(key.provider_id, key.account_label, native,
                               reserved, billable_tokens(_usage))
                    _update_est_factor(native, prompt_est, int(_usage.get("prompt_tokens") or 0))
                    _update_cache_ratio(native, _usage)
                # 无 usage 时保留预留值（请求确实消耗了 token，按估算记账比退回更保守）
                await write_call_log(
                    channel_id=channel.id,
                    tier_order=tier.order,
                    provider_id=tier.provider_id,
                    key_id=key.id,
                    virtual_model=virtual,
                    native_model=native,
                    usage=data.get("usage"),
                    latency_ms=latency_ms,
                    status="success",
                    error=None,
                    stream=False,
                )
                return JSONResponse(status_code=200, content=data)
            retry, mark, msg = classify_error(resp.status_code, resp.text)
            log.info("upstream_error_classified",
                     channel_id=channel.id, key_id=key.id,
                     provider_id=tier.provider_id,
                     virtual_model=virtual, native_model=native,
                     http_status=resp.status_code,
                     error_code=extract_error_code(resp.text),
                     mark=mark.value if mark else None, retry=retry)
            _is_model_quota = is_model_pool_quota(resp.text) or "entitlement" in (resp.text or "").lower()
            if resp.status_code == 429:
                tpm_on_rate_limit(key.provider_id, key.account_label, native, reserved)
                # 仅当确是条数超限时才压 RPM（TPM 打满不代表条数超了）
                if is_rpm_limited(resp.text):
                    rpm_on_rate_limit(key.id, native)
            _refund_budget(key, native, reserved)
            if mark == KeyStatus.rate_limited:
                mark_account_rate_limited(key.provider_id, key.account_label)  # 账号短路：同账号 TPM 冷却
                await mark_key_model_status(db, key_id=key.id, provider_id=tier.provider_id, model_name=native, status=mark, message=msg)
            elif mark == KeyStatus.exhausted and _is_model_quota:
                # 模型池级额度耗尽（含 SenseNova token plan entitlement）：只标记 (key, 模型)，不把整把 key 标死
                mark_model_quota_limited(key.id, virtual)
                await mark_key_model_status(db, key_id=key.id, provider_id=tier.provider_id, model_name=native, status=mark, message=msg)
            elif mark == KeyStatus.invalid and "no access to model" in (resp.text or "").lower():
                # 模型访问权限不足：密钥本身有效，只标记模型级 invalid
                await mark_key_model_status(db, key_id=key.id, provider_id=tier.provider_id, model_name=native, status=mark, message=msg)
            else:
                await mark_key(key, mark, db, message=msg)
            # 400 诊断：记录被拒的 payload keys，定位不兼容参数
            if resp.status_code == 400:
                log.warning("upstream_400_invalid",
                            channel_id=channel.id, key_id=key.id,
                            provider_id=tier.provider_id, slug=tier.provider.slug,
                            virtual_model=virtual, native_model=native,
                            payload_keys=list(payload.keys()),
                            err_text=(resp.text or "")[:300])
            await write_call_log(
                channel_id=channel.id,
                tier_order=tier.order,
                provider_id=tier.provider_id,
                key_id=key.id,
                virtual_model=virtual,
                native_model=native,
                usage=None,
                latency_ms=latency_ms,
                status="error",
                error=msg,
                stream=False,
            )
            last_error = msg
            if retry:
                continue
            return JSONResponse(
                status_code=resp.status_code,
                content={"error": {"message": msg, "type": "upstream_error"}},
            )

    # 网络层失败（ConnectTimeout / ConnectError / TLS 中断）：换 key 解决不了
    # 同一域名连不上的问题。返回 503 + Retry-After，让客户端快速重连，
    # 而不是给 502 让它以为网关挂了立刻猛重试。
    if network_failed:
        log.warning("all_upstreams_network_failed", channel_id=channel.id,
                    virtual_model=virtual, error=last_error)
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": str(int(_NETWORK_BREAKER_SEC))},
            content={"error": {
                "message": f"上游网络不可达（{last_error}），请稍后重试",
                "type": "upstream_unreachable",
            }},
        )

    # 全部尝试失败。若失败原因是限流且确实还有账号在冷却中，返回 429 而非 502：
    # 502 会让客户端当成"网关故障"立刻猛重试，429 + 真实 Retry-After 才是正确信号。
    # （同一请求内 6 个账号被逐个打冷后尚未重新进入 attempt 循环，短路检查来不及生效。）
    #
    # 判定与取值要分开：
    # - 判定用「是否存在冷却中的 key」（any），否则已解冻的 key 会让它误判成无需 429；
    # - Retry-After 取「最早恢复的那把」（min），只要一把解冻就能成功，不该让客户端
    #   按最晚那把（原实现用 max）白等。
    #
    # 触发条件不能只看 last_error：若 candidates 非空但循环里每把 key 都被账号冷却
    # `continue` 跳过，则一次上游都没发，last_error 仍是初始值「无可用上游」，
    # 原条件 startswith("HTTP 429") 不成立 → 直接掉进 502。实测 20 并发里
    # 出现 2 次这种 502（客户端会当成网关故障猛重试）。用 _upstream_calls == 0
    # 把"压根没发出去"也归入冷却场景。
    remaining = [
        account_rate_limited_remaining(k.provider_id, k.account_label) for _, k in attempts
    ]
    cooling = [r for r in remaining if r > 0]
    if cooling and (last_error.startswith("HTTP 429") or _upstream_calls == 0):
        earliest = min(cooling)
        # 主循环会把 key 逐个打成 429（每打一把就多一把进冷却），走完循环时
        # 最后一把刚被打冷——这里必须再给一次机会，否则就是把刚造出来的冷却
        # 甩给客户端。等待交给入口的排队阶段统一轮询（重试轮共享同一 deadline，
        # 总持留不随轮数叠加）；预算剩不下 earliest 时立即 429 + Retry-After，
        # 别把注定失败的请求再塞回排队。只重来一轮（_retry_round 守卫）：等掉
        # 一轮冷却后仍失败就是真没有容量，继续等只会拖长客户端连接。
        if earliest <= deadline - time.monotonic() and _retry_round < 1:
            log.info("cooling_retry_round", channel_id=channel.id,
                     virtual_model=virtual, wait_s=round(earliest, 1),
                     round=_retry_round + 1)
            return await route_chat_completions(
                channel, body, db, _retry_round=_retry_round + 1, _deadline=deadline
            )
        secs = ceil_div_seconds(earliest)
        log.info("all_failed_accounts_cooling_429", channel_id=channel.id,
                 virtual_model=virtual, retry_after_s=secs)
        return _rate_limited_response(f"上游账号均已限流，请 {secs} 秒后重试", earliest)

    if budget_blocked_wait is not None:
        # 有候选 key 但全部被 TPM 预算挡住（走到这里说明等待也没等到）。
        secs = ceil_div_seconds(budget_blocked_wait)
        log.info("tpm_budget_blocked_429", channel_id=channel.id,
                 virtual_model=virtual, wait_s=round(budget_blocked_wait, 1))
        return _rate_limited_response(f"本分钟 token 预算不足，请 {secs} 秒后重试",
                                      budget_blocked_wait)

    if rpm_blocked and _upstream_calls == 0:
        # 所有候选 key 都被 RPM 桶挡下，一次上游都没发。
        # 这是**限速**，不是故障：必须返回 429 + Retry-After，不能落到 502
        # （客户端会把 502 当网关挂了而立刻猛重试，反而加剧限流）。
        # burst 收到 1 之后这条路径会明显变频繁，所以单独处理。
        # RPM 桶按 60 秒窗口补充，等待上限取窗口长度。
        secs = ceil_div_seconds(60.0)
        log.info("rpm_bucket_blocked_429", channel_id=channel.id,
                 virtual_model=virtual, retry_after_s=secs)
        return _rate_limited_response(f"上游请求条数已达上限，请 {secs} 秒后重试", 60.0)

    log.warning(
        "all_upstreams_failed",
        channel_id=channel.id,
        virtual_model=virtual,
        error=last_error,
    )
    return JSONResponse(
        status_code=502,
        content={"error": {"message": f"所有上游均失败：{last_error}", "type": "all_upstreams_failed"}},
    )


async def _stream_passthrough(client: httpx.AsyncClient, response: httpx.Response, meta: dict):
    usage: dict | None = None
    status = "success"
    err = None
    try:
        async for line in response.aiter_lines():
            yield line + "\n"
            if line.startswith("data: ") and '"usage"' in line:
                try:
                    obj = json.loads(line[6:])
                    if obj.get("usage"):
                        usage = obj["usage"]
                except Exception:
                    pass
    except Exception as e:
        status = "error"
        err = f"{type(e).__name__}: {e}"
        # 流中途出错：返回 SSE 错误事件（已发送的内容无法回收）
        try:
            yield f'data: {json.dumps({"error": {"message": str(e), "type": "stream_error"}})}\n\n'
        except Exception:
            pass
    finally:
        try:
            await response.aclose()
        except Exception:
            pass
        await client.aclose()
        latency_ms = int((time.time() - meta["t0"]) * 1000)
        # TPM 结算：流正常结束且有 usage 时按实际值覆盖预留并校准预估；
        # 流中途断了则退回预留（没真正消耗完，不该占用预算）。
        _reserved = meta.get("est_tokens", 0)
        _native = meta["native_model"]
        _pid = meta["provider_id"]
        _acct = meta.get("account_label")
        if usage:
            actual = billable_tokens(usage)
            # 诊断：确认流式响应里的 usage 结构，以及缓存字段到底落在哪。
            log.info("stream_usage_seen", native_model=_native,
                     usage_keys=sorted(usage.keys()),
                     prompt_tokens=int(usage.get("prompt_tokens") or 0),
                     cached_in_details=int(
                         (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
                     ) if isinstance(usage.get("prompt_tokens_details"), dict) else None,
                     prompt_cache_hit_tokens=int(usage.get("prompt_cache_hit_tokens") or 0),
                     billable=actual, reserved=_reserved)
            tpm_settle(_pid, _acct, _native, _reserved, actual)
            _update_est_factor(_native, int(meta.get("est_base", 0)),
                               int(usage.get("prompt_tokens") or 0))
            _update_cache_ratio(_native, usage)
            # RPM 自学习：流完整跑完才算一次成功（此处 status 仍为 success）。
            # 不能放在拿到 200 的地方——那时流刚打开，中途仍可能断。
            if status == "success":
                rpm_on_success(meta["key_id"], _native)
        elif status == "error":
            tpm_release(_pid, _acct, _native, _reserved)
        # 用独立任务写日志：即使客户端中途断开导致生成器被取消，日志也能落库
        asyncio.create_task(
            write_call_log(
                channel_id=meta["channel_id"],
                tier_order=meta["tier_order"],
                provider_id=meta["provider_id"],
                key_id=meta["key_id"],
                virtual_model=meta["virtual_model"],
                native_model=meta["native_model"],
                usage=usage,
                latency_ms=latency_ms,
                status=status,
                error=err,
                stream=True,
            )
        )


async def route_embeddings(channel: Channel, body: dict, db: AsyncSession) -> JSONResponse:
    """/v1/embeddings：复用同一套 Tier fallback + 池内负载均衡 + key 状态机。

    与 chat 不同的是：embeddings 不支持流式，响应 usage 仅含 prompt/total tokens。
    """
    virtual = channel.virtual_model
    # 缓存亲和：embeddings 按 input 前缀派生路由哈希
    affinity = routing_affinity(virtual, body)

    attempts = await _build_attempts(channel, db, affinity)
    if not attempts:
        log.warning("no_available_key", channel_id=channel.id, virtual_model=virtual)
        return _no_key_response()

    last_error = "无可用上游"
    # 同 chat：全冷却时豁免跳过，兜底组合才有机会执行
    allow_quota_limited, allow_account_limited = _cooldown_exemptions(attempts, virtual)
    for tier, key in attempts:
        if account_is_rate_limited(key.provider_id, key.account_label) and not allow_account_limited:
            continue  # 账号短路：该账号已被标记 TPM 冷却
        if model_quota_is_limited(key.id, virtual) and not allow_quota_limited:
            continue  # 模型池冷却：该 key 上本模型的积分池刚报 429
        native = await resolve_native(virtual, tier.provider_id, db)
        # 令牌桶事前控速：该 key+模型无令牌时跳过，换下一把 key（多密钥池自动负载）
        if not acquire_rpm(key.id, native):
            continue
        base = base_url_for(tier.provider)
        if not base:
            last_error = f"供应商 {tier.provider.slug} 缺少 base_url"
            continue
        url = _join(base, "embeddings")
        try:
            raw = decrypt_value(key.key_value)
        except Exception:
            await mark_key(key, KeyStatus.invalid, db, message="密文解密失败")
            continue

        # embeddings 不支持 stream，仅透传 model 与 input 等参数
        payload = dict(body)
        payload["model"] = native
        t0 = time.time()
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=10.0)) as client:
                resp = await _send_with_retry(client, url, headers=_headers(raw), json=payload)
        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"
            continue
        latency_ms = int((time.time() - t0) * 1000)
        if resp.status_code == 200:
            data = resp.json()
            await _revive_if_exhausted(key, db)
            await write_call_log(
                channel_id=channel.id,
                tier_order=tier.order,
                provider_id=tier.provider_id,
                key_id=key.id,
                virtual_model=virtual,
                native_model=native,
                usage=data.get("usage"),
                latency_ms=latency_ms,
                status="success",
                error=None,
                stream=False,
            )
            return JSONResponse(status_code=200, content=data)
        retry, mark, msg = classify_error(resp.status_code, resp.text)
        _is_model_quota = is_model_pool_quota(resp.text) or "entitlement" in (resp.text or "").lower()
        if mark == KeyStatus.rate_limited:
            mark_account_rate_limited(key.provider_id, key.account_label)  # 账号短路：同账号 TPM 冷却
            await mark_key_model_status(db, key_id=key.id, provider_id=tier.provider_id, model_name=native, status=mark, message=msg)
        elif mark == KeyStatus.exhausted and _is_model_quota:
            # 模型池级额度耗尽（含 SenseNova token plan entitlement）：只标记 (key, 模型)，不把整把 key 标死
            mark_model_quota_limited(key.id, virtual)
            await mark_key_model_status(db, key_id=key.id, provider_id=tier.provider_id, model_name=native, status=mark, message=msg)
        elif mark == KeyStatus.invalid and "no access to model" in (resp.text or "").lower():
            # 模型访问权限不足：密钥本身有效，只标记模型级 invalid
            await mark_key_model_status(db, key_id=key.id, provider_id=tier.provider_id, model_name=native, status=mark, message=msg)
        else:
            await mark_key(key, mark, db, message=msg)
        await write_call_log(
            channel_id=channel.id,
            tier_order=tier.order,
            provider_id=tier.provider_id,
            key_id=key.id,
            virtual_model=virtual,
            native_model=native,
            usage=None,
            latency_ms=latency_ms,
            status="error",
            error=msg,
            stream=False,
        )
        last_error = msg
        if retry:
            continue
        return JSONResponse(
            status_code=resp.status_code,
            content={"error": {"message": msg, "type": "upstream_error"}},
        )

    log.warning(
        "all_upstreams_failed",
        channel_id=channel.id,
        virtual_model=virtual,
        error=last_error,
    )
    return JSONResponse(
        status_code=502,
        content={"error": {"message": f"所有上游均失败：{last_error}", "type": "all_upstreams_failed"}},
    )


def _prompt_from_messages(messages) -> str:
    """从 chat messages 里提取生图 prompt。

    取最后一条含文本的消息（覆盖式赋值）；content 为分段数组时拼接
    其中的文本段。agent 对话里最后一条 user 消息即作画指令。
    """
    prompt = ""
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if isinstance(content, str):
            prompt = content  # 取最后一条文本消息
        elif isinstance(content, list):
            parts = []
            for seg in content:
                if isinstance(seg, dict) and isinstance(seg.get("text"), str):
                    parts.append(seg["text"])
                elif isinstance(seg, dict) and isinstance(seg.get("type"), str) and seg.get("type") == "text":
                    parts.append(str(seg.get("text", "")))
            if parts:
                prompt = " ".join(parts)
    return prompt


def collect_image_parts(messages) -> list[str]:
    """从 chat messages 里收集参考图地址（image_url 段）。

    OpenAI 多模态 content 里的 `{"type":"image_url","image_url":{"url":...}}`
    段（http(s) URL 或 data:URL；Anthropic image block 在边缘翻译层已折成
    该形态）。chat 入口分发到生图渠道时据此判断走文生图还是图生图。
    """
    urls: list[str] = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if not isinstance(content, list):
            continue
        for seg in content:
            if not (isinstance(seg, dict) and seg.get("type") == "image_url"):
                continue
            image_url = seg.get("image_url")
            if isinstance(image_url, dict) and isinstance(image_url.get("url"), str) and image_url["url"]:
                urls.append(image_url["url"])
    return urls


def _apply_sensenova_image_defaults(payload: dict, native_model: str, provider_slug: str) -> None:
    """商汤生图参数的网关默认值（仅客户端未显式传时补入；他家生图不动）。

    watermark：官方默认 true（打日日新 Logo 水印），但这是商汤私有参数，
    标准 OpenAI 客户端（第三方生图 App 等）没有地方传，永远只能拿到带水印
    的图。网关在未显式指定时补 settings.SENSENOVA_IMAGE_WATERMARK（默认
    false=无水印）；显式传了的以客户端为准。无水印公测期免费、官方声明
    将来转付费，届时改 env 回 true 即可恢复官方默认，不用改代码。
    """
    if "sensenova" not in (provider_slug or "").lower() and "sensenova-u" not in native_model.lower():
        return
    if "watermark" not in payload:
        payload["watermark"] = settings.SENSENOVA_IMAGE_WATERMARK


# 商汤 U 系列参考图上限（images/edits 的 images 数组最多 5 张，第 1 张为主编辑图）
_IMAGE_EDITS_MAX_IMAGES = 5


def _build_image_payload(body: dict, native_model: str, prefer_url: bool = False) -> dict:
    """构造 images/generations 请求体。

    agent 经 chat/completions 发来的 body 只有 messages 没有 prompt，
    这里提取最后一条 user 消息的文本作为 prompt，并剔除 chat 专用字段。

    prefer_url：经 chat 入口分发的场景（wrap_as_chat）下，未显式指定
    response_format 时默认要 url。生图响应默认可能是 b64_json，一张 2K PNG
    的 base64 有几 MB，塞进 chat JSON 的 markdown 里会被客户端/代理拖死。
    """
    payload = dict(body)
    payload["model"] = native_model
    if prefer_url and not payload.get("response_format"):
        payload["response_format"] = "url"
    if not payload.get("prompt"):
        prompt = _prompt_from_messages(payload.get("messages"))
        if not prompt:
            raise ValueError("无法从 messages 提取生图 prompt")
        payload["prompt"] = prompt
    for key in ("messages", "stream", "max_tokens", "temperature", "top_p", "reasoning_effort", "thinking"):
        payload.pop(key, None)
    if "n" not in payload:
        payload["n"] = 1
    return payload


def _build_image_edits_payload(body: dict, native_model: str, prefer_url: bool = False) -> dict:
    """构造 images/edits 请求体（图生图，商汤 U 系列为首个上游）。

    与 generations 同族：直连端点直接带 model/prompt/images；chat 入口分发
    时从 messages 提取文本为 prompt、image_url 段为参考图。images 归一成
    [{"image_url": "公网 URL 或 data:URL"}]，第 1 张为主编辑图；数量/形状
    不合法直接拒绝，别浪费一次上游调用。
    """
    payload = dict(body)
    payload["model"] = native_model
    if prefer_url and not payload.get("response_format"):
        payload["response_format"] = "url"
    images = payload.get("images")
    if not isinstance(images, list) or not images:
        images = [{"image_url": u} for u in collect_image_parts(payload.get("messages"))]
    if not images:
        raise ValueError("图生图至少需要 1 张参考图（images[].image_url）")
    if len(images) > _IMAGE_EDITS_MAX_IMAGES:
        raise ValueError(f"参考图最多 {_IMAGE_EDITS_MAX_IMAGES} 张（商汤 U 系列上限）")
    normalized = []
    for item in images:
        url = item.get("image_url") if isinstance(item, dict) else None
        if not isinstance(url, str) or not url:
            raise ValueError('images 每项必须是 {"image_url": "公网 URL 或 data:URL"}')
        normalized.append({"image_url": url})
    payload["images"] = normalized
    if not payload.get("prompt"):
        prompt = _prompt_from_messages(payload.get("messages"))
        if not prompt:
            raise ValueError("无法从 messages 提取生图 prompt")
        payload["prompt"] = prompt
    for key in ("messages", "stream", "max_tokens", "temperature", "top_p", "reasoning_effort", "thinking"):
        payload.pop(key, None)
    if "n" not in payload:
        payload["n"] = 1
    return payload


def _image_usage(data: dict) -> dict | None:
    """把商汤图片响应的 usage（input_tokens/output_tokens）折成 OpenAI 口径。

    商汤图模型按 token 计费（usage 带 input/output_tokens），折算后 CallLog
    才能按价表记账；上游没回 usage 的（其他生图家）返回 None，维持不计费。
    """
    u = data.get("usage")
    if not isinstance(u, dict):
        return None
    if not (u.get("input_tokens") or u.get("output_tokens")):
        return None
    return {
        "prompt_tokens": int(u.get("input_tokens") or 0),
        "completion_tokens": int(u.get("output_tokens") or 0),
    }


def _wrap_image_as_chat(data: dict, virtual_model: str) -> dict:
    """把 /v1/images/generations 的响应包装成 OpenAI chat.completion 格式。

    agent 客户端只认 chat/completions，把生图结果以 markdown 图片形式
    放进 message.content，客户端即可直接展示图片。
    """
    urls = []
    for item in data.get("data") or []:
        if item.get("url"):
            urls.append(item["url"])
        elif item.get("b64_json"):
            urls.append(f"data:image/png;base64,{item['b64_json']}")
    text = "\n".join(f"![image]({u})" for u in urls) if urls else "(图片生成失败，无返回数据)"
    return {
        "id": f"chatcmpl-img-{int(time.time() * 1000)}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": virtual_model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


async def route_image_request(
    channel: Channel, body: dict, db: AsyncSession, wrap_as_chat: bool = False
) -> JSONResponse:
    """生图渠道统一入口（chat / Anthropic 自动分发用）。

    消息里带参考图（image_url 段）→ images/edits（图生图），否则 →
    images/generations（文生图）。客户端不需要知道生图端点长什么样：
    发多模态消息就自动图生图，纯文本就文生图。
    """
    images = collect_image_parts(body.get("messages"))
    if images:
        if len(images) > _IMAGE_EDITS_MAX_IMAGES:
            return JSONResponse(
                status_code=400,
                content={"error": {
                    "message": f"参考图最多 {_IMAGE_EDITS_MAX_IMAGES} 张（商汤 U 系列上限）",
                    "type": "invalid_request_error",
                }},
            )
        return await route_image_edits(channel, body, db, wrap_as_chat=wrap_as_chat)
    return await route_image_generations(channel, body, db, wrap_as_chat=wrap_as_chat)


async def route_image_generations(
    channel: Channel, body: dict, db: AsyncSession, wrap_as_chat: bool = False
) -> JSONResponse:
    """/v1/images/generations（文生图）。实现见 _route_image_upstream。"""
    return await _route_image_upstream(channel, body, db, wrap_as_chat=wrap_as_chat, edits=False)


async def route_image_edits(
    channel: Channel, body: dict, db: AsyncSession, wrap_as_chat: bool = False
) -> JSONResponse:
    """/v1/images/edits（图生图/改图）。实现见 _route_image_upstream。"""
    return await _route_image_upstream(channel, body, db, wrap_as_chat=wrap_as_chat, edits=True)


async def _route_image_upstream(
    channel: Channel, body: dict, db: AsyncSession, *, wrap_as_chat: bool, edits: bool
) -> JSONResponse:
    """images/generations 与 images/edits 共用的转发编排。

    复用同一套 Tier fallback + 池内负载均衡 + key 状态机：按 (tier, key)
    尝试序列逐个发上游，命中可恢复错误就标状态并换下一个，成功/失败都写
    CallLog。图片生成/编辑都不支持流式，超时给得更长（120s）。两个端点
    仅差 URL 路径与载荷构造（edits 多一张参考图数组）。
    """
    virtual = channel.virtual_model
    affinity = routing_affinity(virtual, body)

    attempts = await _build_attempts(channel, db, affinity)
    if not attempts:
        log.warning("no_available_key", channel_id=channel.id, virtual_model=virtual)
        return _no_key_response()

    last_error = "无可用上游"
    allow_quota_limited, allow_account_limited = _cooldown_exemptions(attempts, virtual)
    for tier, key in attempts:
        if account_is_rate_limited(key.provider_id, key.account_label) and not allow_account_limited:
            continue
        if model_quota_is_limited(key.id, virtual) and not allow_quota_limited:
            continue
        native = await resolve_native(virtual, tier.provider_id, db)
        # 令牌桶事前控速：该 key+模型无令牌时跳过，换下一把 key
        if not acquire_rpm(key.id, native):
            continue
        base = base_url_for(tier.provider)
        if not base:
            last_error = f"供应商 {tier.provider.slug} 缺少 base_url"
            continue
        url = _join(base, "images/edits" if edits else "images/generations")
        try:
            raw = decrypt_value(key.key_value)
        except Exception:
            await mark_key(key, KeyStatus.invalid, db, message="密文解密失败")
            continue

        try:
            builder = _build_image_edits_payload if edits else _build_image_payload
            payload = builder(body, native, prefer_url=wrap_as_chat)
            # 商汤私有参数的网关默认值（watermark）：只补客户端没显式传的
            _apply_sensenova_image_defaults(payload, native, tier.provider.slug)
        except ValueError as e:
            last_error = str(e)
            continue
        t0 = time.time()
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0)) as client:
                resp = await _send_with_retry(client, url, headers=_headers(raw), json=payload)
        except Exception as e:
            last_error = f"{type(e).__name__}: {e}"
            continue
        latency_ms = int((time.time() - t0) * 1000)
        if resp.status_code == 200:
            data = resp.json()
            await _revive_if_exhausted(key, db)
            await write_call_log(
                channel_id=channel.id,
                tier_order=tier.order,
                provider_id=tier.provider_id,
                key_id=key.id,
                virtual_model=virtual,
                native_model=native,
                usage=_image_usage(data),
                latency_ms=latency_ms,
                status="success",
                error=None,
                stream=False,
            )
            if wrap_as_chat:
                return JSONResponse(status_code=200, content=_wrap_image_as_chat(data, virtual))
            return JSONResponse(status_code=200, content=data)
        retry, mark, msg = classify_error(resp.status_code, resp.text)
        _is_model_quota = is_model_pool_quota(resp.text) or "entitlement" in (resp.text or "").lower()
        if mark == KeyStatus.rate_limited:
            mark_account_rate_limited(key.provider_id, key.account_label)
            await mark_key_model_status(db, key_id=key.id, provider_id=tier.provider_id, model_name=native, status=mark, message=msg)
        elif mark == KeyStatus.exhausted and _is_model_quota:
            mark_model_quota_limited(key.id, virtual)
            await mark_key_model_status(db, key_id=key.id, provider_id=tier.provider_id, model_name=native, status=mark, message=msg)
        elif mark == KeyStatus.invalid and "no access to model" in (resp.text or "").lower():
            await mark_key_model_status(db, key_id=key.id, provider_id=tier.provider_id, model_name=native, status=mark, message=msg)
        else:
            await mark_key(key, mark, db, message=msg)
        await write_call_log(
            channel_id=channel.id,
            tier_order=tier.order,
            provider_id=tier.provider_id,
            key_id=key.id,
            virtual_model=virtual,
            native_model=native,
            usage=None,
            latency_ms=latency_ms,
            status="error",
            error=msg,
            stream=False,
        )
        last_error = msg
        if retry:
            continue
        return JSONResponse(
            status_code=resp.status_code,
            content={"error": {"message": msg, "type": "upstream_error"}},
        )

    log.warning(
        "all_upstreams_failed",
        channel_id=channel.id,
        virtual_model=virtual,
        error=last_error,
    )
    return JSONResponse(
        status_code=502,
        content={"error": {"message": f"所有上游均失败：{last_error}", "type": "all_upstreams_failed"}},
    )
