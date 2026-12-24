from collections import defaultdict
from datetime import date, datetime, timedelta
from operator import attrgetter
from typing import Any, cast

from pymysql.err import OperationalError
from sqlalchemy import and_, bindparam, insert, select, text, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.dml import Insert

from app import logger, scheduler, xray
from app.db import GetDB, crud
from app.db.models import Admin, BotBsDaily, Node, NodeUsage, NodeUserBsUsage, NodeUserUsage, System, User
from app.models.user import UserResponse
from app.services.entry_routes import collect_entry_routes
from app.services.node_realtime import get_route_observations, set_nodes_online
from app.utils.concurrency import get_xray_executor
from app.xray.bs_limit import bs_counter_step, bs_usage_period, period_keys
from app.xray.device_credentials import parse_xray_identity
from app.xray.route_online import build_routed_online, identity_of
from config import (
    DISABLE_RECORDING_NODE_USAGE,
    DISABLE_RECORDING_NODE_USER_USAGE,
    JOB_CLEANUP_NODE_USER_USAGE_INTERVAL,
    JOB_RECORD_NODE_USAGES_INTERVAL,
    JOB_RECORD_USER_USAGES_INTERVAL,
    NODE_USER_USAGE_CLEANUP_BATCH_SIZE,
    NODE_USER_USAGE_RETENTION_DAYS,
    NOTIFY_USER_CONNECTED,
)
from xray_api import XRay as XRayAPI
from xray_api import exc as xray_exc


def safe_execute(db: Session, stmt, params=None):
    if db.bind.name == "mysql":
        if isinstance(stmt, Insert):
            stmt = stmt.prefix_with("IGNORE")

        tries = 0
        done = False
        while not done:
            try:
                db.connection().execute(stmt, params)
                db.commit()
                done = True
            except OperationalError as err:
                # 1213 — deadlock, 1205 — lock wait timeout. Оба транзиентны,
                # ретраим, иначе джоб падает и статистика тика теряется.
                if err.args[0] in (1213, 1205) and tries < 3:
                    db.rollback()
                    tries += 1
                    continue
                raise err

    else:
        db.connection().execute(stmt, params)
        db.commit()


def record_user_stats(params: list, node_id: int | None, consumption_factor: float = 1):
    if not params:
        return

    now = datetime.utcnow()
    created_at = datetime.fromisoformat(now.strftime("%Y-%m-%dT%H:00:00"))

    with GetDB() as db:
        # make user usage row if doesn't exist
        select_stmt = select(NodeUserUsage.user_id).where(
            and_(NodeUserUsage.node_id == node_id, NodeUserUsage.created_at == created_at)
        )
        existings = [r[0] for r in db.execute(select_stmt).fetchall()]
        uids_to_insert = set()

        for p in params:
            uid = int(p["uid"])
            if uid in existings:
                continue
            uids_to_insert.add(uid)

        if uids_to_insert:
            stmt = insert(NodeUserUsage).values(
                user_id=bindparam("uid"),
                created_at=created_at,
                node_id=node_id,
                used_traffic=0,
                last_seen_at=now,
            )
            safe_execute(db, stmt, [{"uid": uid} for uid in uids_to_insert])

        # record
        stmt = (
            update(NodeUserUsage)
            .values(
                used_traffic=NodeUserUsage.used_traffic + bindparam("value") * consumption_factor,
                # Тот же UPDATE, что уже идёт каждый тик — дополнительных запросов к БД нет.
                last_seen_at=now,
            )
            .where(
                and_(
                    NodeUserUsage.user_id == bindparam("uid"),
                    NodeUserUsage.node_id == node_id,
                    NodeUserUsage.created_at == created_at,
                )
            )
        )
        safe_execute(db, stmt, params)


