"""数据空间 cookie 的签名与解析。

v1.19.12 起静态上传文件按签名 cookie ``space_id`` 区分空间目录。
默认空间不写 cookie；无 cookie / 非法签名一律回落默认空间（由调用方决定）。
cookie 只保存空间 ID 与 HMAC 签名，不包含密钥或用户信息。
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any, Optional

from fastapi import Request, Response

from app.core.config import settings
from app.core.space_context import InvalidSpaceId, validate_space_id

SPACE_COOKIE_NAME = "space_id"
_COOKIE_CONTEXT = b"mrrs-space-cookie:v1:"
_FALLBACK_SECRET = "mrrs-space-cookie-fallback"


def _secret() -> bytes:
    value = getattr(settings, "SECRET_KEY", "") or getattr(settings, "CSRF_SECRET_KEY", "")
    return (str(value) or _FALLBACK_SECRET).encode("utf-8")


def _sign(space_id: str) -> str:
    return hmac.new(_secret(), _COOKIE_CONTEXT + space_id.encode("utf-8"), hashlib.sha256).hexdigest()


def sign_space_cookie(space_id: str) -> str:
    """返回 ``<space_id>.<signature>``；space_id 非法时抛 InvalidSpaceId。"""
    normalized = validate_space_id(space_id)
    return f"{normalized}.{_sign(normalized)}"


def parse_space_cookie(value: Any) -> Optional[str]:
    """校验签名并返回 space_id；缺失、格式错误或签名不符返回 None。"""
    if not isinstance(value, str) or "." not in value:
        return None
    space_id, _, signature = value.rpartition(".")
    if not space_id or not signature:
        return None
    try:
        normalized = validate_space_id(space_id)
    except InvalidSpaceId:
        return None
    if not hmac.compare_digest(_sign(normalized), signature):
        return None
    return normalized


def get_cookie_space_id(request: Request) -> Optional[str]:
    """读取请求 cookie 中的签名空间 ID（不查库）。"""
    return parse_space_cookie(request.cookies.get(SPACE_COOKIE_NAME))


def set_space_cookie(response: Response, space_id: str) -> None:
    """为 enter / 切换空间设置 HttpOnly + SameSite=Strict 的签名 cookie。

    默认空间清除 cookie；其他空间签名写入（max_age 30 天）。
    """
    normalized = validate_space_id(space_id)
    if normalized == "default":
        clear_space_cookie(response)
        return
    response.set_cookie(
        key=SPACE_COOKIE_NAME,
        value=sign_space_cookie(normalized),
        max_age=30 * 24 * 3600,
        httponly=True,
        samesite="strict",
        path="/",
    )


def clear_space_cookie(response: Response) -> None:
    response.delete_cookie(key=SPACE_COOKIE_NAME, path="/", httponly=True, samesite="strict")
