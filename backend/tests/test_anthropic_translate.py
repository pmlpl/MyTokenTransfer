"""Anthropic ↔ OpenAI 协议翻译层的单元测试（app/relay/anthropic_translate.py）。

口径见需求：https://docs.anthropic.com/en/api/messages
- 请求：system 两种形态、消息 blocks、tool_use/tool_result、image、tools、
  tool_choice、stop_sequences；Anthropic 专有字段必须丢弃。
- 响应：text/tool_use 块、finish_reason 映射、usage、错误壳。
- 流式：录制的 OpenAI chunk 序列（含 tool_call arguments 分片）→ 完整
  Anthropic 事件序列与顺序。
"""
from __future__ import annotations

import json

import pytest

from app.relay.anthropic_translate import (
    AnthropicBadRequest,
    AnthropicStreamTranslator,
    anthropic_error,
    anthropic_error_from_gateway,
    error_type_for_status,
    estimate_input_tokens,
    map_stop_reason,
    translate_request,
    translate_response,
)

# ── 请求翻译 ─────────────────────────────────────────────────────────

def test_system_string_becomes_one_system_message():
    out = translate_request({
        "model": "m", "max_tokens": 100, "system": "Be helpful.",
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert out["messages"][0] == {"role": "system", "content": "Be helpful."}
    assert out["messages"][1] == {"role": "user", "content": "hi"}


def test_system_blocks_texts_joined():
    out = translate_request({
        "model": "m", "max_tokens": 100,
        "system": [
            {"type": "text", "text": "You are helpful.", "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": "Be concise."},
        ],
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert out["messages"][0] == {"role": "system", "content": "You are helpful.\nBe concise."}


def test_plain_string_content_passthrough():
    out = translate_request({
        "model": "m", "max_tokens": 1,
        "messages": [{"role": "user", "content": "hello"}],
    })
    assert out["messages"] == [{"role": "user", "content": "hello"}]


def test_text_blocks_become_string_content():
    out = translate_request({
        "model": "m", "max_tokens": 1,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "hello "},
            {"type": "text", "text": "world"},
        ]}],
    })
    assert out["messages"] == [{"role": "user", "content": "hello world"}]


def test_assistant_tool_use_becomes_tool_calls():
    out = translate_request({
        "model": "m", "max_tokens": 1,
        "messages": [
            {"role": "user", "content": "run ls"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "I'll run it."},
                {"type": "tool_use", "id": "toolu_1", "name": "bash",
                 "input": {"command": "ls"}},
            ]},
        ],
    })
    assistant = out["messages"][1]
    assert assistant["role"] == "assistant"
    assert assistant["content"] == "I'll run it."
    assert assistant["tool_calls"] == [{
        "id": "toolu_1",
        "type": "function",
        "function": {"name": "bash", "arguments": json.dumps({"command": "ls"})},
    }]


def test_user_tool_result_becomes_tool_message_before_text():
    out = translate_request({
        "model": "m", "max_tokens": 1,
        "messages": [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "toolu_1", "name": "bash", "input": {}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1",
                 "content": [{"type": "text", "text": "file_a\n"}, {"type": "text", "text": "file_b"}]},
                {"type": "text", "text": "continue"},
            ]},
        ],
    })
    assert out["messages"][1] == {"role": "tool", "tool_call_id": "toolu_1",
                                 "content": "file_a\nfile_b"}
    assert out["messages"][2] == {"role": "user", "content": "continue"}


def test_multiple_tool_results_each_own_message():
    out = translate_request({
        "model": "m", "max_tokens": 1,
        "messages": [
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "r1"},
                {"type": "tool_result", "tool_use_id": "t2", "content": "r2"},
            ]},
        ],
    })
    assert out["messages"] == [
        {"role": "tool", "tool_call_id": "t1", "content": "r1"},
        {"role": "tool", "tool_call_id": "t2", "content": "r2"},
    ]


def test_image_block_base64_becomes_data_url():
    out = translate_request({
        "model": "m", "max_tokens": 1,
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                         "data": "QUJD"}},
            {"type": "text", "text": "what is it"},
        ]}],
    })
    assert out["messages"] == [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
        {"type": "text", "text": "what is it"},
    ]}]


