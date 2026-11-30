"""图生图（/v1/images/edits）端点级行为测试（httpx ASGITransport 直打 app）。

覆盖：参数校验（400/404/401）、经网关管线转发到上游 images/edits（载荷归一 +
商汤 watermark 默认值 + usage 折算）、chat 与 Anthropic 入口的智能分发
（消息带参考图 → 图生图，纯文本 → 文生图回归不变）。
"""
from __future__ import annotations

import httpx
import pytest

from app.config import settings
from app.core.security import encrypt_value
from app.database import get_db
from app.main import app
from app.models import ApiKey, Channel, ChannelKey, ChannelTier, KeyStatus, KeyStrategy, Provider
from app.relay import gateway as gw

VIRTUAL = "sensenova-u1.6-lite"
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


async def _image_channel(db) -> Channel:
    p = Provider(name="商汤", slug="sensenova", base_url="https://upstream.test")
    db.add(p)
    await db.commit()
    ch = Channel(
        name="SenseNova 池", virtual_model=VIRTUAL,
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
    return ch


def _fake_send(response: httpx.Response):
    """替换 gw._send_with_retry：返回固定响应并记录上游 URL 与请求体。"""
    async def _fake(client, url, *, headers, json, stream=False):
        _fake.calls.append({"url": url, "json": json})  # type: ignore[attr-defined]
        return response
    _fake.calls = []  # type: ignore[attr-defined]
    return _fake


def _image_ok() -> dict:
    return {
        "created": 1,
        "data": [{"url": "https://cdn.test/gen/abc.png"}],
        "usage": {"input_tokens": 569, "output_tokens": 4096, "total_tokens": 4665},
    }


def _auth() -> dict:
    return {"Authorization": f"Bearer {GW_TOKEN}"}


def _edits_body(**over) -> dict:
    body = {
        "model": VIRTUAL,
        "prompt": "把背景换成雪山",
        "images": [{"image_url": "https://cdn.test/a.png"}],
    }
    body.update(over)
    return body


# ── 直连 /v1/images/edits ─────────────────────────────────────────────

async def test_edits_passthrough_with_watermark_default(client, db_session, monkeypatch):
    await _image_channel(db_session)
    fake = _fake_send(httpx.Response(200, json=_image_ok()))
    monkeypatch.setattr(gw, "_send_with_retry", fake)

    resp = await client.post("/v1/images/edits", json=_edits_body(), headers=_auth())
    assert resp.status_code == 200
    assert resp.json()["data"][0]["url"] == "https://cdn.test/gen/abc.png"

    call = fake.calls[0]
    assert call["url"] == "https://upstream.test/v1/images/edits"
    # 客户端没传 watermark → 网关补默认 false（无水印）
    assert call["json"]["watermark"] is False
    assert call["json"]["prompt"] == "把背景换成雪山"
    assert call["json"]["images"] == [{"image_url": "https://cdn.test/a.png"}]


async def test_edits_respects_explicit_watermark(client, db_session, monkeypatch):
    await _image_channel(db_session)
    fake = _fake_send(httpx.Response(200, json=_image_ok()))
    monkeypatch.setattr(gw, "_send_with_retry", fake)

    resp = await client.post(
        "/v1/images/edits", json=_edits_body(watermark=True), headers=_auth()
    )
    assert resp.status_code == 200
    # 客户端显式要水印 → 以客户端为准
    assert fake.calls[0]["json"]["watermark"] is True


async def test_edits_multiple_images_first_is_primary(client, db_session, monkeypatch):
    await _image_channel(db_session)
    fake = _fake_send(httpx.Response(200, json=_image_ok()))
    monkeypatch.setattr(gw, "_send_with_retry", fake)

    images = [{"image_url": f"https://cdn.test/{i}.png"} for i in range(3)]
    resp = await client.post(
        "/v1/images/edits", json=_edits_body(images=images), headers=_auth()
    )
    assert resp.status_code == 200
    # 顺序保持不变：第 1 张为主编辑图
    assert fake.calls[0]["json"]["images"] == images


@pytest.mark.parametrize("images", [
    None,                       # 缺 images
    [],                         # 空数组
    [{"foo": 1}],               # 形状不对
    [{"image_url": ""}],        # 空 url
    [{"image_url": f"https://x/{i}.png"} for i in range(6)],  # 超 5 张上限
])
async def test_edits_400_on_bad_images(client, db_session, images):
    await _image_channel(db_session)
    body = {"model": VIRTUAL, "prompt": "改图"}
    if images is not None:
        body["images"] = images
    resp = await client.post("/v1/images/edits", json=body, headers=_auth())
    assert resp.status_code == 400


async def test_edits_unknown_model_404(client):
    resp = await client.post(
        "/v1/images/edits",
        json={"model": "no-such-model", "prompt": "x", "images": [{"image_url": "https://a/1.png"}]},
        headers=_auth(),
    )
    assert resp.status_code == 404


async def test_edits_requires_gateway_token(client, db_session):
    await _image_channel(db_session)
    resp = await client.post("/v1/images/edits", json=_edits_body())
    assert resp.status_code == 401


# ── chat 入口智能分发：带参考图 → 图生图，纯文本 → 文生图 ─────────────

async def test_chat_dispatch_routes_by_reference_images(client, db_session, monkeypatch):
    await _image_channel(db_session)
    fake = _fake_send(httpx.Response(200, json=_image_ok()))
    monkeypatch.setattr(gw, "_send_with_retry", fake)

    resp = await client.post("/v1/chat/completions", json={
        "model": VIRTUAL,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "把背景换成雪山"},
            {"type": "image_url", "image_url": {"url": "https://cdn.test/a.png"}},
        ]}],
    }, headers=_auth())
    assert resp.status_code == 200
    # 图片以 markdown 塞在 chat content 里（wrap_as_chat）
    assert "https://cdn.test/gen/abc.png" in resp.json()["choices"][0]["message"]["content"]

    call = fake.calls[0]
    assert call["url"] == "https://upstream.test/v1/images/edits"
    assert call["json"]["prompt"] == "把背景换成雪山"
    assert call["json"]["images"] == [{"image_url": "https://cdn.test/a.png"}]
    assert call["json"]["watermark"] is False


