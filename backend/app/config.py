from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # MySQL
    DATABASE_URL: str = "mysql+aiomysql://mtt:mttpass@127.0.0.1:3306/mytokentransfer"

    # 认证
    MASTER_PASSWORD: str = "change-me"
    SECRET_KEY: str = "change-me-secret"
    SESSION_MAX_AGE: int = 7 * 24 * 3600  # 秒，默认 7 天

    # 网关统一访问密钥（客户端用 Bearer <GATEWAY_TOKEN> 调 /v1/*）
    GATEWAY_TOKEN: str = "change-me-gateway"

    # 密钥静态加密（Fernet key），留空则启动时按 SECRET_KEY 派生
    ENCRYPTION_KEY: str = ""

    # 前端地址（CORS）
    CORS_ORIGINS: list[str] = ["http://127.0.0.1:5173", "http://localhost:5173"]

    # Redis（配置热缓存；不接线时优雅降级，回退 DB）
    REDIS_URL: str = "redis://127.0.0.1:6379/0"

    # 商汤生图 watermark 的网关默认值（客户端未显式传时补入）。
    # 官方默认 true（打日日新 Logo 水印），但这是商汤私有参数，标准 OpenAI
    # 客户端（第三方生图 App 等）没有地方传，永远只能拿到带水印的图，只能由
    # 网关代补。无水印公测期免费、官方声明将来转付费，届时改回 true 即可。
    SENSENOVA_IMAGE_WATERMARK: bool = False

    # 商汤平台 chat 的 max_tokens 上限（flash-lite 实测 [1, 65536]，见 2026-11-30
    # CallLog 的 400）。ZCode 等客户端会把 max_tokens 随上下文动态调大，越界后
    # 每笔都 400 且 agent 无法自救；max_tokens 只是上限不是实际生成量，网关按
    # 供应商钳制不影响实际输出。其它供应商（智谱原生等）不在此钳制范围。
    SENSENOVA_MAX_TOKENS: int = 65536


settings = Settings()
