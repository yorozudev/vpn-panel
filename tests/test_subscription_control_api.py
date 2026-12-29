from __future__ import annotations

import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException, Response

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

# Не импортируем app.routers.__init__: unit-тесту нужен только Control API, а не вся панель.
_routers_stub = types.ModuleType("app.routers")
_routers_stub.__path__ = [str(Path(__file__).parent.parent / "app" / "routers")]
sys.modules["app.routers"] = _routers_stub
_subscription_router_stub = types.ModuleType("app.routers.subscription")
for _name in (
    "revoke_subscription_device",
    "user_get_analytics",
    "user_get_usage",
    "user_subscription",
    "user_subscription_devices",
    "user_subscription_info",
    "user_subscription_with_client_type",
):
    setattr(_subscription_router_stub, _name, MagicMock())
sys.modules["app.routers.subscription"] = _subscription_router_stub

from app.routers import subscription_control as control
from app.utils.client_ip import get_client_ip


def payload(**updates):
    base = control.ControlRequest(
        token="legacy-token",
        user_agent="Happ/1.0",
        accept="application/json",
        x_hwid="hwid-1",
        client_ip="203.0.113.10",
        public_url="https://sub.example.com/sub/legacy-token?from=client",
    )
    return base.model_copy(update=updates)


def test_original_request_preserves_public_url_ip_and_device_headers():
    request = control.build_original_request(payload())
    assert str(request.url) == "https://sub.example.com/sub/legacy-token?from=client"
    assert get_client_ip(request) == "203.0.113.10"
    assert request.headers["x-hwid"] == "hwid-1"
    assert request.headers["user-agent"] == "Happ/1.0"
    assert request.headers["accept"] == "application/json"


def test_control_secret_is_independent_and_required(monkeypatch):
    monkeypatch.setattr(control, "SUBSCRIPTION_CONTROL_SECRET", "")
    with pytest.raises(HTTPException) as disabled:
        control.authorize_control("")
    assert disabled.value.status_code == 404

    monkeypatch.setattr(control, "SUBSCRIPTION_CONTROL_SECRET", "independent-secret")
    with pytest.raises(HTTPException) as forbidden:
        control.authorize_control("wrong")
    assert forbidden.value.status_code == 403
    control.authorize_control("independent-secret")


def test_render_reuses_legacy_token_and_runs_background(monkeypatch):
    captured = {}
    background_called = []

    def fake_render(**kwargs):
        captured.update(kwargs)
        tasks = kwargs["background_tasks"]
        tasks.add_task(background_called.append, "done")
        return Response(content=b"subscription", media_type="application/json")

    monkeypatch.setattr(control, "user_subscription", fake_render)
    response = control.control_render(payload(), db=object(), _=None)
    assert response.body == b"subscription"
    assert captured["token"] == "legacy-token"
    assert captured["x_hwid"] == "hwid-1"
    assert captured["user_agent"] == "Happ/1.0"
    assert str(captured["request"].url).startswith("https://sub.example.com/")
    assert background_called == ["done"]


def test_explicit_client_type_uses_existing_renderer(monkeypatch):
    captured = {}

    def fake_render(**kwargs):
        captured.update(kwargs)
        return Response(content=b"json")

    monkeypatch.setattr(control, "user_subscription_with_client_type", fake_render)
    response = control.control_render(payload(client_type="v2ray-json"), db=object(), _=None)
    assert response.body == b"json"
    assert captured["client_type"] == "v2ray-json"
    assert captured["token"] == "legacy-token"


def test_info_usage_and_revoke_delegate_to_current_logic(monkeypatch):
    marker = object()
    monkeypatch.setattr(control, "get_validated_sub", lambda token, db: marker)
    monkeypatch.setattr(control, "user_subscription_info", lambda dbuser, db: {"dbuser": dbuser})
    assert control.control_info(payload(), db=object(), _=None) == {"dbuser": marker}

    monkeypatch.setattr(control, "user_get_usage", lambda **kwargs: {"usages": [], "username": "u"})
    assert control.control_usage(payload(start="2026-01-01"), db=object(), _=None)["username"] == "u"

    monkeypatch.setattr(control, "user_subscription_devices", lambda **kwargs: {"devices": [{"id": 7, "name": "Mac"}]})
    assert control.control_devices(payload(), db=object(), _=None)["devices"][0]["name"] == "Mac"

    monkeypatch.setattr(control, "user_get_analytics", lambda **kwargs: {"rows": [], "total_traffic": 0})
    assert control.control_analytics(payload(start="2026-01-01"), db=object(), _=None)["total_traffic"] == 0

    captured = {}

    def fake_revoke(**kwargs):
        captured.update(kwargs)
        return Response(status_code=204)

    monkeypatch.setattr(control, "revoke_subscription_device", fake_revoke)
    response = control.control_revoke(payload(device_id=7), db=object(), _=None)
    assert response.status_code == 204
    assert captured["device_id"] == 7
    assert captured["token"] == "legacy-token"


def test_revoke_requires_device_id():
    with pytest.raises(HTTPException) as exc:
        control.control_revoke(payload(), db=object(), _=None)
    assert exc.value.status_code == 422


def test_catalog_contains_tokens_and_active_device_metadata_only(monkeypatch):
    expires = datetime(2026, 1, 2, tzinfo=UTC)
    active = types.SimpleNamespace(
        id=7,
        hwid="hwid-1",
        device_os="iOS",
        ver_os="26.0",
        device_model="iPhone",
        name="iPhone Ивана",
        user_agent="Happ/1.0",
        status="active",
        vless_uuid="must-not-be-exported",
        vless_uuid_expires_at=expires,
    )
    revoked = types.SimpleNamespace(status="revoked")
    user = types.SimpleNamespace(subscription_token="legacy-token", devices=[active, revoked])

    class Query:
        def count(self):
            return 1

        def options(self, *_args):
            return self

        def order_by(self, *_args):
            return self

        def offset(self, value):
            assert value == 0
            return self

        def limit(self, value):
            assert value == 200
            return self

        def all(self):
            return [user]

    monkeypatch.setattr(control, "ensure_subscription_token", lambda db, dbuser: dbuser)
    result = control.control_catalog(
        control.CatalogRequest(), db=types.SimpleNamespace(query=lambda model: Query()), _=None
    )

    assert result["total"] == 1
    assert result["users"] == [
        {
            "token": "legacy-token",
            "devices": [
                {
                    "id": 7,
                    "hwid": "hwid-1",
                    "device_os": "iOS",
                    "ver_os": "26.0",
                    "device_model": "iPhone",
                    "name": "iPhone Ивана",
                    "user_agent": "Happ/1.0",
                    "vless_uuid_expires_at": expires.isoformat(),
                }
            ],
        }
    ]
    assert "must-not-be-exported" not in str(result)


def test_catalog_backfills_missing_legacy_token(monkeypatch):
    user = types.SimpleNamespace(subscription_token=None, devices=[])
    monkeypatch.setattr(
        control,
        "ensure_subscription_token",
        lambda db, dbuser: setattr(dbuser, "subscription_token", "backfilled-token"),
    )

    class Query:
        def count(self):
            return 1

        def options(self, *_args):
            return self

        def order_by(self, *_args):
            return self

        def offset(self, *_args):
            return self

        def limit(self, *_args):
            return self

        def all(self):
            return [user]

    result = control.control_catalog(
        control.CatalogRequest(), db=types.SimpleNamespace(query=lambda model: Query()), _=None
    )
    assert result["users"][0]["token"] == "backfilled-token"
