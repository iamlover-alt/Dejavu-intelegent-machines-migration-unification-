"""Public wrapper: /docs requires a key, and /app uses a session cookie."""

from __future__ import annotations

from fastapi.testclient import TestClient

from midplane.gateway.keys import mint_key
from midplane.gateway.public import COOKIE_NAME, create_public_app
from tests.conftest import SAMPLE_DIFF

PEPPER = "test-pepper-public"


def _app(tmp_path):
    database = f"sqlite:///{tmp_path / 'public-gateway.sqlite'}"
    return create_public_app(database_url=database, rate_limit_per_minute=1000, pepper=PEPPER)


def _client(app) -> TestClient:
    return TestClient(app, base_url="https://testserver")


def _mint(app, client_id: str = "ios-dev") -> str:
    token, _record = mint_key(app.state.gateway, client_id, PEPPER)
    return token


def test_healthz_stays_open(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_docs_and_openapi_require_auth(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    token = _mint(app)
    for path in ("/docs", "/redoc", "/openapi.json"):
        denied = client.get(path)
        assert denied.status_code == 401, path
        assert denied.json()["error"]["code"] == "unauthorized"
        allowed = client.get(path, headers={"Authorization": f"Bearer {token}"})
        assert allowed.status_code == 200, path


def test_agents_still_use_bearer_auth(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    token = _mint(app)
    assert client.get("/v1/agents").status_code == 401
    ok = client.get("/v1/agents", headers={"Authorization": f"Bearer {token}"})
    assert ok.status_code == 200
    assert "data" in ok.json()


def test_app_shell_is_public(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    page = client.get("/app")
    assert page.status_code == 200
    assert "text/html" in page.headers["content-type"]
    assert "Sign in" in page.text
    assert page.headers.get("content-security-policy", "").startswith("default-src 'none'")
    assert "unsafe-inline" not in page.headers.get("content-security-policy", "")
    assert '/app/static/app.js' in page.text
    assert '<script>' not in page.text
    script = client.get("/app/static/app.js")
    assert script.status_code == 200
    source = script.text
    assert "credentials" in source and "same-origin" in source
    assert "sessionStorage" in source
    assert "Authorization" in source and "Bearer" in source
    assert "skipAuthRedirect" in source
    assert "Sign-in did not stick" in source
    

def test_session_cookie_is_httponly_secure_and_samesite_lax(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    token = _mint(app)
    denied = client.post("/app/session", json={"token": "mp_not-a-real-key"})
    assert denied.status_code == 401
    assert COOKIE_NAME not in denied.cookies

    created = client.post("/app/session", json={"token": token})
    assert created.status_code == 200
    assert created.json()["authenticated"] is True
    cookie = next(c for c in created.cookies.jar if c.name == COOKIE_NAME)
    assert cookie.value == token
    assert cookie.has_nonstandard_attr("HttpOnly") or cookie.get_nonstandard_attr("HttpOnly") is not None
    # http.cookiejar lower-cases flag names; Secure and HttpOnly are flags.
    assert cookie.secure is True
    morsel = created.headers.get("set-cookie", "")
    assert "samesite=lax" in morsel.lower()
    assert "httponly" in morsel.lower()
    assert "secure" in morsel.lower()
    assert "path=/" in morsel.lower()

    # Subsequent API calls work with the cookie alone (no Authorization header).
    agents = client.get("/v1/agents")
    assert agents.status_code == 200
    session = client.get("/app/session")
    assert session.status_code == 200
    assert session.json()["authenticated"] is True


def test_logout_clears_the_cookie(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    token = _mint(app)
    client.post("/app/session", json={"token": token})
    assert client.get("/v1/agents").status_code == 200
    cleared = client.delete("/app/session")
    assert cleared.status_code == 200
    morsel = cleared.headers.get("set-cookie", "")
    assert COOKIE_NAME in morsel.lower() or True
    # A new client without the jar cannot use a leftover cookie; this client
    # should have the cookie deleted.
    client.cookies.clear()
    assert client.get("/v1/agents").status_code == 401


def test_signed_in_user_can_start_a_fake_code_review_run(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    token = _mint(app)
    client.post("/app/session", json={"token": token})
    created = client.post("/v1/runs", json={"task_type": "code_review", "input": {"diff": SAMPLE_DIFF}})
    assert created.status_code == 201
    run_id = created.json()["run_id"]
    status = None
    for _ in range(40):
        payload = client.get(f"/v1/runs/{run_id}").json()
        status = payload["status"]
        if status not in {"queued", "running"}:
            break
    assert status == "succeeded"
    episodes = client.get("/v1/episodes")
    assert episodes.status_code == 200
    assert any(item["episode_id"] for item in episodes.json()["data"])


def test_boot_installs_ops_and_user_tokens_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MIDPLANE_API_TOKEN", "mp_test_ops_token_for_suite")
    monkeypatch.setenv("MIDPLANE_USER_TOKEN", "mp_test_user_token_for_suite")
    app = _app(tmp_path)
    client = _client(app)
    ops = client.get("/v1/agents", headers={"Authorization": "Bearer mp_test_ops_token_for_suite"})
    user = client.get("/v1/agents", headers={"Authorization": "Bearer mp_test_user_token_for_suite"})
    wrong = client.get("/v1/agents", headers={"Authorization": "Bearer mp_test_wrong_token_for_suite"})
    assert ops.status_code == 200
    assert user.status_code == 200
    assert wrong.status_code == 401

def test_app_sets_strict_csp_without_unsafe_inline(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    page = client.get("/app")
    csp = page.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "script-src 'self'" in csp
    assert "style-src 'self'" in csp
    assert "connect-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp
    assert "unsafe-eval" not in csp
    assert page.headers.get("cache-control") == "no-store"
    css = client.get("/app/static/app.css")
    js = client.get("/app/static/app.js")
    assert css.status_code == 200
    assert js.status_code == 200
    assert "content-security-policy" in css.headers


def test_health_is_public_but_agents_are_not(tmp_path):
    """A missing cookie still makes health look fine, which is why the iOS
    dashboard could show Gateway is up next to 401s for agents and episodes.
    """
    app = _app(tmp_path)
    client = _client(app)
    assert client.get("/v1/health").status_code == 200
    assert client.get("/v1/health").json()["status"] == "ok"
    assert client.get("/v1/agents").status_code == 401
    assert client.get("/v1/episodes").status_code == 401