async def test_chat_dispatch_text_only_still_generations(client, db_session, monkeypatch):
    await _image_channel(db_session)
    fake = _fake_send(httpx.Response(200, json=_image_ok()))
    monkeypatch.setattr(gw, "_send_with_retry", fake)

    resp = await client.post("/v1/chat/completions", json={
        "model": VIRTUAL,
        "messages": [{"role": "user", "content": "画一只戴宇航头盔的柴犬"}],
    }, headers=_auth())
    assert resp.status_code == 200
    call = fake.calls[0]
    # 回归：纯文本消息仍走文生图，不发 images 字段
    assert call["url"] == "https://upstream.test/v1/images/generations"
    assert "images" not in call["json"]
    assert call["json"]["watermark"] is False


async def test_chat_dispatch_rejects_six_reference_images(client, db_session):
    await _image_channel(db_session)
    content = [{"type": "text", "text": "改图"}] + [
        {"type": "image_url", "image_url": {"url": f"https://cdn.test/{i}.png"}} for i in range(6)
    ]
    resp = await client.post("/v1/chat/completions", json={
        "model": VIRTUAL, "messages": [{"role": "user", "content": content}],
    }, headers=_auth())
    # 6 张参考图直接 400，不烧上游调用
    assert resp.status_code == 400


# ── Anthropic 入口：image block → 图生图 ────────────────────────────

async def test_anthropic_message_with_image_block_routes_to_edits(
        client, db_session, monkeypatch):
    await _image_channel(db_session)
    fake = _fake_send(httpx.Response(200, json=_image_ok()))
    monkeypatch.setattr(gw, "_send_with_retry", fake)

    resp = await client.post("/v1/messages", json={
        "model": VIRTUAL,
        "max_tokens": 64,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "把背景换成雪山"},
            {"type": "image", "source": {"type": "base64",
                                         "media_type": "image/png", "data": "QUJD"}},
        ]}],
    }, headers={"x-api-key": GW_TOKEN})
    assert resp.status_code == 200
    body = resp.json()
    assert body["type"] == "message"

    call = fake.calls[0]
    assert call["url"] == "https://upstream.test/v1/images/edits"
    # image block 在边缘翻译层折成 data URL，进入图生图载荷
    assert call["json"]["images"] == [{"image_url": "data:image/png;base64,QUJD"}]
    assert call["json"]["prompt"] == "把背景换成雪山"
    # 包装成 chat 的 markdown 图片被翻译回 Anthropic text block
    assert "https://cdn.test/gen/abc.png" in body["content"][0]["text"]


# ── generations 回归：水印默认值也覆盖文生图直连 ─────────────────────

async def test_generations_also_gets_watermark_default(client, db_session, monkeypatch):
    await _image_channel(db_session)
    fake = _fake_send(httpx.Response(200, json=_image_ok()))
    monkeypatch.setattr(gw, "_send_with_retry", fake)

    resp = await client.post("/v1/images/generations", json={
        "model": VIRTUAL, "prompt": "画一只猫", "response_format": "url",
    }, headers=_auth())
    assert resp.status_code == 200
    call = fake.calls[0]
    assert call["url"] == "https://upstream.test/v1/images/generations"
    # 第三方生图 App 走文生图同样拿到无水印默认
    assert call["json"]["watermark"] is False
    assert "images" not in call["json"]
