from __future__ import annotations

import importlib.util
import sys
import types
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

# Модели импортируют app.models.user → share; тестовый пакет app.subscription
# намеренно облегчён, поэтому реальный share здесь подменяется до загрузки моделей.
_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app.db.base import Base
from app.db.models import CascadeRoute, Node, NodeDeviceUsage, User, UserDevice
from app.subscription.device_analytics import get_device_analytics
from app.subscription.user_info import devices_json

if sys.modules.get("app.subscription.share") is _share_stub:
    del sys.modules["app.subscription.share"]

_ROOT = Path(__file__).parent.parent


def load_integration():
    name = "device_integration_under_test"
    spec = importlib.util.spec_from_file_location(name, _ROOT / "app/routers/device_integration.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec.loader
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(
            [
                User(id=1, username="first"),
                User(id=2, username="second"),
                UserDevice(id=11, user_id=1, hwid="hwid-1", device_model="iPhone"),
                UserDevice(id=22, user_id=2, hwid="hwid-2", device_model="Pixel"),
                Node(id=100, name="Direct", address="127.0.0.1", port=1, api_port=2),
                Node(id=200, name="🇩🇪 Германия (Франкфурт)", address="127.0.0.2", port=1, api_port=2),
                Node(id=201, name="Germany (exit)", address="127.0.0.3", port=1, api_port=2),
            ]
        )
        session.commit()
        yield session
    engine.dispose()


def test_integration_resolves_username_to_panel_user_id(db, monkeypatch):
    integration = load_integration()
    monkeypatch.setattr(integration, "INTEGRATION_API_TOKEN", "integration-secret")
    app = FastAPI()
    app.include_router(integration.router)
    app.dependency_overrides[integration.get_db] = lambda: db
    client = TestClient(app)

    response = client.get(
        "/api/integration/v1/users/by-username/first",
        headers={"Authorization": "Bearer integration-secret"},
    )
    assert response.status_code == 200
    assert response.json() == {"user_id": 1, "username": "first"}

    response = client.get(
        "/api/integration/v1/users/by-username/missing",
        headers={"Authorization": "Bearer integration-secret"},
    )
    assert response.status_code == 404


def test_integration_auth_rename_and_ownership(db, monkeypatch):

    integration = load_integration()
    monkeypatch.setattr(integration, "INTEGRATION_API_TOKEN", "integration-secret")
    with pytest.raises(HTTPException) as error:
        integration.authorize_integration("Bearer wrong")
    assert error.value.status_code == 403
    integration.authorize_integration("Bearer integration-secret")
    events = []
    monkeypatch.setattr(integration, "emit_device_change", lambda *args: events.append(args))

    result = integration.rename_device(1, 11, integration.DeviceRenameRequest(name="  iPhone   Ивана  "), db)
    assert result["name"] == "iPhone Ивана"
    assert result["device_model"] == "iPhone"
    assert "hwid" not in result and "vless_uuid" not in result
    assert db.get(UserDevice, 11).vless_uuid is None
    assert events[-1][0] == "device.updated" and events[-1][1] == 1

    with pytest.raises(HTTPException) as error:
        integration.rename_device(1, 22, integration.DeviceRenameRequest(name="Чужой"), db)
    assert error.value.status_code == 404
    assert db.get(UserDevice, 22).name is None

    reset = integration.rename_device(1, 11, integration.DeviceRenameRequest(name="   "), db)
    assert reset["name"] == "" and db.get(UserDevice, 11).name is None


def test_integration_delete_unlinks_device_and_emits_existing_event(db, monkeypatch):
    integration = load_integration()
    events = []
    monkeypatch.setattr(integration.crud, "_emit_device_change", lambda *args: events.append(args))
    device = db.get(UserDevice, 11)
    device.status = "active"
    db.commit()

    assert integration.delete_device(1, 11, db) is None
    assert db.get(UserDevice, 11).status == "unlinked"
    assert integration.list_devices(1, db) == {"devices": []}
    assert events[-1][0] == "device.deleted" and events[-1][1] == 1
    assert events[-1][2]["id"] == 11 and events[-1][2]["status"] == "unlinked"

    with pytest.raises(HTTPException) as error:
        integration.delete_device(1, 11, db)
    assert error.value.status_code == 404

    with pytest.raises(HTTPException) as error:
        integration.delete_device(1, 22, db)
    assert error.value.status_code == 404
    assert db.get(UserDevice, 22).status != "unlinked"


def test_integration_disabled_and_name_validation(db, monkeypatch):
    integration = load_integration()
    monkeypatch.setattr(integration, "INTEGRATION_API_TOKEN", "")
    with pytest.raises(HTTPException) as error:
        integration.authorize_integration("")
    assert error.value.status_code == 404
    monkeypatch.setattr(integration, "INTEGRATION_API_TOKEN", "secret")
    with pytest.raises(HTTPException) as error:
        integration.rename_device(1, 11, integration.DeviceRenameRequest(name="bad\u0000name"), db)
    assert error.value.status_code == 422
    with pytest.raises(HTTPException) as error:
        integration.rename_device(1, 11, integration.DeviceRenameRequest(name="x" * 65), db)
    assert error.value.status_code == 422


def test_devices_json_contains_safe_custom_name():
    device = UserDevice(id=11, user_id=1, hwid="secret-hwid", device_model="iPhone", name="<b>Мой</b>")
    payload = devices_json([device])
    assert '"name": "<b>Мой</b>"' not in payload
    assert "\\u003cb\\u003eМой\\u003c/b\\u003e" in payload
    assert "secret-hwid" not in payload


def test_device_stats_accumulate_current_and_previous_without_legacy(db, monkeypatch):
    share = types.ModuleType("app.subscription.share")
    share.generate_v2ray_links = lambda *_args, **_kwargs: []
    monkeypatch.setitem(sys.modules, "app.subscription.share", share)
    from app.jobs import record_usages

    @contextmanager
    def get_db():
        yield db

    monkeypatch.setattr(record_usages, "GetDB", get_db)
    params = [
        {"uid": 1, "device_id": 11, "value": 100},
        {"uid": 1, "device_id": None, "value": 999},
    ]
    record_usages.record_device_stats(params, 100, 1.5)
    record_usages.record_device_stats([{"uid": 1, "device_id": 11, "value": 50}], 100, 1.5)
    row = db.query(NodeDeviceUsage).one()
    assert row.device_id == 11 and row.node_id == 100
    assert row.used_traffic == 225
    assert row.created_at.minute == 0


def test_direct_and_cascade_analytics_use_exit_usage_once(db):
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0, tzinfo=None)
    db.add(CascadeRoute(entry_node_id=200, exit_node_id=201, entry_inbound_tag="entry", cascade_inbound_tag="exit"))
    db.add_all(
        [
            NodeDeviceUsage(device_id=11, node_id=100, created_at=now, used_traffic=100),
            NodeDeviceUsage(device_id=11, node_id=201, created_at=now, used_traffic=250),
            NodeDeviceUsage(device_id=11, node_id=200, created_at=now, used_traffic=999),
            NodeDeviceUsage(device_id=22, node_id=100, created_at=now, used_traffic=500),
            NodeDeviceUsage(device_id=11, node_id=100, created_at=now - timedelta(days=60), used_traffic=700),
        ]
    )
    db.commit()
    result = get_device_analytics(db, 1, now.date().isoformat(), now.date().isoformat())
    assert result["total_traffic"] == 350
    assert len(result["rows"]) == 2
    cascade = next(row for row in result["rows"] if row["node_id"] == 201)
    assert cascade["node_name"] == "🇩🇪 Германия (Франкфурт)"
    assert cascade["used_traffic"] == 250 and cascade["cascade"] is True
    assert all(row["node_id"] != 200 for row in result["rows"])


