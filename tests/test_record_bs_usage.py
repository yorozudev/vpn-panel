"""Учёт БС-трафика в node_user_bs_usage (record_bs_user_stats).

Регресс NPVPN-1518: ORM-овый executemany-UPDATE с дополнительным WHERE в
SQLAlchemy 2.0 всегда падает InvalidRequestError, из-за чего инкремент БС-usage
терялся на каждом тике джоба (строки создавались один раз и больше не росли).
"""

import glob
import importlib.util
import os
import sys
import types
from contextlib import contextmanager
from datetime import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

# Здесь нужны НАСТОЯЩИЕ модели и джоб. Другие тесты (test_subscription_bs_render) кладут
# в sys.modules лёгкие заглушки отдельных модулей (app.db, app.utils.system, …) — если они
# уже там, убираем, иначе импорт ниже подхватит их вместо реальных. Пакеты-заглушки из
# conftest (у них есть __path__) не трогаем: на них держится вся песочница. Обратный
# порядок безопасен — тот тест держит ссылки на свои модули и подменяет crud фикстурой.
for _name, _module in list(sys.modules.items()):
    if _name.startswith("app.") and not hasattr(_module, "__file__") and not hasattr(_module, "__path__"):
        del sys.modules[_name]

# app.db.models тянет app.models.user → app.subscription.share, а тот на импорте делает
# `from . import *` (в песочнице conftest пакет заглушен) и лезет в сеть за public ip.
# Для учёта трафика он не нужен — подменяем на время импорта моделей и сразу убираем,
# чтобы тесты рендера подписки получили настоящий модуль.
_share_stub = types.ModuleType("app.subscription.share")
_share_stub.generate_v2ray_links = lambda *args, **kwargs: []
sys.modules.setdefault("app.subscription.share", _share_stub)

from app.db.base import Base  # noqa: E402
from app.db.models import Bot, BotSettings, GlobalSetting, Node, NodeUserBsUsage, Proxy, User, UserDevice  # noqa: E402
from app.jobs import record_usages  # noqa: E402
from app.jobs.record_usages import record_bs_user_stats  # noqa: E402
from app.xray.bs_limit import period_keys  # noqa: E402

if sys.modules.get("app.subscription.share") is _share_stub:
    del sys.modules["app.subscription.share"]

NODE_ID = 13
USER_ID = 45581
GB = 1024**3


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Node(id=NODE_ID, name="bs-node", address="127.0.0.1", port=62050, api_port=62051, is_bs=True))
        session.add(User(id=USER_ID, username="TEST100", created_at=datetime.utcnow()))
        session.commit()
        yield session


@pytest.fixture
def patched_getdb(db, monkeypatch):
    """record_bs_user_stats открывает свою сессию через GetDB — подменяем на тестовую."""

    @contextmanager
    def fake_getdb():
        yield db

    monkeypatch.setattr(record_usages, "GetDB", fake_getdb)


def bs_usage(db):
    return db.query(NodeUserBsUsage).filter(NodeUserBsUsage.node_id == NODE_ID).one()


def test_first_tick_creates_row_with_delta(db, patched_getdb):
    record_bs_user_stats([{"uid": USER_ID, "value": 1024}], NODE_ID)

    row = bs_usage(db)
    assert row.monthly_used == 1024
    assert row.monthly_period == period_keys(datetime.utcnow())


def test_next_tick_increments_existing_row(db, patched_getdb):
    # Ровно этот шаг и терялся: строка уже есть → идёт UPDATE, а не INSERT.
    record_bs_user_stats([{"uid": USER_ID, "value": 1024}], NODE_ID)
    record_bs_user_stats([{"uid": USER_ID, "value": 3072}], NODE_ID)

    assert bs_usage(db).monthly_used == 4096


def test_usage_coefficient_applied_on_increment(db, patched_getdb):
    record_bs_user_stats([{"uid": USER_ID, "value": 100}], NODE_ID)
    record_bs_user_stats([{"uid": USER_ID, "value": 100}], NODE_ID, consumption_factor=3)

    assert bs_usage(db).monthly_used == 400


def test_stale_month_resets_counter(db, patched_getdb):
    record_bs_user_stats([{"uid": USER_ID, "value": 500}], NODE_ID)
    row = bs_usage(db)
    row.monthly_period = "2000-01"
    db.commit()

    record_bs_user_stats([{"uid": USER_ID, "value": 700}], NODE_ID)

    row = bs_usage(db)
    assert row.monthly_used == 700
    assert row.monthly_period == period_keys(datetime.utcnow())


def _load_bs_period_migration():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    matches = glob.glob(os.path.join(here, "app/db/migrations/versions/*_npvpn_1768_bs_extra_period.py"))
    assert len(matches) == 1, f"expected exactly one bs_extra_period migration, got {matches}"
    spec = importlib.util.spec_from_file_location("bs_extra_period_migration", matches[0])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_backfill_restores_already_consumed_pool(db):
    """База 3 ГБ, куплено 10 ГБ, израсходовано 8 ГБ: в БД лежит съеденный пул 5 ГБ → чиним до 10 ГБ."""
    db.add(Bot(id=1, username="bot1"))
    db.add(BotSettings(id=1, bot_id=1, data={"bs_monthly_limit": 3 * GB}))
    user = db.query(User).filter(User.id == USER_ID).one()
    user.bot_id = 1
    user.bs_extra = 5 * GB
    db.add(
        NodeUserBsUsage(
            user_id=USER_ID,
            node_id=NODE_ID,
            monthly_used=8 * GB,
            monthly_period=period_keys(datetime.utcnow()),
        )
    )
    db.commit()

    _load_bs_period_migration()._backfill(db.connection())
    db.commit()
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 10 * GB
    assert user.bs_extra_period == period_keys(datetime.utcnow())


