"""SEC-09 regression: admin mailbox-debug must resolve the target user.

Before the fix, ApiMailboxDebug built ModuleMail with AnonymousUser() and a
wrong ``process_settings=`` kwarg (TypeError), so every request — regardless
of the user_uid path parameter — returned 500 S000360. Now an unknown uid
must yield 404 S000317 and a known uid must reach ModuleMail with the
resolved user (not an anonymous one).
"""
from __future__ import annotations

import pytest

from app import create_app
from app.utils import constants as cs
from app.utils import errors as err
from app.utils.exceptions import RequestException

ADMIN = "/api/admin/v1/mailbox-debug"


@pytest.fixture()
def admin_client(monkeypatch):
    from app.auth.Admin import Admin

    app = create_app(cs.SOGO_NOT_INIT)
    app.config["TESTING"] = True
    monkeypatch.setattr("app.VoucherAdminService.__init__", lambda self, ps: None)
    monkeypatch.setattr(
        "app.VoucherAdminService.generate_admin_from_voucher",
        staticmethod(lambda token: Admin("smoke-admin")),
    )
    return app.test_client()


def test_unknown_user_returns_404_not_500(admin_client, monkeypatch):
    import app.api.v1.admin.ApiMailboxDebug as dbg

    def _raise(uid):
        raise RequestException(f"User '{uid}' not found", error=err.ERROR_USER_PROFILE_NOT_FOUND)

    monkeypatch.setattr(dbg, "_resolve_target_user", _raise)

    for path in ("/nobody/raw/INBOX/1", "/nobody/headers/INBOX/1"):
        resp = admin_client.get(f"{ADMIN}{path}", headers={"Authorization": "Bearer x"})
        assert resp.status_code == 404, (path, resp.status_code, resp.get_json())
        body = resp.get_json()
        assert body["error_code"] == "S000317", body


def test_known_user_reaches_module_with_resolved_user(admin_client, monkeypatch):
    import app.api.v1.admin.ApiMailboxDebug as dbg
    from app.auth.User import User

    captured = {}

    class FakeModule:
        def __init__(self, user):
            captured["user"] = user

        def get_mail_raw(self, account_id, folder, uid):
            captured["call"] = (account_id, folder, uid)
            return {"raw": "Raw-Source-123"}

    target = User("testuser")
    target.mail = "testuser@example.org"
    monkeypatch.setattr(dbg, "_resolve_target_user", lambda uid: target)
    monkeypatch.setattr(dbg, "ModuleMail", lambda **kw: FakeModule(kw["user"]))

    resp = admin_client.get(f"{ADMIN}/testuser/raw/INBOX/42", headers={"Authorization": "Bearer x"})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["data"]["raw"] == "Raw-Source-123"
    # the resolved target user — not an anonymous one — drives the IMAP lookup
    assert captured["user"].uid == "testuser"
    assert captured["user"].mail == "testuser@example.org"
    assert captured["call"] == ("0", "INBOX", "42")
