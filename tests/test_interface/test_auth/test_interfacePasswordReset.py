"""Unit tests for InterfacePasswordReset (API layer for password recovery).

Tests the API-facing wrapper around ModulePasswordReset: domain setting checks,
user lookup, rate limiting, token generation, email sending, and the verify/reset
endpoints. External dependencies (ModuleAdminUser, ModulePasswordReset, domain
settings) are mocked.
"""
from unittest.mock import MagicMock, patch

import pytest

from app.interface.auth.InterfacePasswordReset import (
    InterfacePasswordReset,
    RATE_LIMIT_WINDOW,
    MAX_REQUESTS_PER_WINDOW,
)
from app.utils.exceptions import RequestException
from app.utils import errors as err


class FakeProcessSettings:
    """Fake process settings for testing."""
    SOGO_P_DB_TYPE = "PostgreSQL"
    SOGO_P_PUBLIC_BASE_URL = "http://localhost:3000"
    SOGO_P_SMTP_SERVER = "smtp.example.com"
    SOGO_P_SMTP_PORT = 587
    SOGO_P_SMTP_FROM = "noreply@example.com"

    def get_db_settings(self):
        return {"host": "localhost", "database": "test"}


class FakeModulePasswordReset:
    """Fake ModulePasswordReset for testing."""
    def __init__(self, *a, **kw):
        pass

    def create_reset_token(self, user_uid, ttl=3600):
        return "FAKE_TOKEN_" + user_uid

    def count_recent_tokens(self, user_uid, within_seconds=300):
        return 0  # no rate limit by default

    def validate_token(self, raw_token):
        if raw_token == "valid_token":
            return {"user_uid": "testuser", "id": 42}
        raise RequestException("Invalid token", err.ERROR_PWD_RESET_TOKEN_INVALID)

    def mark_token_used(self, token_id):
        pass

    def reset_password(self, user_uid, new_password):
        # Default: success; can be overridden per-test
        pass


class FakeModuleAdminUser:
    """Fake ModuleAdminUser for testing."""
    def __init__(self, *a, **kw):
        pass

    def get_user(self, uid):
        # Default: user found
        return {"uid": uid, "domain": "example.org", "mail": f"{uid}@example.org", "cn": uid}


@pytest.fixture
def interface():
    with patch(
        "app.interface.auth.InterfacePasswordReset.ModulePasswordReset",
        FakeModulePasswordReset,
    ):
        iface = InterfacePasswordReset(FakeProcessSettings())
        yield iface