def test_shared_exit_is_not_duplicated_between_entries(db):
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0, tzinfo=None)
    db.add(Node(id=202, name="Second entry", address="127.0.0.4", port=1, api_port=2))
    db.add_all(
        [
            CascadeRoute(entry_node_id=200, exit_node_id=201, entry_inbound_tag="a", cascade_inbound_tag="x"),
            CascadeRoute(entry_node_id=202, exit_node_id=201, entry_inbound_tag="b", cascade_inbound_tag="x"),
            NodeDeviceUsage(device_id=11, node_id=201, created_at=now, used_traffic=250),
        ]
    )
    db.commit()
    result = get_device_analytics(db, 1, now.date().isoformat(), now.date().isoformat())
    assert len(result["rows"]) == 1 and result["total_traffic"] == 250
    assert result["rows"][0]["cascade_ambiguous"] is True
    assert "Second entry" in result["rows"][0]["node_name"]


def test_analytics_rejects_invalid_or_reversed_dates(db):
    with pytest.raises(HTTPException) as error:
        get_device_analytics(db, 1, "not-a-date", "2026-01-01")
    assert error.value.status_code == 400
    with pytest.raises(HTTPException) as error:
        get_device_analytics(db, 1, "2026-02-02", "2026-01-01")
    assert error.value.status_code == 400
