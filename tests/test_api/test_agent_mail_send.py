"""SEC-11 regression: agent mail_send_interface() must match the real ctor.

`agent/__init__.py:mail_send_interface` passed `user_domain_settings=` to
`InterfaceApiMailSend.__init__`, whose kwarg is `user_domain` — TypeError on
EVERY `POST /agent/mail/drafts/{key}/send` (bare 500, even for valid keys).
"""
from __future__ import annotations

import pytest

from app import create_app
from app.utils import constants as cs
from app.utils import errors as err
from app.utils.api.ApiBaseResponse import create_api_base_response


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


def test_draft_send_unknown_key_is_404_not_500(client, monkeypatch):
    """With the ctor-kwarg bug the route died with TypeError → 500 before any key check."""
    from app.interface.mail.InterfaceApiMailSend import InterfaceApiMailSend

    def patched_init(self, process_setting, user, user_domain):
        # minimal init — no LDAP/DB; the assertion is about the KWARG NAMES
        self.process_setting = process_setting
        self.user = user

    def fake_send_mail(self, account_id, mail_data, key=None):
        return create_api_base_response(None, err.ERROR_TMP_DRAFT_NOT_FOUND)

    monkeypatch.setattr(InterfaceApiMailSend, "__init__", patched_init)
    monkeypatch.setattr(InterfaceApiMailSend, "send_mail", fake_send_mail)

    resp = client.post(
        "/api/user/v1/agent/mail/drafts/nonexistent-key/send",
        data="{}",
        content_type="application/json",
    )
    assert resp.status_code != 500, (resp.status_code, resp.get_json())
    assert resp.status_code == 404, (resp.status_code, resp.get_json())
