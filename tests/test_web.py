from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app


def test_page_only_runs_its_own_scripts(client: TestClient) -> None:
    page = client.get("/")
    policy = page.headers["content-security-policy"]
    assert "script-src 'self';" in policy and "unsafe" not in policy and "connect-src 'self';" in policy
    assert "<script>" not in page.text and " style=" not in page.text and " onclick=" not in page.text
    for name in ("app.js", "style.css"):
        assert client.get(f"/static/{name}").status_code == 200
        assert f"/static/{name}" in page.text
    script = client.get("/static/app.js").text
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert unsafe not in script
    assert client.get("/static/../config.py").status_code == 404
    assert client.get("/ui-config").json() == {"issuer": None, "client_id": None}


def test_company_sign_in_is_offered_when_set_up(settings) -> None:
    changes = {
        "oidc_issuer": "https://login.example.test/acme/v2.0", "oidc_audience": "app-id",
        "oidc_client_id": "app-id", "oidc_tenants": "x:acme",
    }
    with TestClient(create_app(settings.model_copy(update=changes))) as c:
        assert c.get("/ui-config").json()["client_id"] == "app-id"
        policy = c.get("/").headers["content-security-policy"]
        assert "connect-src 'self' https://login.example.test;" in policy
