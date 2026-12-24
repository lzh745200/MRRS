"""空间感知的 ``/uploads`` 静态文件处理器。

无 cookie（默认空间）与旧行为一致：从默认上传目录读取。带签名的空间
cookie 必须通过 HMAC 校验且目标空间 active；签名错误、空间停用/隔离或
符号链接逃出对应空间上传目录一律 404，绝不回落到默认空间或其它空间。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.staticfiles import StaticFiles

from app.core.space_context import InvalidSpaceId
from app.core.space_cookie import SPACE_COOKIE_NAME, parse_space_cookie
from app.core.space_registry import get_space
from app.utils.paths import get_space_paths

_NOT_FOUND = PlainTextResponse("Not Found", status_code=404)


class SpaceStaticFiles:
    """按 space cookie 在多个上传目录之间路由的 ASGI 应用。"""

    def __init__(
        self,
        directory: str | os.PathLike[str],
        *,
        default_directory: Optional[str | os.PathLike[str]] = None,
    ) -> None:
        self.default_directory = Path(default_directory or directory)
        self._apps: dict[str, StaticFiles] = {}

    def _static_for(self, directory: Path) -> StaticFiles:
        key = str(directory.resolve())
        app = self._apps.get(key)
        if app is None:
            app = StaticFiles(
                directory=str(directory),
                check_dir=False,
                html=False,
                follow_symlink=False,
            )
            self._apps[key] = app
        return app

    def _space_upload_directory(self, space_id: str) -> Optional[Path]:
        try:
            space = get_space(space_id)
        except (InvalidSpaceId, ValueError):
            return None
        if space is None or getattr(space, "status", "") != "active":
            return None
        try:
            uploads = Path(get_space_paths(space_id).uploads)
        except (OSError, ValueError):
            return None
        return uploads if uploads.is_dir() else None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            return
        cookie_value = Request(scope).cookies.get(SPACE_COOKIE_NAME)
        directory: Optional[Path]
        if cookie_value is None:
            directory = self.default_directory
        else:
            space_id = parse_space_cookie(cookie_value)
            if space_id is None:
                await _NOT_FOUND(scope, receive, send)
                return
            if space_id == "default":
                directory = self.default_directory
            else:
                directory = self._space_upload_directory(space_id)
                if directory is None:
                    await _NOT_FOUND(scope, receive, send)
                    return

        # Starlette 默认 follow_symlink=False：lookup_path 用 realpath 校验
        # 目标仍位于本目录内，绝对路径 / ".." / 符号链接逃逸都会被拒绝。
        await self._static_for(directory)(scope, receive, send)


__all__ = ["SpaceStaticFiles"]
