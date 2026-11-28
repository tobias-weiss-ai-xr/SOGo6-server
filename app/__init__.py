from __future__ import annotations
from typing import cast

import os
import logging
import gzip
from json import loads, dumps
from json.decoder import JSONDecodeError
import time
import uuid

from flask import Flask, request, g, Response, current_app
from flask.typing import ResponseReturnValue
from flask_smorest import Api, Blueprint
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix

from marshmallow.exceptions import ValidationError

from app.auth.User import User, UserAnonymous
from app.auth.Admin import Admin, AdminAnonymous
from app.auth.service.VoucherUserService import VoucherUserService
from app.auth.service.VoucherAdminService import VoucherAdminService
from app.config.settings.ProcessSetting import process_config
from app.config.init_config import init_get_system_and_default_domain_settings, init_get_user_domain_settings
import app.utils.errors as err
from app.utils.api.ApiBaseResponse import create_api_base_response, ApiBaseResponse
from app.utils import constants as cs
from app.utils.logger.logger import logger, logger_api, logger_auth
from app.utils.logger.json_logger import enable_json_logging
from app.utils.api.prometheus import init_prometheus
from app.utils.exceptions import AggravatedException, RequestException

from pathlib import Path

#Apis
from app.api import all_apis
from app.interface.auth.InterfaceAuthUser import InterfaceAuthUser


__version__ = "6.0.0-alpha1"


# ---------------------------------------------------------------------------
# Request ID injection (runs before all blueprints)
# ---------------------------------------------------------------------------

_USE_X_REQUEST_ID = os.environ.get("SOGO_PROPAGATE_REQUEST_ID", "0") == "1"


def _inject_request_id() -> None:
    """Ensure ``g.request_id`` is set (from ``X-Request-Id`` header or generated)."""
    if _USE_X_REQUEST_ID:
        g.request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
    else:
        g.request_id = uuid.uuid4().hex


# ---------------------------------------------------------------------------
# Structured access-log handler
# ---------------------------------------------------------------------------

_SLOW_REQUEST_MS = int(os.environ.get("SOGO_SLOW_REQUEST_MS", "3000"))


def _access_log_level(status: int) -> int:
    """Map an HTTP status to a log level: 5xx ERROR, 4xx WARNING, else INFO.

    Keeps operational triage simple — a grep for ``ERROR`` finds real server
    failures while ``WARNING`` flags client errors worth reviewing.
    """
    if status >= 500:
        return logging.ERROR
    if status >= 400:
        return logging.WARNING
    return logging.INFO


