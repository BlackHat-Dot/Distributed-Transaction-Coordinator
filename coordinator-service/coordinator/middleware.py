import contextvars
import logging

_correlation_id_ctx = contextvars.ContextVar("correlation_id", default="AnonUser")


def set_correlation_id(transaction_id):
    """Set transaction ID for current execution context."""
    return _correlation_id_ctx.set(str(transaction_id) if transaction_id else "AnonUser")


def get_correlation_id():
    """Get transaction ID from current execution context."""
    return _correlation_id_ctx.get()


class TransactionIdFilter(logging.Filter):
    """Injects current transaction/worker context into log records."""

    def filter(self, record):
        tid = get_correlation_id()

        if tid == "AnonUser" and hasattr(record, "request"):
            tid = getattr(record.request, "correlation_id", "AnonUser")

        record.log_tag = "worker=bgworker" if tid == "bgworker" else f"transaction={tid}"
        return True


class CorrelationIdMiddleware:
    """
    Assigns transaction tracking to execution context.
    Defaults to 'AnonUser' until overridden by an authenticated transaction.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method in ("GET") :
            initial_id = "DataFetch"
        else:
            initial_id = "AnonUser"

        request.correlation_id = initial_id

        token = set_correlation_id(initial_id)
        try:
            return self.get_response(request)
        finally:
            _correlation_id_ctx.reset(token)


class CaptchaClearanceMiddleware:
    """Enforce signed session + hCaptcha clearance (clr:s:{session}) for unauthenticated requests."""

    _EXEMPT_PREFIXES = (
        "/health/",
        "/auth/session/",
        "/auth/captcha/verify/",
        "/admin/",
        "/static/",
        "/verify/",
        "/gate/redeem/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from django.conf import settings
        from django.http import JsonResponse

        if request.method == "OPTIONS" or not getattr(settings, "REQUIRE_CAPTCHA_CLEARANCE", True):
            return self.get_response(request)

        path = request.path_info or ""
        if any(path.startswith(prefix) for prefix in self._EXEMPT_PREFIXES):
            return self.get_response(request)

        # Allow authenticated JWT callers and internal/staff service callers
        from coordinator.auth_views import _get_caller
        caller = _get_caller(request)
        if caller and (caller.is_authenticated or caller.is_staff):
            return self.get_response(request)

        from coordinator.session_captcha import (
            get_verified_session_id,
            has_clearance,
            issue_signed_session_id,
        )

        sid = get_verified_session_id(request)
        if sid and has_clearance(sid):
            response = self.get_response(request)
            raw_sid = request.headers.get("X-Session-ID") if hasattr(request, "headers") else None
            if raw_sid and "X-Session-ID" not in response:
                response["X-Session-ID"] = raw_sid.strip()
            return response

        resp = JsonResponse(
            {
                "error": "Your session expired. Please refresh the page to continue.",
                "code": "CAPTCHA_REQUIRED",
                "sitekey": getattr(settings, "HCAPTCHA_SITEKEY", ""),
            },
            status=403,
        )
        if not sid:
            new_token = issue_signed_session_id()
            resp["X-Session-ID"] = new_token
            resp.set_cookie("dtc_anon_sid", new_token, max_age=86400 * 30, httponly=True, samesite="Lax")
        else:
            raw_sid = request.headers.get("X-Session-ID") if hasattr(request, "headers") else None
            if raw_sid:
                resp["X-Session-ID"] = raw_sid.strip()
        return resp
