"""Bind each HTTP request to the data space carried by its signed JWT.

The header ``X-Space-Id`` is intentionally not trusted for data routing.
Unauthenticated requests (login, public config) stay in the default context;
their endpoint dependencies may explicitly select a space from the body.
"""

from __future__ import annotations

from app.core.space_context import DEFAULT_SPACE_ID, current_space, token_space_id


class SpaceContextMiddleware:
    """Pure ASGI middleware: set the ContextVar before downstream dependencies."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        space_id = DEFAULT_SPACE_ID
        headers = scope.get("headers") or []
        auth = next((value for name, value in headers if name.lower() == b"authorization"), b"")
        if auth.lower().startswith(b"bearer "):
            token = auth[7:].decode("latin-1").strip()
            if token:
                try:
                    import jwt
                    from app.core.security import ALGORITHM, SECRET_KEY
                    payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
                    space_id = token_space_id(payload)
                    if space_id != DEFAULT_SPACE_ID:
                        from app.core.space_registry import get_space

                        space = get_space(space_id)
                        if space is None or space.status != "active":
                            space_id = DEFAULT_SPACE_ID
                except Exception:  # nosec:swallow - 令牌非法时回退默认空间，401 由认证层负责
                    # Authentication owns the 401 response.  An invalid token
                    # must never select or expose a non-default data space.
                    space_id = DEFAULT_SPACE_ID

        with current_space(space_id):
            await self.app(scope, receive, send)
