"""POST /v1/messages 端点级行为测试（httpx ASGITransport 直打 app）。

覆盖：双头鉴权（x-api-key / Bearer）、Anthropic 错误壳（400/401/404/429）、
非流式与流式经网关管线转发（假上游 + 真 SQLite 渠道/key，调度、
TPM 记账等中间层全部照常运行）、生图渠道合成事件流、count_tokens、
现有 OpenAI 端点回归。
"""
from __future__ import annotations

import json

import httpx
import pytest

from app.config import settings
from app.core.security import encrypt_value
from app.database import get_db
from app.main import app
from app.models import ApiKey, Channel, ChannelKey, ChannelTier, Provider
from app.models.enums import KeyStatus, KeyStrategy
from app.relay import balancer
from app.relay import gateway as gw

VIRTUAL = "deepseek-v4-flash"
GW_TOKEN = "test-gateway-token"


@pytest.fixture(autouse=True)
def _gateway_token(monkeypatch):
    monkeypatch.setattr(settings, "GATEWAY_TOKEN", GW_TOKEN)


@pytest.fixture(autouse=True)
def _override_db(db_session):
    async def _override():
        yield db_session
    app.dependency_overrides[get_db] = _override
    yield
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture(autouse=True)
def _no_call_log(monkeypatch):
    """跳过 CallLog 落库（计费日志不是本文件的测试对象）。

    模块级 MySQL 引擎的连接池会把 aiomysql 连接绑定到首个事件循环，
    pytest-asyncio 每测一个新循环，第二个复用旧连接的测试就会在
    proactor 上炸（'NoneType' object has no attribute 'send'）。
    """
    async def _noop(**kwargs):
        return None
    monkeypatch.setattr(gw, "write_call_log", _noop)


@pytest.fixture
async def client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _channel_with_one_key(db) -> tuple[Channel, Provider]:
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
    return ch, p


def _anthropic_body(**over):
    body = {
        "model": VIRTUAL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hi"}],
    }
    body.update(over)
    return body