def record_bot_bs_daily(db, node_id: int, deltas: dict[int, int], day: date, billable: bool = True) -> None:
    """Складывает дельты БС-трафика в суточный агрегат по ботам (NPVPN-2044).

    Вызывается из record_bs_user_stats — единственного места, где дельта уже
    посчитана, коэффициент ноды применён, а нода гарантированно БС (вызов стоит
    под `if node_id in bs_node_ids`, и node_id=None туда не попадает).

    billable — приходит от вызывающего готовым (по Node.owner_bot_id ноды
    node_id), а не высчитывается здесь отдельным запросом: джоба тикает раз в
    10 секунд по каждой БС-ноде, лишний SELECT на горячем пути не нужен
    (NPVPN-2044.1). Применяется ТОЛЬКО при вставке новой строки: при конфликте
    (повторный тик того же бота/ноды/дня) billable не трогаем — классификация
    замораживается в момент первой записи строки за сутки и не должна задним
    числом меняться, если владелец ноды сменится в тот же день.

    Не коммитит: должна лечь той же транзакцией, что инкремент node_user_bs_usage.
    """
    if not deltas:
        return

    bot_by_user = dict(
        db.query(User.id, User.bot_id).filter(User.id.in_(list(deltas.keys())), User.bot_id.isnot(None)).all()
    )
    if not bot_by_user:
        return

    per_bot: dict[int, int] = {}
    for uid, delta in deltas.items():
        bot_id = bot_by_user.get(uid)
        if bot_id is None:
            continue
        per_bot[bot_id] = per_bot.get(bot_id, 0) + int(delta)

    # Один bulk-UPSERT на все боты ноды, а не оператор на бота: джоба тикает
    # каждые 10 секунд по каждой БС-ноде, и на одной ноде сидят юзеры многих
    # ботов — поштучная запись превратила бы единицы запросов в сотни на горячем
    # пути панели (у неё уже была беда с нагрузкой, NPVPN-1170).
    rows = [
        {"bot_id": bot_id, "node_id": node_id, "day": day, "used_bytes": used, "billable": billable}
        for bot_id, used in per_bot.items()
    ]
    # Any, потому что диалектные Insert у mysql и sqlite — разные типы;
    # тот же приём, что в app/db/crud.py:write_host_composition_snapshot.
    stmt: Any
    if db.bind is not None and db.bind.dialect.name == "mysql":
        mysql_stmt = mysql_insert(BotBsDaily).values(rows)
        stmt = mysql_stmt.on_duplicate_key_update(used_bytes=BotBsDaily.used_bytes + mysql_stmt.inserted.used_bytes)
    else:
        sqlite_stmt = sqlite_insert(BotBsDaily).values(rows)
        stmt = sqlite_stmt.on_conflict_do_update(
            index_elements=["bot_id", "node_id", "day"],
            set_={"used_bytes": BotBsDaily.used_bytes + sqlite_stmt.excluded.used_bytes},
        )
    db.execute(stmt)