def test_backfill_leaves_pool_intact_when_base_not_exceeded(db):
    db.add(Bot(id=1, username="bot1"))
    db.add(BotSettings(id=1, bot_id=1, data={"bs_monthly_limit": 3 * GB}))
    user = db.query(User).filter(User.id == USER_ID).one()
    user.bot_id = 1
    user.bs_extra = 10 * GB
    db.add(
        NodeUserBsUsage(
            user_id=USER_ID,
            node_id=NODE_ID,
            monthly_used=2 * GB,
            monthly_period=period_keys(datetime.utcnow()),
        )
    )
    db.commit()

    _load_bs_period_migration()._backfill(db.connection())
    db.commit()
    db.expire_all()

    assert db.query(User).filter(User.id == USER_ID).one().bs_extra == 10 * GB


def test_bot_limits_reads_json_column_in_any_driver_form():
    """Драйвер отдаёт JSON-колонку dict/str/bytes — на bytes миграция не должна падать."""

    class FakeBind:
        def execute(self, *_args, **_kwargs):
            return types.SimpleNamespace(
                fetchall=lambda: [
                    (1, {"bs_monthly_limit": 3 * GB}),
                    (2, '{"bs_monthly_limit": 5}'),
                    (3, b'{"bs_monthly_limit": 7}'),
                    (4, None),
                ]
            )

    assert _load_bs_period_migration()._bot_limits(FakeBind()) == {1: 3 * GB, 2: 5, 3: 7, 4: 0}


def test_backfill_ignores_usage_on_non_bs_nodes(db):
    """Расход на обычной ноде в БС-пул не входит — иначе бэкфилл вернёт лишние гигабайты."""
    db.add(Bot(id=1, username="bot1"))
    db.add(BotSettings(id=1, bot_id=1, data={"bs_monthly_limit": 3 * GB}))
    db.add(Node(id=NODE_ID + 1, name="plain", address="127.0.0.2", port=62050, api_port=62051, is_bs=False))
    user = db.query(User).filter(User.id == USER_ID).one()
    user.bot_id = 1
    user.bs_extra = 5 * GB
    db.add(
        NodeUserBsUsage(
            user_id=USER_ID,
            node_id=NODE_ID + 1,
            monthly_used=8 * GB,
            monthly_period=period_keys(datetime.utcnow()),
        )
    )
    db.commit()

    _load_bs_period_migration()._backfill(db.connection())
    db.commit()
    db.expire_all()

    assert db.query(User).filter(User.id == USER_ID).one().bs_extra == 5 * GB


def test_backfill_is_idempotent(db):
    """Повторный вызов (ручная проверка, ретрай) не должен задваивать восстановленный пул."""
    db.add(Bot(id=1, username="bot1"))
    db.add(BotSettings(id=1, bot_id=1, data={"bs_monthly_limit": 3 * GB}))
    user = db.query(User).filter(User.id == USER_ID).one()
    user.bot_id = 1
    user.bs_extra = 5 * GB
    db.add(
        NodeUserBsUsage(
            user_id=USER_ID,
            node_id=NODE_ID,
            monthly_used=8 * GB,
            monthly_period=period_keys(datetime.utcnow()),
        )
    )
    db.commit()

    migration = _load_bs_period_migration()
    migration._backfill(db.connection())
    db.commit()
    db.expire_all()

    migration._backfill(db.connection())
    db.commit()
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 10 * GB
    assert user.bs_extra_period == period_keys(datetime.utcnow())


def _bot_with_limit(db, limit_bytes):
    from app.models.settings import PANEL_SETTINGS_KEY

    db.add(Bot(id=1, username="bot1"))
    db.add(BotSettings(id=1, bot_id=1, data={}))
    db.add(GlobalSetting(key=PANEL_SETTINGS_KEY, data={"bs_monthly_limit": limit_bytes}))
    user = db.query(User).filter(User.id == USER_ID).one()
    user.bot_id = 1
    db.commit()
    return user


def test_normalize_is_noop_within_same_period(db):
    from app.db import crud

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = now
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period=now))
    db.commit()

    assert crud.normalize_bs_extra_period(db, USER_ID, 3 * GB, now, persist=False) == 10 * GB


def test_normalize_is_noop_when_period_is_null(db):
    from app.db import crud

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = None
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period="2000-01"))
    db.commit()

    assert crud.normalize_bs_extra_period(db, USER_ID, 3 * GB, now, persist=False) == 10 * GB


def test_normalize_does_not_carry_global_pool_by_calendar(db):
    from app.db import crud

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = "2000-01"
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period="2000-01"))
    db.commit()

    assert crud.normalize_bs_extra_period(db, USER_ID, 3 * GB, now, persist=False) == 10 * GB


def test_normalize_is_noop_when_period_is_in_the_future(db):
    """Период больше текущего (гонка на границе суток UTC) нельзя откатывать назад:
    иначе следующий тик вычтет тот же перерасход второй раз."""
    from app.db import crud

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = "2999-12"
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period="2999-12"))
    db.commit()

    assert crud.normalize_bs_extra_period(db, USER_ID, 3 * GB, now, persist=True) == 10 * GB
    db.commit()
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 10 * GB
    assert user.bs_extra_period == "2999-12"


def test_normalize_persists_pool_and_period(db):
    from app.db import crud

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = "2000-01"
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period="2000-01"))
    db.commit()

    crud.normalize_bs_extra_period(db, USER_ID, 3 * GB, now, persist=True)
    db.commit()
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 10 * GB
    assert user.bs_extra_period == now


def test_normalize_persist_reads_pool_from_db_not_identity_map(db):
    """Регресс ревью: под FOR UPDATE пул надо перечитать, а не взять из identity map.

    Юзер уже загружен в сессию роутером; между загрузкой и вызовом джоба учёта успела
    нормализовать пул (10 → 5 ГБ) и переставить строку счётчика на текущий месяц.
    Если читать закешированные атрибуты, перенос за прошлый месяц отменится и пул
    вырастет обратно до 10 ГБ — юзер получит неоплаченный трафик.
    """
    from sqlalchemy import text

    from app.db import crud

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = "2000-01"
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period="2000-01"))
    db.commit()

    dbuser = db.query(User).filter(User.id == USER_ID).one()
    assert dbuser.bs_extra == 10 * GB  # атрибуты осели в identity map

    # Конкурентная транзакция мимо ORM: пул перенесён, строка счётчика уже за новый месяц.
    db.execute(
        text("UPDATE users SET bs_extra = :pool, bs_extra_period = :period WHERE id = :uid"),
        {"pool": 5 * GB, "period": now, "uid": USER_ID},
    )
    db.execute(
        text("UPDATE node_user_bs_usage SET monthly_used = 0, monthly_period = :period WHERE user_id = :uid"),
        {"period": now, "uid": USER_ID},
    )

    assert crud.normalize_bs_extra_period(db, USER_ID, 3 * GB, now, persist=True) == 5 * GB
    db.commit()
    db.expire_all()
    assert db.query(User).filter(User.id == USER_ID).one().bs_extra == 5 * GB


