"""Anthropic Messages API ↔ OpenAI Chat Completions 协议翻译层。

只做纯翻译，不做任何调度：Anthropic 请求 → OpenAI 请求体（交给现有
chat completions 管线），OpenAI 响应/SSE 流 → Anthropic 响应/事件流。
上游始终是 OpenAI 兼容格式，本模块对网关内部结构零依赖。

协议参考：https://docs.anthropic.com/en/api/messages
"""
from __future__ import annotations

import json
import uuid

from fastapi.responses import JSONResponse


class AnthropicBadRequest(ValueError):
    """请求体不符合 Anthropic Messages 规范（端点层据此返回 400）。"""


# ── 请求翻译：Anthropic → OpenAI ─────────────────────────────────────

def _translate_system(system) -> str:
    """system 支持字符串或 blocks 数组，blocks 取文本拼接。"""
    if system is None:
        return ""
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        texts = [
            str(b.get("text", ""))
            for b in system
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        return "\n".join(t for t in texts if t)
    raise AnthropicBadRequest("system 必须是字符串或 blocks 数组")


def _translate_image(block: dict) -> dict | None:
    """image block → OpenAI image_url part（base64 转 data URL，url 原样）。"""
    source = block.get("source") or {}
    if not isinstance(source, dict):
        return None
    if source.get("type") == "base64":
        media = source.get("media_type") or "image/png"
        data = source.get("data") or ""
        return {
            "type": "image_url",
            "image_url": {"url": f"data:{media};base64,{data}"},
        }
    if source.get("type") == "url":
        return {"type": "image_url", "image_url": {"url": source.get("url") or ""}}
    return None


def _tool_result_text(content) -> str:
    """tool_result 的 content：字符串原样，数组取文本原样拼接。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [
            str(b.get("text", ""))
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        return "".join(t for t in texts if t)
    return ""


def _translate_assistant_blocks(index: int, blocks: list) -> dict:
    """assistant 消息：text → content，tool_use → tool_calls。

    thinking block（扩展思考回放）没有 OpenAI 对应物，跳过——上游
    看不到思考内容，只看正文与工具调用。
    """
    texts: list[str] = []
    tool_calls: list[dict] = []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        btype = b.get("type")
        if btype == "text":
            t = str(b.get("text", ""))
            if t:
                texts.append(t)
        elif btype == "tool_use":
            tool_calls.append({
                "id": b.get("id") or f"call_{uuid.uuid4().hex[:16]}",
                "type": "function",
                "function": {
                    "name": b.get("name") or "",
                    "arguments": json.dumps(
                        b.get("input") if isinstance(b.get("input"), dict) else {},
                        ensure_ascii=False,
                    ),
                },
            })
    text = "".join(texts)
    msg: dict = {"role": "assistant", "content": text if text or not tool_calls else None}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return msg


def _translate_user_blocks(index: int, blocks: list) -> list[dict]:
    """user 消息：tool_result → 独立 tool 消息（先发），text/image → user 消息。

    Anthropic 把多个 tool_result 放在同一条 user 消息里，OpenAI 要求每条
    tool 消息紧跟 assistant 的 tool_calls 之后，所以先全部展开再放正文。
    纯文本时退化为字符串 content；含图片时保持 parts 数组（相邻 text 合并）。
    """
    tool_msgs: list[dict] = []
    parts: list[dict] = []
    text_buf: list[str] = []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        btype = b.get("type")
        if btype == "text":
            t = str(b.get("text", ""))
            if t:
                text_buf.append(t)
        elif btype == "image":
            part = _translate_image(b)
            if part:
                if text_buf:
                    parts.append({"type": "text", "text": "".join(text_buf)})
                    text_buf = []
                parts.append(part)
        elif btype == "tool_result":
            tool_msgs.append({
                "role": "tool",
                "tool_call_id": b.get("tool_use_id") or "",
                "content": _tool_result_text(b.get("content")),
            })
    if text_buf:
        parts.append({"type": "text", "text": "".join(text_buf)})
    out = list(tool_msgs)
    if parts:
        if len(parts) == 1 and parts[0]["type"] == "text":
            out.append({"role": "user", "content": parts[0]["text"]})
        else:
            out.append({"role": "user", "content": parts})
    return out


def _translate_messages(messages: list) -> list[dict]:
    out: list[dict] = []
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict):
            raise AnthropicBadRequest(f"messages[{i}] 必须是对象")
        role = msg.get("role")
        if role not in ("user", "assistant"):
            raise AnthropicBadRequest(f"messages[{i}].role 必须是 user/assistant")
        content = msg.get("content")
        if isinstance(content, str):
            out.append({"role": role, "content": content})
        elif isinstance(content, list):
            if role == "assistant":
                out.append(_translate_assistant_blocks(i, content))
            else:
                out.extend(_translate_user_blocks(i, content))
        else:
            raise AnthropicBadRequest(
                f"messages[{i}].content 必须是字符串或 blocks 数组"
            )
    return out


def _translate_tools(tools) -> list[dict]:
    """[{name, description, input_schema}] → OpenAI function 工具定义。"""
    out: list[dict] = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        name = t.get("name")
        if not name:
            continue
        fn: dict = {
            "name": name,
            "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
        }
        if t.get("description") is not None:
            fn["description"] = t["description"]
        out.append({"type": "function", "function": fn})
    return out


def _translate_tool_choice(tool_choice):
    """{type: auto|any|none|tool, name} → OpenAI tool_choice。"""
    if tool_choice is None or isinstance(tool_choice, str):
        return tool_choice  # None 不带；字符串视为已是 OpenAI 形态
    if isinstance(tool_choice, dict):
        ttype = tool_choice.get("type")
        if ttype == "auto":
            return "auto"
        if ttype == "any":
            return "required"
        if ttype == "none":
            return "none"
        if ttype == "tool":
            return {"type": "function", "function": {"name": tool_choice.get("name") or ""}}
    raise AnthropicBadRequest("tool_choice 不合法")


def translate_request(body: dict) -> dict:
    """Anthropic Messages 请求体 → OpenAI chat completions 请求体（不含 model，
    由端点层填虚拟模型名）。结构不合法抛 AnthropicBadRequest。

    Anthropic 专有字段（cache_control/metadata/top_k 等）在此被丢弃，
    不透传给上游。
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise AnthropicBadRequest("messages: 必填且为非空数组")
    max_tokens = body.get("max_tokens")
    # 官方现行协议允许 max_tokens=0（预热 prompt cache 用），负数/非整数才拒
    if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens < 0:
        raise AnthropicBadRequest("max_tokens: 必填且为非负整数")

    translated = _translate_messages(messages)
    payload: dict = {"messages": translated, "max_tokens": max_tokens}

    system = _translate_system(body.get("system"))
    if system:
        payload["messages"] = [{"role": "system", "content": system}] + translated

    if body.get("temperature") is not None:
        payload["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        payload["top_p"] = body["top_p"]
    if body.get("stop_sequences"):
        payload["stop"] = body["stop_sequences"]
    if body.get("stream"):
        payload["stream"] = True
    tools = _translate_tools(body.get("tools"))
    if tools:
        payload["tools"] = tools
    tool_choice = _translate_tool_choice(body.get("tool_choice"))
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice
    return payload


# ── 响应翻译：OpenAI → Anthropic（非流式） ───────────────────────────

_STOP_REASON_MAP = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "refusal",
}


def map_stop_reason(finish_reason) -> str:
    """OpenAI finish_reason → Anthropic stop_reason，未知一律 end_turn。"""
    return _STOP_REASON_MAP.get(finish_reason or "stop", "end_turn")


def _parse_tool_arguments(arguments) -> dict:
    """tool_call.arguments（JSON 字符串）→ input 对象。坏 JSON 落 {}，
    不让翻译层因上游格式瑕疵 500。"""
    try:
        parsed = json.loads(arguments) if arguments else {}
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def translate_response(data: dict, model: str) -> dict:
    """OpenAI chat completion 响应 → Anthropic message 响应。

    text 块在前、tool_use 在后（并存时的固定顺序）；model 回填客户端
    请求的虚拟模型名（上游返回的是原生模型名）。
    """
    choices = data.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") or {}

    content_blocks: list[dict] = []
    raw_content = message.get("content")
    if isinstance(raw_content, str) and raw_content:
        content_blocks.append({"type": "text", "text": raw_content})
    elif isinstance(raw_content, list):
        for part in raw_content:
            if isinstance(part, dict) and part.get("type") == "text":
                content_blocks.append({"type": "text", "text": str(part.get("text", ""))})

    for tc in message.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        content_blocks.append({
            "type": "tool_use",
            "id": tc.get("id") or f"toolu_{uuid.uuid4().hex[:16]}",
            "name": fn.get("name") or "",
            "input": _parse_tool_arguments(fn.get("arguments")),
        })

    usage = data.get("usage") or {}
    return {
        "id": data.get("id") or f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content_blocks,
        "stop_reason": map_stop_reason(choice.get("finish_reason")),
        "stop_sequence": None,
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
        },
    }


