"""模型能力判定：生图模型识别的单一事实源。

历史上有三份相同的 `_IMAGE_MODEL_HINTS` 副本（`api/relay.py`、`services/health_check.py`
与 wiki 文档），改一处漏两处。这里收敛成一份，两处统一 import。

判定方式仍是"模型名/渠道名里含特征词"，属于启发式，靠特征词表覆盖主流生图家族。
新增上游时如果模型名不含下列任何词，两条路可走：
  1. 往 `IMAGE_MODEL_HINTS` 补该家族的特征词（快，但表会持续增长）；
  2. 给 Channel 加显式能力字段（彻底，需迁移）。
"""
from __future__ import annotations

# 生图/图生图模型名特征词（小写子串匹配）。
# 按家族归类，每组都注明对应产品，避免后来者不知道某个词是干什么用的。
IMAGE_MODEL_HINTS: tuple[str, ...] = (
    # 通用命名
    "image",          # gpt-image-1 / qwen-image / glm-image / agnes-image-2.5-flash
    "img",            # xxx-img / img2img
    "t2i",            # 文生图（wan2.1-t2i 等）
    "dall-e",         # OpenAI DALL·E 系列
    "sora",           # OpenAI 视频/图像（走 images 端点）
    "flux",           # Black Forest Labs FLUX
    "midjourney",     # Midjourney 中转
    # 各家自研家族
    "sensenova-u",    # 商汤日日新 U 系列（sensenova-u1.6-lite / u1.5-lite）
    "seedream",       # 字节 Seedream / doubao-seedream
    "seededit",       # 字节 SeedEdit（图像编辑）
    "cogview",        # 智谱 CogView
    "kolors",         # 快手可图 Kolors
    "hidream",        # HiDream
    "imagen",         # Google Imagen
    "nano-banana",    # Gemini 图像（nano-banana / nano-banana-pro）
    "stable-diffusion",  # SD / SDXL 系
    "sdxl",
)


def is_image_model_name(name: str | None) -> bool:
    """模型名是否指向生图模型（这类模型不走 `chat/completions`）。"""
    if not name:
        return False
    lowered = name.lower()
    return any(h in lowered for h in IMAGE_MODEL_HINTS)