def record_bs_user_stats(params: list, node_id: int, consumption_factor: float = 1, billable: bool = True):
    """Инкремент node_user_bs_usage для одной БС-ноды (ленивый сброс месяца).

    Купленный пул (User.bs_extra) в течение месяца не трогается — переносится на
    новый месяц нормализацией периода в начале этой же транзакции.

    billable — про владельца ноды (NPVPN-2044.1), прокидывается в
    record_bot_bs_daily как есть, см. его докстринг.
    """
    if not params:
        return

    now = datetime.utcnow()
    yyyymm = period_keys(now)

    with GetDB() as db:
        deltas = {}
        for p in params:
            uid = int(p["uid"])
            deltas[uid] = deltas.get(uid, 0) + int(p["value"] * consumption_factor)

        uids = list(deltas.keys())
        existing_rows = (
            db.query(
                NodeUserBsUsage.user_id,
                NodeUserBsUsage.monthly_used,
                NodeUserBsUsage.monthly_period,
            )
            .filter(
                NodeUserBsUsage.node_id == node_id,
                NodeUserBsUsage.user_id.in_(uids),
            )
            .all()
        )
        existing = {
            r.user_id: {
                "monthly_used": r.monthly_used,
                "monthly_period": r.monthly_period,
            }
            for r in existing_rows
        }
        period_rows = (
            db.query(User.id, User.bs_reset_strategy, User.bs_last_reset_at, User.created_at)
            .filter(User.id.in_(uids))
            .all()
        )
        usage_periods = {
            r.id: bs_usage_period(r.bs_reset_strategy, r.bs_last_reset_at, r.created_at, now) for r in period_rows
        }

        # Одним запросом отбираем только тех, у кого период пула реально отстал:
        # normalize_bs_extra_period берёт SELECT ... FOR UPDATE до проверки периода, а
        # внутри месяца это no-op — иначе каждый тик (раз в 10 с) лочил бы строку users
        # на каждого активного юзера до конца транзакции. Порядок по id детерминированный,
        # чтобы не плодить взаимные блокировки с транзакциями API.
        stale_users = (
            db.query(User.id)
            .filter(
                User.id.in_(uids),
                # Глобальный bs_extra истекает только на rolling reset, а не 1-го числа.
                User.bs_monthly_limit.is_not(None),
                User.bs_extra_period.is_not(None),
                User.bs_extra_period < yyyymm,
            )
            .order_by(User.id)
            .all()
        )
        if stale_users:
            from app.services.panel_settings import get_bs_monthly_limit

            monthly_limit = get_bs_monthly_limit(db)
            # Только персональный календарный пул. Глобальная докупка не переносится.
            for (uid,) in stale_users:
                crud.normalize_bs_extra_period(db, uid, monthly_limit, yyyymm, persist=True)

        to_insert, to_update = [], []
        for uid, delta in deltas.items():
            # Пользователь мог быть удалён между Stats API snapshot и записью.
            if uid not in usage_periods:
                continue
            vals = bs_counter_step(existing.get(uid), delta, usage_periods[uid])
            if uid in existing:
                to_update.append({"uid": uid, **vals})
            else:
                to_insert.append({"user_id": uid, "node_id": node_id, **vals})

        # Оба DML идут через db.connection() (Core), а не db.execute() (ORM): ORM-овый
        # executemany-UPDATE с дополнительным WHERE в SQLAlchemy 2.0 всегда падает с
        # InvalidRequestError "bulk synchronize of persistent objects not supported…".
        # Коммита внутри нет намеренно — usage и перенос пула выше должны лечь
        # одной транзакцией (db.commit() в конце функции).
        if to_insert:
            stmt = insert(NodeUserBsUsage)
            if db.bind.name == "mysql":
                stmt = stmt.prefix_with("IGNORE")
            db.connection().execute(stmt, to_insert)

        if to_update:
            stmt = (
                update(NodeUserBsUsage)
                .where(and_(NodeUserBsUsage.node_id == node_id, NodeUserBsUsage.user_id == bindparam("uid")))
                .values(
                    monthly_used=bindparam("monthly_used"),
                    monthly_period=bindparam("monthly_period"),
                )
            )
            db.connection().execute(stmt, to_update)

        # NPVPN-2044: тот же тик пишет суточный агрегат по ботам — одной
        # транзакцией с инкрементом, чтобы расход не мог попасть в одну таблицу
        # и потеряться в другой.
        record_bot_bs_daily(db, node_id, deltas, now.date(), billable)

        db.commit()


def record_node_stats(params: dict, node_id: int | None):
    if not params:
        return

    created_at = datetime.fromisoformat(datetime.utcnow().strftime("%Y-%m-%dT%H:00:00"))

    with GetDB() as db:
        # make node usage row if doesn't exist
        select_stmt = select(NodeUsage.node_id).where(
            and_(NodeUsage.node_id == node_id, NodeUsage.created_at == created_at)
        )
        notfound = db.execute(select_stmt).first() is None
        if notfound:
            insert_stmt = insert(NodeUsage).values(created_at=created_at, node_id=node_id, uplink=0, downlink=0)
            safe_execute(db, insert_stmt)

        # record
        update_stmt = (
            update(NodeUsage)
            .values(uplink=NodeUsage.uplink + bindparam("up"), downlink=NodeUsage.downlink + bindparam("down"))
            .where(and_(NodeUsage.node_id == node_id, NodeUsage.created_at == created_at))
        )

        safe_execute(db, update_stmt, params)