# ── 错误翻译 ─────────────────────────────────────────────────────────

# 网关/HTTP 状态码 → Anthropic error type。未列出的 4xx 归 invalid_request_error、
# 5xx 归 api_error（保留原状态码，不虚构新状态）。
_ERROR_TYPE_BY_STATUS = {
    400: "invalid_request_error",
    401: "authentication_error",
    402: "billing_error",
    403: "permission_error",
    404: "not_found_error",
    405: "invalid_request_error",
    409: "conflict_error",
    413: "request_too_large",
    422: "invalid_request_error",
    429: "rate_limit_error",
    500: "api_error",
    502: "overloaded_error",
    503: "overloaded_error",
    504: "timeout_error",
    529: "overloaded_error",
}


def error_type_for_status(status_code: int) -> str:
    if status_code in _ERROR_TYPE_BY_STATUS:
        return _ERROR_TYPE_BY_STATUS[status_code]
    if 400 <= status_code < 500:
        return "invalid_request_error"
    return "api_error"


def anthropic_error(
    status_code: int, message: str, error_type: str | None = None,
    headers: dict | None = None,
) -> JSONResponse:
    """统一错误壳 {"type":"error","error":{"type","message"}}。"""
    return JSONResponse(
        status_code=status_code,
        headers=headers or None,
        content={
            "type": "error",
            "error": {"type": error_type or error_type_for_status(status_code), "message": message},
        },
    )


