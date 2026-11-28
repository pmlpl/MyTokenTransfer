"""密钥池调度与状态机：Tier fallback + 池内负载均衡 + 错误分类。

这一层只管"选哪个 key、命中错误后怎么标状态、沿 Tier 链怎么兜底"，
不碰 HTTP。gateway 调用它得到有序的 (tier, key) 尝试序列。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ApiKey, ChannelKey, ChannelTier, KeyModelStatus, KeyStatus, ModelMapping
from app.models.enums import KeyStrategy
from app.services.health_check import _DEFAULT_BASES, _join

log = structlog.get_logger("relay")

# 缓存亲和路由：取消息稳定前缀的字符预算。同会话随历史增长前缀不变 →
# 哈希稳定 → 固定同一上游 key，复用其前缀缓存；共享同一 system+开头消息的
# 会话得到相同哈希 → 聚到同一 key，最大化共享前缀缓存复用。
_AFFINITY_PREFIX_BUDGET = 4096

# 限流冷却时长（秒）：命中 429 时把 key 标 rate_limited 并冷却这段时间
_RATE_LIMIT_COOLDOWN = 60

# 账号级速率限制冷却：同一 provider 下同账号的密钥共享上游 TPM 池（多数厂商
# 按账号/组织限流），一个限流全限流。按 (provider_id, account_label) 标记——
# 多账号部署时只牵连同账号的 key，不误伤别的账号。
# account_label 为 None 的 key 视为同源（未标注账号时保守地共享冷却）。
_account_rate_limited_until: dict[tuple[int, str | None], datetime] = {}

# 连续限流退避阶梯（秒）：同一账号连续被 429 时逐级拉长冷却。
# 固定 60 秒的问题：持续限流场景下网关每分钟原样重试全池 key，
# 每次都撞 429 又重置计时器，客户端侧表现为"一直在重试"。
# 任意一次成功调用（reset_account_backoff）把阶梯清零。
#
# 阶梯必须贴近上游真实恢复时间。2026-11-05 实测（单 key，48k 冷请求，
# 每 10 秒发一次）：429 之后 20–32 秒即恢复，稳定呈
#   t+0/10 429 → t+21/32/42 200 200 200 → t+50/60/70 429 → t+82 200 ...
# 的周期。旧的 60→120→180→300 阶梯把 20 秒的可恢复限流锁成 5 分钟死时间，
# 正是 ZCode「重新连接中 5/10」的直接来源。
# 新阶梯 20→40→60：首档略短于实测恢复时间，撞一次 429 自动升档自纠。
#
# 封顶 60 秒（原为 90）的理由：TPM 限流按 60 秒滚动窗口恢复
# （token_bucket._TPM_WINDOW_SEC），窗口一旦滚过就必然有容量。冷却超过
# 窗口长度的那部分秒数不可能等到任何新容量，是纯死时间——90 秒比窗口多
# 出的 30 秒既救不回请求，又超出网关原地等待上限而被迫甩 429 让客户端重连。
_BACKOFF_STEPS = (20, 40, 60)
_account_backoff_level: dict[tuple[int, str | None], int] = {}


def mark_account_rate_limited(provider_id: int, account_label: str | None,
                              cooldown: int | None = None) -> None:
    """标记某账号处于速率限制冷却期，连续限流时按阶梯退避。

    阶梯只在**同一账号冷却已到期后再次被限流**时升一级。并发突发场景下
    8 个请求同一秒各自收到 429，若每个 429 都升级，阶梯会从 60 直接跳到
    900（实测发生过）——把可恢复的分钟级限流误判成 15 分钟。
    一个限流"事件"只计一级：仍在冷却中收到的 429 视为同一次事件。

    cooldown 显式传入时不走退避（健康探测等场景需要固定时长）。
    """
    acquired = (provider_id, account_label)
    if cooldown is None:
        # 仍在冷却期 → 同一波突发，不升级；只把到期时间刷新为当前档位
        still_cooling = account_is_rate_limited(provider_id, account_label)
        if not still_cooling:
            level = _account_backoff_level.get(acquired, 0)
            cooldown = _BACKOFF_STEPS[min(level, len(_BACKOFF_STEPS) - 1)]
            _account_backoff_level[acquired] = level + 1
        else:
            level = max(0, _account_backoff_level.get(acquired, 1) - 1)
            cooldown = _BACKOFF_STEPS[min(level, len(_BACKOFF_STEPS) - 1)]
    _account_rate_limited_until[acquired] = now_utc() + timedelta(seconds=cooldown)
    log.warning("account_rate_limited", provider_id=provider_id,
                account_label=account_label, cooldown_sec=cooldown,
                level=_account_backoff_level.get(acquired, 0))


def reset_account_backoff(provider_id: int, account_label: str | None) -> None:
    """账号调用成功：清零退避阶梯，下次限流重新从 60 秒起步。"""
    acquired = (provider_id, account_label)
    if _account_backoff_level.pop(acquired, 0):
        log.info("account_backoff_reset", provider_id=provider_id,
                 account_label=account_label)


def account_backoff_level(provider_id: int, account_label: str | None) -> int:
    """当前退避阶梯（0 = 未连续限流）。"""
    return _account_backoff_level.get((provider_id, account_label), 0)


def account_is_rate_limited(provider_id: int, account_label: str | None) -> bool:
    """检查该账号是否处于速率限制冷却期。"""
    until = _account_rate_limited_until.get((provider_id, account_label))
    return until is not None and until > now_utc()


def account_rate_limited_remaining(provider_id: int, account_label: str | None) -> float:
    """返回账号限流冷却剩余秒数（0 表示已过期或未限流）。"""
    until = _account_rate_limited_until.get((provider_id, account_label))
    if until is None:
        return 0.0
    return max(0.0, (until - now_utc()).total_seconds())


# 模型池级额度冷却：转售商按 key×模型 划分积分池，某模型的池子用尽（429
# "Allocated quota exceeded"）与密钥本身无关——同一把 key 上其他模型仍可用。
# 只对 (key, virtual_model) 组合短冷却，不把整把 key 标 exhausted，
# 否则 deepseek 的池子干涸会把 glm-5.2 还能用的 key 全部踢出调度。
_model_quota_limited_until: dict[tuple[int, str], datetime] = {}
_MODEL_QUOTA_COOLDOWN = 300


def mark_model_quota_limited(key_id: int, virtual_model: str,
                             cooldown: int = _MODEL_QUOTA_COOLDOWN) -> None:
    """冷却 (key, 模型) 组合：该 key 上该模型的积分池暂时用尽。"""
    _model_quota_limited_until[(key_id, virtual_model)] = now_utc() + timedelta(seconds=cooldown)
    log.warning("model_quota_limited", key_id=key_id, virtual_model=virtual_model,
                cooldown_sec=cooldown)


def model_quota_is_limited(key_id: int, virtual_model: str) -> bool:
    """检查该 key 上该模型是否处于模型池额度冷却期。"""
    until = _model_quota_limited_until.get((key_id, virtual_model))
    return until is not None and until > now_utc()


def model_quota_limited_remaining(key_id: int, virtual_model: str) -> float:
    """返回 (key, 模型) 模型池冷却剩余秒数（0 表示已过期或未限流）。"""
    until = _model_quota_limited_until.get((key_id, virtual_model))
    if until is None:
        return 0.0
    return max(0.0, (until - now_utc()).total_seconds())


def now_utc() -> datetime:
    """当前 UTC 时间（naive，与 DB 时间口径一致）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def base_url_for(provider) -> str:
    """供应商接口基址：显式 base_url 优先，否则按 slug 兜底。"""
    return provider.base_url or _DEFAULT_BASES.get(provider.slug, "")


