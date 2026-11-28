"""生图请求体构造：chat 入口分发时的 prompt 提取与 response_format 默认值。"""
from __future__ import annotations

from app.relay.gateway import _build_image_payload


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