def get_users_stats(api: XRayAPI):
    try:
        params = defaultdict(int)
        for stat in filter(attrgetter("value"), api.get_users_stats(reset=True, timeout=30)):
            uid, device_id = parse_xray_identity(stat.name)
            params[(uid, device_id)] += stat.value
        return [{"uid": uid, "device_id": device_id, "value": value} for (uid, device_id), value in params.items()]
    except xray_exc.XrayError:
        return []


def record_legacy_activity(api_params: dict) -> None:
    """Запомнить последний фактический трафик общего UUID для safe migration."""
    user_ids = {
        int(param["uid"])
        for params in api_params.values()
        for param in params
        if param.get("device_id") is None and str(param["uid"]).isdigit() and param.get("value", 0) > 0
    }
    if not user_ids:
        return
    try:
        with GetDB() as db:
            db.query(User).filter(User.id.in_(user_ids)).update(
                {User.legacy_vless_last_activity_at: datetime.utcnow()},
                synchronize_session=False,
            )
            db.commit()
    except Exception as exc:
        logger.warning("[device-migration] failed to record legacy activity: %s", exc)


def get_outbounds_stats(api: XRayAPI):
    try:
        params = [
            {"up": stat.value, "down": 0} if stat.link == "uplink" else {"up": 0, "down": stat.value}
            for stat in filter(attrgetter("value"), api.get_outbounds_stats(reset=True, timeout=10))
        ]
        return params
    except xray_exc.XrayError:
        return []


def has_connection_history(user: Any) -> bool:
    """История сохраняется даже после обычного периодического сброса used_traffic."""
    return user.online_at is not None or int(user.used_traffic or 0) > 0 or int(user.reseted_usage or 0) > 0


def notify_first_user_connections(
    api_params: dict[int | None, list],
    never_connected_users: set[int],
) -> None:
    """Поставить однократный user_connected после первого успешно записанного трафика."""
    if not NOTIFY_USER_CONNECTED or not never_connected_users:
        return

    from app.utils import report

    first_connected_ids = {
        int(param["uid"])
        for params in api_params.values()
        for param in params
        if int(param.get("value", 0)) > 0 and int(param["uid"]) in never_connected_users
    }
    if not first_connected_ids:
        return

    try:
        with GetDB() as db:
            users = db.query(User).filter(User.id.in_(first_connected_ids)).all()
            for dbuser in users:
                try:
                    report.user_connected(UserResponse.model_validate(dbuser))
                except Exception as exc:
                    logger.warning(
                        "[user_connected] failed to queue first connection for user_id=%s: %s: %s",
                        dbuser.id,
                        type(exc).__name__,
                        exc,
                    )
    except Exception as exc:
        logger.warning("[user_connected] failed to load first-connected users: %s: %s", type(exc).__name__, exc)