def test_normalize_persist_returns_zero_for_missing_user(db):
    from app.db import crud

    now = period_keys(datetime.utcnow())
    assert crud.normalize_bs_extra_period(db, USER_ID + 999, 3 * GB, now, persist=True) == 0


def test_stale_totals_ignore_rows_older_than_pool_period(db):
    """Строка молчащей ноды из позапрошлого месяца уже была учтена — её не вычитаем снова."""
    from app.db import crud

    now = period_keys(datetime.utcnow())
    db.add(Node(id=NODE_ID + 1, name="bs-node-2", address="127.0.0.2", port=62050, api_port=62051, is_bs=True))
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period="2000-02"))
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID + 1, monthly_used=99 * GB, monthly_period="2000-01"))
    db.commit()

    assert crud.get_bs_usage_totals_stale(db, USER_ID, now, "2000-02") == 8 * GB


def test_stale_totals_ignore_non_bs_nodes(db):
    """Расход на обычной ноде не должен вычитаться из купленного БС-пула."""
    from app.db import crud

    now = period_keys(datetime.utcnow())
    db.add(Node(id=NODE_ID + 1, name="plain", address="127.0.0.2", port=62050, api_port=62051, is_bs=False))
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID + 1, monthly_used=99 * GB, monthly_period="2000-02"))
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period="2000-02"))
    db.commit()

    assert crud.get_bs_usage_totals_stale(db, USER_ID, now, "2000-02") == 8 * GB


def test_get_bs_state_reports_stable_ceiling(db):
    from app.db import crud

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = now
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period=now))
    db.commit()

    state = crud.get_bs_state(db, db.query(User).filter(User.id == USER_ID).one())
    assert state == {
        "monthly_used": 8 * GB,
        "monthly_limit": 3 * GB,
        "pool": 10 * GB,
        "limit_total": 13 * GB,
    }


def test_pool_untouched_by_ticks_within_month(db, patched_getdb):
    """Главный регресс NPVPN-1768: потолок не должен ехать вниз по мере расхода."""
    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = now
    db.commit()

    record_bs_user_stats([{"uid": USER_ID, "value": 4 * GB}], NODE_ID)
    record_bs_user_stats([{"uid": USER_ID, "value": 4 * GB}], NODE_ID)
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 10 * GB
    assert bs_usage(db).monthly_used == 8 * GB


def test_tick_within_month_does_not_touch_pool_rows(db, patched_getdb, monkeypatch):
    """Регресс ревью: внутри месяца нормализация — no-op, и джоба не должна брать
    FOR UPDATE на каждого юзера тика (раз в 10 секунд это N залоченных строк users)."""
    from app.db import crud

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = now
    db.commit()

    calls = []
    monkeypatch.setattr(crud, "normalize_bs_extra_period", lambda *a, **kw: calls.append(a[1]) or 0)

    record_bs_user_stats([{"uid": USER_ID, "value": 4 * GB}], NODE_ID)

    assert calls == []
    assert bs_usage(db).monthly_used == 4 * GB


def test_calendar_month_tick_does_not_change_global_pool(db, patched_getdb):
    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = "2000-01"
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period="2000-01"))
    db.commit()

    record_bs_user_stats([{"uid": USER_ID, "value": 1 * GB}], NODE_ID)
    record_bs_user_stats([{"uid": USER_ID, "value": 1 * GB}], NODE_ID)
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 10 * GB
    assert user.bs_extra_period == "2000-01"
    assert bs_usage(db).monthly_used == 2 * GB


def test_user_bs_traffic_summary_keeps_contract_and_stable_ceiling(db):
    from app.db import crud

    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = "2000-01"
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period="2000-01"))
    db.commit()

    summary = crud.get_user_bs_traffic(db, db.query(User).filter(User.id == USER_ID).one())

    assert set(summary) == {"monthly_used", "monthly_limit", "monthly_limit_with_extra", "extra_bytes"}
    assert summary["monthly_used"] == 0  # прошлый месяц в текущий агрегат не входит
    assert summary["monthly_limit"] == 3 * GB
    assert summary["extra_bytes"] == 10 * GB
    assert summary["monthly_limit_with_extra"] == 13 * GB


def test_bs_monthly_limit_total_uses_normalized_pool(db):
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = "2000-01"
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period="2000-01"))
    db.commit()

    assert db.query(User).filter(User.id == USER_ID).one().bs_monthly_limit_total == 13 * GB


def test_bs_monthly_limit_total_does_not_query_within_month(db):
    """Регресс ревью: пул и его период уже загружены на инстансе, внутри месяца свойство
    не должно делать ни одного запроса — иначе списочные эндпоинты получают +1 запрос
    на каждого пользователя страницы (bs_monthly_used ещё и читает свойство как guard)."""
    from sqlalchemy import event

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = now
    db.commit()

    dbuser = db.query(User).filter(User.id == USER_ID).one()
    from app.services.panel_settings import get_panel_settings

    get_panel_settings(db)  # прогреваем лимит панели на сессии до подсчёта

    statements = []
    engine = db.get_bind()

    def on_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", on_execute)
    try:
        assert dbuser.bs_monthly_limit_total == 13 * GB
        assert dbuser.bs_extra_effective == 10 * GB
        assert dbuser.bs_monthly_limit_total == 13 * GB
        assert dbuser.bs_extra_effective == 10 * GB
    finally:
        event.remove(engine, "before_cursor_execute", on_execute)

    assert statements == []


