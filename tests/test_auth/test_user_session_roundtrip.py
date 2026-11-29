"""User session round trip must preserve the mail-server logins.

Why this test exists: an API token (``sogo_``) stores the creator's
``get_user_session()`` and rebuilds the user with ``init_from_user_session()``
on every request (``ApiApiTokens.verify_api_token``). The mail module opens
IMAP/SMTP/Sieve as ``user.login_mail_server`` / ``login_mail_outgoing`` /
``login_mail_filtering`` — attributes the login path fills from the user
source (``ModuleUserSource``) and ``User.__init__`` otherwise leaves as ``""``.
If the session omits them, every token-authenticated mail call tries to log
in to IMAP as the empty string (``S000310`` IMAP AUTHENTICATIONFAILED) while
voucher-authenticated calls on the same endpoint succeed.

The contract pinned here: whatever the login path sets on the user is
restored by the round trip, so a token-rebuilt user is credential-complete.
"""
import json

import pytest


@pytest.fixture
def logged_in_user():
    """A user as the login path leaves it: uid, password, domain, mail + the
    three mail-server logins (set by ModuleUserSource, not by __init__)."""
    from app.auth.User import User

    user = User("testuser@example.org", "password123", cn="Test User", domain="example.org")
    user.mail = "testuser@example.org"
    user.login_mail_server = "testuser@example.org"
    user.login_mail_outgoing = "testuser@example.org"
    user.login_mail_filtering = "testuser@example.org"
    return user


def _roundtrip(user):
    from app.auth.User import User

    session = json.loads(json.dumps(user.get_user_session()))  # what the token cipher stores
    return User.init_from_user_session(session)


class TestUserSessionCarriesMailLogins:
    def test_session_contains_mail_server_logins(self, logged_in_user):
        session = logged_in_user.get_user_session()
        for key in ("login_mail_server", "login_mail_outgoing", "login_mail_filtering"):
            assert key in session, f"get_user_session() must persist {key!r}"
            assert session[key] == "testuser@example.org"

    def test_roundtrip_restores_login_mail_server(self, logged_in_user):
        """IMAP login for the default account (ModuleMail._get_user_conf)."""
        assert _roundtrip(logged_in_user).login_mail_server == "testuser@example.org"

    def test_roundtrip_restores_login_mail_outgoing(self, logged_in_user):
        """SMTP submission login."""
        assert _roundtrip(logged_in_user).login_mail_outgoing == "testuser@example.org"

    def test_roundtrip_restores_login_mail_filtering(self, logged_in_user):
        """Sieve login."""
        assert _roundtrip(logged_in_user).login_mail_filtering == "testuser@example.org"

    def test_roundtrip_keeps_core_fields(self, logged_in_user):
        """The pre-existing fields must not regress."""
        rebuilt = _roundtrip(logged_in_user)
        assert rebuilt.uid == "testuser@example.org"
        assert rebuilt.password == "password123"
        assert rebuilt.domain == "example.org"
        assert rebuilt.mail == "testuser@example.org"

    def test_roundtrip_is_json_serialisable(self, logged_in_user):
        """The token path stores the session through js_dumps + a Fernet cipher."""
        session = logged_in_user.get_user_session()
        assert json.loads(json.dumps(session)) == session


class TestBackwardCompatibility:
    def test_old_session_without_mail_logins_still_loads(self):
        """Sessions written before this change (6 fields) must keep working:
        rebuilt user falls back to the mail address for every login, which is
        what ModuleUserSource does when no per-service login is configured."""
        from app.auth.User import User

        old_session = {
            "uid": "legacy@example.org", "password": "pw", "domain": "example.org",
            "email": "legacy@example.org", "source_id": "ldap-main", "auth_method": "",
        }
        rebuilt = User.init_from_user_session(old_session)
        assert rebuilt.uid == "legacy@example.org"
        assert rebuilt.login_mail_server == "legacy@example.org"
        assert rebuilt.login_mail_outgoing == "legacy@example.org"
        assert rebuilt.login_mail_filtering == "legacy@example.org"

    def test_explicit_login_is_not_overridden_by_fallback(self, logged_in_user):
        """A user source with a dedicated IMAP login (US_MAIL_SERVER_LOGIN)
        stores that value; the fallback must only fill missing keys."""
        logged_in_user.login_mail_server = "imap-login@example.org"
        assert _roundtrip(logged_in_user).login_mail_server == "imap-login@example.org"
