import logging
import re
import uuid

import requests
from django.conf import settings
from django.core.cache import cache
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner

logger = logging.getLogger(__name__)

_SESSION_SIGNER_SALT = "dtc:anon:session"
_HCAPTCHA_VERIFY_URL = "https://api.hcaptcha.com/siteverify"


def issue_signed_session_id(raw_id=None):
    """Generate a cryptographically signed anonymous session token."""
    signer = TimestampSigner(salt=_SESSION_SIGNER_SALT)
    val = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else uuid.uuid4().hex
    return signer.sign(val)


def get_verified_session_id(request):
    """Extract and verify signed X-Session-ID header or dtc_anon_sid cookie."""
    if not request:
        return None

    raw_token = None
    if hasattr(request, "headers") and request.headers:
        raw_token = request.headers.get("X-Session-ID")
    elif hasattr(request, "META") and request.META:
        raw_token = request.META.get("HTTP_X_SESSION_ID")

    if not raw_token and hasattr(request, "COOKIES") and request.COOKIES:
        raw_token = request.COOKIES.get("dtc_anon_sid")

    if not raw_token or not isinstance(raw_token, str) or not raw_token.strip():
        return None

    signer = TimestampSigner(salt=_SESSION_SIGNER_SALT)
    try:
        verified_raw = signer.unsign(raw_token.strip(), max_age=86400 * 30)
    except (BadSignature, SignatureExpired):
        return None

    sanitized = re.sub(r"[^a-zA-Z0-9_.:-]", "", str(verified_raw))
    return sanitized or None


def clearance_key(session_id):
    return f"clr:s:{session_id}"


def has_clearance(session_id):
    """Return True if clr:s:{session} exists in Redis (or test cache)."""
    if not session_id:
        return False
    key = clearance_key(session_id)
    from coordinator.auth_views import _get_redis_client

    client = _get_redis_client()
    if client:
        try:
            return bool(client.exists(key))
        except Exception:
            pass
    if getattr(settings, "IS_TESTING", False):
        return bool(cache.get(key))
    return False


def grant_clearance(session_id, ttl=None):
    """Store clr:s:{session} in Redis with TTL (default 1800s / 30 min)."""
    if not session_id:
        return False
    ttl_seconds = int(ttl or getattr(settings, "HCAPTCHA_CLEARANCE_TTL", 1800))
    key = clearance_key(session_id)
    from coordinator.auth_views import _get_redis_client

    client = _get_redis_client()
    if client:
        try:
            client.set(key, "1", ex=ttl_seconds)
            return True
        except Exception as exc:
            logger.error("Failed to store captcha clearance in Redis: %s", exc)
            return False
    if getattr(settings, "IS_TESTING", False):
        cache.set(key, "1", timeout=ttl_seconds)
        return True
    return False


def verify_hcaptcha_token(token):
    """Verify hCaptcha response token with hCaptcha's siteverify API."""
    if not token or not isinstance(token, str) or not token.strip():
        return False, "MISSING_TOKEN"

    secret = getattr(settings, "HCAPTCHA_SECRET", "")
    if not secret:
        logger.critical("HCAPTCHA_SECRET is not configured; rejecting captcha verification.")
        return False, "CAPTCHA_NOT_CONFIGURED"

    try:
        resp = requests.post(
            _HCAPTCHA_VERIFY_URL,
            data={"secret": secret, "response": token.strip()},
            timeout=5.0,
        )
        data = resp.json()
    except Exception as exc:
        logger.warning("hCaptcha siteverify request failed: %s", exc)
        return False, "SITEVERIFY_ERROR"

    if data.get("success") is True:
        return True, None
    return False, "CAPTCHA_FAILED"