def test_purchase_normalizes_stale_period_before_increment(db):
    """Покупка в новом месяце не должна лечь поверх непересчитанного пула."""
    from app.db import crud

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = "2000-01"
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period="2000-01"))
    db.commit()

    crud.modify_user_bs_extra(db, db.query(User).filter(User.id == USER_ID).one(), delta_bytes=20 * GB)
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 30 * GB
    assert user.bs_extra_period == now


def test_reset_pool_sets_current_period(db):
    from app.db import crud

    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = "2000-01"
    db.commit()

    crud.reset_user_bs_extra_pool(db, db.query(User).filter(User.id == USER_ID).one())
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 0
    assert user.bs_extra_period == period_keys(datetime.utcnow())


def test_update_user_sets_bs_limit_total(db):
    from app.db import crud
    from app.models.user import UserModify

    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 2 * GB
    db.commit()

    modify = UserModify(
        proxies={},
        bs_limit_total=8 * GB,
    )
    crud.update_user(db, db.query(User).filter(User.id == USER_ID).one(), modify)
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 5 * GB
    assert user.bs_monthly_limit_total == 8 * GB


def test_bs_extra_effective_is_purchased_pool_only(db):
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = None
    db.commit()

    dbuser = db.query(User).filter(User.id == USER_ID).one()
    assert dbuser.bs_extra_effective == 0
    assert dbuser.bs_monthly_limit_total == 3 * GB

    dbuser.bs_extra = 10 * GB
    dbuser.bs_extra_period = period_keys(datetime.utcnow())
    db.commit()

    dbuser = db.query(User).filter(User.id == USER_ID).one()
    assert dbuser.bs_extra_effective == 10 * GB
    assert dbuser.bs_monthly_limit_total == 13 * GB


def test_bs_extra_effective_uses_normalized_pool(db):
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = "2000-01"
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period="2000-01"))
    db.commit()

    dbuser = db.query(User).filter(User.id == USER_ID).one()
    assert dbuser.bs_extra_effective == 10 * GB
    assert dbuser.bs_monthly_limit_total == 13 * GB


def test_update_user_sets_bs_extra_amount(db):
    from app.db import crud
    from app.models.user import UserModify

    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 2 * GB
    db.commit()

    modify = UserModify(
        proxies={},
        bs_extra=10 * GB,
    )
    crud.update_user(db, db.query(User).filter(User.id == USER_ID).one(), modify)
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 10 * GB
    assert user.bs_extra_effective == 10 * GB
    assert user.bs_monthly_limit_total == 13 * GB


def test_update_user_without_bs_fields_keeps_extra_pool(db):
    from app.db import crud
    from app.models.user import UserModify

    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB + 1
    user.bs_extra_period = period_keys(datetime.utcnow())
    db.commit()

    modify = UserModify(proxies={}, note="без смены пула")
    crud.update_user(db, db.query(User).filter(User.id == USER_ID).one(), modify)
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 10 * GB + 1
    assert user.note == "без смены пула"


def test_update_user_rejects_bs_extra_and_limit_total_together(db):
    from app.db import crud
    from app.models.user import UserModify

    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 2 * GB
    user.data_limit = 5 * GB
    user.note = "old"
    db.commit()

    modify = UserModify(
        proxies={},
        bs_extra=0,
        bs_limit_total=8 * GB,
        data_limit=1 * GB,
        note="new",
    )
    with pytest.raises(ValueError, match="одновременно"):
        crud.update_user(db, db.query(User).filter(User.id == USER_ID).one(), modify)
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 2 * GB
    assert user.data_limit == 5 * GB
    assert user.note == "old"


def test_update_user_rejects_limit_total_below_monthly(db):
    from app.db import crud
    from app.models.user import UserModify

    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 2 * GB
    db.commit()

    modify = UserModify(proxies={}, bs_limit_total=1 * GB)
    with pytest.raises(ValueError, match="меньше месячного лимита"):
        crud.update_user(db, db.query(User).filter(User.id == USER_ID).one(), modify)
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 2 * GB


def test_user_modify_rejects_negative_bs_extra_without_proxies():
    from pydantic import ValidationError

    from app.models.user import UserModify

    with pytest.raises(ValidationError) as exc:
        UserModify(bs_extra=-1)
    assert "bs_extra" in str(exc.value)


def test_user_modify_rejects_negative_bs_extra_with_proxies():
    from pydantic import ValidationError

    from app.models.user import UserModify

    with pytest.raises(ValidationError) as extra_exc:
        UserModify(proxies={}, bs_extra=-1)
    assert "bs_extra" in str(extra_exc.value)


def test_user_modify_rejects_negative_fractional_bs_extra():
    from pydantic import ValidationError

    from app.models.user import UserModify

    with pytest.raises(ValidationError) as exc:
        UserModify(bs_extra=-0.5)
    assert "bs_extra" in str(exc.value)


def test_bs_pool_state_cache_misses_after_month_change(db, monkeypatch):
    from app.xray import bs_limit

    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 10 * GB
    user.bs_extra_period = period_keys(datetime.utcnow())
    db.commit()

    dbuser = db.query(User).filter(User.id == USER_ID).one()
    assert dbuser.bs_extra_effective == 10 * GB

    key, _state = dbuser.__dict__["_bs_pool_state_cache"]
    dbuser.__dict__["_bs_pool_state_cache"] = (key, (3 * GB, 999))
    assert dbuser.bs_extra_effective == 999

    monkeypatch.setattr(bs_limit, "period_keys", lambda now: "2099-01")
    assert dbuser.bs_extra_effective == 10 * GB