def _log_access(response: Response) -> Response:
    """Log a structured access line after every request.

    The level follows the response status (5xx → ERROR, 4xx → WARNING, else
    INFO) and requests slower than ``SOGO_SLOW_REQUEST_MS`` (default 3000 ms)
    are additionally flagged with ``slow_request: true`` so they stand out in
    the JSON stream and can be alarmed on.
    """
    duration_ms = (time.time() - g.get("_request_start", time.time())) * 1000
    slow = duration_ms >= _SLOW_REQUEST_MS
    level = _access_log_level(response.status_code)
    logger_api.log(
        level,
        "%s %s %s %s %.1fms%s",
        request.method,
        request.path,
        response.status_code,
        request.user_agent or "-",
        duration_ms,
        " SLOW" if slow else "",
        extra={
            "http_method": request.method,
            "path": request.path,
            "status": response.status_code,
            "duration_ms": round(duration_ms, 1),
            "slow_request": slow,
            "user_agent": str(request.user_agent or "-"),
            "ip": request.remote_addr or "-",
            "content_length": response.content_length or 0,
        },
    )
    return response


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def create_app(sogo_state: int) -> Flask:
    """
    Create and configure the Flask application
    """
    app = Flask(__name__)

    # Trust X-Forwarded-* headers from the one reverse proxy in front (nginx /
    # Traefik). x_proto/x_host: without them Flask generates redirect URLs (e.g.
    # trailing-slash 308) with ``http://`` instead of ``https://``. x_for: the
    # proxy appends the client address to X-Forwarded-For and this makes it
    # ``request.remote_addr`` — the key of the per-IP login and API rate limits
    # and of the audit logs (Werkzeug's default too, spelled out so the
    # reliance stays visible). One hop = the address the proxy appended wins,
    # whatever a client put into the header itself.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1, x_for=1)

    # Backward-compat: rewrite /SOGo/dav/* → /caldav/* or /carddav/* so SOGo5 DAV clients
    # (Apple Calendar, Thunderbird, etc.) can use the legacy /SOGo/dav/ path.
    # Also maps /SOGo/dav/$USER/ → /caldav/principals/user/$USER/ (SOGo5 puts
    # user principals at /SOGo/dav/$USER/, sogo6 separates principals/calendars).
    # CardDAV: /SOGo/dav/$USER/Contacts/ → /carddav/addressbooks/$USER/
    _dav_orig = app.wsgi_app
    def _dav_rewrite(environ, start_response):  # noqa: ANN001, ANN202
        path = environ.get('PATH_INFO', '')
        if path.startswith('/SOGo/dav/'):
            environ['dav_orig_path'] = path  # for response href rewrite
            rest = path[len('/SOGo/dav/'):]
            if not rest:
                environ['PATH_INFO'] = '/caldav/'
            else:
                first_seg = rest.split('/', 1)[0]
                if first_seg in ('principals', 'calendars'):
                    environ['PATH_INFO'] = '/caldav/' + rest
                elif first_seg == 'addressbooks':
                    environ['PATH_INFO'] = '/carddav/' + rest
                else:
                    # SOGo5-style /SOGo/dav/$USER/ → /caldav/principals/user/$USER/
                    # CardDAV: /SOGo/dav/$USER/Contacts/ → /carddav/addressbooks/$USER/
                    parts = rest.split('/')
                    if len(parts) >= 2 and parts[1] == 'Contacts':
                        environ['PATH_INFO'] = f'/carddav/addressbooks/{parts[0]}/'
                    else:
                        environ['PATH_INFO'] = '/caldav/principals/user/' + rest
        return _dav_orig(environ, start_response)
    app.wsgi_app = _dav_rewrite

    app.config.from_object(process_config)
    # Hard cap on HTTP request body size, applied at the WSGI layer (Werkzeug). Protects
    # the server from oversized uploads before any application code reads the body into
    # memory. See app.utils.constants.MAX_HTTP_REQUEST_BYTES for the rationale.
    app.config["MAX_CONTENT_LENGTH"] = cs.MAX_HTTP_REQUEST_BYTES

    # Enable structured JSON logging (auto-detects production)
    enable_json_logging()

    # Store the process config reference for health-check access
    app.config["process_config"] = process_config

    # Initialise Prometheus metrics and expose /metrics
    init_prometheus(app)

    if not app.config.get("DO_SWAGGER"):
        app.config.pop("BASIC_OPENAPI_URL_PREFIX")
        app.config.pop("ADMIN_OPENAPI_URL_PREFIX")
    else:
        # Load custom Swagger UI template
        template_path = Path(__file__).resolve().parent / "templates" / "swagger-ui.html"
        if template_path.exists():
            swagger_template = template_path.read_text(encoding="utf-8")
            app.config["BASIC_OPENAPI_SWAGGER_UI_TEMPLATE"] = swagger_template
            app.config["ADMIN_OPENAPI_SWAGGER_UI_TEMPLATE"] = swagger_template
        else:
            logger.warning("Custom Swagger UI template not found at %s", template_path)

    # --- App-level middleware (runs before/after ALL requests, incl. non-API) ---

    @app.before_request
    def _global_rate_limit() -> None | Response:
        """CRA Art. 15(2)(e) — global API rate limiting (defense-in-depth).

        Limits every API request to a per-IP sliding window, separate from the
        login-specific limiter. Health/well-known paths are excluded.
        Excluded paths:
          - /health, /system, /metrics (monitoring)
          - /.well-known/* and /security.txt (disclosure)
          - /docs and /openapi*.json (documentation)
        """
        path = request.path
        if any(
            path.startswith(p) for p in (
                '/health', '/system', '/metrics',
                '/.well-known', '/security.txt',
                '/docs', '/openapi',
                '/swagger',
            )
        ):
            return None
        if path.startswith('/api/'):
            from app.utils.api.ratelimit import check_global_rate_limit
            result = check_global_rate_limit()
            if result is not None:
                return result
        return None

    @app.before_request
    def _start_request() -> None:
        _inject_request_id()
        g._request_start = time.time()

    @app.after_request
    def _after_request(response: Response) -> Response:
        # Inject request ID into response headers for debugging
        if hasattr(g, "request_id"):
            response.headers.setdefault("X-Request-Id", g.request_id)
        return _log_access(response)

    # --- Blueprint registration ---

    flask_api = Api(app, config_prefix="BASIC_") # type: ignore [call-arg]
    admin_api = Api(app, config_prefix="ADMIN_") # type: ignore [call-arg]

    register_route(flask_api, cs.API_BASIC, sogo_state)
    register_route(admin_api, cs.API_ADMIN, sogo_state)

    # --- Global error handlers (SOGo contract: never leak a raw 500) ---
    # Many views return error responses, but a few (e.g. the admin email-auth
    # and shared-mailbox blueprints) raise RequestException / AggravatedException
    # for missing resources. Without a handler those become bare HTTP 500s.
    # Translate them into the standard SOGo error payload with the right status.
    from app.utils.exceptions import AggravatedException, RequestException
    from app.utils.api.ApiBaseResponse import create_api_base_response

    def _request_exception_response(_e: RequestException) -> tuple[dict, int]:
        # status_code is forwarded so an explicit http_status override on the
        # exception (e.g. 403 for a shared-mailbox membership denial reusing a
        # NOT_FOUND error code) survives into the actual HTTP response.
        return create_api_base_response(None, error=_e.error, status_code=_e.http_status)

    app.errorhandler(RequestException)(_request_exception_response)
    app.errorhandler(AggravatedException)(_request_exception_response)

    # --- CalDAV protocol server (RFC 4791 / RFC 4918 / RFC 6578) ---
    # Registered directly on the app (outside the smorest /api tree) so the
    # WebDAV methods and XML/iCalendar media types are not constrained by the
    # JSON content-type middleware. Includes the .well-known/caldav redirect
    # required by CalDAV client discovery (RFC 6764).
    from app.api.v1.caldav.ApiCalDAV import blp as caldav_blueprint
    app.register_blueprint(caldav_blueprint)

    # --- CardDAV protocol server (RFC 6352 / RFC 4918) ---
    # Registered directly on the app (outside the smorest /api tree) so the
    # WebDAV methods and vCard media types are not constrained by the JSON
    # content-type middleware. Includes the .well-known/carddav redirect.
    from app.api.v1.carddav.ApiCardDAV import blp as carddav_blueprint
    app.register_blueprint(carddav_blueprint)

    # --- Live Updates (Server-Sent Events) ---
    # Registered directly on the app so the SSE endpoint is at /api/sse
    # (not nested under /api/user/v1). Self-authenticating via SSE-1.
    from app.api.v1.user.ApiLiveUpdates import blp as live_updates_blueprint
    app.register_blueprint(live_updates_blueprint)

    # Rewrite /caldav/ → /SOGo/dav/ in DAV XML responses so SOGo5 clients see
    # the legacy path in hrefs. Only applies when the original request was to
    # /SOGo/dav/ (tracked via dav_orig_path set by the WSGI middleware).
    @app.after_request
    def _rewrite_dav_hrefs(response: Response) -> Response:
        # Rewrite /caldav/ or /carddav/ → /SOGo/dav/ in DAV XML responses so SOGo5 clients
        # see the legacy path. Flask-Compress gzip-encodes the body in its own
        # after_request (registered later → runs first), so we may need to
        # decompress before rewriting.
        orig = request.environ.get('dav_orig_path', '')
        if orig.startswith('/SOGo/dav/'):
            if response.mimetype and 'xml' in response.mimetype:
                body = response.get_data()
                is_gzip = response.headers.get('Content-Encoding') == 'gzip'
                if is_gzip:
                    body = gzip.decompress(body)
                if b'/caldav/' in body:
                    # /caldav/principals/user/$EMAIL/ → /SOGo/dav/$EMAIL/
                    body = body.replace(b'/caldav/principals/user/', b'/SOGo/dav/')
                    # remaining /caldav/ → /SOGo/dav/
                    body = body.replace(b'/caldav/', b'/SOGo/dav/')
                if b'/carddav/' in body:
                    # /carddav/addressbooks/$EMAIL/ → /SOGo/dav/$EMAIL/Contacts/
                    body = body.replace(b'/carddav/addressbooks/', b'/SOGo/dav/')
                    # remaining /carddav/ → /SOGo/dav/
                    body = body.replace(b'/carddav/', b'/SOGo/dav/')
                if is_gzip:
                    body = gzip.compress(body)
                response.set_data(body)
            loc = response.headers.get('Location')
            if loc and '/caldav/' in loc:
                response.headers['Location'] = loc.replace('/caldav/', '/SOGo/dav/')
            if loc and '/carddav/' in loc:
                response.headers['Location'] = loc.replace('/carddav/', '/SOGo/dav/')
        return response

    @app.route("/.well-known/caldav", methods=["GET", "PROPFIND", "HEAD"])
    def well_known_caldav() -> Response:
        return Response(status=301, headers={"Location": "/caldav/"})

    @app.route("/.well-known/carddav", methods=["GET", "PROPFIND", "HEAD"])
    def well_known_carddav() -> Response:
        return Response(status=301, headers={"Location": "/carddav/"})

    # --- API Playground routes (/docs, /docs/openapi.json) ---
    @app.route("/docs")
    def docs_redirect() -> Response:
        return Response(status=302, headers={"Location": "/swagger-basic"})

    @app.route("/docs/openapi.json")
    def docs_openapi_redirect() -> Response:
        return Response(status=302, headers={"Location": "/openapi-basic.json"})

    @app.route("/docs/admin")
    def docs_admin_redirect() -> Response:
        return Response(status=302, headers={"Location": "/swagger-admin"})

    @app.route("/docs/admin/openapi.json")
    def docs_admin_openapi_redirect() -> Response:
        return Response(status=302, headers={"Location": "/openapi-admin.json"})

    allowed_origins = [
        process_config.SOGO_P_PUBLIC_BASE_URL or "http://localhost:3000",
    ]
    # In development, also allow the Docker host
    if process_config.SOGO_P_PUBLIC_BASE_URL:
        allowed_origins.append(process_config.SOGO_P_PUBLIC_BASE_URL)

    CORS(app, resources={r"/api/*": {"origins": allowed_origins,
                                     "allow_headers": ["authorization", "content-type"],
                                     "expose_headers": ["X-Pagination", "X-Request-Id"],
                                     "supports_credentials": True}})

    return app


