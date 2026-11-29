"""用真实 anthropic SDK 走 POST /v1/messages 的端到端测试（验收标准）。

SDK 未安装时整文件跳过（importorskip）。上游用假 _send_with_retry 顶住，
渠道/key 用真 SQLite——中间层（调度、TPM 记账、排队）全部真实运行。

验收口径（对应需求）：
- 非流式问答：SDK 拿到合法 message；
- 流式问答：SDK 拿到合法事件流；
- 完整 agent loop：带 bash 工具定义 → 模型 tool_use → 客户端回传
  tool_result → 模型最终回答（非流式与流式各一遍）。
"""
from __future__ import annotations

import json

import httpx
import httpx2
import pytest
from anthropic import AsyncAnthropic

from app.config import settings
from app.core.security import encrypt_value
from app.database import get_db
from app.main import app
from app.models import ApiKey, Channel, ChannelKey, ChannelTier, Provider
from app.models.enums import KeyStatus, KeyStrategy
from app.relay import gateway as gw

anthropic = pytest.importorskip("anthropic")

VIRTUAL = "deepseek-v4-flash"
GW_TOKEN = "test-gateway-token"

BASH_TOOL = {
    "name": "bash",
    "description": "Run a bash command",
    "input_schema": {
        "type": "object",
        "properties": {"command": {"type": "string"}},
        "required": ["command"],
    },
}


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
    """跳过 CallLog 落库（MySQL 连接池跨事件循环复用会炸，见端点测试注释）。"""
    async def _noop(**kwargs):
        return None
    monkeypatch.setattr(gw, "write_call_log", _noop)


@pytest.fixture(autouse=True)
async def _channel_with_one_key(db_session):
    p = Provider(name="P", slug="testprov", base_url="https://upstream.test")
    db_session.add(p)
    await db_session.commit()
    ch = Channel(
        name="ch", virtual_model=VIRTUAL,
        strategy=KeyStrategy.round_robin, max_retries=3,
    )
    db_session.add(ch)
    await db_session.commit()
    tier = ChannelTier(channel_id=ch.id, order=0, provider_id=p.id)
    db_session.add(tier)
    await db_session.flush()
    ak = ApiKey(
        provider_id=p.id, name="k0", key_value=encrypt_value("sk-real"),
        key_mask="sk-…xxxx", status=KeyStatus.active, weight=1, tags=None,
    )
    db_session.add(ak)
    await db_session.flush()
    db_session.add(ChannelKey(channel_tier_id=tier.id, key_id=ak.id, weight=1, priority=0))
    await db_session.commit()
    await db_session.refresh(ch)


@pytest.fixture
async def sdk_client():
    """真实 anthropic SDK，指向本地 app（ASGI 直连，不起端口）。

    anthropic 2.x 底层是 httpx2（httpx 的分叉），http_client 必须给
    httpx2.AsyncClient，否则 SDK 直接拒绝。
    """
    transport = httpx2.ASGITransport(app=app)
    http = httpx2.AsyncClient(transport=transport, base_url="http://test")
    client = AsyncAnthropic(
        api_key=GW_TOKEN,          # SDK 发 x-api-key 头
        base_url="http://test",    # 结尾不带 /v1，SDK 自己拼 /v1/messages
        http_client=http,
        max_retries=0,
    )
    yield client
    await client.close()


# ── 假上游：按请求顺序回放预录的 OpenAI 响应 ─────────────────────────

class _UpstreamScript:
    """按序回放：非流式给 JSON 响应，流式给 SSE 响应；记录收到的请求体。"""

    def __init__(self, monkeypatch, responses: list[httpx.Response]):
        self.responses = list(responses)
        self.seen: list[dict] = []

        async def fake(client, url, *, headers, json, stream=False):
            self.seen.append(json)
            return self.responses.pop(0)

        monkeypatch.setattr(gw, "_send_with_retry", fake)


