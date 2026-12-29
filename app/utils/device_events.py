"""Device lifecycle events в существующий WEBHOOK_ADDRESS канал панели."""

from typing import Any

from app.utils.notification import DeviceNotification, Notification, notify

_ACTIONS = {
    "device.created": Notification.Type.device_created,
    "device.updated": Notification.Type.device_updated,
    "device.deleted": Notification.Type.device_deleted,
}


def device_snapshot(device: Any) -> dict[str, Any]:
    """Единый публичный projection для GET и webhook; приватные identity исключены."""
    return {
        "id": int(device.id),
        "name": getattr(device, "name", None) or "",
        "status": str(device.status),
        "device_model": device.device_model or "Неизвестная модель",
        "device_os": device.device_os or "Неизвестно",
        "ver_os": device.ver_os or "",
        "user_agent": device.user_agent or "",
    }


def emit_device_change(event: str, user_id: int, device: Any) -> None:
    snapshot = device if isinstance(device, dict) else device_snapshot(device)
    notify(
        DeviceNotification(
            action=_ACTIONS[event],
            user_id=int(user_id),
            device=snapshot,
        )
    )
