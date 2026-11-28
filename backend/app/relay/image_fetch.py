"""生图结果代理下载的 URL 安全校验。

为什么要代理：商汤返回的是 OSS 预签名链接（`*.sensecoreapi-oss.cn`），
该域名**不返回 CORS 头**，浏览器里 `fetch` 拿不到字节、`<a download>` 对跨域
链接又会被忽略 —— 用户只能右键另存。要给出真正的「下载」按钮，只能由后端取字节
再以 `Content-Disposition: attachment` 回给前端。

代价是这个端点会替调用方发请求（SSRF 面）。因此：
1. 只允许 https（拒绝 http 明文与降级到内网）；
2. 解析目标域名，任一 IP 落在私网/回环/链路本地/保留段 → 拒绝；
3. 不跟随重定向（重定向可能把请求带到刚被校验排除的内网地址）；
4. 调用方再叠加 Content-Type 必须是 image/*、体积上限。
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlparse


def _is_public_ip(raw: str) -> bool:
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


async def assert_public_https_url(url: str) -> None:
    """校验通过则静默返回，否则抛 ValueError（调用方转 400）。"""
    try:
        parsed = urlparse(url)
    except ValueError as e:
        raise ValueError(f"URL 无法解析：{e}") from e

    if parsed.scheme != "https":
        raise ValueError("只允许 https 链接")
    host = parsed.hostname
    if not host:
        raise ValueError("URL 缺少主机名")

    # 主机名直接就是字面量 IP 时也要拦（getaddrinfo 会原样返回）
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, parsed.port or 443, type=socket.SOCK_STREAM
        )
    except socket.gaierror as e:
        raise ValueError(f"域名无法解析：{host}") from e

    resolved = {info[4][0] for info in infos}
    if not resolved:
        raise ValueError(f"域名无法解析：{host}")
    for ip in resolved:
        if not _is_public_ip(ip):
            raise ValueError(f"目标地址解析到非公网 IP（{ip}），拒绝代理")