def _accepted_content_types() -> set[str] | None:
    """Return the per-route Content-Type allowlist, or None when the default JSON rule applies.

    Routes opt out of the default ``application/json``-only rule by declaring
    ``accepted_content_types: set[str]`` on their MethodView subclass. The middleware then
    enforces that allowlist instead of the JSON check.
    """
    view = current_app.view_functions.get(request.endpoint or "")
    view_class = getattr(view, "view_class", None)
    accepted = getattr(view_class, "accepted_content_types", None)
    return cast("set[str]", accepted) if isinstance(accepted, (set, frozenset)) else None


def _is_public_endpoint() -> bool:
    """Return True when the current route opts into unauthenticated public access.

    A route declares ``public_access: bool = True`` on its MethodView subclass to be reached
    without a bearer token (e.g. a capability-URL feed). Read by introspection, the same way as
    ``accepted_content_types`` — this keeps the auth middleware free of per-route knowledge.
    """
    view = current_app.view_functions.get(request.endpoint or "")
    view_class = getattr(view, "view_class", None)
    return getattr(view_class, "public_access", False) is True


def register_before_request(base_blueprint: Blueprint, kind: str, sogo_state: int) -> None:  # pylint: disable=too-many-statements
    """
    Add the different before request on tha api according to the kind and state

    :param base_blueprint: _description_
    :type base_blueprint: Blueprint
    :param name: _description_
    :type name: str
    :param sogo_state: _description_
    :type sogo_state: int
    :return: _description_
    :rtype: _type_
    """

    @base_blueprint.before_request
    def _attach_endpoint() -> None:
        """Tag the g object with the matched endpoint name for access-log enrichment."""
        g.endpoint = request.endpoint
        
    @base_blueprint.before_request
    def check_content_type() -> ResponseReturnValue | None:  # pylint: disable=too-many-return-statements
        """
        Validate the request Content-Type on writes (POST/PATCH/PUT).

        Default rule: only ``application/json`` is accepted, and the body must be syntactically
        valid JSON. A route can opt out by declaring an ``accepted_content_types`` set on its
        view class (e.g. ``{"text/calendar"}`` for the calendar import endpoint). When set,
        the default JSON rule is replaced by a strict mimetype allowlist and the body is left
        untouched — the route is responsible for parsing it.

        :return: An error response when the Content-Type is unsupported or the JSON body is
            malformed, otherwise None.
        :rtype: ResponseReturnValue | None
        """
        if request.method not in {"POST", "PATCH", "PUT"}:
            return None
        content_length = request.content_length
        if content_length is not None and content_length == 0:
            return None
        accepted: set[str] | None = _accepted_content_types()
        if accepted is not None:
            if request.mimetype not in accepted:
                return create_api_base_response(error=err.ERROR_API_CONTENT_TYPE)
            return None
        if not request.is_json:
            return create_api_base_response(error=err.ERROR_API_CONTENT_TYPE)
        data = request.get_data(as_text=True)
        # An absent Content-Length with an empty body must pass too — same
        # case the explicit content_length == 0 branch above already allows
        # (body-less POST toggles etc.).
        if not data.strip():
            return None
        try:
            loads(data)
        except (TypeError, JSONDecodeError):
            return create_api_base_response(error=err.ERROR_API_NOT_JSON)
        return None

    @base_blueprint.before_request
    def get_user() -> ResponseReturnValue | None:
        """
        Add the user/admin instance to Flask g, even if there is no user/admin
        """

        auth_header = request.authorization
        user: User | Admin = UserAnonymous()
        admin: Admin = AdminAnonymous()

        if auth_header:
            if auth_header.type == 'bearer':
                token_value: str = auth_header.token or ""
                if token_value.startswith("sogo_") or token_value.startswith("sogoimp_"):
                    # Agent API token (per-user "sogo_" or admin-issued "sogoimp_"
                    # impersonation token) — resolved before any voucher parsing.
                    if kind == cs.API_BASIC:
                        from app.api.v1.user.ApiApiTokens import verify_api_token
                        result = verify_api_token(token_value, process_setting=process_config)
                        if result is None:
                            return create_api_base_response(error=err.ERROR_API_TOKEN_INVALID)
                        _token_uid, _token_data = result
                        _token_user = _token_data.get("_user")
                        if _token_user is None or getattr(_token_user, "anonymous", True):
                            # Impersonation tokens carry no user_session: resolve
                            # the target user structurally (uid/domain); mail
                            # operations that need the IMAP password will fail
                            # with a clear error for such tokens.
                            from app.utils.strings import get_domain_from_mail
                            _token_user = User(_token_uid, domain=get_domain_from_mail(_token_uid))
                        user = _token_user
                        user.authenticated = True
                        # Headless credential: the token's user_session blob is
                        # the trust anchor (same as SSO) — skip user-source
                        # re-validation in check_user_and_fill_info.
                        user.auth_method = "api_token"
                        g.token_scopes = _token_data.get("scopes", [])
                        g.token_issuer = _token_data.get("issuer_uid")
                        if g.token_issuer:
                            from app.api.v1.user.ApiApiTokens import log_impersonation_use
                            log_impersonation_use(
                                g.token_issuer, _token_uid, request.endpoint,
                                request_id=getattr(g, "request_id", None),
                            )
                    else:
                        # Admin tier does not accept sogo_/sogoimp_ tokens
                        return create_api_base_response(error=err.ERROR_API_TOKEN_INVALID)
                elif kind == cs.API_BASIC:
                    try:
                        user = VoucherUserService(process_config).generate_user_from_voucher(auth_header.token)
                    except RequestException:
                        user = UserAnonymous()
                elif kind == cs.API_ADMIN:
                    try:
                        admin = VoucherAdminService(process_config).generate_admin_from_voucher(auth_header.token)
                    except RequestException:
                        admin = AdminAnonymous()
            elif auth_header.type == 'basic' and current_app.config[cs.ALLOW_AUTH_BASIC]:
                pass
            else:
                return create_api_base_response(error=err.ERROR_WRONG_AUTHORIZATION_TYPE)

        if kind == cs.API_BASIC:
            g.user = user
        elif kind == cs.API_ADMIN:
            g.admin = admin
        return None

    if kind == cs.API_BASIC:
        @base_blueprint.before_request
        def check_non_anonymous_endpoint() -> ResponseReturnValue | None:
            """
            Add the user instance, even if there is no user
            """
            # Skip authentication check for OPTIONS (CORS preflight)
            if request.method == "OPTIONS":
                return None
            anon_endpoints = {
                "user#Auth.v1_Auth.Auth.ApiAuthUserMode", 
                "user#Auth.v1_Auth.Auth.ApiAuthUserLogin",
                "user#Auth.v1_Auth.Auth.ApiAuthUserCallback",
                "user#System.v1_System.System.ApiSystem",
            }
            if (isinstance(g.user, UserAnonymous)
                    and request.endpoint not in anon_endpoints
                    and not _is_public_endpoint()):
                return create_api_base_response(error=err.ERROR_AUTHENTICATED_ROUTE)
            return None

    if kind == cs.API_ADMIN:
        @base_blueprint.before_request
        def check_admin_authenticated() -> ResponseReturnValue | None:
            """
            Check that admin is authenticated for protected endpoints
            """
            # Skip authentication check for OPTIONS (CORS preflight)
            if request.method == "OPTIONS":
                return None

            # Endpoints that don't require admin authentication
            anon_admin_endpoints = {
                "admin#AdminAuth.v1_AdminAuth.AdminAuth.ApiAdminAuthLogin",
            }

            if (isinstance(g.admin, AdminAnonymous)
                    and request.endpoint not in anon_admin_endpoints
                    and not _is_public_endpoint()):
                return create_api_base_response(error=err.ERROR_AUTHENTICATED_ROUTE)
            return None

    if sogo_state == cs.SOGO_NOT_INIT:
        if kind == cs.API_BASIC:
            @base_blueprint.before_request
            def block_sogo() -> ResponseReturnValue:
                """
                Reject requests for basic api id sogo is not init.
                Health and other public endpoints remain accessible.
                """
                if _is_public_endpoint():
                    return None
                return create_api_base_response(error=err.ERROR_SOGO_INIT)
        elif kind == cs.API_ADMIN:
            @base_blueprint.before_request
            def add_process() -> None:
                """
                _Add the process settings in g
                """
                if 'process_settings' not in g:
                    g.process_settings = process_config

    elif sogo_state == cs.SOGO_OK:
        @base_blueprint.before_request
        def get_config_and_user() -> ResponseReturnValue | None:
            """
            Get and set the config in the global flask
            """
            if 'process_settings' not in g:
                g.process_settings = process_config
            system_settings, default_domain_settings = init_get_system_and_default_domain_settings()
            if 'system_settings' not in g:
                g.system_settings = system_settings
            if 'default_domain' not in g:
                g.default_domain_settings = default_domain_settings

            # Handle basic API (user-based)
            if kind == cs.API_BASIC:
                if 'user' in g:
                    user: User = g.user
                    if isinstance(user, UserAnonymous):
                        g.user_domain_settings = default_domain_settings
                    else:
                        g.user_domain_settings = init_get_user_domain_settings(user)
                        inter = InterfaceAuthUser(process_config, system_settings, g.user_domain_settings)
                        creds_ok, new_user = inter.check_user_and_fill_info(user)
                        if not creds_ok:
                            return create_api_base_response(error=err.ERROR_USER_CREDS_NOT_VALID)
                        else:
                            g.user = new_user
                else:
                    logger.error("No user in Flask g")
                    raise AggravatedException("No user in Flask g")
            # Handle admin API (admin-based)
            elif kind == cs.API_ADMIN:
                if 'admin' not in g:
                    logger.error("No admin in Flask g")
                    raise AggravatedException("No admin in Flask g")
            else:
                logger.error("No user in Flask g")
                raise AggravatedException("No user in Flask g")
            return None