def test_tools_definition_translation():
    out = translate_request({
        "model": "m", "max_tokens": 1,
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{
            "name": "bash",
            "description": "Run a command",
            "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}},
        }],
    })
    assert out["tools"] == [{
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Run a command",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
        },
    }]


@pytest.mark.parametrize("anthropic_choice,openai_choice", [
    ({"type": "auto"}, "auto"),
    ({"type": "any"}, "required"),
    ({"type": "none"}, "none"),
    ({"type": "tool", "name": "bash"}, {"type": "function", "function": {"name": "bash"}}),
])
def test_tool_choice_translation(anthropic_choice, openai_choice):
    out = translate_request({
        "model": "m", "max_tokens": 1,
        "messages": [{"role": "user", "content": "hi"}],
        "tools": [{"name": "bash", "input_schema": {"type": "object"}}],
        "tool_choice": anthropic_choice,
    })
    assert out["tool_choice"] == openai_choice


def test_sampling_params_and_stop_sequences():
    out = translate_request({
        "model": "m", "max_tokens": 99,
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.7, "top_p": 0.9, "stop_sequences": ["END", "\n\n"],
        "top_k": 40, "metadata": {"user_id": "u1"}, "stream": True,
    })
    assert out["max_tokens"] == 99
    assert out["temperature"] == 0.7
    assert out["top_p"] == 0.9
    assert out["stop"] == ["END", "\n\n"]
    assert out["stream"] is True
    # Anthropic 专有字段不得透传给上游
    assert "top_k" not in out and "metadata" not in out


@pytest.mark.parametrize("body_patch", [
    {"messages": []},                        # messages 缺失/空
    {"messages": [{"role": "user", "content": "hi"}]},                  # max_tokens 缺失
    {"messages": [{"role": "user", "content": "hi"}], "max_tokens": None},
    {"messages": [{"role": "user", "content": "hi"}], "max_tokens": -1},
    {"messages": [{"role": "user", "content": "hi"}], "max_tokens": "100"},
])
def test_invalid_request_raises_400_material(body_patch):
    with pytest.raises(AnthropicBadRequest):
        translate_request({"model": "m", **body_patch})


def test_max_tokens_zero_allowed():
    """官方现行协议允许 max_tokens=0（预热 prompt cache 用），负数才拒。"""
    out = translate_request({
        "model": "m", "max_tokens": 0,
        "messages": [{"role": "user", "content": "hi"}],
    })
    assert out["max_tokens"] == 0


# ── 响应翻译 ─────────────────────────────────────────────────────────

def _openai_completion(content="hello!", tool_calls=None, finish="stop", usage=None):
    message: dict = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "native-x",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": usage or {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }


def test_translate_response_pure_text():
    out = translate_response(_openai_completion(), "virtual-m")
    assert out["id"] == "chatcmpl-1"
    assert out["type"] == "message"
    assert out["role"] == "assistant"
    assert out["model"] == "virtual-m"          # 回填客户端请求的虚拟模型名
    assert out["content"] == [{"type": "text", "text": "hello!"}]
    assert out["stop_reason"] == "end_turn"
    assert out["stop_sequence"] is None
    assert out["usage"] == {"input_tokens": 11, "output_tokens": 7}


def test_translate_response_text_and_tool_calls_coexist_text_first():
    out = translate_response(_openai_completion(
        content="I'll run it.",
        tool_calls=[{
            "id": "call_9", "type": "function",
            "function": {"name": "bash", "arguments": '{"command": "ls"}'},
        }],
        finish="tool_calls",
    ), "virtual-m")
    assert [b["type"] for b in out["content"]] == ["text", "tool_use"]
    assert out["content"][1] == {
        "type": "tool_use", "id": "call_9", "name": "bash", "input": {"command": "ls"},
    }
    assert out["stop_reason"] == "tool_use"


def test_translate_response_bad_tool_arguments_fall_to_empty_input():
    out = translate_response(_openai_completion(
        content=None,
        tool_calls=[{"id": "c", "type": "function",
                     "function": {"name": "bash", "arguments": "not-json{"}}],
        finish="tool_calls",
    ), "m")
    assert out["content"][0]["input"] == {}


def test_translate_response_empty_content_when_only_tool_calls():
    out = translate_response(_openai_completion(
        content=None,
        tool_calls=[{"id": "c", "type": "function",
                     "function": {"name": "bash", "arguments": "{}"}}],
        finish="tool_calls",
    ), "m")
    assert [b["type"] for b in out["content"]] == ["tool_use"]
    assert out["stop_reason"] == "tool_use"