async def resolve_native(virtual_model: str, provider_id: int, db: AsyncSession) -> str:
    """虚拟模型 → 该供应商的 native 模型名（无映射则原样透传）。

    纯配置查询，每次转发调 2-6 次，Redis 缓存命中后直接返回。
    空串哨兵表示"无映射，透传"，避免重复空查 DB。
    """
    from app.core.cache import cache_get, cache_set

    cache_key = f"mm:{virtual_model}:{provider_id}"
    cached = await cache_get(cache_key)
    if cached is not None:
        return cached if cached else virtual_model
    mm = await db.scalar(
        select(ModelMapping).where(
            ModelMapping.virtual_model == virtual_model, ModelMapping.provider_id == provider_id
        )
    )
    native = mm.native_model if mm else ""
    await cache_set(cache_key, native)
    return native if native else virtual_model


def _head_prefix(messages, budget: int = _AFFINITY_PREFIX_BUDGET) -> str:
    """提取对话稳定头部（system + 第一条 user），用于路由亲和哈希。

    只取头部而非整段历史：历史随轮次增长，整段哈希会逐轮变化，导致
    同一会话漂移到不同 key、缓存全部落空；头部在会话内固定，哈希跨轮次
    稳定。共享同一头部的会话聚到同一 key，最大化头部前缀缓存复用。
    """
    parts: list[str] = []
    size = 0
    seen_user = False
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role", "")
        content = m.get("content", "")
        if isinstance(content, list):  # 多模态 content 数组
            try:
                content = json.dumps(content, ensure_ascii=False, sort_keys=True)
            except (TypeError, ValueError):
                content = str(content)
        part = f"{role}:{content}"
        if role == "system":
            parts.append(part)
            size += len(part)
        elif not seen_user:  # 第一条非 system（通常是首条 user）
            parts.append(part)
            size += len(part)
            seen_user = True
        else:
            break  # 头部已取完，历史增长不再参与
        if size >= budget:
            break
    return "".join(parts)


