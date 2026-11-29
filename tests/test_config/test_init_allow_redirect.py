"""First-boot openid bootstrap: the allow-redirect list is derived, not typed.

When the shipped init JSON selects ``SOGO_D_AUTH_TYPE=openid`` the schema
requires ``SOGO_D_OPENID_ALLOW_REDIRECT`` (a list of UI callback faces).
Operators should not have to hand-maintain that list in lockstep with the
IdP client registration, so ``_ensure_openid_allow_redirect`` derives it
from the public base URL and the tenant domains the deployment exposes.
"""
import pytest

from app.config.init_config import _ensure_openid_allow_redirect


class TestEnsureOpenidAllowRedirect:
    def test_plain_auth_is_left_alone(self):
        data = {"AUTH_SETTINGS": {"SOGO_D_AUTH_TYPE": "plain"}}
        assert _ensure_openid_allow_redirect(
            data, "https://webmail.example.org", "home.example.org"
        ) == {"AUTH_SETTINGS": {"SOGO_D_AUTH_TYPE": "plain"}}

    def test_derives_https_and_http_faces_for_every_tenant(self):
        data = {"AUTH_SETTINGS": {"SOGO_D_AUTH_TYPE": "openid"}}
        out = _ensure_openid_allow_redirect(
            data, "https://webmail.example.org", "home.example.org, opensme.auth.example.org"
        )
        uris = out["AUTH_SETTINGS"]["SOGO_D_OPENID_ALLOW_REDIRECT"]
        assert uris == [
            "https://webmail.example.org/api/user/v1/auth/callback/home.example.org",
            "http://webmail.example.org/api/user/v1/auth/callback/home.example.org",
            "https://webmail.example.org/api/user/v1/auth/callback/home.local",
            "https://webmail.example.org/api/user/v1/auth/callback/opensme.auth.example.org",
            "http://webmail.example.org/api/user/v1/auth/callback/opensme.auth.example.org",
            "https://webmail.example.org/api/user/v1/auth/callback/opensme.local",
        ]

    def test_explicit_list_in_the_init_data_wins(self):
        explicit = ["https://custom.example.org/cb"]
        data = {"AUTH_SETTINGS": {
            "SOGO_D_AUTH_TYPE": "openid",
            "SOGO_D_OPENID_ALLOW_REDIRECT": explicit,
        }}
        out = _ensure_openid_allow_redirect(data, "https://webmail.example.org", "home.example.org")
        assert out["AUTH_SETTINGS"]["SOGO_D_OPENID_ALLOW_REDIRECT"] == explicit

    def test_placeholder_that_expanded_to_nothing_is_treated_as_missing(self):
        # A bare "${VAR}" in the JSON whose env var is unset expands to "".
        data = {"AUTH_SETTINGS": {
            "SOGO_D_AUTH_TYPE": "openid",
            "SOGO_D_OPENID_ALLOW_REDIRECT": "",
        }}
        out = _ensure_openid_allow_redirect(data, "https://webmail.example.org", "home.example.org")
        assert out["AUTH_SETTINGS"]["SOGO_D_OPENID_ALLOW_REDIRECT"]

    def test_no_public_base_url_means_nothing_can_be_derived(self):
        data = {"AUTH_SETTINGS": {"SOGO_D_AUTH_TYPE": "openid"}}
        out = _ensure_openid_allow_redirect(data, "", "home.example.org")
        assert "SOGO_D_OPENID_ALLOW_REDIRECT" not in out["AUTH_SETTINGS"]

    def test_input_is_not_mutated(self):
        data = {"AUTH_SETTINGS": {"SOGO_D_AUTH_TYPE": "openid"}}
        _ensure_openid_allow_redirect(data, "https://webmail.example.org", "home.example.org")
        assert "SOGO_D_OPENID_ALLOW_REDIRECT" not in data["AUTH_SETTINGS"]
