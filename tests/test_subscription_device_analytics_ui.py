from __future__ import annotations

import json
import pathlib

import jinja2

_ROOT = pathlib.Path(__file__).parent.parent
_DIR = _ROOT / "app/templates/subscription"


def render() -> str:
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(_DIR)), undefined=jinja2.ChainableUndefined)
    return env.get_template("index.html").render(
        {
            "token": "TOKEN",
            "devices_json": json.dumps(
                [{"id": 1, "status": "active", "name": "iPhone Ивана", "device_model": "iPhone"}],
                ensure_ascii=False,
            ),
            "client_apps": {},
            "user": {
                "subscription_url": "https://sub.example.test/sub/TOKEN",
                "status": {"value": "active"},
                "device_limit": 3,
            },
            "devices": [],
            "sub_path": "sub",
            "sub_statics": "/statics/subscription/",
            "support": {"mode": "none"},
        }
    )


def test_analytics_tab_has_both_navigation_variants_and_filter_states():
    html = render()
    assert html.count("currentPage = 'analytics'") == 2
    assert html.count("currentPage === 'analytics'") >= 4
    assert "Аналитика" in html
    assert 'type="date" x-model="analyticsStart"' in html
    assert 'type="date" x-model="analyticsEnd"' in html
    assert "Загружаем трафик…" in html
    assert "За выбранный период трафика нет" in html
    assert "Не удалось загрузить аналитику" in html
    assert "Период анализа" in html and "Трафик устройств по локациям" in html
    assert 'x-for="group in analyticsDevices"' in html
    assert '<details class="analytics-device">' in html
    assert "Итого по устройству" in html
    assert "расход измерен на выходной ноде" not in html


def test_names_refresh_without_rename_controls_or_sensitive_fields():
    html = render()
    assert 'x-text="device.name || device.device_model"' in html
    assert "/TOKEN/devices`" in html
    assert "refreshDeviceNames" in html and "15000" in html
    assert "this.analyticsRows = this.analyticsRows.map" in html
    assert "device_name: update.name || update.device_model" in html
    assert "document.visibilityState === 'visible'" in html
    assert "Переименовать" not in html
    assert "device.hwid" not in html and "device.vless_uuid" not in html


def test_analytics_fetches_selected_range_and_never_injects_html():
    html = render()
    assert "new URLSearchParams({ start: this.analyticsStart, end: this.analyticsEnd })" in html
    assert "/TOKEN/analytics?${query}" in html
    assert 'x-text="group.device_name"' in html
    assert 'x-text="row.node_name"' in html
    assert 'x-text="bytesFormat(row.used_traffic)"' in html
    assert "x-html" not in html


def test_analytics_groups_rows_and_preserves_global_and_device_totals():
    html = render()
    assert "get analyticsDevices()" in html
    assert "const groups = new Map()" in html
    assert "group.rows.push(row)" in html
    assert "group.total += Number(row.used_traffic || 0)" in html
    assert 'x-text="bytesFormat(group.total)"' in html
    assert "get analyticsTotal()" in html
    assert "return this.analyticsRows.reduce" in html


def test_analytics_uses_existing_style_tokens():
    css = (_DIR / "styles/components.css").read_text()
    assert ".analytics-card" in css
    assert "background: var(--surface)" in css
    assert "border-radius: var(--large-border)" in css
    assert ".analytics-device__summary:focus-visible" in css
    assert ".analytics-filter input:focus-visible" in css
    assert "prefers-reduced-motion" in css
    assert "@media (max-width: 639px)" in css
