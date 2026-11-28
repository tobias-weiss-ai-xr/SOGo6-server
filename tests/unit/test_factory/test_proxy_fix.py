"""Reverse-proxy trust configured in the app factory (``app/__init__.py``).

Behind nginx / Traefik the proxy appends the client address to
``X-Forwarded-For``. ProxyFix has to adopt it (``x_for``); otherwise every
client behind the proxy shares the proxy's address in ``request.remote_addr``
and the per-IP login and API rate limits collapse into one global bucket while
the audit logs record the proxy. The factory sets x_for=1 explicitly (it is
also Werkzeug's default) so that reliance is visible and pinned. Fixture-free,
like the ``test_interface`` structural tests.
"""


def _seen_client_ip(app, headers=None):
    """Ask the app (through its WSGI stack, ProxyFix included) for remote_addr."""
    from flask import request

    app.add_url_rule("/_test/client-ip", "client-ip", lambda: request.remote_addr or "")
    with app.test_client() as client:
        return client.get("/_test/client-ip", headers=headers or {}).get_data(as_text=True)


def _create_app():
    from app import create_app
    from app.utils import constants as cs

    return create_app(cs.SOGO_OK)


class TestProxyFixClientAddress:
    def test_x_forwarded_for_from_the_proxy_is_the_client_address(self):
        app = _create_app()
        assert _seen_client_ip(app, {"X-Forwarded-For": "203.0.113.9"}) == "203.0.113.9"

    def test_one_hop_takes_the_address_the_proxy_appended_not_what_the_client_sent(self):
        # nginx/traefik use $proxy_add_x_forwarded_for: <whatever the client sent>, <client>
        app = _create_app()
        seen = _seen_client_ip(app, {"X-Forwarded-For": "198.51.100.1, 203.0.113.9"})
        assert seen == "203.0.113.9"

    def test_no_header_keeps_the_peer_address(self):
        app = _create_app()
        assert _seen_client_ip(app)  # the test client's own address, not empty