@pytest.mark.parametrize("finish_reason,stop_reason", [
    ("stop", "end_turn"),
    ("length", "max_tokens"),
    ("tool_calls", "tool_use"),
    ("content_filter", "refusal"),
    (None, "end_turn"),
    ("weird_future_value", "end_turn"),
])
def test_stop_reason_mapping(finish_reason, stop_reason):
    assert map_stop_reason(finish_reason) == stop_reason
    data = _openai_completion(finish=finish_reason)
    assert translate_response(data, "m")["stop_reason"] == stop_reason


def test_translate_response_content_parts_array():
    """上游把 content 吐成 parts 数组（多模态壳）时取 text parts。"""
    data = _openai_completion()
    data["choices"][0]["message"]["content"] = [{"type": "text", "text": "part1"},
                                                {"type": "text", "text": "part2"}]
    out = translate_response(data, "m")
    assert out["content"] == [{"type": "text", "text": "part1"},
                              {"type": "text", "text": "part2"}]


def test_translate_response_empty_choices():
    out = translate_response({"id": "x", "choices": [], "usage": {}}, "m")
    assert out["content"] == []
    assert out["stop_reason"] == "end_turn"


# ── 错误翻译 ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("status_code,error_type", [
    (400, "invalid_request_error"),
    (401, "authentication_error"),
    (402, "billing_error"),
    (403, "permission_error"),
    (404, "not_found_error"),
    (409, "conflict_error"),
    (413, "request_too_large"),
    (429, "rate_limit_error"),
    (500, "api_error"),
    (502, "overloaded_error"),
    (503, "overloaded_error"),
    (504, "timeout_error"),
    (529, "overloaded_error"),
    (418, "invalid_request_error"),   # 未列出的 4xx
    (599, "api_error"),              # 未列出的 5xx
])
def test_error_type_mapping(status_code, error_type):
    assert error_type_for_status(status_code) == error_type
    resp = anthropic_error(status_code, "boom")
    assert resp.status_code == status_code
    body = json.loads(resp.body)
    assert body == {"type": "error", "error": {"type": error_type, "message": "boom"}}


def test_gateway_error_translated_with_retry_after_kept():
    from fastapi.responses import JSONResponse
    gateway_resp = JSONResponse(
        status_code=429,
        headers={"Retry-After": "17"},
        content={"error": {"message": "上游账号均已限流，请 17 秒后重试",
                           "type": "rate_limited"}},
    )
    out = anthropic_error_from_gateway(gateway_resp)
    assert out.status_code == 429
    assert out.headers["Retry-After"] == "17"
    body = json.loads(out.body)
    assert body["type"] == "error"
    assert body["error"]["type"] == "rate_limit_error"
    assert body["error"]["message"] == "上游账号均已限流，请 17 秒后重试"


def test_gateway_error_body_without_error_key():
    from fastapi.responses import JSONResponse
    out = anthropic_error_from_gateway(JSONResponse(status_code=503, content={"detail": "x"}))
    assert out.status_code == 503
    body = json.loads(out.body)
    assert body["error"]["type"] == "overloaded_error"
    assert "503" in body["error"]["message"]


# ── 流式翻译 ──────────────────────────────────────────────────────────

def _chunk(delta: dict | None = None, finish=None, usage=None):
    obj: dict = {"id": "chatcmpl-s", "object": "chat.completion.chunk",
                 "created": 1, "model": "native-x", "choices": []}
    if delta is not None or finish is not None:
        obj["choices"] = [{"index": 0, "delta": delta or {}, "finish_reason": finish}]
    if usage is not None:
        obj["usage"] = usage
    return f"data: {json.dumps(obj, ensure_ascii=False)}"


async def _upstream(*lines: str):
    for line in lines:
        yield line


async def _collect(translator: AnthropicStreamTranslator) -> list[tuple[str, dict]]:
    """跑完翻译器，把每个事件解析成 (event_name, data)。"""
    events = [e async for e in translator]
    parsed = []
    for raw in events:
        head, _, data_line = raw.partition("\n")
        parsed.append((head[len("event: "):], json.loads(data_line[len("data: "):])))
    return parsed


