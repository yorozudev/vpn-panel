import json
import math
from datetime import UTC, datetime
from uuid import UUID

from app.db import Session, crud
from app.db.models import User
from app.models.proxy import ProxyTypes
from app.models.user import UserResponse


def devices_json(devices) -> str:
    payload = json.dumps(
        [
            {
                "id": device.id,
                "status": device.status,
                "name": getattr(device, "name", None) or "",
                "device_model": device.device_model or "Неизвестная модель",
                "device_os": device.device_os or "Неизвестно",
                "ver_os": device.ver_os or "",
                "user_agent": device.user_agent or "",
            }
            for device in devices
        ],
        ensure_ascii=False,
    )
    # Device metadata is embedded in an HTML script element; keep it valid JSON.
    return payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def get_user_note(user: UserResponse, note_template: str) -> str:
    """Return note from SUB_CLIENT_NOTE with <days_left> and <tg_id> placeholders."""
    if not note_template:
        return ""
    note_template = note_template.replace("<tg_id>", user.username.split("_", 1)[0])
    expire_ts = int(user.expire or 0)
    if expire_ts <= 0:
        return note_template.replace("<days_left>", "0")
    now_ts = int(datetime.now(UTC).timestamp())
    seconds_left = max(0, expire_ts - now_ts)
    days_left = math.ceil(seconds_left / 86400)
    return note_template.replace("<days_left>", str(days_left))


def get_subscription_user_info(user: UserResponse) -> dict:
    """upload/download/total/expire для Happ: обычный расход и data_limit."""
    return {
        "upload": 0,
        "download": user.used_traffic,
        "total": user.data_limit if user.data_limit is not None else 0,
        "expire": user.expire if user.expire is not None else 0,
    }


def get_empty_subscription_user(user: UserResponse) -> UserResponse:
    return user.model_copy(update={"proxies": {}, "inbounds": {}})


def _apply_device_vless_credential(
    user: UserResponse,
    db: Session,
    dbuser: User,
    dbdevice,
) -> UserResponse:
    """Подставить UUID разрешённого HWID, не меняя остальные proxy-протоколы."""
    if dbdevice.hwid == crud.UNKNOWN_DEVICE_HWID or ProxyTypes.VLESS not in user.proxies:
        return user
    vless_proxy = user.proxies[ProxyTypes.VLESS]
    if not hasattr(vless_proxy, "model_copy"):
        # Совместимость с облегчёнными subscription-объектами внешних модулей.
        return user
    credential, change = crud.ensure_user_device_vless_uuid(db, dbdevice)
    if change != "unchanged":
        # Стартовые конфиги тоже содержат devices; этот вызов нужен для доступа
        # без ожидания перезапуска Xray. При ротации прежний UUID сохраняется
        # на grace-period под временным email с тем же device_id.
        from app import xray

        if change == "rotated":
            xray.operations.rotate_device(dbuser, dbdevice)
        else:
            xray.operations.add_device(dbuser, dbdevice)
    if dbdevice.vless_config_delivered_at is None:
        # Фиксируем первую выдачу, а не hourly refresh: иначе grace period никогда
        # не закончится у регулярно обновляющих подписку клиентов.
        dbdevice.vless_config_delivered_at = datetime.utcnow()
        db.commit()
    device_proxy = vless_proxy.model_copy(update={"id": UUID(credential)})
    return user.model_copy(update={"proxies": {**user.proxies, ProxyTypes.VLESS: device_proxy}})


def resolve_device_limit_subscription_state(
    user: UserResponse,
    db: Session,
    dbuser: User,
    is_revoked: bool,
    is_expired: bool,
    bot_settings: dict,
    *,
    user_agent: str,
    x_hwid: str | None,
    x_device_os: str | None,
    x_ver_os: str | None,
    x_device_model: str | None,
    client_ip: str | None = None,
) -> tuple[UserResponse, bool, bool, bool]:
    """Returns user, device_limited, device_limited_hard_for_gen, unsupported_blocks."""
    device_limited = False
    device_limited_hard_for_gen = False
    unsupported_client = False
    hard_mode = bool(bot_settings.get("sub_device_limit_hard_mode"))
    if not is_revoked and not is_expired:
        registration = crud.register_subscription_device(
            db,
            dbuser,
            x_hwid,
            x_device_os,
            x_ver_os,
            x_device_model,
            user_agent,
            hard_mode=hard_mode,
            client_ip=client_ip,
            read_only_auth=True,
        )
        unsupported_client = registration.unsupported
        dbdevice = crud.get_user_device_by_hwid(db, dbuser, x_hwid or crud.UNKNOWN_DEVICE_HWID)
        if (
            dbdevice is not None
            and dbdevice.hwid == crud.UNKNOWN_DEVICE_HWID
            and not getattr(dbuser, "legacy_vless_enabled", True)
        ):
            # После отключения legacy нельзя выдавать клиенту заведомо нерабочий
            # общий UUID. Нужен Happ/HWID либо ручной rollback администратора.
            unsupported_client = True
        if (
            dbdevice is not None
            and not registration.over_limit
            and not registration.unsupported
            and not unsupported_client
        ):
            user = _apply_device_vless_credential(user, db, dbuser, dbdevice)
        device_limited = registration.over_limit
        device_limited_hard_for_gen = registration.full_stub
    unsupported_blocks = unsupported_client
    if is_revoked or is_expired or unsupported_blocks or device_limited_hard_for_gen:
        user = get_empty_subscription_user(user)
    return user, device_limited, device_limited_hard_for_gen, unsupported_blocks