def routing_affinity(virtual_model: str, body: dict, budget: int = _AFFINITY_PREFIX_BUDGET) -> int:
    """由虚拟模型 + 对话稳定头部计算确定性路由亲和哈希（跨请求稳定）。

    上游按 API key 隔离前缀缓存：同一会话固定到同一 key 才能复用其缓存。
    仅用于同池内确定性的 key 选择，不涉及敏感信息持久化。
    """
    messages = body.get("messages")
    if isinstance(messages, list):
        seed = f"{virtual_model}\x00{_head_prefix(messages, budget)}"
    else:
        # embeddings 等无 messages 的请求：退到 input 前部（精确重复→同 key）
        inp = body.get("input")
        if isinstance(inp, str):
            seed = f"{virtual_model}\x00{inp[:budget]}"
        elif isinstance(inp, list):
            seed = f"{virtual_model}\x00{json.dumps(inp, ensure_ascii=False, sort_keys=True)[:budget]}"
        else:
            seed = virtual_model
    return int.from_bytes(hashlib.sha256(seed.encode("utf-8")).digest()[:8], "big")


async def ordered_keys(
    tier: ChannelTier,
    strategy: KeyStrategy,
    db: AsyncSession,
    affinity: int = 0,
    model_name: str | None = None,
) -> list[ApiKey]:
    """层内按策略排序的可用密钥（跳过非 active / 限流冷却中 / 模型级不可用）。

    model_name 为当前渠道在该供应商上的原生模型名；传入后额外检查
    key_model_statuses，跳过该模型上 exhausted/invalid/冷却中的密钥。
    无记录视为默认 active。

    affinity=0 时行为与旧版一致（round_robin 即 id 升序、weighted 即随机洗牌），
    保证向后兼容；传入非 0 亲和哈希后，同会话确定性固定同一 key，
    降低因 key 抖动导致的上游前缀缓存未命中。
    """
    rows = await db.execute(select(ChannelKey).where(ChannelKey.channel_tier_id == tier.id))
    cks = list(rows.scalars())

    def _usable(ck: ChannelKey, ak: ApiKey) -> bool:
        if ak.status == KeyStatus.rate_limited:
            # 冷却已到期但巡检尚未复测回 active：直接当可用，最多省一个巡检周期的容量
            if ak.rate_limited_until and ak.rate_limited_until > now_utc():
                return False
        elif ak.status != KeyStatus.active:
            return False
        return True

    def _model_usable(kms) -> bool:
        if kms is None:
            return True
        if kms.status == KeyStatus.rate_limited:
            # 冷却已到期但巡检尚未复测回 active：当可用
            # 与密钥级 fast-path 同理，省一个巡检周期（10 分钟）的付费兜底
            if kms.rate_limited_until and kms.rate_limited_until > now_utc():
                return False
            return True
        return kms.status == KeyStatus.active

    # all_pairs：层内全部密钥（不因冷却而变动），只用来确定"亲和序号 → 哪把 key"。
    # pairs：其中当前真正可用的子集。
    all_pairs: list[tuple[ChannelKey, ApiKey]] = []
    for ck in cks:
        ak = await db.get(ApiKey, ck.key_id)
        if ak:
            all_pairs.append((ck, ak))

    usable_ids: set[int] = set()
    for ck, ak in all_pairs:
        if not _usable(ck, ak):
            continue
        if model_name:
            kms = await get_key_model_status(db, ak.id, model_name)
            if not _model_usable(kms):
                continue
        usable_ids.add(ak.id)

    # 关键：排序与亲和移位都必须在**完整列表**上做。
    # 若先过滤掉冷却中的 key 再 `affinity % len(pairs)`，任何一把 key 进冷却都会
    # 改变列表长度 → 同一会话被重定位到另一把 key → 上游前缀缓存（按 key 隔离）
    # 全部失效 → 原本只占几百 token 的请求变成整段 prompt 的冷请求 → 撞限流 →
    # 该 key 又进冷却 → 再次重定位。实测这是 ZCode「每两条就 429 一条」的死循环。
    pairs = list(all_pairs)
    if strategy == KeyStrategy.priority:
        pairs.sort(key=lambda x: (-x[0].priority, x[0].id))
    elif strategy == KeyStrategy.weighted:
        # 按 weight 重复后打散；用 affinity 播种 → 同会话确定性随机，亲和固定
        import random

        rng = random.Random(affinity)
        pool: list[tuple[ChannelKey, ApiKey]] = []
        for p in pairs:
            pool.extend([p] * max(1, p[0].weight))
        rng.shuffle(pool)
        seen: set[int] = set()
        ordered = []
        for p in pool:
            if p[1].id in seen:
                continue
            seen.add(p[1].id)
            ordered.append(p)
        # 补上未被随机选中的
        for p in pairs:
            if p[1].id not in seen:
                ordered.append(p)
                seen.add(p[1].id)
        pairs = ordered
    else:  # round_robin：id 升序后按亲和哈希循环移位，同一会话固定首位 key
        pairs.sort(key=lambda x: x[0].id)
        if affinity and len(pairs) > 1:
            idx = affinity % len(pairs)
            pairs = pairs[idx:] + pairs[:idx]

    # 最后再按可用性过滤，保留上面算好的相对顺序
    return [p[1] for p in pairs if p[1].id in usable_ids]