def anthropic_error_from_gateway(resp: JSONResponse) -> JSONResponse:
    """把网关内部错误响应（{error:{message,type}}）翻成 Anthropic 错误壳。

    Retry-After（429 排队响应必带）原样透传，客户端 SDK 靠它定退避节奏。
    """
    message = ""
    try:
        data = json.loads(resp.body)
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                message = str(err.get("message") or "")
    except Exception:
        pass
    if not message:
        message = f"上游错误（HTTP {resp.status_code}）"
    headers = None
    if resp.headers.get("Retry-After"):
        headers = {"Retry-After": resp.headers["Retry-After"]}
    return anthropic_error(resp.status_code, message, headers=headers)


# ── 流式翻译：OpenAI SSE → Anthropic 事件流 ──────────────────────────

def sse_event(name: str, data: dict) -> str:
    """Anthropic SSE 事件：`event: <name>\\ndata: <json>\\n\\n`。"""
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class AnthropicStreamTranslator:
    """边收边翻的异步生成器：上游 OpenAI SSE 行 → Anthropic 事件流。

    用法：StreamingResponse(AnthropicStreamTranslator(upstream_lines, model))。
    状态机（块 index 从 0 递增，按首次出现顺序分配）：
    - 首个 data chunk → message_start（usage 给 input_tokens，若首 chunk 带）
      + ping
    - delta.content 首个片段 → content_block_start(text)；后续 → text_delta
    - delta.tool_calls[i] 首片段（带 id/name）→ content_block_start(tool_use)；
      arguments 增量 → input_json_delta(partial_json)
    - finish_reason → 记下 stop_reason（映射）
    - [DONE] / 上游结束 → 依次 content_block_stop(每个已开块) → message_delta
      （stop_reason + output_tokens）→ message_stop
    - 上游吐 {"error":...} → Anthropic error 事件后终止（官方语义：随即可断流）
    """

    def __init__(self, upstream, model: str):
        self._upstream = upstream  # 异步迭代器，产出 SSE 行（str/bytes）
        self._model = model
        self._started = False
        self._next_index = 0
        self._text_block: int | None = None
        self._tool_blocks: dict[int, int] = {}  # OpenAI tool_calls[].index → 块 index
        self._open_blocks: list[int] = []
        self._usage: dict | None = None
        self._stop_reason = "end_turn"
        self._errored = False

    def _handle_chunk(self, obj: dict) -> list[str]:
        """处理一个 OpenAI chunk，返回要发的事件（可能为空）。"""
        events: list[str] = []
        if not self._started:
            # 部分供应商（DeepSeek）每个 chunk 都带 usage，首 chunk 就能给出
            # input_tokens；拿不到的（usage 在末尾才来）先给 0
            if obj.get("usage"):
                self._usage = obj["usage"]
            events.extend(self._message_start_events())
        if obj.get("usage"):
            self._usage = obj["usage"]

        if isinstance(obj.get("error"), (dict, str)):
            self._errored = True
            raw = obj["error"]
            err = raw if isinstance(raw, dict) else {"message": str(raw)}
            events.append(sse_event("error", {
                "type": "error",
                "error": {
                    "type": "api_error",
                    "message": str(err.get("message") or "上游流式响应中断"),
                },
            }))
            return events

        choices = obj.get("choices") or []
        choice = choices[0] if choices and isinstance(choices[0], dict) else None
        if not choice:
            return events  # 纯 usage chunk（include_usage 的末尾 chunk）

        delta = choice.get("delta") or {}
        # 1. 文本增量：首片段开 text 块
        content = delta.get("content")
        if isinstance(content, str) and content:
            if self._text_block is None:
                self._text_block = self._next_index
                self._next_index += 1
                self._open_blocks.append(self._text_block)
                events.append(sse_event("content_block_start", {
                    "type": "content_block_start",
                    "index": self._text_block,
                    "content_block": {"type": "text", "text": ""},
                }))
            events.append(sse_event("content_block_delta", {
                "type": "content_block_delta",
                "index": self._text_block,
                "delta": {"type": "text_delta", "text": content},
            }))
        # 2. 工具调用增量：按 OpenAI tool_calls[].index 区分多个工具
        for tc in delta.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            oi = int(tc.get("index") or 0)
            fn = tc.get("function") or {}
            args_frag = fn.get("arguments")
            if oi not in self._tool_blocks:
                block_index = self._next_index
                self._next_index += 1
                self._tool_blocks[oi] = block_index
                self._open_blocks.append(block_index)
                events.append(sse_event("content_block_start", {
                    "type": "content_block_start",
                    "index": block_index,
                    "content_block": {
                        "type": "tool_use",
                        "id": tc.get("id") or f"toolu_{uuid.uuid4().hex[:16]}",
                        "name": fn.get("name") or "",
                        "input": {},
                    },
                }))
            if isinstance(args_frag, str) and args_frag:
                events.append(sse_event("content_block_delta", {
                    "type": "content_block_delta",
                    "index": self._tool_blocks[oi],
                    "delta": {"type": "input_json_delta", "partial_json": args_frag},
                }))
        # 3. finish_reason：记下，事件在收尾序列里发
        if choice.get("finish_reason"):
            self._stop_reason = map_stop_reason(choice["finish_reason"])
        return events

    def _message_start_events(self) -> list[str]:
        """message_start（+ 紧随的 ping）。首 chunk 带不到 usage 的先给 0。"""
        self._started = True
        input_tokens = int((self._usage or {}).get("prompt_tokens") or 0)
        return [
            sse_event("message_start", {
                "type": "message_start",
                "message": {
                    "id": f"msg_{uuid.uuid4().hex[:24]}",
                    "type": "message",
                    "role": "assistant",
                    "model": self._model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": input_tokens, "output_tokens": 0},
                },
            }),
            sse_event("ping", {"type": "ping"}),
        ]

    def _closing_events(self) -> list[str]:
        """[DONE]/上游结束后的收尾序列：逐块 stop → message_delta → message_stop。"""
        events: list[str] = []
        if not self._started:
            # 上游一个 chunk 都没给（空流）也要给客户端一个合法的完整序列
            events.extend(self._message_start_events())
        for idx in self._open_blocks:
            events.append(sse_event("content_block_stop", {
                "type": "content_block_stop", "index": idx,
            }))
        self._open_blocks = []
        output_tokens = int((self._usage or {}).get("completion_tokens") or 0)
        events.append(sse_event("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": self._stop_reason, "stop_sequence": None},
            "usage": {"output_tokens": output_tokens},
        }))
        events.append(sse_event("message_stop", {"type": "message_stop"}))
        return events

    async def __aiter__(self):
        aborted = False
        try:
            async for raw in self._upstream:
                done = False
                for line in self._iter_sse_lines(raw):
                    if not line.startswith("data:"):
                        continue  # 空行/event 行/注释行
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        done = True
                        break
                    try:
                        obj = json.loads(payload)
                    except Exception:
                        continue
                    for event in self._handle_chunk(obj):
                        yield event
                    if self._errored:
                        done = True
                        break
                if done:
                    break
        except BaseException:
            # 客户端断开（GeneratorExit/CancelledError）：不补发收尾事件，
            # 此时再 yield 会把生成器打挂（ignored GeneratorExit）
            aborted = True
            raise
        finally:
            if not aborted and not self._errored:
                for event in self._closing_events():
                    yield event

    @staticmethod
    def _iter_sse_lines(raw) -> list[str]:
        """把上游产出的一块内容（str/bytes，可能含多行）拆成单行列表。"""
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        return [ln for ln in (l.strip() for l in str(raw).split("\n")) if ln]


