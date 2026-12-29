from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest
from fastapi.encoders import jsonable_encoder
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app.db import crud
from app.db.base import Base
from app.db.models import User, UserDevice
from app.models.user import UserDeviceUpdate
from app.utils import device_events, notification

if sys.modules.get("app.subscription.share") is _share_stub:
    del sys.modules["app.subscription.share"]


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(
            [
                User(id=1, username="first"),
                UserDevice(id=11, user_id=1, hwid="existing", device_model="iPhone", status="active"),
            ]
        )
        session.commit()
        yield session
    engine.dispose()


def test_device_event_uses_existing_webhook_queue_and_excludes_private_identity(monkeypatch):
    monkeypatch.setattr(notification, "WEBHOOK_ADDRESS", ["https://bot.example.test/webhook"])
    notification.queue.clear()
    device = SimpleNamespace(
        id=11,
        name="iPhone Ивана",
        status="active",
        device_model="iPhone",
        device_os="iOS",
        ver_os="18.0",
        user_agent="Happ",
        hwid="private-hwid",
        vless_uuid="private-uuid",
        last_ip="192.0.2.1",
    )
    device_events.emit_device_change("device.created", 1, device)
    message = notification.queue.popleft()
    payload = jsonable_encoder(message)
    assert payload["action"] == "device_created" and payload["user_id"] == 1
    assert payload["device"]["name"] == "iPhone Ивана" and payload["event_id"]
    assert payload["enqueued_at"] and payload["tries"] == 0
    serialized = str(payload)
    assert "private-hwid" not in serialized and "private-uuid" not in serialized and "192.0.2.1" not in serialized


def test_existing_notification_retry_preserves_device_event_id(monkeypatch):
    monkeypatch.setattr(
        sys.modules["app"],
        "app",
        SimpleNamespace(on_event=lambda *_args, **_kwargs: lambda fn: fn),
        raising=False,
    )
    from app.jobs import send_notifications

    monkeypatch.setattr(notification, "WEBHOOK_ADDRESS", ["https://bot.example.test/webhook"])
    monkeypatch.setattr(send_notifications, "send", lambda _data: False)
    notification.queue.clear()
    snapshot = {
        "id": 11,
        "name": "",
        "status": "unlinked",
        "device_model": "iPhone",
        "device_os": "iOS",
        "ver_os": "",
        "user_agent": "Happ",
    }
    device_events.emit_device_change("device.deleted", 1, snapshot)
    event_id = notification.queue[0].event_id
    send_notifications.send_notifications()
    assert len(notification.queue) == 1
    delivery = notification.queue[0]
    assert delivery.tries == 1 and delivery.event_id == event_id


def test_device_event_disabled_with_existing_webhook_channel(monkeypatch):
    monkeypatch.setattr(notification, "WEBHOOK_ADDRESS", [])
    notification.queue.clear()
    device_events.emit_device_change("device.updated", 1, {})
    assert not notification.queue


def test_crud_emits_only_real_device_lifecycle_changes(db, monkeypatch):
    events = []
    monkeypatch.setattr(crud, "_emit_device_change", lambda *args: events.append(args))
    user = db.get(User, 1)

    crud.register_subscription_device(db, user, "existing", None, None, None, None, hard_mode=False)
    assert events == []

    crud.register_subscription_device(db, user, "new-device", "Windows", "11", "PC", "Incy", hard_mode=False)
    assert events[-1][0] == "device.created"
    new_id = events[-1][2]["id"]

    crud.unlink_user_device(db, db.get(UserDevice, new_id))
    assert events[-1][0] == "device.deleted" and events[-1][2]["status"] == "unlinked"
    count = len(events)
    crud.unlink_user_device(db, db.get(UserDevice, new_id))
    assert len(events) == count

    crud.register_subscription_device(db, user, "new-device", "Windows", "11", "PC", "Incy", hard_mode=False)
    assert events[-1][0] == "device.created"

    device = db.get(UserDevice, 11)
    crud.update_user_device(db, device, UserDeviceUpdate(device_model="iPhone Pro"))
    assert events[-1][0] == "device.updated" and events[-1][2]["device_model"] == "iPhone Pro"
    crud.revoke_user_device(db, device)
    assert events[-1][0] == "device.deleted" and events[-1][2]["status"] == "revoked"
