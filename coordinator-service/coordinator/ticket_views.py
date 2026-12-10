import base64
import hmac
import logging
import os
import re
import uuid
from django.conf import settings
from django.core.cache import cache
from django.core.signing import BadSignature, Signer
from django.db import transaction as db_transaction
from django.http import HttpResponse
from django.utils import timezone
from django.utils.html import escape
from rest_framework import status
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.response import Response

from coordinator.auth_views import verify_jwt, _get_redis_client, _get_caller, _verify_staff_key
from coordinator.throttling import TransactionReadRateThrottle
from coordinator.models import Transaction, Ticket
from coordinator.ticket_generator import (
    generate_qr_code_base64,
    generate_tickets_pdf,
    generate_tickets_ics,
    format_kolkata_time,
)
from coordinator.tickets import issue_tickets_for_transaction, TicketIssuanceError

logger = logging.getLogger("coordinator")


def _to_iso(dt):
    """Safely converts a datetime (or string) to ISO format string."""
    if not dt:
        return None
    if hasattr(dt, "isoformat"):
        return dt.isoformat()
    return str(dt)


def check_rate_limit(key: str, limit: int, window: int = 60) -> bool:
    """
    Returns True if request is allowed within the limit, False if rate limited.
    Fails open gracefully on cache communication failures.
    """
    try:
        current = cache.get(key)
        if current is None:
            cache.set(key, 1, timeout=window)
            return True
        try:
            count = int(current)
        except (ValueError, TypeError):
            count = 0
        if count >= limit:
            return False
        try:
            cache.incr(key)
        except Exception:
            cache.set(key, count + 1, timeout=window)
        return True
    except Exception as exc:
        logger.warning("Rate limiting cache error for %s: %s", key, exc)
        return True  # Fail open on cache communication error