# ── count_tokens 粗略估算 ───────────────────────────────────────────

def estimate_input_tokens(body: dict) -> int:
    """POST /v1/messages/count_tokens 的粗略估算值。

    上游（OpenAI 兼容端点）没有对应的 token 计数接口，Claude Code 又会
    调它做上下文管理，这里按 字符//3 + 每条消息 4 token 估文本，
    base64 图片按字节折算——只求量级正确，不追求精确。
    """
    total = 0
    system = body.get("system")
    if isinstance(system, str):
        total += len(system) // 3 + 4
    elif isinstance(system, list):
        for b in system:
            if isinstance(b, dict) and b.get("type") == "text":
                total += len(str(b.get("text", ""))) // 3
        total += 4
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        total += 4
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content) // 3
        elif isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                btype = b.get("type")
                if btype == "text":
                    total += len(str(b.get("text", ""))) // 3
                elif btype == "tool_use":
                    total += len(json.dumps(b.get("input") or {}, ensure_ascii=False)) // 3
                elif btype == "tool_result":
                    total += len(_tool_result_text(b.get("content"))) // 3
                elif btype == "image":
                    source = b.get("source") or {}
                    if isinstance(source, dict) and source.get("type") == "base64":
                        # base64 字符 → 原始字节，再按 ~350B/token 折算（约等于
                        # Anthropic 1MP 图片 ≈1400 token 的量级）
                        total += len(str(source.get("data") or "")) * 3 // 4 // 350 + 100
    for t in body.get("tools") or []:
        if isinstance(t, dict):
            total += len(json.dumps(t, ensure_ascii=False)) // 3 + 8
    return max(1, total)
