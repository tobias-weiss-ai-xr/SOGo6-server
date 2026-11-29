"""SEC-10 regression: agent calendar query-arg validation must be 400, not 500.

``_events_query_args`` / the delete args call ``Schema().load()`` manually,
outside flask-smorest's ``@blp.arguments`` — a marshmallow ValidationError
there used to escape as a bare HTTP 500. Now it maps to 400 S000300.
"""
from __future__ import annotations

import pytest

from app import create_app
from app.utils import constants as cs


@pytest.fixture()
def client(monkeypatch):
    from app.auth.User import User

    app = create_app(cs.SOGO_OK)
    app.config["TESTING"] = True

    class FakeAuthUser:
        def __init__(self, *args, **kwargs):
            pass

        def check_user_and_fill_info(self, user):
            return True, user

    monkeypatch.setattr("app.init_get_system_and_default_domain_settings", lambda: ({}, {}))
    monkeypatch.setattr("app.init_get_user_domain_settings", lambda user: {})
    monkeypatch.setattr("app.InterfaceAuthUser", FakeAuthUser)
    monkeypatch.setattr("app.VoucherUserService.__init__", lambda self, ps: None)
    monkeypatch.setattr(
        "app.VoucherUserService.generate_user_from_voucher",
        staticmethod(lambda token: User("testuser@example.org", cn="Test User", domain="example.org")),
    )
    test_client = app.test_client()
    test_client.environ_base["HTTP_AUTHORIZATION"] = "Bearer test-token"
    return test_client


BASE = "/api/user/v1/agent/calendar"


def test_events_garbage_dates_400_not_500(client):
    resp = client.get(f"{BASE}/events?from=garbage&to=garbage")
    assert resp.status_code == 400, (resp.status_code, resp.get_json())
    assert resp.get_json()["error_code"] == "S000300", resp.get_json()


def test_events_missing_range_still_ok_or_400_not_500(client, monkeypatch):
    from unittest.mock import MagicMock
    import app.api.v1.agent.ApiAgentCalendar as mod

    inter = MagicMock()
    inter.get_events.return_value = ({"data": {"events": []}}, 200)
    monkeypatch.setattr(mod, "calendar_interface", lambda: inter)
    resp = client.get(f"{BASE}/events")
    assert resp.status_code != 500


def test_delete_bad_recurrence_400_not_500(client):
    resp = client.delete(f"{BASE}/events/some-key?recurrence_id=garbage")
    assert resp.status_code in (400, 404), (resp.status_code, resp.get_json())
    if resp.status_code == 400:
        assert resp.get_json()["error_code"] == "S000300", resp.get_json()


def test_freebusy_garbage_dates_400_not_500(client):
    resp = client.get(f"{BASE}/freebusy?uids=testuser@example.org&from=garbage&to=garbage")
    assert resp.status_code == 400, (resp.status_code, resp.get_json())
    assert resp.get_json()["error_code"] == "S000300", resp.get_json()


def test_freebusy_valid_dates_reach_interface_with_datetimes(client, monkeypatch):
    from datetime import datetime
    from unittest.mock import MagicMock
    import app.api.v1.agent.ApiAgentCalendar as mod

    inter = MagicMock()
    inter.get_freebusy.return_value = ({"data": {}}, 200)
    monkeypatch.setattr(mod, "calendar_interface", lambda: inter)
    resp = client.get(f"{BASE}/freebusy?uids=testuser@example.org&from=2026-11-29T00:00:00Z&to=2026-11-30T00:00:00Z")
    assert resp.status_code == 200, (resp.status_code, resp.get_json())
    body = inter.get_freebusy.call_args[0][0]
    # SEC-10b: the interface requires parsed datetimes, not raw strings
    assert isinstance(body["start"], datetime), type(body["start"])
    assert isinstance(body["end"], datetime), type(body["end"])
