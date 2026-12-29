"""Read-model аналитики трафика устройств для страницы подписки."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import func

from app.db.models import CascadeRoute, Node, NodeDeviceUsage, UserDevice

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def resolve_analytics_period(start: str = "", end: str = "") -> tuple[datetime, datetime]:
    """Разобрать календарный диапазон; конец YYYY-MM-DD включается целиком."""
    now = datetime.now(UTC)
    try:
        start_at = _parse_datetime(start) if start else now - timedelta(days=30)
        if not end:
            end_at = now
        else:
            end_at = _parse_datetime(end)
            if _DATE_ONLY.fullmatch(end):
                end_at += timedelta(days=1)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid date range or format") from exc
    if end_at <= start_at:
        raise HTTPException(status_code=400, detail="Start date must be before end date")
    return start_at, end_at


def get_device_analytics(db, user_id: int, start: str = "", end: str = "") -> dict:
    start_at, end_at = resolve_analytics_period(start, end)
    devices = db.query(UserDevice).filter(UserDevice.user_id == user_id).order_by(UserDevice.id).all()
    device_by_id = {int(device.id): device for device in devices}
    if not device_by_id:
        return {
            "devices": [],
            "rows": [],
            "total_traffic": 0,
            "start": start_at.isoformat(),
            "end": end_at.isoformat(),
        }

    usages = (
        db.query(
            NodeDeviceUsage.device_id,
            NodeDeviceUsage.node_id,
            func.sum(NodeDeviceUsage.used_traffic).label("used_traffic"),
        )
        .filter(
            NodeDeviceUsage.device_id.in_(device_by_id),
            NodeDeviceUsage.created_at >= start_at.replace(tzinfo=None),
            NodeDeviceUsage.created_at < end_at.replace(tzinfo=None),
        )
        .group_by(NodeDeviceUsage.device_id, NodeDeviceUsage.node_id)
        .all()
    )
    nodes = {int(node.id): str(node.name) for node in db.query(Node).all()}
    routes = db.query(CascadeRoute).all()
    entries_by_exit: dict[int, set[str]] = {}
    entry_node_ids = {int(route.entry_node_id) for route in routes}
    for route in routes:
        entry_name = nodes.get(int(route.entry_node_id))
        if entry_name:
            entries_by_exit.setdefault(int(route.exit_node_id), set()).add(entry_name)

    rows = []
    for usage in usages:
        used = int(usage.used_traffic or 0)
        if used <= 0:
            continue
        device = device_by_id[int(usage.device_id)]
        node_id = int(usage.node_id) if usage.node_id is not None else None
        # Cascade-счётчик на входной ноде не прибавляем к выходному: это двойной
        # учёт одного соединения. Прямой трафик входной cascade-ноды по общему
        # per-user counter отделить невозможно, поэтому он не выдумывается.
        if node_id in entry_node_ids:
            continue
        entry_names = sorted(entries_by_exit.get(node_id, ())) if node_id is not None else []
        if entry_names:
            # На выходной ноде измеряется один поток. Если к ней ведут несколько
            # входов, counters Xray не различают их: показываем варианты одной строкой,
            # а не копируем байты в каждую входную ноду.
            node_name = " / ".join(entry_names)
            ambiguous = len(entry_names) > 1
        else:
            node_name = nodes.get(node_id, "Локальная нода" if node_id is None else "Удалённая нода")
            ambiguous = False
        rows.append(
            {
                "device_id": int(device.id),
                "device_name": device.name or device.device_model or f"Устройство #{device.id}",
                "device_model": device.device_model or "Неизвестная модель",
                "node_id": node_id,
                "node_name": node_name,
                "used_traffic": used,
                "cascade": bool(entry_names),
                "cascade_ambiguous": ambiguous,
            }
        )
    rows.sort(key=lambda row: (row["device_name"].casefold(), row["node_name"].casefold()))
    return {
        "devices": [
            {
                "id": int(device.id),
                "name": device.name or "",
                "device_model": device.device_model or "Неизвестная модель",
            }
            for device in devices
        ],
        "rows": rows,
        "total_traffic": sum(row["used_traffic"] for row in rows),
        "start": start_at.isoformat(),
        "end": end_at.isoformat(),
    }