async def last_resort_keys(
    tier: ChannelTier,
    db: AsyncSession,
    limit: int,
) -> list[ApiKey]:
    """全池耗尽时的最后尝试候选：该层 exhausted 密钥按最久未测优先。

    转售商按 key 的额度窗口滚动恢复常在几分钟到几十分钟内，与其让请求
    直接 503，不如拿最久未测的 exhausted 密钥赌一把窗口已重置；
    失败代价只是一次快速 429，成功则直接续上生产流量。
    """
    rows = await db.execute(select(ChannelKey).where(ChannelKey.channel_tier_id == tier.id))
    keys: list[ApiKey] = []
    for ck in rows.scalars():
        ak = await db.get(ApiKey, ck.key_id)
        if ak and ak.status == KeyStatus.exhausted:
            keys.append(ak)
    keys.sort(key=lambda k: (k.last_tested_at or datetime.min, k.id))
    return keys[: max(1, limit)]


async def final_resort_keys(
    tier: ChannelTier,
    db: AsyncSession,
    limit: int,
) -> list[ApiKey]:
    """tier TPM 冷却期的最终兜底：层内全部密钥（仅排除 invalid）。

    高并发客户端（爬虫类）能把整池打到 429 → 整层 60 秒冷却，此时前面
    各级兜底都被 tier 冷却守卫跳过，请求直接 503。TPM 窗口按分钟滚动，
    冷却尾部的最后尝试常能成功，代价只是再吃一次快速 429。
    """
    rows = await db.execute(select(ChannelKey).where(ChannelKey.channel_tier_id == tier.id))
    keys: list[ApiKey] = []
    for ck in rows.scalars():
        ak = await db.get(ApiKey, ck.key_id)
        if ak and ak.status != KeyStatus.invalid:
            keys.append(ak)
    keys.sort(key=lambda k: (k.last_tested_at or datetime.min, k.id))
    return keys[: max(1, limit)]


