"""Read-model аналитики трафика устройств для страницы подписки."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import selectinload

from app.db.models import CascadeRoute, Node, NodeDeviceUsage, ProxyInbound, UserDevice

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
    node_rows = db.query(Node).options(selectinload(Node.inbounds).selectinload(ProxyInbound.hosts)).all()
    remarks_by_node: dict[int, set[str]] = {}
    remarks_by_inbound: dict[str, set[str]] = {}
    for node in node_rows:
        node_id = int(node.id)
        remarks_by_node[node_id] = set()
        for inbound in node.inbounds:
            remarks = {host.remark.strip() for host in inbound.hosts if host.remark and host.remark.strip()}
            remarks_by_inbound.setdefault(str(inbound.tag), set()).update(remarks)
            remarks_by_node[node_id].update(remarks)

    routes = db.query(CascadeRoute).all()
    entries_by_exit: dict[int, set[str]] = {}
    for route in routes:
        entry_id = int(route.entry_node_id)
        # Публичный remark именно Entry-inbound'а. Node.name и служебные
        # BS/владельческие названия в subscription API не возвращаются.
        entry_names = remarks_by_inbound.get(str(route.entry_inbound_tag), set())
        if not entry_names:
            entry_names = {f"Локация #{entry_id}"}
        entries_by_exit.setdefault(int(route.exit_node_id), set()).update(entry_names)

    rows = []
    for usage in usages:
        used = int(usage.used_traffic or 0)
        if used <= 0:
            continue
        device = device_by_id[int(usage.device_id)]
        node_id = int(usage.node_id) if usage.node_id is not None else None
        entry_names = sorted(entries_by_exit.get(node_id, ())) if node_id is not None else []
        if entry_names:
            # Строка содержит трафик Exit (node_id), но показывает только
            # публичные remark Entry-хостов. Общий Exit не дублируется.
            node_name = " / ".join(entry_names)
            ambiguous = len(entry_names) > 1
        else:
            direct_names = remarks_by_node.get(node_id, set()) if node_id is not None else set()
            node_name = (
                " / ".join(sorted(direct_names))
                if direct_names
                else ("Локальная нода" if node_id is None else f"Локация #{node_id}")
            )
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