class TestRequestReset:
    def test_user_not_found_returns_requested_true(self, interface, monkeypatch):
        # Patch ModuleAdminUser: exact lookup raises (unknown uid)
        mock_admin = MagicMock()
        mock_admin.get_user.side_effect = RequestException(
            "not found", error=err.ERROR_USER_PROFILE_NOT_FOUND
        )
        monkeypatch.setattr(
            "app.module.admin.ModuleAdminUser.ModuleAdminUser",
            lambda **kw: mock_admin,
        )
        result, status = interface.request_reset("unknown")
        assert result["data"]["requested"] is True
        assert status == 200

    def test_user_found_creates_token(self, interface, monkeypatch):
        mock_admin = MagicMock()
        mock_admin.get_user.return_value = {"uid": "alice", "domain": "example.org", "mail": "alice@example.org", "cn": "Alice"}
        monkeypatch.setattr(
            "app.module.admin.ModuleAdminUser.ModuleAdminUser",
            lambda **kw: mock_admin,
        )
        # Patch domain settings to enable password recovery
        monkeypatch.setattr(
            "app.config.init_config.init_get_user_domain_settings",
            lambda user: {"AUTH_SETTINGS": {"SOGO_D_PWD_RECOVERY": True}},
        )
        result, status = interface.request_reset("alice")
        assert result["data"]["requested"] is True
        assert status == 200

    def test_domain_recovery_disabled_returns_requested_true(self, interface, monkeypatch):
        mock_admin = MagicMock()
        mock_admin.get_user.return_value = {"uid": "alice", "domain": "example.org", "mail": "alice@example.org", "cn": "Alice"}
        monkeypatch.setattr(
            "app.module.admin.ModuleAdminUser.ModuleAdminUser",
            lambda **kw: mock_admin,
        )
        monkeypatch.setattr(
            "app.config.init_config.init_get_user_domain_settings",
            lambda user: {"AUTH_SETTINGS": {"SOGO_D_PWD_RECOVERY": False}},
        )
        result, status = interface.request_reset("alice")
        assert result["data"]["requested"] is True
        assert status == 200

    def test_rate_limited_returns_requested_true(self, interface, monkeypatch):
        mock_admin = MagicMock()
        mock_admin.get_user.return_value = {"uid": "alice", "domain": "example.org", "mail": "alice@example.org", "cn": "Alice"}
        monkeypatch.setattr(
            "app.module.admin.ModuleAdminUser.ModuleAdminUser",
            lambda **kw: mock_admin,
        )
        monkeypatch.setattr(
            "app.config.init_config.init_get_user_domain_settings",
            lambda user: {"AUTH_SETTINGS": {"SOGO_D_PWD_RECOVERY": True}},
        )
        # Simulate rate limit exceeded
        interface.module.count_recent_tokens = lambda uid, within_seconds: MAX_REQUESTS_PER_WINDOW
        result, status = interface.request_reset("alice")
        assert result["data"]["requested"] is True
        assert status == 200

    def test_builds_reset_link_with_base_url(self, interface, monkeypatch):
        mock_admin = MagicMock()
        mock_admin.get_user.return_value = {"uid": "alice", "domain": "example.org", "mail": "alice@example.org", "cn": "Alice"}
        monkeypatch.setattr(
            "app.module.admin.ModuleAdminUser.ModuleAdminUser",
            lambda **kw: mock_admin,
        )
        monkeypatch.setattr(
            "app.config.init_config.init_get_user_domain_settings",
            lambda user: {"AUTH_SETTINGS": {"SOGO_D_PWD_RECOVERY": True}},
        )
        # Patch send_reset_email to capture the link
        captured_link = []
        def capture_email(recipient_email, recipient_name, reset_link, **kw):
            captured_link.append(reset_link)
        interface.module.send_reset_email = capture_email
        interface.request_reset("alice")
        assert len(captured_link) == 1
        assert "FAKE_TOKEN_alice" in captured_link[0]
        assert "http://localhost:3000" in captured_link[0]


    LDAP_RECORD = {
        "uid": ["alice@example.org"],
        "mail": ["alice@example.org", "alice.alias@example.org"],
        "cn": ["Alice", "Alice Example"],
    }

    def _wire(self, interface, monkeypatch, record, recovery=True):
        mock_admin = MagicMock()
        mock_admin.get_user.return_value = record
        monkeypatch.setattr(
            "app.module.admin.ModuleAdminUser.ModuleAdminUser",
            lambda **kw: mock_admin,
        )
        seen = {}
        def settings_for(user):
            seen["domain"] = user.domain
            return {"AUTH_SETTINGS": {"SOGO_D_PWD_RECOVERY": recovery}}
        monkeypatch.setattr("app.config.init_config.init_get_user_domain_settings", settings_for)
        captured = {}
        def capture_token(user_uid, ttl=3600):
            captured["uid"] = user_uid
            return "tok-" + str(user_uid)
        def capture_email(recipient_email, recipient_name, reset_link, **kw):
            captured.update(email=recipient_email, name=recipient_name, link=reset_link)
        interface.module.create_reset_token = capture_token
        interface.module.send_reset_email = capture_email
        return mock_admin, seen, captured

    def test_lookup_is_the_exact_uid_not_a_substring_search(self, interface, monkeypatch):
        # "testuser" used to resolve to whichever matching uid sorted first (testuser2@…)
        mock_admin, _, captured = self._wire(interface, monkeypatch, self.LDAP_RECORD)
        interface.request_reset("alice@example.org")
        mock_admin.get_user.assert_called_once_with("alice@example.org")
        mock_admin.list_users.assert_not_called()

    def test_list_valued_ldap_attributes_become_strings(self, interface, monkeypatch):
        # parse_python_ldap_record yields every attribute as a list; uid went
        # into the SQL parameter and mail into msg["To"] as lists
        _, seen, captured = self._wire(interface, monkeypatch, self.LDAP_RECORD)
        interface.request_reset("alice@example.org")
        assert captured["uid"] == "alice@example.org"
        assert captured["email"] == "alice@example.org"
        assert captured["name"] == "Alice"
        assert captured["link"] == (
            "http://localhost:3000/auth/password-reset?token=tok-alice@example.org"
        )

    def test_empty_attributes_fall_back_to_the_requested_username(self, interface, monkeypatch):
        # no mail address → nothing to send, but the token is still for the requested uid
        _, seen, captured = self._wire(interface, monkeypatch, {"uid": [], "mail": [], "cn": []})
        interface.request_reset("alice@example.org")
        assert captured["uid"] == "alice@example.org"
        assert "email" not in captured


class TestVerifyToken:
    def test_valid_token_returns_user_uid(self, interface):
        result, status = interface.verify_token("valid_token")
        assert result["data"]["user_uid"] == "testuser"
        assert result["data"]["valid"] is True
        assert status == 200

    def test_invalid_token_returns_error(self, interface):
        result, status = interface.verify_token("invalid_token")
        assert result["data"] is None
        assert result["error_code"] == err.ERROR_PWD_RESET_TOKEN_INVALID.c
        assert status == err.ERROR_PWD_RESET_TOKEN_INVALID.h