async def test_stream_text_only_full_sequence():
    usage = {"prompt_tokens": 21, "completion_tokens": 5}
    events = await _collect(AnthropicStreamTranslator(_upstream(
        _chunk(delta={"role": "assistant", "content": ""}),
        _chunk(delta={"content": "Hel"}),
        _chunk(delta={"content": "lo"}),
        _chunk(delta={}, finish="stop"),
        _chunk(usage=usage),
        "data: [DONE]",
    ), "virtual-m"))

    names = [n for n, _ in events]
    assert names == [
        "message_start", "ping",
        "content_block_start", "content_block_delta", "content_block_delta",
        "content_block_stop", "message_delta", "message_stop",
    ]
    start, _ping = events[0], events[1]
    assert start[1]["message"]["model"] == "virtual-m"
    assert start[1]["message"]["usage"]["input_tokens"] == 0  # usage 末尾才来
    assert start[1]["message"]["content"] == []
    block_start = events[2][1]
    assert block_start["index"] == 0
    assert block_start["content_block"] == {"type": "text", "text": ""}
    assert events[3][1]["delta"] == {"type": "text_delta", "text": "Hel"}
    assert events[4][1]["delta"] == {"type": "text_delta", "text": "lo"}
    assert events[5][1] == {"type": "content_block_stop", "index": 0}
    delta = events[6][1]
    assert delta["delta"] == {"stop_reason": "end_turn", "stop_sequence": None}
    assert delta["usage"] == {"output_tokens": 5}
    assert events[7][1] == {"type": "message_stop"}


async def test_stream_usage_in_first_chunk_gives_input_tokens():
    usage = {"prompt_tokens": 33, "completion_tokens": 2}
    events = await _collect(AnthropicStreamTranslator(_upstream(
        _chunk(delta={"role": "assistant", "content": "hi"}, usage=usage),
        _chunk(delta={}, finish="stop"),
        "data: [DONE]",
    ), "m"))
    assert events[0][1]["message"]["usage"]["input_tokens"] == 33


async def test_stream_tool_call_arguments_fragmented():
    """工具调用参数分片到达 → input_json_delta 增量拼接可还原完整 JSON。"""
    events = await _collect(AnthropicStreamTranslator(_upstream(
        _chunk(delta={"role": "assistant", "content": None}),
        _chunk(delta={"tool_calls": [{
            "index": 0, "id": "call_1", "type": "function",
            "function": {"name": "bash", "arguments": ""},
        }]}),
        _chunk(delta={"tool_calls": [{"index": 0, "function": {"arguments": '{"comm'}}]}),
        _chunk(delta={"tool_calls": [{"index": 0,
                                      "function": {"arguments": 'and": "ls -la"}'}}]}),
        _chunk(delta={}, finish="tool_calls"),
        _chunk(usage={"prompt_tokens": 10, "completion_tokens": 9}),
        "data: [DONE]",
    ), "m"))

    names = [n for n, _ in events]
    assert names == [
        "message_start", "ping",
        "content_block_start",   # tool_use 块
        "content_block_delta", "content_block_delta",   # 两段 arguments 增量
        "content_block_stop",
        "message_delta", "message_stop",
    ]
    block_start = events[2][1]
    assert block_start["index"] == 0
    assert block_start["content_block"] == {
        "type": "tool_use", "id": "call_1", "name": "bash", "input": {},
    }
    frags = [e[1]["delta"]["partial_json"] for e in events[3:5]]
    assert json.loads("".join(frags)) == {"command": "ls -la"}
    assert events[6][1]["delta"]["stop_reason"] == "tool_use"
    assert events[6][1]["usage"]["output_tokens"] == 9


async def test_stream_text_then_tool_two_blocks_incremental_index():
    events = await _collect(AnthropicStreamTranslator(_upstream(
        _chunk(delta={"content": "I'll run"}),
        _chunk(delta={"tool_calls": [{
            "index": 0, "id": "call_1", "type": "function",
            "function": {"name": "bash", "arguments": '{"command": "ls"}'},
        }]}),
        _chunk(delta={}, finish="tool_calls"),
        _chunk(usage={"prompt_tokens": 5, "completion_tokens": 8}),
        "data: [DONE]",
    ), "m"))

    starts = [d for n, d in events if n == "content_block_start"]
    assert starts[0]["index"] == 0 and starts[0]["content_block"]["type"] == "text"
    assert starts[1]["index"] == 1 and starts[1]["content_block"]["type"] == "tool_use"
    stops = [(d["index"]) for n, d in events if n == "content_block_stop"]
    assert stops == [0, 1]
    # 首片段带完整 arguments：开块后立即跟一条 input_json_delta
    tool_deltas = [d for n, d in events
                   if n == "content_block_delta" and d["delta"]["type"] == "input_json_delta"]
    assert len(tool_deltas) == 1
    assert json.loads(tool_deltas[0]["delta"]["partial_json"]) == {"command": "ls"}


