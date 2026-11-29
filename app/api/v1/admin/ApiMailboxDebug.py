"""Mailbox Debug Panel (#35) — raw email source, Sieve trace, IMAP session log.

Provides diagnostic information for troubleshooting mail delivery issues.

SEC-09: these endpoints used to build ``ModuleMail`` with an AnonymousUser
(and a wrong ``process_settings=`` kwarg, which raised TypeError), so the
``user_uid`` path parameter was ignored and every call ended in S000360/500.
They now resolve the *target* user from the configured user sources (admin
bind, no password needed) exactly like the login flow does.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from flask.views import MethodView
from flask.typing import ResponseReturnValue
from flask_smorest import Blueprint

from app.utils import errors as err
from app.utils.api.ApiBaseResponse import create_api_base_response
from app.utils.exceptions import RequestException
from app.module.mail.ModuleMail import ModuleMail
from app.config.settings.DomainSettings import MailSettingsObj
from app.config.settings.ProcessSetting import ProcessSetting
from app.auth.User import User

if TYPE_CHECKING:
    pass

blp = Blueprint("Mailbox Debug", __name__, url_prefix="/mailbox-debug")


def _resolve_target_user(user_uid: str) -> User:
    """Resolve *user_uid* from the configured user sources — admin debug only.

    Uses the admin bind (read-only LDAP lookup), never a password. Fills
    ``mail`` and the three login_* fields the same way the login flow does,
    so ModuleMail can open the target user's IMAP account.

    :raises RequestException: with ERROR_USER_PROFILE_NOT_FOUND when the uid
        is unknown to every user source.
    """
    from app.config.init_config import (
        init_get_system_and_default_domain_settings,
        init_get_user_domain_settings,
    )
    from app.module.auth.ModuleUserSource import ModuleUserSource

    user = User(user_uid)
    _system_settings, default_domain_settings = init_get_system_and_default_domain_settings()
    try:
        domain_settings = init_get_user_domain_settings(user)
    except Exception:  # domainless uid → fall back to the default domain settings
        domain_settings = default_domain_settings
    module_us = ModuleUserSource.init_from_domain_settings(domain_settings)
    for source_id in module_us.all_user_sources:
        user.source_id = source_id
        module_us.get_contact_info_for_user(user)
        if not user.anonymous:
            break
    if user.anonymous:
        raise RequestException(f"User '{user_uid}' not found", error=err.ERROR_USER_PROFILE_NOT_FOUND)
    return user


def _debug_module(user_uid: str) -> ModuleMail:
    return ModuleMail(
        user=_resolve_target_user(user_uid),
        mail_settings=MailSettingsObj(),
        process_setting=ProcessSetting(),
    )


@blp.route("/<string:user_uid>/raw/<string:folder>/<string:mail_uid>")
class ApiMailboxDebugRaw(MethodView):
    """View raw email source."""

    def get(self, user_uid: str, folder: str, mail_uid: str) -> ResponseReturnValue:
        """Return the raw source of an email."""
        try:
            module = _debug_module(user_uid)
        except RequestException as exc:
            return create_api_base_response(None, exc.error or err.ERROR_USER_PROFILE_NOT_FOUND)
        try:
            raw = module.get_mail_raw("0", folder, mail_uid)
            return create_api_base_response({"raw": raw.get("raw", "")})
        except Exception:
            return create_api_base_response(None, err.ERROR_MAIL_DOWNLOAD_FAILED)


@blp.route("/<string:user_uid>/headers/<string:folder>/<string:mail_uid>")
class ApiMailboxDebugHeaders(MethodView):
    """View parsed email headers."""

    def get(self, user_uid: str, folder: str, mail_uid: str) -> ResponseReturnValue:
        """Return all email headers as key-value pairs."""
        try:
            module = _debug_module(user_uid)
        except RequestException as exc:
            return create_api_base_response(None, exc.error or err.ERROR_USER_PROFILE_NOT_FOUND)
        try:
            detail = module.get_mail_detail("0", folder, mail_uid)
            # Extract SMTP/IMAP trace info
            trace = {
                "received": detail.get("mail", {}).get("Received", []),
                "message_id": detail.get("message_id", ""),
                "authentication_results": detail.get("mail", {}).get("Authentication-Results", ""),
                "dkim_signature": detail.get("mail", {}).get("DKIM-Signature", ""),
                "spf_status": detail.get("mail", {}).get("Received-SPF", ""),
            }
            return create_api_base_response(trace)
        except Exception:
            return create_api_base_response(None, err.ERROR_MAIL_DOWNLOAD_FAILED)
