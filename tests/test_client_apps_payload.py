from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.models.settings import DEFAULT_CLIENT_APPS, PLATFORMS, ClientAppsPayload, merge_client_apps_defaults


def _payload(**overrides) -> dict:
    base = {
        "apps": [
            {
                "id": "happ",
                "name": "Happ Proxy",
                "scheme": "happ",
                "enabled": True,
                "links": {"android": "https://play.google.com/store/apps/details?id=com.happproxy"},
            }
        ],
        "primary_by_platform": {"android": "happ"},
    }
    base.update(overrides)
    return base


def test_valid_payload_normalizes_missing_links_to_empty_strings():
    payload = ClientAppsPayload.model_validate(_payload())

    assert payload.apps[0].links["ios_ru"] == ""
    assert payload.apps[0].links["android"].startswith("https://")


def test_javascript_scheme_is_rejected():
    with pytest.raises(ValidationError):
        ClientAppsPayload.model_validate(
            _payload(
                apps=[
                    {
                        "id": "evil",
                        "name": "Evil",
                        "scheme": "javascript",
                        "enabled": True,
                        "links": {"android": "javascript:alert(1)"},
                    }
                ],
                primary_by_platform={},
            )
        )


def test_non_http_link_is_rejected():
    with pytest.raises(ValidationError):
        ClientAppsPayload.model_validate(
            _payload(
                apps=[
                    {
                        "id": "happ",
                        "name": "Happ Proxy",
                        "scheme": "happ",
                        "enabled": True,
                        "links": {"android": "ftp://example.com/app.apk"},
                    }
                ]
            )
        )


def test_duplicate_app_id_is_rejected():
    app = {"id": "happ", "name": "Happ", "scheme": "happ", "enabled": True, "links": {}}
    with pytest.raises(ValidationError):
        ClientAppsPayload.model_validate(_payload(apps=[app, dict(app)], primary_by_platform={}))


def test_primary_pointing_to_unknown_app_is_rejected():
    with pytest.raises(ValidationError):
        ClientAppsPayload.model_validate(_payload(primary_by_platform={"android": "nope"}))


def test_primary_pointing_to_disabled_app_is_rejected():
    with pytest.raises(ValidationError):
        ClientAppsPayload.model_validate(
            _payload(
                apps=[
                    {
                        "id": "happ",
                        "name": "Happ Proxy",
                        "scheme": "happ",
                        "enabled": False,
                        "links": {"android": "https://play.google.com/store/apps/details?id=com.happproxy"},
                    }
                ]
            )
        )


def test_merge_returns_defaults_for_empty_raw():
    assert merge_client_apps_defaults(None) == DEFAULT_CLIENT_APPS
    assert merge_client_apps_defaults({}) == DEFAULT_CLIENT_APPS


def test_merge_falls_back_to_defaults_on_broken_data():
    assert merge_client_apps_defaults({"apps": "garbage"}) == DEFAULT_CLIENT_APPS


def test_app_store_notice_defaults_to_enabled_for_existing_settings():
    payload = ClientAppsPayload.model_validate(_payload())

    assert payload.show_app_store_notice is True
    assert merge_client_apps_defaults(_payload())["show_app_store_notice"] is True


def test_app_store_notice_can_be_disabled():
    payload = ClientAppsPayload.model_validate(_payload(show_app_store_notice=False))

    assert payload.show_app_store_notice is False
    assert merge_client_apps_defaults(_payload(show_app_store_notice=False))["show_app_store_notice"] is False


def test_enabled_platforms_default_to_all_for_existing_settings():
    payload = ClientAppsPayload.model_validate(_payload())

    assert payload.enabled_platforms == list(PLATFORMS)
    assert merge_client_apps_defaults(_payload())["enabled_platforms"] == list(PLATFORMS)


def test_enabled_platforms_can_hide_linux_and_normalize_order():
    payload = ClientAppsPayload.model_validate(_payload(enabled_platforms=["windows", "ios", "android"]))

    assert payload.enabled_platforms == ["ios", "android", "windows"]
    assert "linux" not in payload.enabled_platforms


def test_unknown_or_duplicate_enabled_platform_is_rejected():
    with pytest.raises(ValidationError):
        ClientAppsPayload.model_validate(_payload(enabled_platforms=["ios", "ios"]))
    with pytest.raises(ValidationError):
        ClientAppsPayload.model_validate(_payload(enabled_platforms=["unknown"]))


def test_defaults_are_valid():
    ClientAppsPayload.model_validate(DEFAULT_CLIENT_APPS)
