"""SEC-07 regression: LDAP filter injection via ModuleGroup.user_dn_from_email.

The student-group enroll/drop endpoints pass request-body emails into
``user_dn_from_email``, which used to interpolate the raw local-part into the
LDAP filter. A payload like ``x*)(uid=admin`` closed the filter early and
made the lookup return *another* user's DN — which the caller then writes
into group membership (``add_member``). The uid must be escaped with
``ldap_escape`` (no wildcard) so the filter stays a single exact-match clause.
"""
from __future__ import annotations

import ldap.filter

from app.module.admin.ModuleGroup import ModuleGroup


class _CapturingClient:
    """Stand-in for ClientLdap that records the filter it was given."""

    def __init__(self):
        self.filters: list[str] = []

    def search_entries(self, base_dn, l_filter, attributes):
        self.filters.append(l_filter)
        return []


def _module_with_client(client) -> ModuleGroup:
    mod = ModuleGroup(process_settings=None)
    mod._client = client
    mod._users_base = "ou=users,dc=example,dc=org"
    # _get_ldap_client returns self._client only when connected+binded; bypass
    mod._get_ldap_client = lambda: client  # type: ignore[method-assign]
    return mod


def test_user_dn_from_email_escapes_injection_payload():
    client = _CapturingClient()
    mod = _module_with_client(client)

    mod.user_dn_from_email("x*)(uid=admin@example.org")

    assert len(client.filters) == 1
    l_filter = client.filters[0]
    # The raw payload must NOT appear verbatim (that would be injectable) ...
    assert "*)(" not in l_filter
    # ... the payload must appear fully escaped instead ...
    expected = ldap.filter.escape_filter_chars("x*)(uid=admin", escape_mode=0)
    assert f"(uid={expected})" in l_filter
    # ... and the structural filter is exactly one AND of two clauses.
    assert l_filter == f"(&(uid={expected})(objectClass=inetOrgPerson))"


def test_user_dn_from_email_escapes_wildcard_and_backslash():
    client = _CapturingClient()
    mod = _module_with_client(client)

    mod.user_dn_from_email("*\\*@example.org")

    l_filter = client.filters[0]
    # '*' must not survive as a wildcard (escape_mode=0, with_wildcard=False)
    assert "(uid=*)" not in l_filter
    assert ldap.filter.escape_filter_chars("*\\*", escape_mode=0) in l_filter


def test_user_dn_from_email_plain_uid_unchanged():
    client = _CapturingClient()
    mod = _module_with_client(client)

    mod.user_dn_from_email("alice@example.org")

    assert client.filters[0] == "(&(uid=alice)(objectClass=inetOrgPerson))"