async def test_stream_two_tools_side_by_side():
    events = await _collect(AnthropicStreamTranslator(_upstream(
        _chunk(delta={"tool_calls": [
            {"index": 0, "id": "c1", "type": "function",
             "function": {"name": "bash", "arguments": '{"command": "ls"}'}},
            {"index": 1, "id": "c2", "type": "function",
             "function": {"name": "cat", "arguments": '{"path": "x"}'}},
        ]}),
        _chunk(delta={}, finish="tool_calls"),
        _chunk(usage={"prompt_tokens": 1, "completion_tokens": 4}),
        "data: [DONE]",
    ), "m"))
    starts = [d for n, d in events if n == "content_block_start"]
    assert [s["index"] for s in starts] == [0, 1]
    assert starts[0]["content_block"]["name"] == "bash"
    assert starts[1]["content_block"]["name"] == "cat"


async def test_stream_empty_upstream_still_valid_sequence():
    events = await _collect(AnthropicStreamTranslator(_upstream(
        "data: [DONE]",
    ), "m"))
    names = [n for n, _ in events]
    assert names == ["message_start", "ping", "message_delta", "message_stop"]
    assert events[2][1]["usage"] == {"output_tokens": 0}


async def test_stream_without_done_marker_closes_cleanly():
    """上游没发 [DONE] 就断流：收尾序列照常补发，不吐半截流。"""
    events = await _collect(AnthropicStreamTranslator(_upstream(
        _chunk(delta={"content": "hi"}),
        _chunk(delta={}, finish="stop"),
    ), "m"))
    assert [n for n, _ in events][-2:] == ["message_delta", "message_stop"]


async def test_stream_error_event_ends_without_closing_sequence():
    events = await _collect(AnthropicStreamTranslator(_upstream(
        _chunk(delta={"content": "partial"}),
        f'data: {json.dumps({"error": {"message": "upstream broke", "type": "stream_error"}})}',
        _chunk(delta={"content": "never"}),
    ), "m"))
    names = [n for n, _ in events]
    assert names[-1] == "error"
    assert "message_stop" not in names and "message_delta" not in names
    err = events[-1][1]
    assert err["type"] == "error"
    assert err["error"]["message"] == "upstream broke"


async def test_stream_multiline_and_bytes_input():
    """上游一次吐多行/字节块也能拆开解析（不依赖逐行产出的上游）。"""
    raw = (_chunk(delta={"content": "a"}) + "\n\n" + _chunk(delta={}, finish="stop")
           + "\n\ndata: [DONE]\n\n").encode()
    events = await _collect(AnthropicStreamTranslator(_upstream(raw), "m"))
    assert [n for n, _ in events] == [
        "message_start", "ping", "content_block_start", "content_block_delta",
        "content_block_stop", "message_delta", "message_stop",
    ]


async def test_stream_finish_reason_length_maps_to_max_tokens():
    events = await _collect(AnthropicStreamTranslator(_upstream(
        _chunk(delta={"content": "x"}),
        _chunk(delta={}, finish="length"),
        "data: [DONE]",
    ), "m"))
    delta = next(d for n, d in events if n == "message_delta")
    assert delta["delta"]["stop_reason"] == "max_tokens"


# ── count_tokens 估算 ────────────────────────────────────────────────

def test_estimate_input_tokens_positive_and_monotonic():
    small = estimate_input_tokens({
        "model": "m", "messages": [{"role": "user", "content": "hi"}],
    })
    big = estimate_input_tokens({
        "model": "m", "system": "You are a helpful assistant with long instructions.",
        "messages": [{"role": "user", "content": "a much longer user message " * 20}],
        "tools": [{"name": "bash", "description": "Run commands",
                   "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}],
    })
    assert small >= 1
    assert big > small * 3
