"""网关内排队等槽位的回归测试（2026-11-28 改造）。

实测证据（不要重新排查）：上游池子是「短时抽干、约 20 秒量级自动恢复」
——下游同一分钟内一次 2.6s 拿到 429、紧接着一次完全成功。因此上游全限流
时，网关应在内部轮询等槽位，预算耗尽才 429，且 429 必带 Retry-After
（流式客户端无法透明重试，立即 429 对它等于必失败）。

验收口径：
- 排队生效：全冷却时不立即 429，等到了就发出去；
- Retry-After 必带：预算耗尽/排队已满的 429 都有整数秒的头；
- 流式不吐半截：stream=true 全冷却时返回的是 429 JSON，绝不是先开流再断。
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi.responses import JSONResponse, StreamingResponse

from app.core.security import encrypt_value
from app.models import ApiKey, Channel, ChannelKey, ChannelTier, Provider
from app.models.enums import KeyStatus, KeyStrategy
from app.relay import balancer
from app.relay import gateway as gw
from app.relay import token_bucket as tb

VIRTUAL = "deepseek-v4-flash"


def _tier(pid: int = 7):
    return SimpleNamespace(id=1, provider_id=pid)


def _key(i: int, pid: int = 7, acct: str | None = None):
    return SimpleNamespace(id=i, provider_id=pid, account_label=acct)


def _attempts(*keys):
    return [(_tier(k.provider_id), k) for k in keys]


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch):
    """轮询间隔压到 50ms，让「等待」路径的用例跑得快又不失真。"""
    monkeypatch.setattr(gw, "_QUEUE_POLL_INTERVAL", 0.05)


# ── 探测函数：rpm_wait / model_quota_limited_remaining ──────────────

def test_rpm_wait_zero_when_bucket_full():
    assert tb.rpm_wait(11, "m") == 0.0


def test_rpm_wait_computes_refill_time():
    b = tb._get_bucket(11, "m")
    b.tokens = 0.5  # 桶被之前的请求用掉大半
    expect = (1.0 - 0.5) / b.rate
    assert abs(tb.rpm_wait(11, "m") - expect) < 0.1


def test_rpm_wait_does_not_consume():
    """探测不能消耗探测对象：wait 两次读数必须一致。"""
    b = tb._get_bucket(11, "m")
    b.tokens = 0.5
    first = tb.rpm_wait(11, "m")
    second = tb.rpm_wait(11, "m")
    assert abs(first - second) < 0.05
    assert abs(b.tokens - 0.5) < 0.05


def test_model_quota_remaining_roundtrip():
    assert balancer.model_quota_limited_remaining(42, VIRTUAL) == 0.0
    balancer.mark_model_quota_limited(42, VIRTUAL, cooldown=120)
    assert 119 <= balancer.model_quota_limited_remaining(42, VIRTUAL) <= 120


# ── 槽位扫描：逐 key 的等待与原因 ───────────────────────────────────

def test_scan_all_clear_when_pool_fresh():
    waits, reasons = gw._scan_slot_waits(
        _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=False, prompt_est=10, output_est=10,
    )
    assert waits == [0.0]
    assert reasons == [""]


def test_scan_account_cooldown_blocks_and_attributes_reason():
    balancer.mark_account_rate_limited(7, None, cooldown=10)
    waits, reasons = gw._scan_slot_waits(
        _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=False, prompt_est=10, output_est=10,
    )
    assert 9 <= waits[0] <= 10
    assert reasons[0] == "account"


def test_scan_quota_blocks_unless_exempt():
    balancer.mark_model_quota_limited(11, VIRTUAL, cooldown=300)
    waits, _ = gw._scan_slot_waits(
        _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=False, prompt_est=10, output_est=10,
    )
    assert waits[0] >= 299  # 300s 冷却远超预算 → 立即 429 而不是干等

    waits2, _ = gw._scan_slot_waits(
        _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=True, prompt_est=10, output_est=10,
    )
    assert waits2[0] == 0.0  # 全池都冷却时豁免守卫生效，兜底赌窗口滚动


def test_scan_rpm_empty_bucket_blocks():
    tb._get_bucket(11, "native-x").tokens = 0.5
    waits, reasons = gw._scan_slot_waits(
        _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=False, prompt_est=10, output_est=10,
    )
    assert waits[0] > 1.0
    assert reasons[0] == "rpm"


def test_scan_tpm_full_window_blocks():
    st = tb._get_tpm_state(7, None, "native-x")
    st.budget = 1000
    st.window.append((time.monotonic(), 1000.0))  # 整窗打满
    waits, reasons = gw._scan_slot_waits(
        _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=False, prompt_est=10, output_est=10,
    )
    assert waits[0] > 30
    assert reasons[0] == "tpm"


def test_scan_takes_max_of_parallel_timers():
    """四个计时器并行流逝，key 可用时间由最长的那项决定。"""
    balancer.mark_account_rate_limited(7, None, cooldown=3)
    tb._get_bucket(11, "native-x").tokens = 0.0  # RPM 补充要 ~12s > 3s 冷却
    waits, reasons = gw._scan_slot_waits(
        _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=False, prompt_est=10, output_est=10,
    )
    assert waits[0] > 3
    assert reasons[0] == "rpm"


# ── 排队循环：等待 / 超时 / 队列满 ──────────────────────────────────

async def test_no_queue_when_slot_free():
    t0 = time.monotonic()
    resp = await gw._wait_for_slot(
        SimpleNamespace(id=1), _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=False, prompt_est=10, output_est=10,
        deadline=time.monotonic() + 5, stream=False,
    )
    assert resp is None
    assert time.monotonic() - t0 < 0.2
    assert gw._queue_waiters == 0


async def test_immediate_429_when_next_wake_beyond_budget():
    """最早可用点在预算之外 → 立即 429，不做无谓轮询。"""
    balancer.mark_account_rate_limited(7, None, cooldown=60)
    t0 = time.monotonic()
    resp = await gw._wait_for_slot(
        SimpleNamespace(id=1), _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=False, prompt_est=10, output_est=10,
        deadline=time.monotonic() + 5, stream=False,
    )
    assert time.monotonic() - t0 < 1.0
    assert isinstance(resp, JSONResponse)
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "60"
    body = resp.body
    assert b"rate_limited" in body and "上游账号均已限流".encode() in body
    assert gw._queue_waiters == 0


async def test_immediate_429_when_budget_cannot_afford_the_wait():
    """预算 5s、冷却 60s：同一形态，Retry-After 指向剩余冷却。"""
    balancer.mark_account_rate_limited(7, None, cooldown=60)
    resp = await gw._wait_for_slot(
        SimpleNamespace(id=1), _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=False, prompt_est=10, output_est=10,
        deadline=time.monotonic() + 5, stream=True,
    )
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "60"


async def test_wait_succeeds_after_short_cooldown():
    """首档短冷却（~0.3s）应等到并放行——排队生效的最小样本。"""
    balancer.mark_account_rate_limited(7, None, cooldown=0.3)
    t0 = time.monotonic()
    resp = await gw._wait_for_slot(
        SimpleNamespace(id=1), _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=False, prompt_est=10, output_est=10,
        deadline=time.monotonic() + 5, stream=False,
    )
    elapsed = time.monotonic() - t0
    assert resp is None
    assert elapsed >= 0.25, f"冷却还没等够就放行了（{elapsed:.3f}s）"
    assert elapsed < 2.0
    assert gw._queue_waiters == 0  # 排队计数必须随退出释放


async def test_wait_releases_waiter_counter_on_timeout():
    balancer.mark_account_rate_limited(7, None, cooldown=30)
    resp = await gw._wait_for_slot(
        SimpleNamespace(id=1), _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=False, prompt_est=10, output_est=10,
        deadline=time.monotonic() + 0.2, stream=False,
    )
    assert resp.status_code == 429
    assert gw._queue_waiters == 0


async def test_wait_times_out_when_slot_moves_away(monkeypatch):
    """等待中途槽位被并发请求抢走 → 按新的可用点 429 + Retry-After。"""
    scans = [
        ([0.1], ["account"]),   # 首扫：马上就好
        ([5.0], ["account"]),   # 醒来重扫：被抢了，还要 5s
    ]
    monkeypatch.setattr(
        gw, "_scan_slot_waits",
        lambda *a, **kw: scans.pop(0),
    )
    resp = await gw._wait_for_slot(
        SimpleNamespace(id=1), _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=False, prompt_est=10, output_est=10,
        deadline=time.monotonic() + 5, stream=False,
    )
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "5"
    assert gw._queue_waiters == 0


async def test_queue_full_rejects_immediately(monkeypatch):
    """排队容量上限：超限立即 429 + Retry-After，计数不被消耗。"""
    monkeypatch.setattr(gw, "_QUEUE_MAX_WAITERS", 2)
    gw._queue_waiters = 2
    balancer.mark_account_rate_limited(7, None, cooldown=10)
    resp = await gw._wait_for_slot(
        SimpleNamespace(id=1), _attempts(_key(11)), ["native-x"], VIRTUAL,
        allow_quota_limited=False, prompt_est=10, output_est=10,
        deadline=time.monotonic() + 5, stream=False,
    )
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "10"
    assert "排队已满".encode() in resp.body
    assert gw._queue_waiters == 2  # 拒绝路径不进队、不释放别人的名额


# ── 429 helper：Retry-After 必带 ────────────────────────────────────

def test_rate_limited_response_fallback_is_20():
    resp = gw._rate_limited_response("上游账号均已限流")
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "20"
    assert b"rate_limited" in resp.body


def test_rate_limited_response_ceils_fractional_wait():
    resp = gw._rate_limited_response("x", 0.4)
    assert resp.headers["Retry-After"] == "1"


def test_rate_limited_response_ignores_nonpositive_wait():
    assert gw._rate_limited_response("x", 0).headers["Retry-After"] == "20"
    assert gw._rate_limited_response("x", -3).headers["Retry-After"] == "20"


# ── 路由级：全冷却时 429 必带 Retry-After，流式绝不先开流 ───────────

async def _channel_with_one_key(db) -> tuple[Channel, Provider, ApiKey]:
    p = Provider(name="P", slug="testprov", base_url="https://upstream.test")
    db.add(p)
    await db.commit()
    ch = Channel(
        name="ch", virtual_model=VIRTUAL,
        strategy=KeyStrategy.round_robin, max_retries=3,
    )
    db.add(ch)
    await db.commit()
    tier = ChannelTier(channel_id=ch.id, order=0, provider_id=p.id)
    db.add(tier)
    await db.flush()
    ak = ApiKey(
        provider_id=p.id, name="k0", key_value=encrypt_value("sk-real"),
        key_mask="sk-…xxxx", status=KeyStatus.active, weight=1, tags=None,
    )
    db.add(ak)
    await db.flush()
    db.add(ChannelKey(channel_tier_id=tier.id, key_id=ak.id, weight=1, priority=0))
    await db.commit()
    await db.refresh(ch)
    return ch, p, ak


async def test_route_all_cooling_returns_429_with_retry_after(db_session, monkeypatch):
    """验收 2：全池冷却且预算耗尽 → 429 + 整数秒 Retry-After，快速返回。"""
    ch, p, _ak = await _channel_with_one_key(db_session)
    balancer.mark_account_rate_limited(p.id, None, cooldown=60)
    monkeypatch.setattr(gw, "_QUEUE_WAIT_BUDGET", 1.0)

    t0 = time.monotonic()
    resp = await gw.route_chat_completions(
        ch, {"model": VIRTUAL, "messages": [{"role": "user", "content": "hi"}]},
        db_session,
    )
    elapsed = time.monotonic() - t0
    assert isinstance(resp, JSONResponse)
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "60"
    assert b"rate_limited" in resp.body
    assert elapsed < 3.0, f"预算耗尽的 429 不该拖 {elapsed:.2f}s"


async def test_route_stream_all_cooling_never_opens_stream(db_session, monkeypatch):
    """验收 3：stream=true 全冷却 → 429 JSON，绝不「先 200 开流再断」。"""
    ch, p, _ak = await _channel_with_one_key(db_session)
    balancer.mark_account_rate_limited(p.id, None, cooldown=60)
    monkeypatch.setattr(gw, "_QUEUE_WAIT_BUDGET", 1.0)

    resp = await gw.route_chat_completions(
        ch,
        {"model": VIRTUAL, "stream": True,
         "messages": [{"role": "user", "content": "hi"}]},
        db_session,
    )
    assert isinstance(resp, JSONResponse)
    assert not isinstance(resp, StreamingResponse)
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "60"


async def test_route_waits_out_short_cooldown_then_forwards(db_session, monkeypatch):
    """验收 1：短冷却（~0.3s）不立即 429，排队等到后正常转发返回 200。"""
    ch, p, _ak = await _channel_with_one_key(db_session)
    balancer.mark_account_rate_limited(p.id, None, cooldown=0.3)
    monkeypatch.setattr(gw, "_QUEUE_WAIT_BUDGET", 10.0)

    async def fake_send(client, url, *, headers, json, stream=False):
        return httpx.Response(200, json={
            "id": "chatcmpl-test", "object": "chat.completion",
            "created": 1, "model": VIRTUAL,
            "choices": [{"index": 0,
                         "message": {"role": "assistant", "content": "ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
        })

    monkeypatch.setattr(gw, "_send_with_retry", fake_send)

    t0 = time.monotonic()
    resp = await gw.route_chat_completions(
        ch, {"model": VIRTUAL, "messages": [{"role": "user", "content": "hi"}]},
        db_session,
    )
    elapsed = time.monotonic() - t0
    assert resp.status_code == 200
    assert elapsed >= 0.25, f"排队没等冷却就发出了（{elapsed:.3f}s）"
    assert elapsed < 5.0