def test_revoke_user_sub_rotates_keys_without_bs_limit_total(db, monkeypatch):
    """Сброс ссылки передаёт в update_user только ключи, не UserResponse.

    UserResponse наследует bs_extra, но не bs_limit_total. При пустом bs_extra
    update_user доходил до modify.bs_limit_total и отвечал 500.
    """
    from app.db import crud
    from app.db import models as db_models
    from app.models.proxy import ProxyTypes

    class _FakeXrayConfig:
        inbounds_by_protocol: dict = {}

    monkeypatch.setattr(db_models.xray, "config", _FakeXrayConfig(), raising=False)

    old_id = "35e4e39c-7d5c-4f4b-8b71-558e4f37ff53"
    user = db.query(User).filter(User.id == USER_ID).one()
    user.subscription_token = "sub-token"
    user.bs_extra = None
    user.note = "keep-me"
    db.add(Proxy(user_id=USER_ID, type=ProxyTypes.VLESS, settings={"id": old_id, "flow": ""}))
    db.add(UserDevice(user_id=USER_ID, hwid="hw-1", status="active"))
    db.commit()

    crud.revoke_user_sub(db, db.query(User).filter(User.id == USER_ID).one())
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    proxy = db.query(Proxy).filter(Proxy.user_id == USER_ID).one()
    device = db.query(UserDevice).filter(UserDevice.user_id == USER_ID).one()
    assert user.subscription_token is None
    assert user.sub_revoked_at is not None
    assert user.bs_extra is None
    assert user.note == "keep-me"
    assert proxy.settings["id"] != old_id
    assert device.status == "revoked"


def test_revoke_user_sub_keeps_existing_next_plan(db, monkeypatch):
    """Сброс ссылки не передаёт next_plan, и запланированный тариф остаётся."""
    from app.db import crud
    from app.db import models as db_models
    from app.db.models import NextPlan
    from app.models.proxy import ProxyTypes

    class _FakeXrayConfig:
        inbounds_by_protocol: dict = {}

    monkeypatch.setattr(db_models.xray, "config", _FakeXrayConfig(), raising=False)

    db.add(
        Proxy(
            user_id=USER_ID, type=ProxyTypes.VLESS, settings={"id": "35e4e39c-7d5c-4f4b-8b71-558e4f37ff53", "flow": ""}
        )
    )
    db.add(
        NextPlan(
            user_id=USER_ID,
            data_limit=5 * GB,
            expire=1_893_456_000,
            add_remaining_traffic=True,
            fire_on_either=False,
        )
    )
    db.commit()

    crud.revoke_user_sub(db, db.query(User).filter(User.id == USER_ID).one())
    db.expire_all()

    plan = db.query(NextPlan).filter(NextPlan.user_id == USER_ID).one()
    assert plan.data_limit == 5 * GB
    assert plan.expire == 1_893_456_000
    assert plan.add_remaining_traffic is True
    assert plan.fire_on_either is False


def test_update_user_clears_next_plan_only_when_explicitly_null(db):
    from app.db import crud
    from app.db.models import NextPlan
    from app.models.user import UserModify

    db.add(
        NextPlan(
            user_id=USER_ID,
            data_limit=5 * GB,
            expire=1_893_456_000,
            add_remaining_traffic=True,
            fire_on_either=False,
        )
    )
    db.commit()

    crud.update_user(db, db.query(User).filter(User.id == USER_ID).one(), UserModify(proxies={}, note="без тарифа"))
    db.expire_all()
    plan = db.query(NextPlan).filter(NextPlan.user_id == USER_ID).one()
    assert plan.data_limit == 5 * GB
    assert db.query(User).filter(User.id == USER_ID).one().note == "без тарифа"

    crud.update_user(db, db.query(User).filter(User.id == USER_ID).one(), UserModify(proxies={}, next_plan=None))
    db.expire_all()
    assert db.query(NextPlan).filter(NextPlan.user_id == USER_ID).one_or_none() is None


@pytest.mark.parametrize("global_limit,personal_limit", [(3 * GB, GB), (3 * GB, 8 * GB), (0, 2 * GB)])
def test_personal_bs_limit_replaces_global_base_and_adds_pool(db, global_limit, personal_limit):
    from app.db import crud

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, global_limit)
    user.bs_monthly_limit = personal_limit
    user.bs_extra = 20 * GB
    user.bs_extra_period = now
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=GB, monthly_period=now))
    db.commit()
    db.expire_all()

    dbuser = db.query(User).filter(User.id == USER_ID).one()
    assert dbuser.bs_monthly_limit_total == personal_limit + 20 * GB
    assert dbuser.bs_extra_effective == 20 * GB
    assert crud.get_bs_state(db, dbuser) == {
        "monthly_used": GB,
        "monthly_limit": personal_limit,
        "pool": 20 * GB,
        "limit_total": personal_limit + 20 * GB,
    }
    assert dbuser.bs_extra == 20 * GB


def test_personal_bs_limit_zero_is_real_effective_limit(db):
    user = _bot_with_limit(db, 3 * GB)
    user.bs_monthly_limit = 0
    db.commit()
    db.expire_all()

    dbuser = db.query(User).filter(User.id == USER_ID).one()
    assert dbuser.bs_monthly_limit_total == 0
    assert dbuser.bs_extra_effective == 0


def test_update_user_personal_bs_limit_omitted_set_and_clear(db):
    from app.db import crud
    from app.models.user import UserModify

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_extra = 2 * GB
    user.bs_extra_period = now
    db.commit()

    crud.update_user(db, user, UserModify(proxies={}, bs_monthly_limit=GB))
    assert user.bs_monthly_limit == GB
    crud.update_user(db, user, UserModify(proxies={}, note="omitted"))
    assert user.bs_monthly_limit == GB
    crud.update_user(db, user, UserModify(proxies={}, bs_monthly_limit=None))
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_monthly_limit is None
    assert user.bs_monthly_limit_total == 5 * GB
    assert user.bs_extra == 2 * GB


def test_update_user_allows_personal_limit_with_pool_change(db):
    from app.db import crud
    from app.models.user import UserModify

    user = _bot_with_limit(db, 3 * GB)
    db.commit()

    crud.update_user(db, user, UserModify(proxies={}, bs_monthly_limit=GB, bs_extra=2 * GB))
    db.expire_all()
    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_monthly_limit == GB
    assert user.bs_extra == 2 * GB
    assert user.bs_monthly_limit_total == 3 * GB


def test_personal_bs_subscription_suffix_includes_pool(db):
    from app.subscription.bs_context_builder import load_bs_usage_suffix

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 3 * GB)
    user.bs_monthly_limit = 5 * GB
    user.bs_extra = 2 * GB
    user.bs_extra_period = now
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=6 * GB, monthly_period=now))
    db.commit()

    assert load_bs_usage_suffix(db, USER_ID, 3 * GB, 5 * GB) == " - (6/7 ГБ)"


