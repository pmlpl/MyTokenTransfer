"""生图下载代理的 URL 校验：挡住 SSRF 面的最小用例集。"""
from __future__ import annotations

import pytest

from app.relay.image_fetch import _is_public_ip, assert_public_https_url


@pytest.mark.parametrize(
    "url",
    [
        "http://aoss.cn-sh-01.sensecoreapi-oss.cn/a.png",  # 非 https
        "file:///etc/passwd",
        "ftp://example.com/a.png",
        "https:///a.png",  # 缺主机名
        "https://127.0.0.1/a.png",
        "https://127.0.0.1:8082/api/keys",
        "https://localhost/a.png",
        "https://10.0.0.5/a.png",
        "https://192.168.1.1/a.png",
        "https://169.254.169.254/latest/meta-data/",  # 云元数据地址
        "https://[::1]/a.png",
    ],
)
async def test_rejects_non_public_or_non_https(url: str):
    with pytest.raises(ValueError):
        await assert_public_https_url(url)


@pytest.mark.parametrize(
    ("ip", "expected"),
    [
        ("8.8.8.8", True),
        ("1.1.1.1", True),
        ("127.0.0.1", False),
        ("10.1.2.3", False),
        ("172.16.0.1", False),
        ("192.168.0.1", False),
        ("169.254.169.254", False),
        ("0.0.0.0", False),
        ("::1", False),
        ("fe80::1", False),
        ("not-an-ip", False),
    ],
)
def test_is_public_ip(ip: str, expected: bool):
    assert _is_public_ip(ip) is expected