class TestResetPassword:
    def test_valid_token_updates_password(self, interface, monkeypatch):
        # Patch ModuleAdminUser to succeed
        mock_admin = MagicMock()
        monkeypatch.setattr(
            "app.module.admin.ModuleAdminUser.ModuleAdminUser",
            lambda **kw: mock_admin,
        )
        result, status = interface.reset_password("valid_token", "newpass123")
        assert result["data"]["reset"] is True
        assert status == 200

    def test_short_password_returns_validation_error(self, interface):
        result, status = interface.reset_password("valid_token", "123")
        assert result["data"] is None
        assert result["error_code"] == err.ERROR_VALIDATION_ERROR.c

    def test_invalid_token_returns_error(self, interface):
        result, status = interface.reset_password("invalid_token", "newpass123")
        assert result["data"] is None
        assert result["error_code"] == err.ERROR_PWD_RESET_TOKEN_INVALID.c

    def test_reset_failure_returns_error(self, interface):
        # Make the fake module raise an error
        interface.module.reset_password = lambda uid, pw: (_ for _ in ()).throw(
            RequestException("LDAP failed", err.ERROR_PWD_RESET_UPDATE_FAILED)
        )
        result, status = interface.reset_password("valid_token", "newpass123")
        assert result["data"] is None
        assert result["error_code"] == err.ERROR_PWD_RESET_UPDATE_FAILED.c

    def test_marks_token_used_after_success(self, interface, monkeypatch):
        mock_admin = MagicMock()
        monkeypatch.setattr(
            "app.module.admin.ModuleAdminUser.ModuleAdminUser",
            lambda **kw: mock_admin,
        )
        mark_used_called = []
        original_mark = interface.module.mark_token_used
        def capture_mark(token_id):
            mark_used_called.append(token_id)
            return original_mark(token_id)
        interface.module.mark_token_used = capture_mark
        interface.reset_password("valid_token", "newpass123")
        assert len(mark_used_called) == 1
        assert mark_used_called[0] == 42  # token id from fake module


class TestSmtpEndpoint:
    """The reset mail goes to the in-network Stalwart: container port, not the
    host-published one (20025 exists only on the Docker host; inside the
    compose network it is 25). Both overridable via env for a relay outside
    the network."""

    def _request(self, interface, monkeypatch):
        mock_admin = MagicMock()
        mock_admin.get_user.return_value = {"uid": "alice", "domain": "example.org", "mail": "alice@example.org", "cn": "Alice"}
        monkeypatch.setattr(
            "app.module.admin.ModuleAdminUser.ModuleAdminUser",
            lambda **kw: mock_admin,
        )
        monkeypatch.setattr(
            "app.config.init_config.init_get_user_domain_settings",
            lambda user: {"AUTH_SETTINGS": {"SOGO_D_PWD_RECOVERY": True}},
        )
        captured = {}
        def capture_email(recipient_email, recipient_name, reset_link, **kw):
            captured.update(kw)
        interface.module.send_reset_email = capture_email
        interface.request_reset("alice")
        return captured

    def test_default_is_the_in_network_mx_port(self, interface, monkeypatch):
        monkeypatch.delenv("SOGO_SMTP_SERVER", raising=False)
        monkeypatch.delenv("SOGO_SMTP_PORT", raising=False)
        kw = self._request(interface, monkeypatch)
        assert (kw["smtp_host"], kw["smtp_port"]) == ("sogo6-stalwart", 25)

    def test_env_overrides_for_a_relay_outside_the_network(self, interface, monkeypatch):
        monkeypatch.setenv("SOGO_SMTP_SERVER", "mailrelay.example.org")
        monkeypatch.setenv("SOGO_SMTP_PORT", "587")
        kw = self._request(interface, monkeypatch)
        assert (kw["smtp_host"], kw["smtp_port"]) == ("mailrelay.example.org", 587)

    def test_unparseable_port_falls_back_to_the_default(self, interface, monkeypatch):
        monkeypatch.setenv("SOGO_SMTP_PORT", "smtp")
        kw = self._request(interface, monkeypatch)
        assert kw["smtp_port"] == 25


class TestSmtpEndpointWithCredentials:
    def test_port_defaults_to_submission_465_when_credentials_are_set(self, monkeypatch):
        from app.interface.auth.InterfacePasswordReset import smtp_endpoint

        monkeypatch.delenv("SOGO_SMTP_SERVER", raising=False)
        monkeypatch.delenv("SOGO_SMTP_PORT", raising=False)
        monkeypatch.setenv("SOGO_SMTP_USER", "noreply@example.org")
        monkeypatch.setenv("SOGO_SMTP_PASS", "s3cret")
        assert smtp_endpoint() == ("sogo6-stalwart", 465)

    def test_explicit_port_still_wins_with_credentials(self, monkeypatch):
        from app.interface.auth.InterfacePasswordReset import smtp_endpoint

        monkeypatch.setenv("SOGO_SMTP_PORT", "587")
        monkeypatch.setenv("SOGO_SMTP_USER", "noreply@example.org")
        assert smtp_endpoint() == ("sogo6-stalwart", 587)