def record_user_usages() -> None:
    api_instances: dict[int | None, Any] = {None: xray.api}
    usage_coefficient: dict[int | None, float] = {None: 1}  # default usage coefficient for the main api instance

    for remote_node_id, raw_node in list(xray.nodes.items()):
        node = cast(Any, raw_node)
        if node.connected and node.started:
            api_instances[remote_node_id] = node.api
            usage_coefficient[remote_node_id] = node.usage_coefficient  # fetch the usage coefficient

    executor = get_xray_executor()
    futures = {node_id: executor.submit(get_users_stats, api) for node_id, api in api_instances.items()}
    # Сбой одной ноды не должен ронять весь джоб и терять статистику остальных.
    api_params: dict[int | None, list[dict[str, Any]]] = {}
    failed_nodes: set[int] = set()
    for node_id, future in futures.items():
        try:
            api_params[node_id] = future.result()
        except Exception as e:
            logger.warning(f"[record_user_usages] failed to collect stats for node {node_id}: {type(e).__name__}: {e}")
            api_params[node_id] = []
            if node_id is not None:
                failed_nodes.add(node_id)

    record_legacy_activity(api_params)

    # Тот же ответ Xray используем для realtime online: никаких дополнительных
    # обращений к Stats API. Access log Entry даёт только маршрут, активность —
    # текущий stats snapshot, поэтому long-lived connections не теряются.
    try:
        entry_routes = collect_entry_routes()
    except Exception as exc:
        logger.warning("[realtime] failed to load cascade routes: %s", exc)
        entry_routes = []
    node_params = {node_id: params for node_id, params in api_params.items() if node_id is not None}
    observations = {}
    for entry_id in {route["entry_node_id"] for route in entry_routes}:
        identities = {identity_of(param) for param in node_params.get(entry_id, [])}
        observations.update(get_route_observations(entry_id, identities))
    set_nodes_online(build_routed_online(node_params, failed_nodes, entry_routes, observations))

    users_usage_totals: defaultdict[Any, int] = defaultdict(int)
    for node_id, params in api_params.items():
        coefficient = usage_coefficient.get(node_id, 1)  # get the usage coefficient for the node
        for param in params:
            users_usage_totals[param["uid"]] += int(param["value"] * coefficient)  # apply the usage coefficient
    users_usage = list({"uid": uid, "value": value} for uid, value in users_usage_totals.items())
    if not users_usage:
        return

    admin_usage: defaultdict[int, int] = defaultdict(int)
    never_connected_users: set[int] = set()
    connection_tracking_ready = False
    activity_at = datetime.utcnow()
    user_ids = [int(u["uid"]) for u in users_usage]
    try:
        with GetDB() as db:
            user_rows = (
                db.query(User.id, User.admin_id, User.online_at, User.used_traffic, User.reseted_usage)
                .filter(User.id.in_(user_ids))
                .all()
            )
            user_admin_map = {int(row.id): row.admin_id for row in user_rows}
            never_connected_users = {int(row.id) for row in user_rows if not has_connection_history(row)}
            connection_tracking_ready = True
        for user_usage in users_usage:
            admin_id = user_admin_map.get(int(user_usage["uid"]))
            if admin_id:
                admin_usage[admin_id] += user_usage["value"]
    except Exception as e:
        # Не можем посчитать admin-агрегат — это не повод терять учёт трафика
        # самих юзеров, просто пропускаем admin-обновление этого тика.
        logger.warning(f"[record_user_usages] failed to build admin usage map: {type(e).__name__}: {e}")
        admin_usage = defaultdict(int)

    # record users usage
    try:
        with GetDB() as db:
            stmt = (
                update(User)
                .where(User.id == bindparam("uid"))
                .values(used_traffic=User.used_traffic + bindparam("value"), online_at=activity_at)
            )

            safe_execute(db, stmt, users_usage)

            admin_data = [{"admin_id": admin_id, "value": value} for admin_id, value in admin_usage.items()]
            if admin_data:
                admin_update_stmt = (
                    update(Admin)
                    .where(Admin.id == bindparam("admin_id"))
                    .values(users_usage=Admin.users_usage + bindparam("value"))
                )
                safe_execute(db, admin_update_stmt, admin_data)
    except Exception as e:
        # Счётчики xray уже сброшены (reset=True), трафик этого тика потерян
        # безвозвратно — но джоб не должен умирать и пропускать следующие тики.
        logger.error(f"[record_user_usages] failed to write user/admin usage: {type(e).__name__}: {e}")
    else:
        if connection_tracking_ready:
            notify_first_user_connections(api_params, never_connected_users)

    if DISABLE_RECORDING_NODE_USER_USAGE:
        return

    # id всех БС-нод — для них дополнительно ведём node_user_bs_usage. Заодно
    # вытягиваем владельца (NPVPN-2044.1): одним запросом, не по одному на тик,
    # чтобы не плодить лишний SELECT на горячем пути (джоба тикает каждые 10 с).
    try:
        with GetDB() as db:
            bs_node_owners = dict(db.query(Node.id, Node.owner_bot_id).filter(Node.is_bs.is_(True)).all())
    except Exception as e:
        logger.warning(f"[record_user_usages] failed to load BS node ids: {type(e).__name__}: {e}")
        bs_node_owners = {}
    bs_node_ids = set(bs_node_owners)

    for node_id, params in api_params.items():
        try:
            record_user_stats(params, node_id, usage_coefficient[node_id])
        except Exception as e:
            logger.warning(
                f"[record_user_usages] failed to record node_user_usage for node {node_id}: {type(e).__name__}: {e}"
            )
        # node_id=None (главный xray-инстанс) никогда не попадает в bs_node_ids
        # (там только целочисленные id нод из БД), поэтому БС-учёт его не трогает.
        if node_id in bs_node_ids:
            try:
                billable = bs_node_owners.get(node_id) is None
                record_bs_user_stats(params, cast(int, node_id), usage_coefficient[node_id], billable)
            except Exception as e:
                logger.warning(
                    f"[record_user_usages] failed to record node_user_bs_usage for "
                    f"node {node_id}: {type(e).__name__}: {e}"
                )


def record_node_usages():
    api_instances = {None: xray.api}
    for node_id, node in list(xray.nodes.items()):
        if node.connected and node.started:
            api_instances[node_id] = node.api

    executor = get_xray_executor()
    futures = {node_id: executor.submit(get_outbounds_stats, api) for node_id, api in api_instances.items()}
    api_params = {node_id: future.result() for node_id, future in futures.items()}

    total_up = 0
    total_down = 0
    for node_id, params in api_params.items():
        for param in params:
            total_up += param["up"]
            total_down += param["down"]
    if not (total_up or total_down):
        return

    # record nodes usage
    with GetDB() as db:
        stmt = update(System).values(uplink=System.uplink + total_up, downlink=System.downlink + total_down)
        safe_execute(db, stmt)

    if DISABLE_RECORDING_NODE_USAGE:
        return

    for node_id, params in api_params.items():
        record_node_stats(params, node_id)


def cleanup_node_user_usages():
    if NODE_USER_USAGE_RETENTION_DAYS <= 0:
        return
    cutoff = datetime.utcnow() - timedelta(days=NODE_USER_USAGE_RETENTION_DAYS)
    with GetDB() as db:
        if db.bind.name == "mysql":
            result = db.execute(
                text("DELETE FROM node_user_usages WHERE created_at < :cutoff LIMIT :batch_size"),
                {"cutoff": cutoff, "batch_size": NODE_USER_USAGE_CLEANUP_BATCH_SIZE},
            )
        else:
            result = db.execute(
                text(
                    "DELETE FROM node_user_usages WHERE id IN "
                    "(SELECT id FROM node_user_usages WHERE created_at < :cutoff LIMIT :batch_size)"
                ),
                {"cutoff": cutoff, "batch_size": NODE_USER_USAGE_CLEANUP_BATCH_SIZE},
            )
        db.commit()
        deleted = result.rowcount
    if deleted > 0:
        logger.info(f"[cleanup] deleted {deleted} rows from node_user_usages (cutoff={cutoff})")


scheduler.add_job(
    record_user_usages, "interval", seconds=JOB_RECORD_USER_USAGES_INTERVAL, coalesce=True, max_instances=1
)
scheduler.add_job(
    record_node_usages, "interval", seconds=JOB_RECORD_NODE_USAGES_INTERVAL, coalesce=True, max_instances=1
)
scheduler.add_job(
    cleanup_node_user_usages, "interval", seconds=JOB_CLEANUP_NODE_USER_USAGE_INTERVAL, coalesce=True, max_instances=1
)