def test_review_bs_nodes_blocks_zero_override_without_usage(db, monkeypatch):
    from contextlib import nullcontext

    from app.db.models import NodeUserBlock
    from app.jobs import review_bs_nodes

    user = db.query(User).filter(User.id == USER_ID).one()
    user.bs_monthly_limit = 0
    db.commit()
    monkeypatch.setattr(review_bs_nodes, "GetDB", lambda: nullcontext(db))
    monkeypatch.setattr(
        review_bs_nodes.xray,
        "operations",
        types.SimpleNamespace(remove_user_from_node=lambda *args: None),
        raising=False,
    )

    review_bs_nodes.review_bs_nodes()

    blocks = db.query(NodeUserBlock).filter(NodeUserBlock.user_id == USER_ID).all()
    assert [(block.node_id, block.period) for block in blocks] == [(NODE_ID, "agg")]


def test_review_bs_nodes_adds_pool_to_positive_override(db, monkeypatch):
    from contextlib import nullcontext

    from app.db.models import NodeUserBlock
    from app.jobs import review_bs_nodes

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 100 * GB)
    user.bs_monthly_limit = 2 * GB
    user.bs_extra = 100 * GB
    user.bs_extra_period = now
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=102 * GB, monthly_period=now))
    db.commit()
    monkeypatch.setattr(review_bs_nodes, "GetDB", lambda: nullcontext(db))
    monkeypatch.setattr(
        review_bs_nodes.xray,
        "operations",
        types.SimpleNamespace(remove_user_from_node=lambda *args: None),
        raising=False,
    )

    review_bs_nodes.review_bs_nodes()

    assert db.query(NodeUserBlock).filter(NodeUserBlock.user_id == USER_ID, NodeUserBlock.node_id == NODE_ID).one()


def test_create_user_saves_personal_bs_limit(db, monkeypatch):
    from app.db import crud
    from app.models import user as user_model
    from app.models.user import UserCreate

    monkeypatch.setattr(
        user_model.xray,
        "config",
        types.SimpleNamespace(inbounds_by_tag={}, inbounds_by_protocol={}),
        raising=False,
    )
    monkeypatch.setattr(crud, "create_subscription_token", lambda username: "test-token")
    created = UserCreate(
        username="personal_bs",
        proxies={"vless": {}},
        inbounds={"vless": []},
        bs_monthly_limit=7 * GB,
    )
    dbuser = crud.create_user(db, created)
    assert dbuser.bs_monthly_limit == 7 * GB


def test_personal_bs_pool_is_not_carried_to_next_month(db):
    from app.db import crud

    user = _bot_with_limit(db, 100 * GB)
    user.bs_monthly_limit = 5 * GB
    user.bs_extra = 2 * GB
    user.bs_extra_period = "2000-01"
    db.commit()
    db.expire_all()

    dbuser = db.query(User).filter(User.id == USER_ID).one()
    assert dbuser.bs_monthly_limit_total == 5 * GB
    assert dbuser.bs_extra_effective == 0
    assert (
        crud.normalize_bs_extra_period(
            db,
            USER_ID,
            5 * GB,
            period_keys(datetime.utcnow()),
            persist=True,
        )
        == 0
    )
    db.expire_all()
    assert db.query(User).filter(User.id == USER_ID).one().bs_extra == 0


def test_personal_bs_pool_always_resets_on_prolong(db):
    from app.db import crud

    user = _bot_with_limit(db, 3 * GB)
    user.bs_monthly_limit = 5 * GB
    user.bs_extra = 2 * GB
    db.commit()

    crud.modify_user_bs_extra(db, user, reset=True)
    db.expire_all()
    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_monthly_limit == 5 * GB
    assert user.bs_extra == 0


def test_personal_bs_pool_can_be_purchased_with_global_zero(db):
    from app.db import crud
    from app.models.user import UserModify

    user = _bot_with_limit(db, 0)
    user.bs_monthly_limit = 5 * GB
    db.commit()

    crud.update_user(db, user, UserModify(proxies={}, bs_extra=2 * GB))
    db.expire_all()
    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 2 * GB
    assert user.bs_monthly_limit_total == 7 * GB


def test_review_bs_nodes_does_not_block_base_usage_when_pool_available(db, monkeypatch):
    from contextlib import nullcontext

    from app.db.models import NodeUserBlock
    from app.jobs import review_bs_nodes

    now = period_keys(datetime.utcnow())
    user = _bot_with_limit(db, 100 * GB)
    user.bs_monthly_limit = 2 * GB
    user.bs_extra = 100 * GB
    user.bs_extra_period = now
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=2 * GB, monthly_period=now))
    db.commit()
    monkeypatch.setattr(review_bs_nodes, "GetDB", lambda: nullcontext(db))

    review_bs_nodes.review_bs_nodes()

    assert db.query(NodeUserBlock).filter(NodeUserBlock.user_id == USER_ID).count() == 0


def test_record_bs_usage_uses_per_user_rolling_periods(db, patched_getdb):
    from datetime import timedelta

    second_id = USER_ID + 1
    first_anchor = datetime.utcnow().replace(microsecond=0) - timedelta(days=2)
    second_anchor = datetime.utcnow().replace(microsecond=0) - timedelta(days=10)
    first = db.query(User).filter(User.id == USER_ID).one()
    first.bs_reset_strategy = "day"
    first.bs_last_reset_at = first_anchor
    second = User(
        id=second_id,
        username="TEST100_SECOND",
        created_at=second_anchor,
        bs_reset_strategy="month",
        bs_last_reset_at=second_anchor,
    )
    db.add(second)
    db.commit()

    record_bs_user_stats(
        [{"uid": USER_ID, "value": 100}, {"uid": second_id, "value": 200}],
        NODE_ID,
    )
    record_bs_user_stats(
        [{"uid": USER_ID, "value": 25}, {"uid": second_id, "value": 50}],
        NODE_ID,
    )

    rows = db.query(NodeUserBsUsage).order_by(NodeUserBsUsage.user_id).all()
    assert [(r.user_id, r.monthly_used, r.monthly_period) for r in rows] == [
        (USER_ID, 125, first_anchor.isoformat(timespec="seconds")),
        (second_id, 250, second_anchor.isoformat(timespec="seconds")),
    ]


