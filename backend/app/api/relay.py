from __future__ import annotations

import re
from pathlib import PurePosixPath
from urllib.parse import unquote, urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import require_gateway
from app.database import get_db
from app.models import Channel, ModelPricing
from app.relay.capabilities import is_image_model_name
from app.relay.gateway import (
    route_chat_completions,
    route_embeddings,
    route_image_edits,
    route_image_generations,
    route_image_request,
)
from app.relay.image_fetch import assert_public_https_url

router = APIRouter(
    prefix="/v1",
    tags=["relay"],
    dependencies=[Depends(require_gateway)],
)


async def _load_channel(model: str, db: AsyncSession) -> Channel | None:
    return await db.scalar(
        select(Channel).where(Channel.virtual_model == model, Channel.is_active.is_(True))
    )


def _is_image_channel(channel: Channel) -> bool:
    """判断该渠道是否为生图渠道（模型名/渠道名含图片特征词）。

    生图模型（如 agnes-image-2.5-flash、sensenova-u1.6-lite）走
    /v1/images/generations；agent 客户端只调 /v1/chat/completions 时，
    由这里识别并自动分发。特征词表见 app.relay.capabilities。
    """
    return is_image_model_name(f"{channel.virtual_model} {channel.name}")


@router.post("/chat/completions")
async def chat_completions(request: Request, db: AsyncSession = Depends(get_db)):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请求体不是合法 JSON")
    model = body.get("model")
    if not model:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "缺少 model 字段")
    channel = await _load_channel(model, db)
    if not channel:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"未找到 model '{model}' 对应的通道")
    # 生图渠道自动分发：agent 只调 chat/completions 时，按消息里有没有参考图
    # 决定转文生图还是图生图，并把图片 URL 包装成聊天响应返回（多模态内容），
    # 客户端无需改任何配置
    if _is_image_channel(channel):
        return await route_image_request(channel, body, db, wrap_as_chat=True)
    return await route_chat_completions(channel, body, db)


@router.post("/embeddings")
async def embeddings(request: Request, db: AsyncSession = Depends(get_db)):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请求体不是合法 JSON")
    model = body.get("model")
    if not model:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "缺少 model 字段")
    channel = await _load_channel(model, db)
    if not channel:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"未找到 model '{model}' 对应的通道")
    return await route_embeddings(channel, body, db)


@router.post("/images/generations")
async def image_generations(request: Request, db: AsyncSession = Depends(get_db)):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请求体不是合法 JSON")
    model = body.get("model")
    if not model:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "缺少 model 字段")
    channel = await _load_channel(model, db)
    if not channel:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"未找到 model '{model}' 对应的通道")
    return await route_image_generations(channel, body, db)


@router.post("/images/edits")
async def image_edits(request: Request, db: AsyncSession = Depends(get_db)):
    """图生图/改图：参考图 + 编辑指令（商汤 U 系列为首个上游）。

    商汤的 edits 是 JSON 接口（OpenAI 官方是 multipart，这里对齐商汤形状）：
    `images` 为对象数组，每项 `{"image_url": "公网 URL 或 data:URL"}`，
    最多 5 张，第 1 张为主编辑图；其余参数与 generations 相同。
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请求体不是合法 JSON")
    model = body.get("model")
    if not model:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "缺少 model 字段")
    images = body.get("images")
    if not isinstance(images, list) or not images:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            '图生图缺少 images（参考图数组，每项 {"image_url": "公网 URL 或 data:URL"}）',
        )
    if len(images) > 5:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "参考图最多 5 张（商汤 U 系列上限）")
    for item in images:
        url = item.get("image_url") if isinstance(item, dict) else None
        if not isinstance(url, str) or not url:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                'images 每项必须是 {"image_url": "公网 URL 或 data:URL"}',
            )
    channel = await _load_channel(model, db)
    if not channel:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"未找到 model '{model}' 对应的通道")
    return await route_image_edits(channel, body, db)


@router.get("/models")
async def list_models(db: AsyncSession = Depends(get_db)):
    """OpenAI 兼容的模型列表（来源：所有启用的通道），并附上价格表里的上下文长度。

    `type` 是网关自己加的非标准字段（OpenAI 客户端会忽略未知字段）：
    Playground 靠它决定要不要显示生图参数面板，避免前端再抄一份特征词表。
    """
    rows = await db.execute(select(Channel).where(Channel.is_active.is_(True)).order_by(Channel.id))
    channels = rows.scalars().all()
    prices = await db.execute(select(ModelPricing))
    ctx = {p.model_name: p.context_length for p in prices.scalars()}
    data = [
        {
            "id": c.virtual_model,
            "object": "model",
            "owned_by": "mytokentransfer",
            "type": "image" if _is_image_channel(c) else "chat",
            "context_length": ctx.get(c.virtual_model, 0),
        }
        for c in channels
    ]
    return {"object": "list", "data": data}


# 单张图片的下载上限。4K PNG 大致 10-20MB，给到 40MB 足够，同时挡住被当成
# 通用文件代理来拖大文件。
_MAX_IMAGE_BYTES = 40 * 1024 * 1024
_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9._-]")


def _attachment_name(url: str, content_type: str) -> str:
    """从 URL 路径里取文件名；取不到就按 content-type 生成一个。"""
    stem = PurePosixPath(unquote(urlparse(url).path)).name
    stem = _UNSAFE_FILENAME.sub("_", stem)
    if "." not in stem:
        # 路径没有扩展名（如 /image/png），别拼成 "png.png"，直接给个通用名
        ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}.get(
            content_type.split(";")[0].strip().lower(), "png"
        )
        stem = f"image.{ext}"
    return stem or "image.png"


@router.get("/images/download")
async def download_image(url: str = Query(..., description="上游返回的图片地址")):
    """把上游图片取回并以附件形式回给浏览器。

    存在理由：生图 CDN（如商汤的 `*.sensecoreapi-oss.cn`）不返回 CORS 头，
    浏览器里既 `fetch` 不到字节，`<a download>` 对跨域链接也会被忽略，
    只能右键另存。要给出真正的下载按钮，必须由后端代取一次。
    SSRF 防护见 `app/relay/image_fetch.py`。
    """
    try:
        await assert_public_https_url(url)
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e))

    try:
        # 不跟随重定向：重定向目标没有经过上面的 IP 校验
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0)) as client:
            resp = await client.get(url, follow_redirects=False)
    except Exception as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"取图失败：{type(e).__name__}: {e}")

    if resp.status_code in (301, 302, 303, 307, 308):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "图片地址发生重定向，已拒绝跟随")
    if resp.status_code != 200:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"上游返回 HTTP {resp.status_code}")

    content_type = resp.headers.get("content-type", "")
    if not content_type.lower().startswith("image/"):
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            f"目标不是图片（Content-Type: {content_type or '缺失'}）",
        )
    if len(resp.content) > _MAX_IMAGE_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "图片超过 40MB 上限")

    name = _attachment_name(url, content_type)
    return Response(
        content=resp.content,
        media_type=content_type,
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )
