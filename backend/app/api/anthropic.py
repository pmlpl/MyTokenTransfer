"""Anthropic Messages API 兼容端点（边缘适配层）。

POST /v1/messages：Anthropic 请求 → 翻译成 OpenAI 格式 → 走**现有的**
chat completions 内部管线（渠道调度 / key 池 / RPM·TPM 令牌桶 / 排队 /
五级降级 / ModelMapping / 用量统计照常生效）→ OpenAI 响应 → 翻译回
Anthropic 格式。协议细节见 app/relay/anthropic_translate.py。

端点路径必须是 /v1/messages：anthropic SDK 在 base_url 后直接拼
/v1/messages，Claude Code 同理。

鉴权两种头都收：anthropic SDK 发 `x-api-key`，Claude Code 的
AUTH_TOKEN 模式发 `Authorization: Bearer`，均对 GATEWAY_TOKEN 校验。
"""
from __future__ import annotations

import hmac
import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.relay import _is_image_channel, _load_channel
from app.config import settings
from app.database import get_db
from app.relay.anthropic_translate import (
    AnthropicBadRequest,
    AnthropicStreamTranslator,
    anthropic_error,
    anthropic_error_from_gateway,
    estimate_input_tokens,
    sse_event,
    translate_request,
    translate_response,
)
from app.relay.gateway import route_chat_completions, route_image_request

router = APIRouter(prefix="/v1", tags=["relay-anthropic"])


def _auth_error(request: Request) -> JSONResponse | None:
    """网关统一密钥校验：x-api-key（anthropic SDK）或 Bearer（Claude Code）。

    返回 None = 通过；返回 JSONResponse = 401（Anthropic 错误壳，
    依赖抛 HTTPException 会变成 FastAI 默认格式，所以这里直接给响应）。
    """
    token = (request.headers.get("x-api-key") or "").strip()
    if not token:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth.split(" ", 1)[1].strip()
    if not token:
        return anthropic_error(401, "Missing gateway token", "authentication_error")
    # encode 成 bytes 再比对：compare_digest 对非 ASCII str 会 TypeError
    if not hmac.compare_digest(token.encode(), settings.GATEWAY_TOKEN.encode()):
        return anthropic_error(401, "Invalid gateway token", "authentication_error")
    return None


async def _parse_body(request: Request) -> tuple[dict | None, JSONResponse | None]:
    """读 JSON 请求体：失败给 Anthropic 400 错误壳。"""
    try:
        body = await request.json()
    except Exception:
        return None, anthropic_error(400, "请求体不是合法 JSON", "invalid_request_error")
    if not isinstance(body, dict):
        return None, anthropic_error(400, "请求体必须是 JSON 对象", "invalid_request_error")
    return body, None


@router.post("/messages")
async def create_message(request: Request, db: AsyncSession = Depends(get_db)):
    auth_err = _auth_error(request)
    if auth_err:
        return auth_err
    body, body_err = await _parse_body(request)
    if body_err:
        return body_err

    model = body.get("model")
    if not model or not isinstance(model, str):
        return anthropic_error(400, "缺少 model 字段", "invalid_request_error")

    try:
        openai_body = translate_request(body)
    except AnthropicBadRequest as e:
        return anthropic_error(400, str(e), "invalid_request_error")
    openai_body["model"] = model  # 虚拟模型名：管线内会按 ModelMapping 换原生名
    stream = bool(openai_body.get("stream"))

    channel = await _load_channel(model, db)
    if not channel:
        return anthropic_error(404, f"未找到 model '{model}' 对应的通道", "not_found_error")

    # 生图渠道走 chat 自动分发（与 /v1/chat/completions 同口径：消息带
    # image block → 图生图，纯文本 → 文生图），结果包装成 chat 格式后再
    # 翻译回 Anthropic
    if _is_image_channel(channel):
        resp = await route_image_request(channel, openai_body, db, wrap_as_chat=True)
    else:
        resp = await route_chat_completions(channel, openai_body, db)

    if isinstance(resp, StreamingResponse):
        # 流式：包住原始 SSE 行生成器，边收边翻成 Anthropic 事件流
        return StreamingResponse(
            AnthropicStreamTranslator(resp.body_iterator, model),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    if resp.status_code != 200:
        return anthropic_error_from_gateway(resp)

    data = json.loads(resp.body)
    if stream:
        # 客户端要流式但管线只回得出完整 JSON（生图渠道）：把整条消息
        # 合成合法事件流，别让 SSE 客户端收到裸 JSON 断在半路
        return StreamingResponse(
            _synthetic_stream(translate_response(data, model)),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )
    return JSONResponse(status_code=200, content=translate_response(data, model))


async def _synthetic_stream(message: dict):
    """把一条完整的 Anthropic message 拆成合法的事件序列（一次性吐出）。"""
    yield sse_event("message_start", {
        "type": "message_start",
        "message": {**message, "content": [], "stop_reason": None, "stop_sequence": None},
    })
    yield sse_event("ping", {"type": "ping"})
    for index, block in enumerate(message.get("content") or []):
        yield sse_event("content_block_start", {
            "type": "content_block_start", "index": index,
            "content_block": (
                {"type": "text", "text": ""}
                if block.get("type") == "text"
                else {"type": "tool_use", "id": block.get("id"),
                      "name": block.get("name"), "input": {}}
            ),
        })
        if block.get("type") == "text":
            yield sse_event("content_block_delta", {
                "type": "content_block_delta", "index": index,
                "delta": {"type": "text_delta", "text": block.get("text", "")},
            })
        else:
            yield sse_event("content_block_delta", {
                "type": "content_block_delta", "index": index,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": json.dumps(block.get("input") or {}, ensure_ascii=False),
                },
            })
        yield sse_event("content_block_stop", {
            "type": "content_block_stop", "index": index,
        })
    yield sse_event("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": message.get("stop_reason"), "stop_sequence": None},
        "usage": {"output_tokens": (message.get("usage") or {}).get("output_tokens", 0)},
    })
    yield sse_event("message_stop", {"type": "message_stop"})


@router.post("/messages/count_tokens")
async def count_tokens(request: Request):
    """Claude Code 会调的 token 计数：上游没有对应接口，给粗略估算值。

    估算不依赖渠道配置（同一个 prompt 对任何模型量级都差不多），
    未知模型也能答，让客户端的上下文管理不至于断在门口。
    """
    auth_err = _auth_error(request)
    if auth_err:
        return auth_err
    body, body_err = await _parse_body(request)
    if body_err:
        return body_err

    if not body.get("model") or not isinstance(body.get("model"), str):
        return anthropic_error(400, "缺少 model 字段", "invalid_request_error")
    if body.get("messages") is not None and not isinstance(body.get("messages"), list):
        return anthropic_error(400, "messages 必须是数组", "invalid_request_error")

    return JSONResponse(status_code=200, content={"input_tokens": estimate_input_tokens(body)})
