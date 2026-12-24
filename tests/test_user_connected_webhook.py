from __future__ import annotations

import sys
import types
from contextlib import contextmanager
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.utils

_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app.db.base import Base  # noqa: E402
from app.db.models import User  # noqa: E402
from app.jobs import record_usages  # noqa: E402
from app.models.user import UserResponse  # noqa: E402
from app.utils import notification  # noqa: E402

if sys.modules.get("app.subscription.share") is _share_stub:
    del sys.modules["app.subscription.share"]

NOW = datetime(2026, 12, 24, 12, 0, 0)


def test_first_connected_payload_contains_panel_username():
    user = UserResponse.model_construct(username="test-user", proxies={}, inbounds={})

    event = notification.UserConnected(
        username=user.username,
        user=user,
    )

    assert event.action == notification.Notification.Type.user_connected
    assert event.username == "test-user"
    assert event.user.username == "test-user"
    assert "subscription_name" not in event.model_fields
    assert "source" not in event.model_fields
    assert "user_agent" not in event.model_fields


@pytest.mark.parametrize(
    ("online_at", "used_traffic", "reseted_usage", "has_history"),
    [
        (None, 0, 0, False),
        (NOW, 0, 0, True),
        (None, 1, 0, True),
        (None, 0, 1, True),
    ],
)
def test_only_brand_new_subscription_has_no_connection_history(online_at, used_traffic, reseted_usage, has_history):
    row = types.SimpleNamespace(
        online_at=online_at,
        used_traffic=used_traffic,
        reseted_usage=reseted_usage,
    )

    assert record_usages.has_connection_history(row) is has_history


@pytest.fixture
def connected_db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(User(id=1, username="test-user", created_at=NOW))
        db.commit()
        yield db


def _capture_events(monkeypatch, db):
    events = []

    @contextmanager
    def fake_getdb():
        yield db

    fake_report = types.SimpleNamespace(user_connected=lambda user: events.append(user))
    monkeypatch.setattr(record_usages, "GetDB", fake_getdb)
    monkeypatch.setattr(record_usages, "NOTIFY_USER_CONNECTED", True)
    monkeypatch.setattr(app.utils, "report", fake_report, raising=False)
    monkeypatch.setattr(
        record_usages.UserResponse,
        "model_validate",
        classmethod(lambda cls, user: user),
    )
    return events


def test_first_traffic_queues_event_only_for_never_connected_user(monkeypatch, connected_db):
    events = _capture_events(monkeypatch, connected_db)
    api_params = {
        7: [{"uid": 1, "value": 100}],
        None: [{"uid": 1, "value": 50}],
    }

    record_usages.notify_first_user_connections(api_params, {1})

    assert len(events) == 1
    assert events[0].username == "test-user"

    # После первого записанного трафика пользователь больше не является новым.
    record_usages.notify_first_user_connections(api_params, set())
    assert len(events) == 1


def test_existing_subscription_with_history_does_not_queue_event(monkeypatch, connected_db):
    events = _capture_events(monkeypatch, connected_db)

    record_usages.notify_first_user_connections({7: [{"uid": 1, "value": 100}]}, set())

    assert events == []


def test_disabled_first_connected_notification_does_not_open_db(monkeypatch):
    monkeypatch.setattr(record_usages, "NOTIFY_USER_CONNECTED", False)

    def unexpected_db():
        raise AssertionError("DB must not be opened while user_connected is disabled")

    monkeypatch.setattr(record_usages, "GetDB", unexpected_db)

    record_usages.notify_first_user_connections({1: [{"uid": 1, "value": 100}]}, {1})


def test_webhook_queue_error_does_not_escape_usage_job(monkeypatch, connected_db):
    _capture_events(monkeypatch, connected_db)

    def fail_to_queue(*_args, **_kwargs):
        raise RuntimeError("queue failed")

    monkeypatch.setattr(app.utils.report, "user_connected", fail_to_queue)

    record_usages.notify_first_user_connections({1: [{"uid": 1, "value": 100}]}, {1})
