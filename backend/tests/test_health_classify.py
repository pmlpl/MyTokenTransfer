"""健康探测 _classify 接线层单测：ProbeResult → (状态, 错误, 冷却到期)。

这是曾经出 bug 的地方——健康探测把额度用尽(429 quota)误判成瞬时限流。
现在 _classify 复用 relay.errors.classify_error，确保与转发路径一致。
"""
from __future__ import annotations

from app.models.enums import KeyStatus
from app.services.health_check import ProbeResult, _classify, _is_image_model_name


def _probe(ok, status, body="") -> ProbeResult:
    return ProbeResult(
        ok=ok,
        http_status=status,
        balance=None,
        error=f"HTTP {status}: {body}" if status else "net error",
        body=body,
    )


def test_ok_marks_active_no_cooldown():
    status, err, rlu = _classify(_probe(True, 200), KeyStatus.rate_limited)
    assert status == KeyStatus.active
    assert err is None and rlu is None


def test_429_with_quota_marks_exhausted_no_cooldown():
    # 额度用尽：不设冷却（5 小时窗口里冷却无意义），靠巡检恢复
    status, _err, rlu = _classify(
        _probe(False, 429, '{"error":{"message":"token plan entitlement exhausted"}}'),
        KeyStatus.active,
    )
    assert status == KeyStatus.exhausted
    assert rlu is None  # 关键：不是 rate_limited，无冷却


def test_plain_429_marks_rate_limited_with_cooldown():
    status, _err, rlu = _classify(_probe(False, 429, "Too Many Requests"), KeyStatus.active)
    assert status == KeyStatus.rate_limited
    assert rlu is not None  # 瞬时限流：设短冷却


def test_5xx_keeps_current_status():
    # 瞬时上游错误：不劣化 key 状态
    status, _err, rlu = _classify(_probe(False, 503, "upstream unavailable"), KeyStatus.active)
    assert status == KeyStatus.active
    assert rlu is None


def test_network_error_keeps_current_and_preserves_message():
    status, err, rlu = _classify(
        ProbeResult(False, None, None, "ConnectError: timed out"), KeyStatus.exhausted
    )
    assert status == KeyStatus.exhausted  # 保留原状态
    assert err == "ConnectError: timed out"
    assert rlu is None


# ---- 生图模型探测跳过 ----
# 生图模型（如 agnes-image-2.5-flash）不走 chat/completions 端点，用对话探测
# 会吃 400 invalid_request。_probe 识别后应退到列模型接口或跳过，不标失败。
def test_image_model_name_detection():
    assert _is_image_model_name("agnes-image-2.5-flash")
    assert _is_image_model_name("dall-e-3")
    assert _is_image_model_name("flux-pro")
    assert _is_image_model_name("sora-2")
    # 商汤日日新 U 系列：模型名不含 image/img，靠 sensenova-u 特征词命中
    assert _is_image_model_name("sensenova-u1.6-lite")
    assert _is_image_model_name("sensenova-u1.5-lite")
    # 其他自研家族
    assert _is_image_model_name("doubao-seedream-4-0")
    assert _is_image_model_name("cogview-4")
    assert _is_image_model_name("nano-banana-pro")
    assert not _is_image_model_name("gpt-4o")
    assert not _is_image_model_name("deepseek-v4-flash")
    assert not _is_image_model_name("claude-sonnet-4")
    # 文本模型不能被误伤
    assert not _is_image_model_name("sensenova-6.8-flash")
    assert not _is_image_model_name("glm-5.3")
    assert not _is_image_model_name("")
    assert not _is_image_model_name(None)
