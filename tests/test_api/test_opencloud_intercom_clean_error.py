"""W-1 regression: OpenCloud endpoints must degrade to a CLEAN 503 S000491.

When nubusintercom is not configured (INTERCOM_SHARED_SECRET unset) or
unreachable, `_call_intercom()` must return None and the handler must answer
ERROR_INTERCOM_UNREACHABLE (503 S000491). Before this fix the HMAC signature
was computed *outside* the try in `_call_intercom`, so a missing secret leaked
AggravatedException → unhandled 500 S999999 "Undefined Error" on every
/user/v1/opencloud/* request (observed live on vhrz2392).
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


def test_call_intercom_with_missing_secret_returns_none(monkeypatch):
    """No INTERCOM_SHARED_SECRET + body → clean None (was: unhandled raise)."""
    import app.api.v1.user.ApiOpenCloud as mod

    monkeypatch.delenv("INTERCOM_SHARED_SECRET", raising=False)
    monkeypatch.setattr(mod, "_INTERCOM_SECRET", "")
    result = mod._call_intercom("/api/v1/token/exchange", "POST", {"user_uid": "u", "scopes": [], "timestamp": 1})
    assert result is None


def test_call_intercom_unreachable_with_secret_returns_none(monkeypatch):
    """Secret present but service unreachable → clean None."""
    import app.api.v1.user.ApiOpenCloud as mod

    monkeypatch.setattr(mod, "_INTERCOM_SECRET", "s" * 32)
    monkeypatch.setattr(mod, "_INTERCOM_URL", "http://127.0.0.1:1")

    def _boom(*a, **k):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(mod.urllib.request, "urlopen", _boom)
    assert mod._call_intercom("/x", "GET") is None


def test_browse_missing_intercom_returns_503_not_500(client):
    """GET /user/v1/opencloud/files/browse with no intercom → 503 S000491."""
    import app.api.v1.user.ApiOpenCloud as mod

    # Force the exact prod-misconfiguration we fixed (no secret at all).
    import os

    if os.getenv("INTERCOM_SHARED_SECRET"):
        pytest.skip("INTERCOM_SHARED_SECRET is exported in this env; not the misconfig case")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(mod, "_INTERCOM_SECRET", "")
    try:
        resp = client.get("/api/user/v1/opencloud/files/browse?path=/&type=all")
        assert resp.status_code == 503, f"expected 503 got {resp.status_code}: {resp.get_data(as_text=True)[:150]}"
        body = resp.get_json(silent=True) or {}
        assert body.get("error_code") == "S000491"
        assert body.get("error_msg") == "Could not obtain intercom token"
    finally:
        monkeypatch.undo()