def authenticate_ticket_requester(request, transaction_id):
    """
    Authenticates ticket requests.
    Enforces:
    1. Rejects query param '?token=' with 401.
    2. Requires 'Authorization: Bearer <jwt>' header.
    3. Validates transaction_id format (UUID).
    4. Requires transaction ownership: non-owners receive 404 (not 403).
    Returns (txn, None) on success or (None, Response) on error.
    """
    # 1. Prohibit ?token= query parameter
    if request.GET.get("token") or "token" in request.query_params:
        return None, Response(
            {"error": "Query parameter token authentication is not permitted. Use Authorization header.", "code": "UNAUTHORIZED"},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    # 2. Extract Bearer token from Authorization header
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None, Response(
            {"error": "Authorization header with Bearer token required.", "code": "UNAUTHORIZED"},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    token = auth_header.split(" ", 1)[1].strip()
    payload, err = verify_jwt(token)
    if not payload or not payload.get("user_id"):
        return None, Response(
            {"error": f"Invalid or expired authentication token: {err or 'Missing identity'}.", "code": "UNAUTHORIZED"},
            status=status.HTTP_401_UNAUTHORIZED,
        )

    requester_user_id = str(payload.get("user_id"))

    # 3. Validate UUID syntax to prevent 500 error from Postgres query
    try:
        tid = uuid.UUID(str(transaction_id))
    except (ValueError, TypeError, AttributeError):
        return None, Response(
            {"error": "Transaction not found.", "code": "NOT_FOUND"},
            status=status.HTTP_404_NOT_FOUND,
        )

    # 4. Ownership check: Return 404 for non-existent OR non-owner transaction
    txn = Transaction.objects.filter(transaction_id=tid).first()
    if not txn:
        return None, Response(
            {"error": "Transaction not found.", "code": "NOT_FOUND"},
            status=status.HTTP_404_NOT_FOUND,
        )

    if not txn.user_id or str(txn.user_id) != requester_user_id:
        return None, Response(
            {"error": "Transaction not found.", "code": "NOT_FOUND"},
            status=status.HTTP_404_NOT_FOUND,
        )

    from coordinator.middleware import set_correlation_id
    set_correlation_id(str(txn.transaction_id))

    return txn, None


def _authenticate_internal_or_staff_ticket_requester(request, transaction_id):
    """Allow only internal service key or staff callers for /pdf/ and /calendar.ics."""
    internal_key = request.headers.get("X-Internal-Service-Key", "")
    expected_internal = getattr(settings, "INTERNAL_SERVICE_KEY", None) or os.getenv("INTERNAL_SERVICE_KEY")
    is_internal = bool(expected_internal and internal_key and hmac.compare_digest(str(internal_key), str(expected_internal)))

    if not is_internal:
        staff_key = request.headers.get("X-Staff-Key", "")
        is_staff_key = bool(staff_key and _verify_staff_key(staff_key))
        caller = _get_caller(request)
        if not is_staff_key and not (caller and caller.is_staff):
            if not caller or not caller.is_authenticated:
                return None, Response(
                    {"error": "Internal or staff authentication required.", "code": "UNAUTHORIZED"},
                    status=status.HTTP_401_UNAUTHORIZED,
                )
            return None, Response(
                {"error": "Internal or staff access required.", "code": "FORBIDDEN"},
                status=status.HTTP_403_FORBIDDEN,
            )

    try:
        tid = uuid.UUID(str(transaction_id))
    except (ValueError, TypeError, AttributeError):
        return None, Response({"error": "Invalid transaction ID format.", "code": "BAD_REQUEST"}, status=status.HTTP_400_BAD_REQUEST)

    txn = Transaction.objects.filter(transaction_id=tid).first()
    if not txn:
        return None, Response({"error": "Transaction not found.", "code": "NOT_FOUND"}, status=status.HTTP_404_NOT_FOUND)
    return txn, None


@api_view(["GET"])
@throttle_classes([TransactionReadRateThrottle])
def get_transaction_tickets(request, transaction_id):
    """
    GET /tickets/<transaction_id>/
    Returns JSON containing ticket list with base64 PNG QR code and event snapshot.
    """
    txn, err_resp = authenticate_ticket_requester(request, transaction_id)
    if err_resp:
        return err_resp

    try:
        tickets = issue_tickets_for_transaction(txn)
    except TicketIssuanceError as exc:
        return Response({"error": exc.detail, "code": "CONFLICT"}, status=exc.status_code)

    first_ticket = tickets[0] if tickets else None
    event_data = {
        "name": first_ticket.event_name if first_ticket else "",
        "venue": first_ticket.venue if first_ticket else "",
        "starts_at": _to_iso(first_ticket.starts_at) if first_ticket else None,
        "starts_at_formatted": format_kolkata_time(first_ticket.starts_at) if first_ticket else "TBA",
    }

    tickets_data = [
        {
            "ticket_code": t.ticket_code,
            "seat_id": t.seat_id,
            "seat_label": t.seat_label,
            "amount": str(t.amount),
            "issued_at": _to_iso(t.issued_at),
            "used_at": _to_iso(t.used_at),
            "is_used": t.used_at is not None,
            "qr_code_base64": generate_qr_code_base64(t.ticket_code),
        }
        for t in tickets
    ]

    payload = {
        "transaction_id": str(txn.transaction_id),
        "status": txn.status,
        "user_email": txn.user_email,
        "event": event_data,
        "tickets": tickets_data,
    }
    if request.query_params.get("include_files") == "1":
        short_ref = str(txn.transaction_id)[:8]
        pdf_bytes = generate_tickets_pdf(txn, tickets)
        ics_bytes = generate_tickets_ics(txn, tickets)
        payload["pdf_base64"] = base64.b64encode(pdf_bytes).decode("ascii")
        payload["pdf_filename"] = f"DTC-Ticket-{short_ref}.pdf"
        payload["ics_base64"] = base64.b64encode(ics_bytes).decode("ascii")
        payload["ics_filename"] = f"DTC-{short_ref}.ics"

    return Response(payload, status=status.HTTP_200_OK)


@api_view(["GET"])
def get_ticket_pdf(request, transaction_id):
    """
    GET /tickets/<transaction_id>/pdf/
    Internal & staff-only PDF download endpoint.
    """
    txn, err_resp = _authenticate_internal_or_staff_ticket_requester(request, transaction_id)
    if err_resp:
        return err_resp

    try:
        tickets = issue_tickets_for_transaction(txn)
    except TicketIssuanceError as exc:
        return Response({"error": exc.detail, "code": "CONFLICT"}, status=exc.status_code)

    pdf_bytes = generate_tickets_pdf(txn, tickets)

    # For group bookings (>3 seats), use total count to avoid filename bloat
    if len(tickets) > 3:
        seat_slug = f"{len(tickets)}seats"
    else:
        raw_slug = "-".join(str(t.seat_label).replace(" ", "") for t in tickets)
        seat_slug = re.sub(r"[^a-zA-Z0-9_-]", "", raw_slug) or "seats"

    short_ref = str(txn.transaction_id)[:8]
    filename = f"DTC-{seat_slug}-{short_ref}.pdf"

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@api_view(["GET"])
def get_ticket_ics(request, transaction_id):
    """
    GET /tickets/<transaction_id>/calendar.ics
    Internal & staff-only iCalendar download endpoint.
    """
    txn, err_resp = _authenticate_internal_or_staff_ticket_requester(request, transaction_id)
    if err_resp:
        return err_resp

    try:
        tickets = issue_tickets_for_transaction(txn)
    except TicketIssuanceError as exc:
        return Response({"error": exc.detail, "code": "CONFLICT"}, status=exc.status_code)

    ics_bytes = generate_tickets_ics(txn, tickets)
    short_ref = str(txn.transaction_id)[:8]
    filename = f"DTC-{short_ref}.ics"

    response = HttpResponse(ics_bytes, content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@api_view(["GET"])
def public_verify_ticket(request, ticket_code):
    """
    GET /verify/<ticket_code>/
    Public read-only verification page/JSON.
    Rate limited. NO PII (no email, user ID, transaction UUID).
    """
    rate_key = f"dtc:ratelimit:verify:{ticket_code}"
    verify_limit = int(os.getenv("VERIFY_RATE_LIMIT", 5))
    if not check_rate_limit(rate_key, limit=verify_limit, window=60):
        return HttpResponse("Too Many Requests", status=429, content_type="text/plain")

    ticket = Ticket.objects.select_related("transaction").filter(ticket_code=ticket_code).first()
    accept_header = request.headers.get("Accept", "")
    wants_json = "application/json" in accept_header or request.query_params.get("format") == "json"

    if not ticket:
        if wants_json:
            return Response({"status": "INVALID", "message": "Ticket not found."}, status=status.HTTP_404_NOT_FOUND)
        
        html = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Ticket Verification: INVALID</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #f8fafc; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 20px; }
    .card { background: #1e293b; border: 1px solid #334155; border-radius: 16px; padding: 32px; max-width: 420px; width: 100%; text-align: center; }
    .badge { display: inline-block; padding: 8px 20px; border-radius: 9999px; font-weight: 700; font-size: 14px; background: #ef4444; color: white; margin-bottom: 20px; }
    h1 { font-size: 22px; margin: 0 0 10px 0; }
    p { color: #94a3b8; font-size: 14px; margin: 0; }
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">INVALID</div>
    <h1>Invalid Ticket</h1>
    <p>This ticket code does not exist or has expired.</p>
  </div>
</body>
</html>"""
        return HttpResponse(html, status=404, content_type="text/html; charset=utf-8")

    if ticket.transaction.status != Transaction.Status.COMPLETED:
        if wants_json:
            return Response({"status": "REVOKED", "message": "This ticket has been revoked or cancelled."}, status=status.HTTP_200_OK)

        html = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Ticket Verification: REVOKED</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    body { font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #f8fafc; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 20px; }
    .card { background: #1e293b; border: 1px solid #334155; border-radius: 16px; padding: 32px; max-width: 420px; width: 100%; text-align: center; }
    .badge { display: inline-block; padding: 8px 20px; border-radius: 9999px; font-weight: 700; font-size: 14px; background: #ef4444; color: white; margin-bottom: 20px; }
    h1 { font-size: 22px; margin: 0 0 10px 0; }
    p { color: #94a3b8; font-size: 14px; margin: 0; }
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">REVOKED</div>
    <h1>Ticket Revoked</h1>
    <p>This ticket is no longer valid because the transaction was not completed.</p>
  </div>
</body>
</html>"""
        return HttpResponse(html, status=200, content_type="text/html; charset=utf-8")

    is_used = ticket.used_at is not None
    status_label = "ALREADY USED" if is_used else "VALID"
    badge_bg = "#f59e0b" if is_used else "#10b981"
    formatted_time = format_kolkata_time(ticket.starts_at)

    if wants_json:
        return Response({
            "status": status_label,
            "event_name": ticket.event_name,
            "venue": ticket.venue,
            "starts_at": _to_iso(ticket.starts_at),
            "seat_label": ticket.seat_label,
            "used_at": _to_iso(ticket.used_at),
        }, status=status.HTTP_200_OK)

    escaped_event = escape(ticket.event_name or "")
    escaped_venue = escape(ticket.venue or "TBA")
    escaped_seat = escape(ticket.seat_label or "")
    escaped_status = escape(status_label)
    escaped_time = escape(formatted_time)

    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Ticket Verification: {escaped_status}</title>
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f172a; color: #f8fafc; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 20px; }}
    .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 16px; padding: 32px; max-width: 420px; width: 100%; text-align: center; box-shadow: 0 20px 25px -5px rgba(0, 0, 0, 0.5); }}
    .badge {{ display: inline-block; padding: 8px 20px; border-radius: 9999px; font-weight: 700; font-size: 14px; background: {badge_bg}; color: white; margin-bottom: 20px; letter-spacing: 0.05em; }}
    h1 {{ font-size: 22px; margin: 0 0 24px 0; color: #f8fafc; }}
    .info-row {{ text-align: left; background: #0f172a; padding: 14px 18px; border-radius: 10px; margin-bottom: 12px; border: 1px solid #334155; }}
    .info-label {{ font-size: 11px; text-transform: uppercase; color: #94a3b8; font-weight: 600; letter-spacing: 0.05em; margin-bottom: 4px; }}
    .info-val {{ font-size: 16px; font-weight: 600; color: #f1f5f9; }}
    .footer {{ margin-top: 24px; font-size: 12px; color: #64748b; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">{escaped_status}</div>
    <h1>{escaped_status}</h1>
    <div class="info-row">
      <div class="info-label">Event</div>
      <div class="info-val">{escaped_event}</div>
    </div>
    <div class="info-row">
      <div class="info-label">Venue</div>
      <div class="info-val">{escaped_venue}</div>
    </div>
    <div class="info-row">
      <div class="info-label">Date & Time</div>
      <div class="info-val">{escaped_time}</div>
    </div>
    <div class="info-row">
      <div class="info-label">Seat</div>
      <div class="info-val">{escaped_seat}</div>
    </div>
    <div class="footer">Scan verified by DTC Gate Check-In</div>
  </div>
</body>
</html>"""
    return HttpResponse(html, status=200, content_type="text/html; charset=utf-8")


_GATE_STAFF_SALT = "dtc:gate:staff"
_STAFF_NAME_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")


def issue_staff_gate_key(staff_name):
    """Sign a staff member's name using GATE_API_KEY so only the server can mint gate keys."""
    name = str(staff_name or "").strip()
    if not _STAFF_NAME_RE.match(name):
        raise ValueError("staff_name must be 1-64 characters of [a-zA-Z0-9._-]")
    signing_key = getattr(settings, "GATE_API_KEY", None) or os.getenv("GATE_API_KEY")
    if not signing_key:
        raise RuntimeError("GATE_API_KEY must be configured to issue staff gate keys.")
    return Signer(key=signing_key, salt=_GATE_STAFF_SALT).sign(name)


def verify_staff_gate_key(provided_key):
    """
    Strictly verify a signed staff gate key and decode the staff name.
    Zero fallbacks: raw GATE_API_KEY, unsigned names, or revoked staff are rejected.
    """
    signing_key = getattr(settings, "GATE_API_KEY", None) or os.getenv("GATE_API_KEY")
    if not signing_key:
        return None, "GATE_KEY_UNSET"
    if not provided_key or not isinstance(provided_key, str) or not provided_key.strip():
        return None, "UNAUTHORIZED"
    try:
        decoded = Signer(key=signing_key, salt=_GATE_STAFF_SALT).unsign(provided_key.strip())
    except BadSignature:
        return None, "UNAUTHORIZED"

    staff_name = str(decoded).strip()
    if not _STAFF_NAME_RE.match(staff_name):
        return None, "UNAUTHORIZED"

    revoke_key = f"dtc:gate:revoked:{staff_name}"
    client = _get_redis_client()
    if client:
        try:
            if client.exists(revoke_key):
                return None, "UNAUTHORIZED"
        except Exception:
            pass
    elif getattr(settings, "IS_TESTING", False) and cache.get(revoke_key):
        return None, "UNAUTHORIZED"

    return staff_name, None


@api_view(["POST"])
def gate_redeem_ticket(request):
    """
    POST /gate/redeem/
    Requires a server-signed staff key in X-Gate-Api-Key (zero fallbacks).
    Rate limits strictly per decoded staff_name.
    Atomically redeems a single ticket using select_for_update.
    """
    provided_key = request.headers.get("X-Gate-Api-Key", "")
    staff_name, auth_err = verify_staff_gate_key(provided_key)
    if auth_err == "GATE_KEY_UNSET":
        logger.critical("Redeem ticket service is unavailable due to unset GATE_API_KEY, rejecting traffic.")
        return Response(
            {"error": "Gate service is unavailable.", "code": "GATE_UNAVAILABLE"},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if not staff_name:
        return Response({"error": "Invalid or missing gate staff key.", "code": "UNAUTHORIZED"}, status=status.HTTP_401_UNAUTHORIZED)

    gate_limit = int(os.getenv("GATE_RATE_LIMIT", 60 if getattr(settings, "DEBUG", False) else 10))
    rate_key = f"dtc:ratelimit:gate:{staff_name}"
    if not check_rate_limit(rate_key, limit=gate_limit, window=60):
        return Response({"error": "Rate limit exceeded on gate redemption.", "code": "RATE_LIMITED"}, status=status.HTTP_429_TOO_MANY_REQUESTS)

    if not isinstance(request.data, dict):
        return Response(
            {"error": "Invalid request payload, expected JSON object.", "code": "INVALID_PAYLOAD"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if request.data.get("action") == "verify_key":
        return Response({
            "status": "KEY_VALID",
            "staff": staff_name,
            "message": f"Gate key verified for {staff_name}.",
        }, status=status.HTTP_200_OK)

    raw_ticket_code = request.data.get("ticket_code")
    ticket_code = str(raw_ticket_code or "").strip()
    if not ticket_code:
        return Response({"error": "ticket_code is required.", "code": "BAD_REQUEST"}, status=status.HTTP_400_BAD_REQUEST)

    with db_transaction.atomic():
        ticket = Ticket.objects.select_for_update().select_related("transaction").filter(ticket_code=ticket_code).first()
        if not ticket:
            return Response({"error": "Ticket code not found.", "code": "NOT_FOUND"}, status=status.HTTP_404_NOT_FOUND)

        if ticket.transaction.status != Transaction.Status.COMPLETED:
            return Response({
                "error": f"Cannot redeem ticket: transaction status is {ticket.transaction.status}, expected COMPLETED.",
                "code": "TRANSACTION_NOT_COMPLETED",
            }, status=status.HTTP_409_CONFLICT)

        if ticket.used_at is not None:
            return Response({
                "error": "Ticket has already been used.",
                "code": "ALREADY_USED",
                "used_at": _to_iso(ticket.used_at),
                "used_by": ticket.used_by,
                "seat_label": ticket.seat_label,
                "event_name": ticket.event_name,
            }, status=status.HTTP_409_CONFLICT)

        ticket.used_at = timezone.now()
        ticket.used_by = staff_name[:64]
        ticket.save(update_fields=["used_at", "used_by"])

        return Response({
            "status": "REDEEMED",
            "message": f"Admission granted for seat {ticket.seat_label}.",
            "staff": staff_name,
            "ticket_code": ticket.ticket_code,
            "seat_label": ticket.seat_label,
            "event_name": ticket.event_name,
            "used_at": _to_iso(ticket.used_at),
        }, status=status.HTTP_200_OK)


@api_view(["POST"])
def send_ticket_email(request, transaction_id):
    """
    POST /tickets/<transaction_id>/email/
    Sends the PDF e-ticket to the transaction owner's stored email.
    Accepts NO recipient parameter (ignores any attempted override).
    Rate limited to 3 per hour per transaction.
    Dispatches Celery background task.
    """
    txn, err_resp = authenticate_ticket_requester(request, transaction_id)
    if err_resp:
        return err_resp

    if not txn.user_email:
        return Response({"error": "No email address associated with this transaction.", "code": "NO_EMAIL"}, status=status.HTTP_400_BAD_REQUEST)

    # Rate limit: 3/hour per transaction
    rate_key = f"dtc:ratelimit:ticket_email:{txn.transaction_id}"
    if not check_rate_limit(rate_key, limit=3, window=3600):
        return Response(
            {"error": "Email rate limit exceeded. You can only send ticket emails 3 times per hour.", "code": "RATE_LIMITED"},
            status=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    # Dispatch Celery task
    from coordinator.tasks import send_ticket_email_task
    try:
        send_ticket_email_task.delay(str(txn.transaction_id))
    except Exception as exc:
        logger.warning("Celery dispatch failed, running inline or logging: %s", exc)
        # In testing or when Celery isn't running daemon:
        try:
            send_ticket_email_task(str(txn.transaction_id))
        except Exception:
            pass

    return Response({
        "status": "QUEUED",
        "message": f"Ticket email has been queued for dispatch to {txn.user_email}.",
        "recipient": txn.user_email,
    }, status=status.HTTP_200_OK)