def register_after_request(base_blueprint: Blueprint) -> None:
    """
    register after request for the api

    :param base_blueprint: _description_
    :type base_blueprint: Blueprint
    :return: _description_
    :rtype: _type_
    """

    @base_blueprint.after_request
    def bad_request_handler(response: Response) -> ResponseReturnValue:
        if response.status_code == 400:
            if response.content_type == "application/json":
                body = response.get_json()
                #Check if the body is a SOGo one
                try:
                    ApiBaseResponse().load(body)
                except ValidationError:
                    response.set_data(dumps(
                        create_api_base_response(body, err.ERROR_VALIDATION_ERROR)
                    ))

        # Security headers
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-XSS-Protection", "1; mode=block")
        # Content-Security-Policy: restrict script/style sources
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "img-src 'self' data:; "
            "font-src 'self' https://cdn.jsdelivr.net; "
            "connect-src 'self' https://cdn.jsdelivr.net",
        )
        # Referrer-Policy
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        # Permissions-Policy: disallow features by default
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=()",
        )

        return response

def register_route(flask_api: Api, name: str, sogo_state: int) -> None:
    """
    Resgister all blueprints
    """

    for version, version_apis in all_apis.items():
        basic_apis = version_apis[name]
        for api in basic_apis:
            version_blueprint = Blueprint(f"{version}_{api.name}", version, url_prefix=f'{name}/{version}')
            version_blueprint.register_blueprint(api)
            base_blueprint = Blueprint(f"{name}#{api.name}", name, url_prefix='/api')
            base_blueprint.register_blueprint(version_blueprint)
            register_after_request(base_blueprint)
            register_before_request(base_blueprint, name, sogo_state)

            flask_api.register_blueprint(base_blueprint)
