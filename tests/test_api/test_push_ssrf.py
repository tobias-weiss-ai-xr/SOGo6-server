"""SSRF guard regression — outbound fetch targets must be public HTTPS.

Any endpoint this server contacts on behalf of a user (web-push subscription
endpoints) must not resolve to internal/private/loopback/metadata ranges,
otherwise an authenticated user could make the server probe or POST to
internal services (SSRF). The guard lives in ``app.utils.net.ssrf`` and is
applied on the push subscription write path and at send time.
"""
from __future__ import annotations

import pytest

from app.utils.exceptions import RequestException
from app.utils.net.ssrf import require_public_https_url
from app.svc.push import PushService as svc_push


GOOD = "https://fcm.googleapis.com/fcm/send/x"


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",                      # urllib default opener would read local files
        "ftp://10.0.0.5/x",                        # non-https scheme
        "http://example.com/push",                 # plain http
        "https://127.0.0.1:6379/push",             # loopback
        "https://localhost/fcm",                   # loopback hostname
        "https://[::1]/push",                      # IPv6 loopback
        "https://169.254.169.254/latest/meta-data",  # cloud metadata (link-local)
        "https://10.0.0.8/fcm",                    # RFC 1918
        "https://192.168.1.7/",                    # RFC 1918
        "https://172.16.0.1/",                     # RFC 1918
        "https:///push",                           # no hostname
    ],
)
def test_ssrf_guard_rejects(url: str) -> None:
    with pytest.raises(RequestException):
        require_public_https_url(url)


@pytest.mark.parametrize(
    "url",
    [
        GOOD,
        "https://updates.push.services.mozilla.com/wpush/v2/abc",
        "https://www.google.com/sw/push",
    ],
)
def test_ssrf_guard_accepts_public_https(url: str) -> None:
    assert require_public_https_url(url)  # returns normalized scheme://netloc-ish


def test_push_subscribe_rejects_internal_endpoint(monkeypatch):
    svc = svc_push.PushService(cache=object())
    with pytest.raises(RequestException):
        svc.subscribe("u1", {"endpoint": "http://127.0.0.1:6379/x", "keys": {}})
    with pytest.raises(RequestException):
        svc.subscribe("u1", {"endpoint": "file:///etc/shadow", "keys": {}})


def test_push_send_skips_invalid_endpoint(monkeypatch):
    calls = []
    svc = svc_push.PushService(cache=None)

    def fake_req(endpoint, data=None, headers=None, method=None):
        calls.append(endpoint)
        raise AssertionError("must not be reached")

    monkeypatch.setattr("urllib.request.Request", fake_req)
    # _send_to_subscription returns None in this copy; ensure no urllib call
    svc._send_to_subscription({"endpoint": "http://127.0.0.1:6379/x"}, "{}")
    svc._send_to_subscription({"endpoint": "file:///etc/passwd"}, "{}")
    assert calls == []  # guard skipped both before any Request() was built
