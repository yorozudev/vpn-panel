"""Приватный Control API для отдельно развёрнутого subscription service.

Токены передаются только в JSON-теле POST, а не в URL: служебные access-логи не
должны становиться копией всех публичных ссылок подписок. Аутентификация отдельная
от административного JWT и от подписи пользовательских subscription tokens.
"""

from __future__ import annotations

import hmac
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import selectinload

from app.db import Session, User, get_db
from app.db.crud import ensure_subscription_token
from app.dependencies import get_validated_sub
from app.routers.subscription import (
    revoke_subscription_device,
    user_get_analytics,
    user_get_usage,
    user_subscription,
    user_subscription_devices,
    user_subscription_info,
    user_subscription_with_client_type,
)
from config import SUBSCRIPTION_CONTROL_SECRET, XRAY_SUBSCRIPTION_PATH

router = APIRouter(prefix="/internal/subscription", include_in_schema=False)

ClientType = Literal["sing-box", "clash-meta", "clash", "outline", "v2ray", "v2ray-json", "incy"]


class CatalogRequest(BaseModel):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=200, ge=1, le=500)


class ControlRequest(BaseModel):
    token: str = Field(min_length=1, max_length=4096)
    client_type: ClientType | None = None
    user_agent: str = Field(default="", max_length=4096)
    accept: str = Field(default="", max_length=2048)
    x_hwid: str | None = Field(default=None, max_length=256)
    x_device_os: str | None = Field(default=None, max_length=256)
    x_ver_os: str | None = Field(default=None, max_length=256)
    x_device_model: str | None = Field(default=None, max_length=512)
    client_ip: str | None = Field(default=None, max_length=2048)
    public_url: str | None = Field(default=None, max_length=8192)
    start: str = Field(default="", max_length=128)
    end: str = Field(default="", max_length=128)
    device_id: int | None = Field(default=None, gt=0)


def authorize_control(x_subscription_control_key: str = Header(default="")) -> None:
    # Без настроенного секрета endpoint не существует для внешнего наблюдателя.
    if not SUBSCRIPTION_CONTROL_SECRET:
        raise HTTPException(status_code=404, detail="Not Found")
    if not hmac.compare_digest(x_subscription_control_key, SUBSCRIPTION_CONTROL_SECRET):
        raise HTTPException(status_code=403, detail="Forbidden")


def _header_value(value: str | None) -> bytes:
    return str(value or "").encode("latin-1", errors="ignore")


def build_original_request(payload: ControlRequest) -> Request:
    """Восстановить публичный URL/IP для существующих subscription-заголовков и HWID."""
    fallback_path = f"/{XRAY_SUBSCRIPTION_PATH}/{payload.token}"
    public = urlsplit(payload.public_url or "")
    scheme = public.scheme if public.scheme in {"http", "https"} else "https"
    host = public.netloc or "subscription.invalid"
    path = public.path or fallback_path
    query = public.query.encode("ascii", errors="ignore")
    headers = {
        "host": host,
        "user-agent": payload.user_agent,
        "accept": payload.accept,
    }
    if payload.client_ip:
        headers["x-forwarded-for"] = payload.client_ip
    for name in ("x-hwid", "x-device-os", "x-ver-os", "x-device-model"):
        value = getattr(payload, name.replace("-", "_"))
        if value is not None:
            headers[name] = value
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": scheme,
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query,
        "root_path": "",
        "headers": [(name.encode("ascii"), _header_value(value)) for name, value in headers.items()],
        "client": ((payload.client_ip or "127.0.0.1").split(",")[0].strip(), 0),
        "server": (host.split(":", 1)[0], 443 if scheme == "https" else 80),
    }
    return Request(scope)


def _run_background(response: Response, tasks: BackgroundTasks) -> None:
    """Выполнить синхронные post-response tasks при прямом вызове subscription router."""
    for task in tasks.tasks:
        if task.is_async:
            raise RuntimeError("Async subscription background task requires ASGI execution")
        task.func(*task.args, **task.kwargs)
    tasks.tasks.clear()


