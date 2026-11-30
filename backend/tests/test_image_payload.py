"""生图请求体构造：chat 入口分发时的 prompt 提取、图生图载荷与商汤默认值。"""
from __future__ import annotations

import pytest

from app.config import settings
from app.relay.gateway import (
    _apply_sensenova_image_defaults,
    _build_image_edits_payload,
    _build_image_payload,
    _image_usage,
    collect_image_parts,
)


def test_extract_prompt_from_messages():
    body = {
        "model": "sensenova-u1.6-lite",
        "messages": [{"role": "user", "content": "画一只戴宇航头盔的柴犬"}],
        "stream": True,
        "max_tokens": 100,
    }
    payload = _build_image_payload(body, "sensenova-u1.6-lite", prefer_url=True)
    assert payload["prompt"] == "画一只戴宇航头盔的柴犬"
    assert payload["model"] == "sensenova-u1.6-lite"
    # chat 专用字段被剔除，否则上游会回 400
    for key in ("messages", "stream", "max_tokens"):
        assert key not in payload
    assert payload["n"] == 1


def test_prefer_url_only_when_absent():
    # chat 入口分发：未指定 response_format → 默认 url，避免几 MB 的 base64 塞进聊天 JSON
    assert _build_image_payload({"prompt": "cat"}, "m", prefer_url=True)["response_format"] == "url"
    # 客户端显式指定则尊重原文
    explicit = _build_image_payload(
        {"prompt": "cat", "response_format": "b64_json"}, "m", prefer_url=True
    )
    assert explicit["response_format"] == "b64_json"
    # 直连 /v1/images/generations 不改写，交给上游默认
    assert "response_format" not in _build_image_payload({"prompt": "cat"}, "m")


def test_content_blocks_prompt():
    body = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "你是画师"},
            {"role": "user", "content": [{"type": "text", "text": "赛博朋克城市夜景"}]},
        ],
    }
    assert _build_image_payload(body, "m")["prompt"] == "赛博朋克城市夜景"


# ── 参考图提取（chat/Anthropic 入口 → 图生图） ────────────────────────

def test_collect_image_parts():
    messages = [
        {"role": "user", "content": [
            {"type": "text", "text": "把背景换成雪山"},
            {"type": "image_url", "image_url": {"url": "https://cdn.test/a.png"}},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
        ]},
        {"role": "user", "content": "纯文本消息不影响"},
    ]
    assert collect_image_parts(messages) == [
        "https://cdn.test/a.png",
        "data:image/png;base64,QUJD",
    ]
    # 空段 / 缺 url / 非分段 content / 非消息项一律忽略
    assert collect_image_parts([
        {"role": "user", "content": "str"},
        {"role": "user", "content": [{"type": "image_url"}]},
        {"role": "user", "content": [{"type": "image_url", "image_url": {}}]},
        "not-a-message",
    ]) == []


# ── 图生图载荷构造 ───────────────────────────────────────────────────

def test_build_image_edits_payload_direct():
    body = {
        "model": "sensenova-u1.6-lite",
        "prompt": "把背景换成雪山",
        "images": [{"image_url": "https://cdn.test/a.png"}],
        "stream": True,
    }
    payload = _build_image_edits_payload(body, "sensenova-u1.6-lite")
    assert payload["images"] == [{"image_url": "https://cdn.test/a.png"}]
    assert payload["prompt"] == "把背景换成雪山"
    # chat 专用字段剔除、n 默认 1，与 generations 同族
    for key in ("messages", "stream", "max_tokens"):
        assert key not in payload
    assert payload["n"] == 1


def test_build_image_edits_payload_from_messages():
    body = {
        "model": "sensenova-u1.6-lite",
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "https://cdn.test/a.png"}},
            {"type": "text", "text": "把背景换成雪山"},
        ]}],
        "max_tokens": 100,
    }
    payload = _build_image_edits_payload(body, "sensenova-u1.6-lite", prefer_url=True)
    assert payload["prompt"] == "把背景换成雪山"
    # 提取出的参考图归一成 images[]，第 1 张即主编辑图
    assert payload["images"] == [{"image_url": "https://cdn.test/a.png"}]
    assert payload["response_format"] == "url"
    for key in ("messages", "max_tokens"):
        assert key not in payload


def test_build_image_edits_payload_rejects_bad_images():
    with pytest.raises(ValueError):
        _build_image_edits_payload({"prompt": "改图"}, "m")  # 没有参考图
    with pytest.raises(ValueError):
        _build_image_edits_payload({"prompt": "改图", "images": []}, "m")
    with pytest.raises(ValueError):
        _build_image_edits_payload({"prompt": "改图", "images": [{"foo": 1}]}, "m")  # 形状不对
    with pytest.raises(ValueError):  # 超过商汤 U 系列的 5 张上限
        _build_image_edits_payload(
            {"prompt": "改图", "images": [{"image_url": f"https://x/{i}.png"} for i in range(6)]},
            "m",
        )
    # 消息里也只有文字、没有参考图 → 同样无法图生图
    with pytest.raises(ValueError):
        _build_image_edits_payload(
            {"messages": [{"role": "user", "content": "只有文字"}]}, "m", prefer_url=True
        )


# ── 商汤生图参数的网关默认值 ─────────────────────────────────────────

def test_sensenova_watermark_default_only_when_absent():
    payload = {"model": "sensenova-u1.6-lite", "prompt": "cat"}
    _apply_sensenova_image_defaults(payload, "sensenova-u1.6-lite", "sensenova")
    # 客户端没传 watermark → 网关补默认（无水印），第三方生图 App 没法传这个私有参数
    assert payload["watermark"] is False


def test_sensenova_watermark_respects_explicit_value():
    for explicit in (True, False):
        payload = {"watermark": explicit}
        _apply_sensenova_image_defaults(payload, "sensenova-u1.6-lite", "sensenova")
        assert payload["watermark"] is explicit


def test_sensenova_watermark_not_injected_for_other_providers():
    # watermark 是商汤私有参数，补给别家（如智谱 CogView）会吃 400
    payload = {"model": "cogview-4", "prompt": "cat"}
    _apply_sensenova_image_defaults(payload, "cogview-4", "zhipu")
    assert "watermark" not in payload


def test_sensenova_watermark_by_model_name():
    # 自建供应商（slug 随便起）但模型名是商汤 U 系列 → 也要补
    payload = {"prompt": "cat"}
    _apply_sensenova_image_defaults(payload, "sensenova-u1.6-lite", "myprov")
    assert payload["watermark"] is False


def test_sensenova_watermark_env_escape_hatch(monkeypatch):
    # 无水印公测期免费、官方声明将来转付费：届时把 env 调回 true 即可恢复官方默认
    monkeypatch.setattr(settings, "SENSENOVA_IMAGE_WATERMARK", True)
    payload = {"prompt": "cat"}
    _apply_sensenova_image_defaults(payload, "sensenova-u1.6-lite", "sensenova")
    assert payload["watermark"] is True


# ── 商汤图片 usage 折算成 OpenAI 口径（进 CallLog 记账） ─────────────

def test_image_usage():
    data = {"usage": {"input_tokens": 569, "output_tokens": 4096, "total_tokens": 4665}}
    assert _image_usage(data) == {"prompt_tokens": 569, "completion_tokens": 4096}
    assert _image_usage({"usage": {}}) is None
    assert _image_usage({}) is None  # 他家生图上游不回 usage → 维持不计费