def _openai_ok_json(text: str = "hello") -> dict:
    return {
        "id": "chatcmpl-1", "object": "chat.completion", "created": 1,
        "model": VIRTUAL,
        "choices": [{"index": 0,
                     "message": {"role": "assistant", "content": text},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }


def _fake_send_returning(response: httpx.Response):
    """替换 gw._send_with_retry：返回固定响应并记录发往上游的请求体。"""
    async def _fake(client, url, *, headers, json, stream=False):
        _fake.seen.append(json)  # type: ignore[attr-defined]
        return response
    _fake.seen = []  # type: ignore[attr-defined]
    return _fake


# ── 鉴权 ─────────────────────────────────────────────────────────────

async def test_auth_via_x_api_key(client, db_session, monkeypatch):
    await _channel_with_one_key(db_session)
    monkeypatch.setattr(
        gw, "_send_with_retry",
        _fake_send_returning(httpx.Response(200, json=_openai_ok_json())),
    )
    resp = await client.post(
        "/v1/messages", json=_anthropic_body(),
        headers={"x-api-key": GW_TOKEN},
    )
    assert resp.status_code == 200
    assert resp.json()["type"] == "message"


async def test_auth_via_bearer(client, db_session, monkeypatch):
    await _channel_with_one_key(db_session)
    monkeypatch.setattr(
        gw, "_send_with_retry",
        _fake_send_returning(httpx.Response(200, json=_openai_ok_json())),
    )
    resp = await client.post(
        "/v1/messages", json=_anthropic_body(),
        headers={"Authorization": f"Bearer {GW_TOKEN}"},
    )
    assert resp.status_code == 200


@pytest.mark.parametrize("headers", [
    {},                                     # 头缺失
    {"x-api-key": "wrong-token"},           # x-api-key 错误
    {"Authorization": "Bearer wrong"},     # Bearer 错误
])
async def test_auth_failure_is_anthropic_401(client, headers):
    resp = await client.post("/v1/messages", json=_anthropic_body(), headers=headers)
    assert resp.status_code == 401
    body = resp.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "authentication_error"
    assert body["error"]["message"]


# ── 请求校验与错误壳 ─────────────────────────────────────────────────

async def test_invalid_json_returns_anthropic_400(client):
    resp = await client.post(
        "/v1/messages", content=b"not-json",
        headers={"x-api-key": GW_TOKEN},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["type"] == "invalid_request_error"


async def test_missing_max_tokens_returns_400(client):
    resp = await client.post(
        "/v1/messages",
        json={"model": VIRTUAL, "messages": [{"role": "user", "content": "hi"}]},
        headers={"x-api-key": GW_TOKEN},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["type"] == "invalid_request_error"
    assert "max_tokens" in resp.json()["error"]["message"]


async def test_unknown_model_returns_404_not_found_error(client):
    resp = await client.post(
        "/v1/messages",
        json=_anthropic_body(model="no-such-model"),
        headers={"x-api-key": GW_TOKEN},
    )
    assert resp.status_code == 404
    body = resp.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "not_found_error"


async def test_upstream_all_failed_maps_to_overloaded_error(client, db_session, monkeypatch):
    await _channel_with_one_key(db_session)
    monkeypatch.setattr(
        gw, "_send_with_retry",
        _fake_send_returning(httpx.Response(500, json={"error": {"message": "boom"}})),
    )
    resp = await client.post("/v1/messages", json=_anthropic_body(),
                             headers={"x-api-key": GW_TOKEN})
    assert resp.status_code == 502  # 保留网关原状态码
    body = resp.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "overloaded_error"


async def test_rate_limited_429_keeps_retry_after(client, db_session, monkeypatch):
    """全池账号冷却且预算耗尽 → Anthropic 壳的 429，Retry-After 必须透传。"""
    _ch, p = await _channel_with_one_key(db_session)
    balancer.mark_account_rate_limited(p.id, None, cooldown=60)
    monkeypatch.setattr(gw, "_QUEUE_WAIT_BUDGET", 1.0)

    resp = await client.post("/v1/messages", json=_anthropic_body(),
                             headers={"x-api-key": GW_TOKEN})
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "60"
    body = resp.json()
    assert body["type"] == "error"
    assert body["error"]["type"] == "rate_limit_error"
    assert "上游账号均已限流" in body["error"]["message"]


# ── 非流式转发：翻译进/翻译出都过一遍真实管线 ───────────────────────

async def test_nonstream_translates_request_and_response(client, db_session, monkeypatch):
    await _channel_with_one_key(db_session)
    fake = _fake_send_returning(httpx.Response(200, json=_openai_ok_json("网关正常")))
    monkeypatch.setattr(gw, "_send_with_retry", fake)

    resp = await client.post("/v1/messages", json=_anthropic_body(
        system="You are helpful.",
        messages=[{"role": "user", "content": [{"type": "text", "text": "run it"}]}],
        temperature=0.5, stop_sequences=["END"],
        tools=[{"name": "bash", "description": "run",
                "input_schema": {"type": "object"}}],
    ), headers={"x-api-key": GW_TOKEN})

    assert resp.status_code == 200
    # 管线收到的是 OpenAI 格式（model 已被 _build_payload 换成原生名）
    sent = fake.seen[0]
    assert sent["messages"][0] == {"role": "system", "content": "You are helpful."}
    assert sent["messages"][1] == {"role": "user", "content": "run it"}
    assert sent["tools"][0]["function"]["name"] == "bash"
    assert sent["stop"] == ["END"]
    assert sent["max_tokens"] == 64
    assert sent["stream"] is False
    # 客户端拿到的是 Anthropic 格式
    body = resp.json()
    assert body["type"] == "message"
    assert body["role"] == "assistant"
    assert body["model"] == VIRTUAL
    assert body["content"] == [{"type": "text", "text": "网关正常"}]
    assert body["stop_reason"] == "end_turn"
    assert body["usage"] == {"input_tokens": 11, "output_tokens": 7}


async def test_nonstream_tool_call_roundtrip(client, db_session, monkeypatch):
    await _channel_with_one_key(db_session)
    monkeypatch.setattr(gw, "_send_with_retry", _fake_send_returning(httpx.Response(200, json={
        "id": "c2", "object": "chat.completion", "created": 1, "model": VIRTUAL,
        "choices": [{"index": 0, "message": {
            "role": "assistant", "content": "I'll run it.",
            "tool_calls": [{"id": "call_1", "type": "function",
                            "function": {"name": "bash",
                                         "arguments": '{"command": "ls"}'}}],
        }, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 6, "total_tokens": 15},
    })))
    resp = await client.post("/v1/messages", json=_anthropic_body(),
                             headers={"x-api-key": GW_TOKEN})
    assert resp.status_code == 200
    body = resp.json()
    assert [b["type"] for b in body["content"]] == ["text", "tool_use"]
    assert body["content"][1]["input"] == {"command": "ls"}
    assert body["stop_reason"] == "tool_use"


# ── 流式转发 ─────────────────────────────────────────────────────────

class _SSEStream(httpx.AsyncByteStream):
    """把整段 SSE 文本包成可 aiter_lines 的上游响应体。"""

    def __init__(self, payload: str):
        self._lines = [ln + "\n" for ln in payload.split("\n") if ln != ""]

    async def __aiter__(self):
        for line in self._lines:
            yield line.encode()


def _openai_chunk(delta: dict | None = None, finish=None, usage=None):
    obj: dict = {"id": "cs", "object": "chat.completion.chunk", "created": 1,
                 "model": VIRTUAL, "choices": []}
    if delta is not None or finish is not None:
        obj["choices"] = [{"index": 0, "delta": delta or {}, "finish_reason": finish}]
    if usage is not None:
        obj["usage"] = usage
    return f"data: {json.dumps(obj, ensure_ascii=False)}"


_UPSTREAM_TEXT_SSE = "\n\n".join([
    _openai_chunk(delta={"role": "assistant", "content": ""}),
    _openai_chunk(delta={"content": "Hel"}),
    _openai_chunk(delta={"content": "lo"}),
    _openai_chunk(delta={}, finish="stop"),
    _openai_chunk(usage={"prompt_tokens": 11, "completion_tokens": 5}),
    "data: [DONE]",
]) + "\n\n"


def _sse_upstream_response(payload: str) -> httpx.Response:
    return httpx.Response(200, stream=_SSEStream(payload))


def _parse_sse(raw: bytes) -> list[tuple[str, dict]]:
    events = []
    for block in raw.decode().split("\n\n"):
        if not block.strip():
            continue
        name, _, data_line = block.partition("\ndata: ")
        events.append((name[len("event: "):], json.loads(data_line)))
    return events


async def test_stream_endpoint_translates_sse(client, db_session, monkeypatch):
    await _channel_with_one_key(db_session)
    fake = _fake_send_returning(_sse_upstream_response(_UPSTREAM_TEXT_SSE))
    monkeypatch.setattr(gw, "_send_with_retry", fake)

    async with client.stream("POST", "/v1/messages",
                             json=_anthropic_body(stream=True),
                             headers={"x-api-key": GW_TOKEN}) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        raw = b""
        async for chunk in resp.aiter_bytes():
            raw += chunk

    # 事件序列与顺序：message_start → ping → 文本块 → 收尾三连
    events = _parse_sse(raw)
    assert [n for n, _ in events] == [
        "message_start", "ping",
        "content_block_start", "content_block_delta", "content_block_delta",
        "content_block_stop", "message_delta", "message_stop",
    ]
    text = "".join(d["delta"]["text"] for n, d in events
                   if n == "content_block_delta" and d["delta"]["type"] == "text_delta")
    assert text == "Hello"
    assert fake.seen[0]["stream"] is True  # 上游确实按流式请求
    assert fake.seen[0]["stream_options"] == {"include_usage": True}


async def test_stream_tool_use_fragmented_arguments(client, db_session, monkeypatch):
    await _channel_with_one_key(db_session)
    sse = "\n\n".join([
        _openai_chunk(delta={"role": "assistant", "content": None}),
        _openai_chunk(delta={"tool_calls": [{
            "index": 0, "id": "call_1", "type": "function",
            "function": {"name": "bash", "arguments": ""}}]}),
        _openai_chunk(delta={"tool_calls": [
            {"index": 0, "function": {"arguments": '{"comm'}}]}),
        _openai_chunk(delta={"tool_calls": [
            {"index": 0, "function": {"arguments": 'and": "ls -la"}'}}]}),
        _openai_chunk(delta={}, finish="tool_calls"),
        _openai_chunk(usage={"prompt_tokens": 8, "completion_tokens": 9}),
        "data: [DONE]",
    ]) + "\n\n"
    monkeypatch.setattr(gw, "_send_with_retry",
                        _fake_send_returning(_sse_upstream_response(sse)))

    async with client.stream("POST", "/v1/messages",
                             json=_anthropic_body(stream=True),
                             headers={"x-api-key": GW_TOKEN}) as resp:
        assert resp.status_code == 200
        raw = b""
        async for chunk in resp.aiter_bytes():
            raw += chunk

    events = _parse_sse(raw)
    names = [n for n, _ in events]
    assert names == [
        "message_start", "ping",
        "content_block_start", "content_block_delta", "content_block_delta",
        "content_block_stop", "message_delta", "message_stop",
    ]
    block = next(d for n, d in events if n == "content_block_start")["content_block"]
    assert block == {"type": "tool_use", "id": "call_1", "name": "bash", "input": {}}
    frags = "".join(d["delta"]["partial_json"] for n, d in events
                    if n == "content_block_delta" and d["delta"]["type"] == "input_json_delta")
    assert json.loads(frags) == {"command": "ls -la"}
    delta = next(d for n, d in events if n == "message_delta")
    assert delta["delta"]["stop_reason"] == "tool_use"
    assert delta["usage"]["output_tokens"] == 9


# ── 生图渠道：非流式给 markdown 图，流式合成事件流 ──────────────────

async def test_image_channel_wraps_markdown_and_synthetic_stream(
        client, db_session, monkeypatch):
    p = Provider(name="IMG", slug="imgprov", base_url="https://upstream.test")
    db_session.add(p)
    await db_session.commit()
    ch = Channel(
        name="image-model-pro", virtual_model="image-model-pro",
        strategy=KeyStrategy.round_robin, max_retries=3,
    )
    db_session.add(ch)
    await db_session.commit()
    tier = ChannelTier(channel_id=ch.id, order=0, provider_id=p.id)
    db_session.add(tier)
    await db_session.flush()
    ak = ApiKey(provider_id=p.id, name="k0", key_value=encrypt_value("sk-real"),
                key_mask="sk-…xxxx", status=KeyStatus.active, weight=1, tags=None)
    db_session.add(ak)
    await db_session.flush()
    db_session.add(ChannelKey(channel_tier_id=tier.id, key_id=ak.id, weight=1, priority=0))
    await db_session.commit()
    await db_session.refresh(ch)

    monkeypatch.setattr(gw, "_send_with_retry", _fake_send_returning(httpx.Response(200, json={
        "created": 1, "data": [{"url": "https://cdn.test/img.png"}],
    })))

    body = {"model": "image-model-pro", "max_tokens": 100,
            "messages": [{"role": "user", "content": "画一只猫"}]}

    resp = await client.post("/v1/messages", json=body, headers={"x-api-key": GW_TOKEN})
    assert resp.status_code == 200
    text_block = resp.json()["content"][0]
    assert text_block["type"] == "text"
    assert "https://cdn.test/img.png" in text_block["text"]

    # stream=true 生图上游不支持流式，客户端也要拿到合法事件流
    async with client.stream("POST", "/v1/messages", json={**body, "stream": True},
                             headers={"x-api-key": GW_TOKEN}) as sresp:
        assert sresp.status_code == 200
        assert sresp.headers["content-type"].startswith("text/event-stream")
        raw = b""
        async for chunk in sresp.aiter_bytes():
            raw += chunk
    events = _parse_sse(raw)
    assert [n for n, _ in events][-2:] == ["message_delta", "message_stop"]
    text = "".join(d["delta"].get("text", "") for n, d in events if n == "content_block_delta")
    assert "https://cdn.test/img.png" in text


# ── count_tokens ─────────────────────────────────────────────────────

async def test_count_tokens_returns_estimate(client):
    resp = await client.post(
        "/v1/messages/count_tokens",
        json={"model": VIRTUAL,
              "messages": [{"role": "user", "content": "hello world " * 50}]},
        headers={"x-api-key": GW_TOKEN},
    )
    assert resp.status_code == 200
    assert resp.json()["input_tokens"] > 50


async def test_count_tokens_requires_auth(client):
    resp = await client.post(
        "/v1/messages/count_tokens",
        json={"model": VIRTUAL, "messages": []},
    )
    assert resp.status_code == 401
    assert resp.json()["error"]["type"] == "authentication_error"


async def test_count_tokens_missing_model_400(client):
    resp = await client.post(
        "/v1/messages/count_tokens",
        json={"messages": []},
        headers={"x-api-key": GW_TOKEN},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["type"] == "invalid_request_error"


# ── 回归：现有 OpenAI 端点不受影响 ───────────────────────────────────

async def test_openai_endpoint_still_works_alongside(client, db_session, monkeypatch):
    """同一个 app 里 OpenAI /v1/chat/completions 照常（Bearer 鉴权口径不变）。"""
    await _channel_with_one_key(db_session)
    monkeypatch.setattr(gw, "_send_with_retry",
                        _fake_send_returning(httpx.Response(200, json=_openai_ok_json())))

    resp = await client.post(
        "/v1/chat/completions",
        json={"model": VIRTUAL, "messages": [{"role": "user", "content": "hi"}]},
        headers={"Authorization": f"Bearer {GW_TOKEN}"},
    )
    assert resp.status_code == 200
    assert resp.json()["choices"][0]["message"]["content"] == "hello"

    # OpenAI 端点不认 x-api-key（鉴权口径未被 Anthropic 端点改变）
    resp2 = await client.post(
        "/v1/chat/completions",
        json={"model": VIRTUAL, "messages": [{"role": "user", "content": "hi"}]},
        headers={"x-api-key": GW_TOKEN},
    )
    assert resp2.status_code == 401
    assert resp2.json()["detail"]  # FastAPI 默认错误格式，不是 Anthropic 壳
