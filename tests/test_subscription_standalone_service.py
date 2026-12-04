from __future__ import annotations

import os
import subprocess
import sys

import pytest
import requests
from fastapi.testclient import TestClient

from subscription_service import control, settings
from subscription_service.main import app

client = TestClient(app)
TOKEN = "legacy-token-without-real-credentials"


def upstream_response(content: bytes = b'{"outbounds":[]}', status: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = content
    response.headers.update(
        {
            "Content-Type": "application/json",
            "Content-Length": str(len(content)),
            "Subscription-Userinfo": "upload=0; download=10; total=100",
            "Profile-Web-Page-Url": f"https://sub.example.com/sub/{TOKEN}",
            "Content-Encoding": "gzip",
        }
    )
    return response


def test_legacy_link_forwards_hwid_public_url_and_headers(monkeypatch):
    captured = {}

    def post(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return upstream_response()

    monkeypatch.setattr(settings, "PANEL_CONTROL_URL", "https://panel.internal")
    monkeypatch.setattr(settings, "CONTROL_SECRET", "control-secret")
    monkeypatch.setattr(control.requests, "post", post)
    response = client.get(
        f"/sub/{TOKEN}/",
        headers={
            "Host": "sub.example.com",
            "User-Agent": "Happ/1.0",
            "Accept": "application/json",
            "X-Hwid": "hwid-1",
            "X-Device-Os": "iOS",
            "X-Ver-Os": "26.0",
            "X-Device-Model": "iPhone",
            "X-Forwarded-For": "203.0.113.10",
        },
    )
    assert response.status_code == 200
    assert response.json() == {"outbounds": []}
    assert response.headers["subscription-userinfo"] == "upload=0; download=10; total=100"
    assert response.headers["profile-web-page-url"] == f"https://sub.example.com/sub/{TOKEN}"
    assert "content-encoding" not in response.headers
    assert captured["url"] == "https://panel.internal/internal/subscription/render"
    assert TOKEN not in captured["url"]
    payload = captured["json"]
    assert payload["token"] == TOKEN
    assert payload["x_hwid"] == "hwid-1"
    assert payload["x_device_os"] == "iOS"
    assert payload["x_ver_os"] == "26.0"
    assert payload["x_device_model"] == "iPhone"
    assert payload["client_ip"] == "203.0.113.10"
    assert payload["public_url"] == f"http://sub.example.com/sub/{TOKEN}/"
    assert captured["headers"]["X-Subscription-Control-Key"] == "control-secret"


@pytest.mark.parametrize(
    ("path", "operation", "extra"),
    [
        (f"/sub/{TOKEN}/info", "info", {}),
        (f"/sub/{TOKEN}/usage?start=2026-01-01&end=2026-02-01", "usage", {"start": "2026-01-01", "end": "2026-02-01"}),
        (f"/sub/{TOKEN}/v2ray-json", "render", {"client_type": "v2ray-json"}),
        (f"/sub/{TOKEN}/devices/7/revoke", "revoke", {"device_id": 7}),
    ],
)
def test_all_legacy_routes_use_control_api(monkeypatch, path, operation, extra):
    captured = {}

    def post(url, **kwargs):
        captured["url"] = url
        captured["payload"] = kwargs["json"]
        return upstream_response(b"{}")

    monkeypatch.setattr(settings, "PANEL_CONTROL_URL", "https://panel.internal")
    monkeypatch.setattr(settings, "CONTROL_SECRET", "control-secret")
    monkeypatch.setattr(control.requests, "post", post)
    response = client.get(path)
    assert response.status_code == 200
    assert captured["url"].endswith(f"/internal/subscription/{operation}")
    assert captured["payload"]["token"] == TOKEN
    for key, value in extra.items():
        assert captured["payload"][key] == value


def test_head_preserves_headers_without_body(monkeypatch):
    monkeypatch.setattr(settings, "PANEL_CONTROL_URL", "https://panel.internal")
    monkeypatch.setattr(settings, "CONTROL_SECRET", "control-secret")
    monkeypatch.setattr(control.requests, "post", lambda *args, **kwargs: upstream_response(b"secret-body"))
    response = client.head(f"/sub/{TOKEN}")
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["subscription-userinfo"]


def test_legacy_links_can_be_disabled(monkeypatch):
    monkeypatch.setattr(settings, "LEGACY_LINK_ENABLED", False)
    response = client.get(f"/sub/{TOKEN}")
    assert response.status_code == 404


def test_control_failure_does_not_leak_panel_address(monkeypatch):
    monkeypatch.setattr(settings, "PANEL_CONTROL_URL", "https://panel.internal")
    monkeypatch.setattr(settings, "CONTROL_SECRET", "control-secret")

    def fail(*args, **kwargs):
        raise requests.ConnectionError("https://panel.internal must not leak")

    monkeypatch.setattr(control.requests, "post", fail)
    response = client.get(f"/sub/{TOKEN}")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "15"
    assert b"panel.internal" not in response.content


def test_standalone_import_does_not_load_panel_database():
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        ["/tmp/npvpn-test-deps", os.path.dirname(os.path.dirname(__file__))]
    )
    code = (
        "import sys; import subscription_service.main; "
        "assert 'app.db' not in sys.modules; "
        "assert 'app.xray' not in sys.modules; print('isolated')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.stdout.strip() == "isolated"