def _isoformat(value) -> str | None:
    return value.isoformat() if value is not None else None


@router.post("/catalog")
def control_catalog(
    payload: CatalogRequest,
    db: Session = Depends(get_db),
    _: None = Depends(authorize_control),
):
    """Отдать read-model для реплики, не экспортируя UUID и административные секреты.

    Каталог нужен только фоновой синхронизации. Сами конфиги по-прежнему создаются
    существующими subscription-функциями панели, поэтому TTL/ротация UUID здесь не
    дублируются и не меняются.
    """
    total = db.query(User).count()
    users = (
        db.query(User)
        .options(selectinload(User.devices))
        .order_by(User.id)
        .offset(payload.offset)
        .limit(payload.limit)
        .all()
    )
    entries = []
    for dbuser in users:
        ensure_subscription_token(db, dbuser)
        devices = [
            {
                "id": device.id,
                "hwid": device.hwid,
                "device_os": device.device_os,
                "ver_os": device.ver_os,
                "device_model": device.device_model,
                "name": device.name,
                "user_agent": device.user_agent,
                "vless_uuid_expires_at": _isoformat(device.vless_uuid_expires_at),
            }
            for device in dbuser.devices
            if device.status == "active"
        ]
        entries.append({"token": dbuser.subscription_token, "devices": devices})
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "offset": payload.offset,
        "limit": payload.limit,
        "total": total,
        "users": entries,
    }


@router.post("/render")
def control_render(
    payload: ControlRequest,
    db: Session = Depends(get_db),
    _: None = Depends(authorize_control),
) -> Response:
    request = build_original_request(payload)
    tasks = BackgroundTasks()
    if payload.client_type:
        response = user_subscription_with_client_type(
            request=request,
            token=payload.token,
            client_type=payload.client_type,
            db=db,
            user_agent=payload.user_agent,
            x_hwid=payload.x_hwid,
            x_device_os=payload.x_device_os,
            x_ver_os=payload.x_ver_os,
            x_device_model=payload.x_device_model,
        )
    else:
        response = user_subscription(
            request=request,
            token=payload.token,
            background_tasks=tasks,
            db=db,
            user_agent=payload.user_agent,
            x_hwid=payload.x_hwid,
            x_device_os=payload.x_device_os,
            x_ver_os=payload.x_ver_os,
            x_device_model=payload.x_device_model,
        )
    _run_background(response, tasks)
    return response


@router.post("/info")
def control_info(
    payload: ControlRequest,
    db: Session = Depends(get_db),
    _: None = Depends(authorize_control),
):
    dbuser = get_validated_sub(payload.token, db)
    return user_subscription_info(dbuser=dbuser, db=db)


@router.post("/usage")
def control_usage(
    payload: ControlRequest,
    db: Session = Depends(get_db),
    _: None = Depends(authorize_control),
):
    dbuser = get_validated_sub(payload.token, db)
    return user_get_usage(dbuser=dbuser, start=payload.start, end=payload.end, db=db)


@router.post("/devices")
def control_devices(
    payload: ControlRequest,
    db: Session = Depends(get_db),
    _: None = Depends(authorize_control),
):
    dbuser = get_validated_sub(payload.token, db)
    return user_subscription_devices(dbuser=dbuser, db=db)


@router.post("/analytics")
def control_analytics(
    payload: ControlRequest,
    db: Session = Depends(get_db),
    _: None = Depends(authorize_control),
):
    dbuser = get_validated_sub(payload.token, db)
    return user_get_analytics(dbuser=dbuser, start=payload.start, end=payload.end, db=db)


@router.post("/revoke")
def control_revoke(
    payload: ControlRequest,
    db: Session = Depends(get_db),
    _: None = Depends(authorize_control),
) -> Response:
    if payload.device_id is None:
        raise HTTPException(status_code=422, detail="device_id is required")
    return revoke_subscription_device(
        request=build_original_request(payload),
        token=payload.token,
        device_id=payload.device_id,
        db=db,
    )
