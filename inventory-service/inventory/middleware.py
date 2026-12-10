import contextvars
import logging

_correlation_id_ctx = contextvars.ContextVar("correlation_id", default="AnonUser")


def get_correlation_id():
    return _correlation_id_ctx.get()


def set_correlation_id(transaction_id):
    return _correlation_id_ctx.set(str(transaction_id) if transaction_id else "AnonUser")


class TransactionIdFilter(logging.Filter):
    """Injects current transaction/worker context into log records."""

    def filter(self, record):
        tid = get_correlation_id()
        record.log_tag = "worker=bgworker" if tid == "bgworker" else f"transaction={tid}"
        return True


class CorrelationIdMiddleware:
    """
    Assigns transaction tracking to execution context.
    Unauthenticated users and non-transaction fetches default to 'AnonUser'.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        tid = request.META.get("HTTP_X_CORRELATION_ID") or "AnonUser"
        token = set_correlation_id(tid)
        try:
            return self.get_response(request)
        finally:
            _correlation_id_ctx.reset(token)


TransactionIdMiddleware = CorrelationIdMiddleware


class AnonymousSessionMiddleware:
    """
    Ensures legitimate anonymous clients always receive a cryptographically signed session token
    in the response headers and cookies, enabling session-based throttling without risk of forgery.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)

        # If client provided a valid session ID, ensure it's echoed in the response
        raw_token = None
        if hasattr(request, "headers") and request.headers:
            raw_token = request.headers.get("X-Session-ID")
        elif hasattr(request, "META") and request.META:
            raw_token = request.META.get("HTTP_X_SESSION_ID")

        if raw_token and isinstance(raw_token, str) and raw_token.strip():
            from django.core.signing import TimestampSigner
            from .throttling import _SESSION_SIGNER_SALT
            signer = TimestampSigner(salt=_SESSION_SIGNER_SALT)
            try:
                signer.unsign(raw_token.strip(), max_age=86400 * 30)
                response["X-Session-ID"] = raw_token.strip()
                return response
            except Exception:
                pass

        # For requests without a valid session header, attach a signed session token
        if "X-Session-ID" not in response:
            from .throttling import issue_signed_session_id
            new_sid = issue_signed_session_id()
            response["X-Session-ID"] = new_sid
            response.set_cookie("dtc_anon_sid", new_sid, max_age=86400 * 30, httponly=True, samesite="Lax")

        return response


class CaptchaClearanceMiddleware:
    """Enforce signed session + hCaptcha clearance (clr:s:{session}) for unauthenticated requests."""

    _EXEMPT_PREFIXES = (
        "/health/",
        "/ready/",
        "/session/",
        "/seats/session/",
        "/admin/",
        "/static/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from django.conf import settings
        from django.core.cache import cache
        from django.http import JsonResponse

        if request.method == "OPTIONS" or not getattr(settings, "REQUIRE_CAPTCHA_CLEARANCE", True):
            return self.get_response(request)

        path = request.path_info or ""
        if any(path.startswith(prefix) for prefix in self._EXEMPT_PREFIXES):
            return self.get_response(request)

        from .auth import _get_authenticated_user_id, _verify_internal_service_key
        from .throttling import _get_verified_session_id, issue_signed_session_id, _is_exempt_from_throttling

        # Allow authenticated JWT callers, staff, and internal coordinator calls
        if _get_authenticated_user_id(request) or _is_exempt_from_throttling(request):
            return self.get_response(request)
        _, internal_ok = _verify_internal_service_key(request)
        if internal_ok:
            return self.get_response(request)

        try:
            sid = _get_verified_session_id(request)
        except Exception:
            sid = None

        cleared = False
        if sid:
            clr_key = f"clr:s:{sid}"
            from .services import _get_active_redis_client
            client = _get_active_redis_client()
            if client:
                try:
                    cleared = bool(client.exists(clr_key))
                except Exception:
                    pass
            elif getattr(settings, "IS_TESTING", False):
                cleared = bool(cache.get(clr_key))

        if cleared:
            return self.get_response(request)

        resp = JsonResponse(
            {
                "error": "Your session expired. Please refresh the page to continue.",
                "code": "CAPTCHA_REQUIRED",
                "sitekey": getattr(settings, "HCAPTCHA_SITEKEY", ""),
            },
            status=403,
        )
        if not sid:
            new_sid = issue_signed_session_id()
            resp["X-Session-ID"] = new_sid
            resp.set_cookie("dtc_anon_sid", new_sid, max_age=86400 * 30, httponly=True, samesite="Lax")
        return resp

