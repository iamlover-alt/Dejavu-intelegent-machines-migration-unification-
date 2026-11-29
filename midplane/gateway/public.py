"""Public-facing gateway: bearer or session-cookie auth, plus the /app UI.

FastAPI still serves /docs, /redoc, and /openapi.json, but those paths are not
covered by require_key. This wrapper applies the same hashed-token check the
gateway already uses, and also accepts a session cookie set by POST /app/session.

The cookie is HttpOnly, SameSite=Lax, Path=/, and Secure on HTTPS. SameSite=Lax
is used because SameSite=Strict cookies are often dropped in iOS in-app
WKWebView / ITP. The HttpOnly cookie is still preferred. If the browser does
not send it back, the /app UI may keep the token in sessionStorage for this tab
and send Authorization: Bearer — that is readable by XSS, so /app is served
with a strict Content-Security-Policy and no inline script or style.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from midplane.gateway.app import create_app
from midplane.gateway.keys import hash_token, pepper_from_env
from midplane.gateway.store import GatewayStore

HEALTH_PATHS = frozenset({"/healthz", "/v1/health", "/v1/ready", "/v1/health/graph"})
PUBLIC_EXACT = frozenset({"/app", "/app/", "/app/index.html"})
COOKIE_NAME = "midplane_key"
CLIENT_ID = "ios-dev"
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _is_public(method: str, path: str) -> bool:
    if method in {"GET", "HEAD"} and path in HEALTH_PATHS:
        return True
    if method in {"GET", "HEAD"} and (path in PUBLIC_EXACT or path.startswith("/app/static/")):
        return True
    if method == "POST" and path == "/app/session":
        return True
    if method == "DELETE" and path == "/app/session":
        return True
    return False


def _header(headers: list[tuple[bytes, bytes]], name: str) -> str | None:
    needle = name.lower().encode()
    for key, value in headers:
        if key.lower() == needle:
            return value.decode("latin1")
    return None


def _bearer_from_headers(headers: list[tuple[bytes, bytes]]) -> str | None:
    raw = _header(headers, "authorization") or ""
    scheme, _, credential = raw.partition(" ")
    token = credential.strip()
    if scheme.lower() == "bearer" and token:
        return token
    return None


def _cookie_from_headers(headers: list[tuple[bytes, bytes]]) -> str | None:
    raw = _header(headers, "cookie") or ""
    for part in raw.split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE_NAME and value:
            return value
    return None


class SessionAuthMiddleware:
    """Require a valid bearer token or session cookie on every non-public route.

    When the browser sends only the session cookie, the middleware injects an
    Authorization header so the existing require_key dependency keeps working
    and the OpenAPI contract does not change.
    """

    def __init__(self, app, store: GatewayStore, pepper: str) -> None:
        self.app = app
        self._store = store
        self._pepper = pepper

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        method = scope.get("method") or "GET"
        headers = list(scope.get("headers") or [])
        if _is_public(method, path):
            await self.app(scope, receive, send)
            return
        token = _bearer_from_headers(headers) or _cookie_from_headers(headers)
        if not token or self._store.find_active_key(hash_token(token, self._pepper)) is None:
            request_id = (_header(headers, "x-request-id") or "").strip() or f"req_{uuid.uuid4().hex}"
            body = (
                b'{"error":{"code":"unauthorized","message":"Missing or invalid API key.",'
                + f'"request_id":"{request_id}"'.encode()
                + b"}}"
            )
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                        (b"x-request-id", request_id.encode()),
                        (b"www-authenticate", b"Bearer"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        if _bearer_from_headers(headers) is None:
            headers.append((b"authorization", f"Bearer {token}".encode()))
            scope = dict(scope, headers=headers)
        await self.app(scope, receive, send)


# Boot reinstalls every listed env token into the key store. Values are never
# printed. MIDPLANE_API_TOKEN is the ops key; MIDPLANE_USER_TOKEN is the
# sign-in key the operator pastes at /app.
TOKEN_ENV_VARS = ("MIDPLANE_API_TOKEN", "MIDPLANE_USER_TOKEN")


def install_key_from_env(store: GatewayStore, pepper: str) -> int:
    """Load API tokens from env into the key store without printing them."""

    installed = 0
    for name in TOKEN_ENV_VARS:
        token = os.environ.get(name, "").strip()
        if not token:
            continue
        digest = hash_token(token, pepper)
        if store.find_active_key(digest) is None:
            store.insert_key(
                key_id="key_" + uuid.uuid4().hex[:16],
                key_hash=digest,
                key_prefix=token[:12],
                client_id=CLIENT_ID,
            )
        installed += 1
    return installed


def _cookie_secure(request: Request) -> bool:
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


def _set_session_cookie(response: Response, token: str, request: Request) -> None:
    response.set_cookie(
        COOKIE_NAME,
        token,
        httponly=True,
        secure=_cookie_secure(request),
        samesite="lax",
        path="/",
    )


def _clear_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        COOKIE_NAME,
        path="/",
        secure=_cookie_secure(request),
        httponly=True,
        samesite="lax",
    )


# Strict CSP so a sessionStorage fallback token is not an easy XSS target.
# No 'unsafe-inline' or 'unsafe-eval': CSS and JS are served as static files.
APP_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "connect-src 'self'; img-src 'self' data:; font-src 'self'; "
    "form-action 'self'; base-uri 'self'; frame-ancestors 'none'; object-src 'none'"
)
APP_HEADERS = {
    "Content-Security-Policy": APP_CSP,
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}


def _with_app_headers(response: Response) -> Response:
    for key, value in APP_HEADERS.items():
        response.headers[key] = value
    return response


def _add_app_routes(app) -> None:
    @app.get("/app", include_in_schema=False)
    @app.get("/app/", include_in_schema=False)
    @app.get("/app/index.html", include_in_schema=False)
    def app_home() -> HTMLResponse:
        page = STATIC_DIR / "app.html"
        return _with_app_headers(HTMLResponse(page.read_text(encoding="utf-8")))

    @app.get("/app/static/{name}", include_in_schema=False)
    def app_static(name: str) -> Response:
        if "/" in name or name.startswith("."):
            return JSONResponse({"error": {"code": "not_found", "message": "Not found."}}, status_code=404)
        path = STATIC_DIR / name
        if not path.is_file():
            return JSONResponse({"error": {"code": "not_found", "message": "Not found."}}, status_code=404)
        media = "text/html" if path.suffix == ".html" else "application/octet-stream"
        if path.suffix == ".css":
            media = "text/css"
        elif path.suffix == ".js":
            media = "application/javascript"
        return _with_app_headers(Response(path.read_bytes(), media_type=media))

    @app.post("/app/session", include_in_schema=False)
    async def create_session(request: Request) -> Response:
        token = ""
        content_type = (request.headers.get("content-type") or "").lower()
        if "application/json" in content_type:
            try:
                payload = await request.json()
            except Exception:
                payload = {}
            if isinstance(payload, dict):
                token = str(payload.get("token") or "").strip()
        else:
            form = await request.form()
            token = str(form.get("token") or "").strip()
        pepper = app.state.pepper
        record = app.state.gateway.find_active_key(hash_token(token, pepper)) if token else None
        if record is None:
            return JSONResponse(
                {
                    "error": {
                        "code": "unauthorized",
                        "message": "Missing or invalid API key.",
                    }
                },
                status_code=401,
            )
        response = JSONResponse({"authenticated": True, "client": record.client_id})
        _set_session_cookie(response, token, request)
        return response

    @app.delete("/app/session", include_in_schema=False)
    def delete_session(request: Request) -> Response:
        response = JSONResponse({"authenticated": False})
        _clear_session_cookie(response, request)
        return response

    @app.get("/app/session", include_in_schema=False)
    def read_session() -> JSONResponse:
        # Reached only when the middleware accepted a cookie or bearer token.
        return JSONResponse({"authenticated": True})


def create_public_app(
    database_url: str | None = None,
    rate_limit_per_minute: int | None = None,
    pepper: str | None = None,
    **kwargs,
):
    """Build the gateway with public-route auth and the /app UI."""

    app = create_app(
        database_url=database_url,
        rate_limit_per_minute=rate_limit_per_minute,
        pepper=pepper,
        **kwargs,
    )
    key_pepper = pepper if pepper is not None else pepper_from_env()
    install_key_from_env(app.state.gateway, key_pepper)
    _add_app_routes(app)
    app.add_middleware(SessionAuthMiddleware, store=app.state.gateway, pepper=key_pepper)
    return app


def main() -> None:
    import uvicorn

    os.environ.setdefault("MIDPLANE_HOST", "0.0.0.0")
    if os.environ.get("PORT") and not os.environ.get("MIDPLANE_PORT"):
        os.environ["MIDPLANE_PORT"] = os.environ["PORT"]
    host = os.environ.get("MIDPLANE_HOST", "0.0.0.0")
    port = int(os.environ.get("MIDPLANE_PORT") or os.environ.get("PORT") or "8000")
    uvicorn.run(create_public_app, factory=True, host=host, port=port)


if __name__ == "__main__":
    main()