def test_ordinary_reset_does_not_touch_bs_usage(db):
    from app.db import crud

    user = db.query(User).filter(User.id == USER_ID).one()
    user.used_traffic = 500
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=300, monthly_period="keep-me"))
    db.commit()

    crud.reset_user_data_usage(db, user)
    db.expire_all()

    assert db.query(User).filter(User.id == USER_ID).one().used_traffic == 0
    row = db.query(NodeUserBsUsage).filter(NodeUserBsUsage.user_id == USER_ID).one()
    assert (row.monthly_used, row.monthly_period) == (300, "keep-me")


def test_mass_ordinary_reset_does_not_touch_bs_usage(db):
    from app.db import crud

    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=300, monthly_period="keep-me"))
    db.commit()
    crud.reset_all_users_data_usage(db)
    db.expire_all()
    assert db.query(NodeUserBsUsage).filter(NodeUserBsUsage.user_id == USER_ID).one().monthly_used == 300


def test_independent_bs_reset_preserves_limit_and_calendar_extra(db, monkeypatch):
    from contextlib import nullcontext
    from datetime import timedelta

    from app.jobs import reset_user_bs_data_usage as bs_reset_job

    user = db.query(User).filter(User.id == USER_ID).one()
    user.bs_reset_strategy = "day"
    user.bs_last_reset_at = datetime.utcnow() - timedelta(days=1)
    user.bs_monthly_limit = 7 * GB
    user.bs_extra = 2 * GB
    user.bs_extra_period = period_keys(datetime.utcnow())
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=300, monthly_period="old-period"))
    db.commit()
    monkeypatch.setattr(bs_reset_job, "GetDB", lambda: nullcontext(db))

    bs_reset_job.reset_user_bs_data_usage()
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert db.query(NodeUserBsUsage).filter(NodeUserBsUsage.user_id == USER_ID).count() == 0
    assert user.bs_monthly_limit == 7 * GB
    assert user.bs_reset_strategy == "day"
    assert user.bs_extra == 2 * GB
    assert user.bs_extra_period == period_keys(datetime.utcnow())
    assert user.bs_last_reset_at is not None


def test_current_rolling_usage_is_charged_against_stale_calendar_extra(db):
    user = _bot_with_limit(db, 3 * GB)
    anchor = datetime.utcnow().replace(microsecond=0)
    user.bs_last_reset_at = anchor
    user.bs_extra = 10 * GB
    user.bs_extra_period = "2000-01"
    db.add(
        NodeUserBsUsage(
            user_id=USER_ID,
            node_id=NODE_ID,
            monthly_used=8 * GB,
            monthly_period=anchor.isoformat(timespec="seconds"),
        )
    )
    db.commit()
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra_effective == 10 * GB
    assert user.bs_monthly_used == 8 * GB
    assert user.bs_monthly_limit_total == 13 * GB


def test_update_user_changes_only_bs_strategy_and_keeps_anchor(db):
    from app.db import crud
    from app.models.user import UserModify

    user = db.query(User).filter(User.id == USER_ID).one()
    anchor = datetime.utcnow().replace(microsecond=0)
    user.bs_last_reset_at = anchor
    db.commit()

    crud.update_user(db, user, UserModify(proxies={}, bs_reset_strategy="week"))
    db.expire_all()
    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_reset_strategy == "week"
    assert user.bs_last_reset_at == anchor


def test_user_bs_strategy_api_default_and_validation():
    from pydantic import ValidationError

    from app.models.user import User, UserModify

    assert User().bs_reset_strategy == "month"
    assert UserModify(bs_reset_strategy="year").bs_reset_strategy == "year"
    with pytest.raises(ValidationError):
        UserModify(bs_reset_strategy="no_reset")


def test_user_dialog_submits_bs_reset_strategy():
    from pathlib import Path

    source = (Path(__file__).parent.parent / "app/dashboard/src/components/UserDialog.tsx").read_text()
    user_type = (Path(__file__).parent.parent / "app/dashboard/src/types/User.ts").read_text()
    assert 'bs_reset_strategy: "month"' in source
    assert 'name="bs_reset_strategy"' in source
    assert 'z.enum(["day", "week", "month", "year"])' in source
    assert '| "bs_reset_strategy"' in user_type


def test_review_bs_nodes_uses_each_users_current_rolling_period(db, monkeypatch):
    from contextlib import nullcontext

    from app.db.models import NodeUserBlock
    from app.jobs import review_bs_nodes

    second_id = USER_ID + 1
    first_anchor = datetime.utcnow().replace(microsecond=0)
    second_anchor = first_anchor.replace(year=first_anchor.year - 1)
    first = db.query(User).filter(User.id == USER_ID).one()
    first.bs_monthly_limit = GB
    first.bs_last_reset_at = first_anchor
    second = User(
        id=second_id,
        username="TEST100_REVIEW_SECOND",
        created_at=second_anchor,
        bs_monthly_limit=GB,
        bs_last_reset_at=second_anchor,
    )
    db.add(second)
    db.add_all(
        [
            NodeUserBsUsage(
                user_id=USER_ID,
                node_id=NODE_ID,
                monthly_used=2 * GB,
                monthly_period=first_anchor.isoformat(timespec="seconds"),
            ),
            NodeUserBsUsage(
                user_id=second_id,
                node_id=NODE_ID,
                monthly_used=2 * GB,
                monthly_period="expired-period",
            ),
        ]
    )
    db.commit()
    monkeypatch.setattr(review_bs_nodes, "GetDB", lambda: nullcontext(db))
    monkeypatch.setattr(
        review_bs_nodes.xray,
        "operations",
        types.SimpleNamespace(
            remove_user_from_node=lambda *args: None,
            add_user_to_node=lambda *args: None,
        ),
        raising=False,
    )

    review_bs_nodes.review_bs_nodes()

    blocked_ids = {uid for (uid,) in db.query(NodeUserBlock.user_id).all()}
    assert blocked_ids == {USER_ID}