def _openai_text_json(text: str, finish="stop") -> httpx.Response:
    return httpx.Response(200, json={
        "id": "chatcmpl-e2e", "object": "chat.completion", "created": 1,
        "model": VIRTUAL,
        "choices": [{"index": 0,
                     "message": {"role": "assistant", "content": text},
                     "finish_reason": finish}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
    })


def _openai_tool_json() -> httpx.Response:
    return httpx.Response(200, json={
        "id": "chatcmpl-tool", "object": "chat.completion", "created": 1,
        "model": VIRTUAL,
        "choices": [{"index": 0, "message": {
            "role": "assistant", "content": "Let me check.",
            "tool_calls": [{"id": "call_e2e", "type": "function",
                            "function": {"name": "bash",
                                         "arguments": '{"command": "echo hi"}'}}],
        }, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
    })


class _SSEStream(httpx.AsyncByteStream):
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


def _text_sse(text: str, finish="stop") -> httpx.Response:
    payload = "\n\n".join([
        _openai_chunk(delta={"role": "assistant", "content": text[:1]}),
        _openai_chunk(delta={"content": text[1:]}) if len(text) > 1 else _openai_chunk(delta={}),
        _openai_chunk(delta={}, finish=finish),
        _openai_chunk(usage={"prompt_tokens": 15, "completion_tokens": 4}),
        "data: [DONE]",
    ]) + "\n\n"
    return httpx.Response(200, stream=_SSEStream(payload))


def _tool_sse() -> httpx.Response:
    payload = "\n\n".join([
        _openai_chunk(delta={"role": "assistant", "content": "Let me check."}),
        _openai_chunk(delta={"tool_calls": [{
            "index": 0, "id": "call_sse", "type": "function",
            "function": {"name": "bash", "arguments": ""}}]}),
        _openai_chunk(delta={"tool_calls": [
            {"index": 0, "function": {"arguments": '{"comm'}}]}),
        _openai_chunk(delta={"tool_calls": [
            {"index": 0, "function": {"arguments": 'and": "echo hi"}'}}]}),
        _openai_chunk(delta={}, finish="tool_calls"),
        _openai_chunk(usage={"prompt_tokens": 15, "completion_tokens": 8}),
        "data: [DONE]",
    ]) + "\n\n"
    return httpx.Response(200, stream=_SSEStream(payload))


# ── 非流式问答 ───────────────────────────────────────────────────────

async def test_sdk_nonstream_chat(sdk_client, monkeypatch):
    _UpstreamScript(monkeypatch, [_openai_text_json("你好，我是网关。")])

    msg = await sdk_client.messages.create(
        model=VIRTUAL, max_tokens=64,
        messages=[{"role": "user", "content": "打个招呼"}],
    )
    # SDK 的 pydantic 模型能完整解析 = 外壳字段全对
    assert msg.type == "message"
    assert msg.role == "assistant"
    assert msg.model == VIRTUAL
    assert msg.content[0].type == "text"
    assert msg.content[0].text == "你好，我是网关。"
    assert msg.stop_reason == "end_turn"
    assert msg.usage.input_tokens == 12
    assert msg.usage.output_tokens == 6


async def test_sdk_auth_error_is_typed(sdk_client):
    """401 会被 SDK 解析成 AuthenticationError（Anthropic 错误壳生效）。"""
    from anthropic import AuthenticationError

    bad = AsyncAnthropic(api_key="wrong", base_url="http://test",
                         http_client=httpx2.AsyncClient(
                             transport=httpx2.ASGITransport(app=app),
                             base_url="http://test"),
                         max_retries=0)
    with pytest.raises(AuthenticationError) as ei:
        await bad.messages.create(
            model=VIRTUAL, max_tokens=8,
            messages=[{"role": "user", "content": "hi"}],
        )
    await bad.close()
    assert ei.value.status_code == 401


# ── 流式问答 ─────────────────────────────────────────────────────────

async def test_sdk_stream_chat(sdk_client, monkeypatch):
    _UpstreamScript(monkeypatch, [_text_sse("流式没问题")])

    collected = []
    async with sdk_client.messages.stream(
        model=VIRTUAL, max_tokens=64,
        messages=[{"role": "user", "content": "流式说句话"}],
    ) as stream:
        async for text in stream.text_stream:
            collected.append(text)
        final = await stream.get_final_message()

    assert "".join(collected) == "流式没问题"
    assert final.type == "message"
    assert final.stop_reason == "end_turn"
    assert final.usage.output_tokens == 4


async def test_sdk_stream_raw_event_order(sdk_client, monkeypatch):
    """验收：流式事件序列合法（顺序 + 类型由 SDK 原样给出）。"""
    _UpstreamScript(monkeypatch, [_text_sse("ok")])

    names: list[str] = []
    async with sdk_client.messages.stream(
        model=VIRTUAL, max_tokens=32,
        messages=[{"role": "user", "content": "hi"}],
    ) as stream:
        async for event in stream:
            names.append(event.type)
    assert names[0] == "message_start"
    # （SDK 在迭代器里过滤掉了 ping，客户端不需要感知它）
    assert names[1] == "content_block_start"
    assert names[-1] == "message_stop"
    assert names[-2] == "message_delta"
    # 中间是若干 content_block_start/delta/stop
    assert "content_block_delta" in names
    assert names.index("content_block_start") < names.index("content_block_delta")
    assert names.index("content_block_delta") < names.index("content_block_stop")


# ── 完整 agent loop：bash 工具 → tool_use → tool_result → 最终回答 ──

async def test_sdk_agent_loop_nonstream(sdk_client, monkeypatch):
    """验收核心：模型发起 tool_use、拿到 tool_result 后给出最终回答。"""
    script = _UpstreamScript(monkeypatch, [
        _openai_tool_json(),        # 第 1 轮：模型发起 bash 工具调用
        _openai_text_json("命令输出是 hi。"),  # 第 2 轮：看到工具结果后作答
    ])

    messages: list = [{"role": "user", "content": "运行 echo hi 并告诉我输出"}]
    resp = await sdk_client.messages.create(
        model=VIRTUAL, max_tokens=256, tools=[BASH_TOOL], messages=messages,
    )

    assert resp.stop_reason == "tool_use"
    tool_block = next(b for b in resp.content if b.type == "tool_use")
    assert tool_block.name == "bash"
    assert tool_block.input == {"command": "echo hi"}

    # 管线第 1 轮收到的确实是 OpenAI 格式的工具定义
    assert script.seen[0]["tools"][0]["function"]["name"] == "bash"
    assert script.seen[0]["messages"][-1]["content"] == "运行 echo hi 并告诉我输出"

    # agent loop 第 2 轮：回传 tool_result
    messages.append({"role": "assistant", "content": resp.content})
    messages.append({"role": "user", "content": [{
        "type": "tool_result",
        "tool_use_id": tool_block.id,
        "content": "hi",
    }]})
    final = await sdk_client.messages.create(
        model=VIRTUAL, max_tokens=256, tools=[BASH_TOOL], messages=messages,
    )

    assert final.stop_reason == "end_turn"
    assert final.content[0].type == "text"
    assert "hi" in final.content[0].text
    # 第 2 轮请求里，tool_use 被翻成了 tool_calls、tool_result 翻成了 tool 消息
    round2 = script.seen[1]["messages"]
    assert round2[-2]["role"] == "assistant"
    assert round2[-2]["tool_calls"][0]["id"] == tool_block.id
    assert json.loads(round2[-2]["tool_calls"][0]["function"]["arguments"]) == {"command": "echo hi"}
    assert round2[-1] == {"role": "tool", "tool_call_id": tool_block.id, "content": "hi"}


async def test_sdk_agent_loop_stream(sdk_client, monkeypatch):
    """流式版 agent loop：tool_use 参数分片到达，SDK 仍能拼出完整 input。"""
    _UpstreamScript(monkeypatch, [_tool_sse(), _text_sse("命令输出是 hi。")])

    messages: list = [{"role": "user", "content": "运行 echo hi 并告诉我输出"}]
    async with sdk_client.messages.stream(
        model=VIRTUAL, max_tokens=256, tools=[BASH_TOOL], messages=messages,
    ) as stream:
        resp = await stream.get_final_message()

    assert resp.stop_reason == "tool_use"
    tool_block = next(b for b in resp.content if b.type == "tool_use")
    assert tool_block.name == "bash"
    assert tool_block.input == {"command": "echo hi"}  # 分片 arguments 拼接完整

    messages.append({"role": "assistant", "content": resp.content})
    messages.append({"role": "user", "content": [{
        "type": "tool_result", "tool_use_id": tool_block.id, "content": "hi",
    }]})
    async with sdk_client.messages.stream(
        model=VIRTUAL, max_tokens=256, tools=[BASH_TOOL], messages=messages,
    ) as stream:
        text_parts = [t async for t in stream.text_stream]
        final = await stream.get_final_message()

    assert "hi" in "".join(text_parts)
    assert final.stop_reason == "end_turn"


async def test_sdk_count_tokens(sdk_client, monkeypatch):
    """Claude Code 会调的 count_tokens：SDK 原生方法可用（粗略估算值）。"""
    resp = await sdk_client.messages.count_tokens(
        model=VIRTUAL,
        messages=[{"role": "user", "content": "hello world " * 20}],
        tools=[BASH_TOOL],
    )
    assert resp.input_tokens > 20