async def mark_key(
    key: ApiKey,
    status: KeyStatus | None,
    db: AsyncSession,
    *,
    message: str | None = None,
) -> None:
    """按错误分类结果标记 key 状态；状态劣化时顺带写一条告警。"""
    if status is None:
        return
    before = key.status
    key.status = status
    if status == KeyStatus.rate_limited:
        key.rate_limited_until = now_utc() + timedelta(seconds=_RATE_LIMIT_COOLDOWN)
    log.warning(
        "key_status_changed",
        key_id=key.id,
        provider_id=key.provider_id,
        before=before.value if before else None,
        after=status.value,
        message=message,
    )
    # 状态劣化到 exhausted/invalid 时写一条告警（由调用方随同 commit）
    from app.services.alerts import emit_key_alert, resolve_key_alerts

    await emit_key_alert(
        db,
        key_id=key.id,
        provider_id=key.provider_id,
        key_name=key.name,
        before=before,
        after=status,
        message=message or "上游请求失败",
    )
    # key 从非 active 恢复为 active → 自动 resolve 其历史未解决告警
    if status == KeyStatus.active and before != KeyStatus.active:
        await resolve_key_alerts(db, key.id)
    await db.commit()


async def get_key_model_status(
    db: AsyncSession, key_id: int, model_name: str
) -> KeyModelStatus | None:
    """查询密钥在某个原生模型上的细粒度状态（无记录表示默认 active）。"""
    return await db.scalar(
        select(KeyModelStatus).where(
            KeyModelStatus.key_id == key_id, KeyModelStatus.model_name == model_name
        )
    )


async def mark_key_model_status(
    db: AsyncSession,
    *,
    key_id: int,
    provider_id: int,
    model_name: str,
    status: KeyStatus | None,
    message: str | None = None,
) -> None:
    """标记密钥在某个原生模型上的细粒度状态（upsert）。

    status=None 时不改变状态，仅更新 last_error/last_tested_at。
    无记录时自动插入（默认 active），有记录时更新。
    """
    kms = await get_key_model_status(db, key_id, model_name)
    now = now_utc()
    if kms is None:
        kms = KeyModelStatus(
            key_id=key_id,
            provider_id=provider_id,
            model_name=model_name,
            status=status or KeyStatus.active,
            last_error=message,
            last_tested_at=now,
        )
        if status == KeyStatus.rate_limited:
            kms.rate_limited_until = now + timedelta(seconds=_RATE_LIMIT_COOLDOWN)
        db.add(kms)
    else:
        if status is not None:
            kms.status = status
        if message is not None:
            kms.last_error = message
        kms.last_tested_at = now
        if status == KeyStatus.rate_limited:
            kms.rate_limited_until = now + timedelta(seconds=_RATE_LIMIT_COOLDOWN)
        elif status != KeyStatus.rate_limited:
            kms.rate_limited_until = None
    log.warning(
        "key_model_status_changed",
        key_id=key_id,
        provider_id=provider_id,
        model_name=model_name,
        status=(status.value if status else None),
        message=message,
    )
    await db.commit()