def _bs_user_with_inbound(db, monkeypatch):
    from app import xray
    from app.db.models import ProxyInbound
    from app.models.proxy import ProxyTypes

    inbound = ProxyInbound(tag="bs-vless")
    node = db.query(Node).filter(Node.id == NODE_ID).one()
    node.inbounds = [inbound]
    user = db.query(User).filter(User.id == USER_ID).one()
    user.proxies = [Proxy(type=ProxyTypes.VLESS, settings={}, excluded_inbounds=[inbound])]
    db.commit()
    config = types.SimpleNamespace(
        inbounds_by_protocol={ProxyTypes.VLESS: [{"tag": "bs-vless"}]},
        inbounds_by_tag={"bs-vless": {"tag": "bs-vless"}},
    )
    monkeypatch.setattr(xray, "config", config, raising=False)
    return user


def test_enabling_bs_inbound_starts_individual_period(db, monkeypatch):
    from app.db import crud
    from app.models.proxy import ProxyTypes
    from app.models.user import UserModify

    user = _bs_user_with_inbound(db, monkeypatch)
    old_anchor = datetime(2020, 1, 1)
    user.bs_last_reset_at = old_anchor
    user.bs_extra = 7 * GB
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=123, monthly_period="old"))
    db.commit()

    modify = UserModify(
        proxies={ProxyTypes.VLESS: {}},
        inbounds={ProxyTypes.VLESS: ["bs-vless"]},
    )
    updated = crud.update_user(db, user, modify)

    assert updated.bs_last_reset_at > old_anchor
    assert updated.bs_extra == 0
    assert db.query(NodeUserBsUsage).filter(NodeUserBsUsage.user_id == USER_ID).count() == 0
    first_anchor = updated.bs_last_reset_at

    # Повторное сохранение уже включённого БС не начинает новый период.
    crud.update_user(db, updated, modify)
    assert updated.bs_last_reset_at == first_anchor


def test_non_bs_inbound_and_unrelated_update_do_not_restart_period(db, monkeypatch):
    from app.db import crud
    from app.models.user import UserModify

    user = _bs_user_with_inbound(db, monkeypatch)
    old_anchor = datetime(2020, 1, 1)
    user.bs_last_reset_at = old_anchor
    db.commit()

    crud.update_user(db, user, UserModify(proxies={}, note="no access change"))
    assert user.bs_last_reset_at == old_anchor


def test_expired_renewal_with_enabled_bs_starts_new_period(db, monkeypatch):
    from datetime import timedelta

    from app.db import crud
    from app.models.proxy import ProxyTypes
    from app.models.user import UserModify, UserStatus

    user = _bs_user_with_inbound(db, monkeypatch)
    crud.update_user(
        db,
        user,
        UserModify(proxies={ProxyTypes.VLESS: {}}, inbounds={ProxyTypes.VLESS: ["bs-vless"]}),
    )
    old_anchor = datetime.utcnow() - timedelta(days=10)
    user.status = UserStatus.expired
    user.bs_last_reset_at = old_anchor
    user.bs_extra = 7 * GB
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=123, monthly_period="old"))
    db.commit()

    updated = crud.update_user(
        db,
        user,
        UserModify(proxies={}, expire=int((datetime.utcnow() + timedelta(days=30)).timestamp())),
    )

    assert updated.status == UserStatus.active
    assert updated.bs_last_reset_at > old_anchor
    assert updated.bs_extra == 0
    assert db.query(NodeUserBsUsage).filter(NodeUserBsUsage.user_id == USER_ID).count() == 0


def test_active_renewal_with_enabled_bs_keeps_current_period(db, monkeypatch):
    from datetime import timedelta

    from app.db import crud
    from app.models.proxy import ProxyTypes
    from app.models.user import UserModify, UserStatus

    user = _bs_user_with_inbound(db, monkeypatch)
    crud.update_user(
        db,
        user,
        UserModify(proxies={ProxyTypes.VLESS: {}}, inbounds={ProxyTypes.VLESS: ["bs-vless"]}),
    )
    old_anchor = datetime.utcnow() - timedelta(days=10)
    user.status = UserStatus.active
    user.bs_last_reset_at = old_anchor
    user.bs_extra = 7 * GB
    db.commit()

    updated = crud.update_user(
        db,
        user,
        UserModify(proxies={}, expire=int((datetime.utcnow() + timedelta(days=30)).timestamp())),
    )

    assert updated.status == UserStatus.active
    assert updated.bs_last_reset_at == old_anchor
    assert updated.bs_extra == 7 * GB


def test_expired_renewal_without_bs_does_not_start_period(db):
    from datetime import timedelta

    from app.db import crud
    from app.models.user import UserModify, UserStatus

    user = db.query(User).filter(User.id == USER_ID).one()
    old_anchor = datetime.utcnow() - timedelta(days=10)
    user.status = UserStatus.expired
    user.bs_last_reset_at = old_anchor
    user.bs_extra = 7 * GB
    db.commit()

    updated = crud.update_user(
        db,
        user,
        UserModify(proxies={}, expire=int((datetime.utcnow() + timedelta(days=30)).timestamp())),
    )

    assert updated.status == UserStatus.active
    assert updated.bs_last_reset_at == old_anchor
    assert updated.bs_extra == 7 * GB


def test_global_extra_expires_on_individual_rolling_reset(db, monkeypatch):
    from contextlib import nullcontext
    from datetime import timedelta

    from app.jobs import reset_user_bs_data_usage as bs_reset_job

    user = _bot_with_limit(db, 3 * GB)
    user.bs_last_reset_at = datetime.utcnow() - timedelta(days=30)
    user.bs_extra = 10 * GB
    user.bs_extra_period = "2000-01"
    db.add(NodeUserBsUsage(user_id=USER_ID, node_id=NODE_ID, monthly_used=8 * GB, monthly_period="old"))
    db.commit()
    monkeypatch.setattr(bs_reset_job, "GetDB", lambda: nullcontext(db))

    bs_reset_job.reset_user_bs_data_usage()
    db.expire_all()

    user = db.query(User).filter(User.id == USER_ID).one()
    assert user.bs_extra == 0
    assert user.bs_monthly_limit_total == 3 * GB
    assert db.query(NodeUserBsUsage).filter(NodeUserBsUsage.user_id == USER_ID).count() == 0
