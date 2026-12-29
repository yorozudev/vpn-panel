"""Независимый integration API для собственного бота и веб-кабинета.

Доступ выдаётся отдельным Bearer token. Здесь нет зависимости от npvpn Bot Access,
административного JWT, subscription token или публичного JavaScript.
"""

from __future__ import annotations

import hmac
import unicodedata

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.db import crud, get_db
from app.db.models import User, UserDevice
from app.utils.device_events import device_snapshot, emit_device_change
from config import INTEGRATION_API_TOKEN

router = APIRouter(prefix="/api/integration/v1", tags=["Integration"])


def authorize_integration(authorization: str = Header(default="")) -> None:
    if not INTEGRATION_API_TOKEN:
        raise HTTPException(status_code=404, detail="Not Found")
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer" or not hmac.compare_digest(token, INTEGRATION_API_TOKEN):
        raise HTTPException(status_code=403, detail="Forbidden")


def normalize_device_name(value: str) -> str | None:
    if any(unicodedata.category(char).startswith("C") for char in value):
        raise HTTPException(status_code=422, detail="Device name contains control characters")
    name = " ".join(value.split())
    if len(name) > 64:
        raise HTTPException(status_code=422, detail="Device name must contain at most 64 characters")
    return name or None


class DeviceRenameRequest(BaseModel):
    name: str = Field(default="", max_length=256)


def public_device(device: UserDevice) -> dict:
    return device_snapshot(device)


@router.get("/users/by-username/{username}")
def get_user_by_username(
    username: str,
    db: Session = Depends(get_db),
    _: None = Depends(authorize_integration),
):
    user = db.query(User).filter(User.username == username).first()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return {"user_id": int(user.id), "username": str(user.username)}


@router.get("/users/{user_id}/devices")
def list_devices(
    user_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(authorize_integration),
):
    user = db.query(User.id).filter(User.id == user_id).first()
    if user is None:
        raise HTTPException(status_code=404, detail="User not found")
    devices = (
        db.query(UserDevice)
        .filter(UserDevice.user_id == user_id, UserDevice.status.in_(("active", "limited")))
        .order_by(UserDevice.id)
        .all()
    )
    return {"devices": [public_device(device) for device in devices]}


@router.patch("/users/{user_id}/devices/{device_id}")
def rename_device(
    user_id: int,
    device_id: int,
    payload: DeviceRenameRequest,
    db: Session = Depends(get_db),
    _: None = Depends(authorize_integration),
):
    device = db.query(UserDevice).filter(UserDevice.id == device_id, UserDevice.user_id == user_id).first()
    if device is None:
        # Одинаковый ответ для чужого и несуществующего устройства.
        raise HTTPException(status_code=404, detail="Device not found")
    before = device_snapshot(device)
    setattr(device, "name", normalize_device_name(payload.name))
    db.commit()
    db.refresh(device)
    if before != device_snapshot(device):
        emit_device_change("device.updated", user_id, device)
    return public_device(device)


@router.delete("/users/{user_id}/devices/{device_id}", status_code=204)
def delete_device(
    user_id: int,
    device_id: int,
    db: Session = Depends(get_db),
    _: None = Depends(authorize_integration),
) -> None:
    user = db.query(User).filter(User.id == user_id).first()
    device = (
        db.query(UserDevice)
        .filter(
            UserDevice.id == device_id,
            UserDevice.user_id == user_id,
            UserDevice.status.in_(("active", "limited")),
        )
        .first()
    )
    if user is None or device is None:
        # Одинаковый ответ для чужого, уже удалённого и несуществующего устройства.
        raise HTTPException(status_code=404, detail="Device not found")
    crud.unlink_user_device(db, device, subscription_owner=user)
