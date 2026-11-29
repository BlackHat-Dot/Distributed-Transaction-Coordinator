# Imports standard library JSON serialization and parsing module.
import json
# Imports standard logging facility for application events and diagnostic tracing.
import logging
# Imports operating system interface for reading environment variables.
import os
# Imports time module for performance benchmarking and epoch timestamp calculations.
import time
# Imports UUID generation library for unique distributed transaction IDs.
import uuid
# Imports threading library for concurrent background async task orchestration.
import threading
# Imports Redis client driver for distributed caching and session locking.
import redis
# Imports HTTP requests library for outbound microservice coordination.
import requests


# Imports application settings configuration registry.
from django.conf import settings
# Imports database transaction controls and integrity violation exceptions.
from django.db import IntegrityError, transaction
# Imports database-level timestamp function for atomic expiration evaluations.
from django.db.models.functions import Now
# Imports standard and streaming HTTP response classes for synchronous and SSE endpoints.
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
# Imports Django timezone utilities for timezone-aware datetime generation.
from django.utils import timezone
# Imports ISO-8601 datetime string parser utility.
from django.utils.dateparse import parse_datetime
# Imports high-precision Decimal numeric class for accurate financial calculations.
from decimal import Decimal

# Imports HTTPAdapter for configuring custom connection pools and retry strategies.
from requests.adapters import HTTPAdapter
# Imports HTTP transport exception classes for timeout and connection error handling.
from requests.exceptions import RequestException, Timeout
# Imports REST framework view decorators for throttling, permissions, and method routing.
from rest_framework.decorators import api_view, throttle_classes, permission_classes
# Imports REST framework exception representing failed caller authentication.
from rest_framework.exceptions import AuthenticationFailed
# Imports REST framework standard response wrapper for serializing responses.
from rest_framework.response import Response

# Imports authentication caller extraction and staff key verification helpers.
from coordinator.auth_views import (
    _get_caller, _verify_staff_key
)
# Imports custom rate limit throttles and booking authentication guards.
from coordinator.throttling import (
    BookingRateThrottle,
    IsBookingAuthenticated,
    RecoveryStatusRateThrottle,
    TransactionReadRateThrottle,
)
# Imports correlation ID context variable accessors for end-to-end distributed tracing.
from .middleware import get_correlation_id, set_correlation_id
# Imports database models representing transactions and append-only saga audit logs.
from .models import SagaEvent, Transaction
# Imports background compensation sweeper to recover crashed or stuck distributed transactions.
from .recovery import execute_compensation_sweep
# Imports transactional status transition helper recording append-only audit events.
from .saga_log import _set_status_with_event

# Initializes module-level structured logger bound to coordinator views.
logger = logging.getLogger(__name__)

# Outbound HTTP connection timeout (seconds)
REQUEST_CONNECT_TIMEOUT = float(os.getenv("REQUEST_CONNECT_TIMEOUT", "2.0"))
# Outbound HTTP read timeout (seconds, falling back to REQUEST_TIMEOUT env)
REQUEST_READ_TIMEOUT = float(os.getenv("REQUEST_READ_TIMEOUT", os.getenv("REQUEST_TIMEOUT", "5.0")))
# Request timeout tuple (connect, read) for outbound HTTP calls
REQUEST_TIMEOUT = (REQUEST_CONNECT_TIMEOUT, REQUEST_READ_TIMEOUT)

# Downstream Inventory microservice base URL
INVENTORY_BASE_URL = os.getenv("INVENTORY_SERVICE_URL", "http://127.0.0.1:8000").rstrip("/")
# Downstream Payment microservice base URL
PAYMENT_BASE_URL = os.getenv("PAYMENT_SERVICE_URL", "http://127.0.0.1:8001").rstrip("/")

# Downstream Inventory microservice endpoints
INVENTORY_RESERVE_URL = f"{INVENTORY_BASE_URL}/seats/reserve/"
INVENTORY_CONFIRM_URL = f"{INVENTORY_BASE_URL}/seats/confirm/"
INVENTORY_RELEASE_URL = f"{INVENTORY_BASE_URL}/seats/release/"
INVENTORY_PRICING_URL = f"{INVENTORY_BASE_URL}/seats/pricing/"

# Downstream Payment microservice endpoints
PAYMENT_CHARGE_URL = f"{PAYMENT_BASE_URL}/payments/charge/"
PAYMENT_CHECK_URL = f"{PAYMENT_BASE_URL}/payments/check/"
PAYMENT_REFUND_URL = f"{PAYMENT_BASE_URL}/payments/refund/"
PAYMENT_VOID_URL = f"{PAYMENT_BASE_URL}/payments/void/"

# Shared secret for service-to-service internal authentication (X-Internal-Service-Key)
INTERNAL_SERVICE_KEY = getattr(settings, "INTERNAL_SERVICE_KEY", None) or os.getenv("INTERNAL_SERVICE_KEY")

# verified
# Resolves correlation ID from argument or active request context variable.
def _corr_id(correlation_id):
    """Return fresh UUIDv4 or middleware ContextVar,."""
    # Converts explicit correlation ID to string or falls back to context variable.
    return str(correlation_id) or get_correlation_id()

# verified
# Evaluates whether chaos fault injection is currently toggled on in settings.
def _faults_on():
    """Return True ENABLE_FAULT_INJECTION is enabled."""
    # Reads fault injection setting flag with safe default of False.
    flag = getattr(settings, "ENABLE_FAULT_INJECTION", False)
    # Casts setting value to strict boolean truthiness.
    return bool(flag)


# Holds singleton HTTP client session instance reused across worker threads.
_sess = None
# Reentrant synchronization lock protecting thread-safe lazy session initialization.
_lock = threading.Lock()

# verified
# Provides thread-safe lazy singleton accessor for the shared HTTP connection pool.
def _get_sess():
    # References module-level shared session singleton.
    global _sess
    # First check of double-checked locking optimization before acquiring lock.
    if _sess is None:
        # Acquires thread lock to serialize session pool initialization.
        with _lock:
            # Second check of double-checked locking optimization inside critical section.
            if _sess is None:
                # Configures a thread-safe HTTP connection pool with keep-alive reuse to eliminate TCP/TLS handshake latency on inter-service RPCs.
                _sess = requests.Session()
                # Initializes HTTP transport adapter with connection pool sizing of 25.
                ad = HTTPAdapter(pool_connections=25, pool_maxsize=25)
                # Mounts connection pool adapter for HTTP protocol prefixes.
                _sess.mount("http://", ad)
                # Mounts connection pool adapter for HTTPS protocol prefixes.
                _sess.mount("https://", ad)
    # Returns configured singleton session instance.
    return _sess

# verified
# Dispatches HTTP request using pooled session with enforced default timeout.
def _http(method, url, **kwargs):
    # Applies standard connect and read timeouts unless explicitly overridden by caller.
    kwargs.setdefault("timeout", REQUEST_TIMEOUT)
    # Dispatches request through pooled session client.
    return _get_sess().request(method, url, **kwargs)

# verified
# Executes best-effort compensation releasing held seats back to Inventory.
def _release_inventory(tx_id, reason=""):
    """Best-effort release of every seat hold for tx_id in Inventory Service."""
    # Resolves tracking correlation ID from transaction ID.
    cid = _corr_id(tx_id)
    # Constructs internal service authorization and tracing headers.
    headers = {
        "X-Correlation-ID": cid,
        "X-Internal-Service-Key": INTERNAL_SERVICE_KEY,
    }
    # Protects network invocation against connection failure and unhandled exceptions.
    try:
        # Dispatches best-effort hold cancellation to Inventory so uncommitted seats are immediately returned to the available pool.
        _http("POST", INVENTORY_RELEASE_URL, json={"transaction_id": str(tx_id)}, headers=headers).raise_for_status()
        # Returns True indicating inventory hold release succeeded.
        return True
    # Handles network and HTTP error responses from Inventory Service.
    except RequestException as exc:
        # Logs structured warning detailing compensation failure and correlation ID.
        logger.warning(
            "Failed to release hold for tx %s %s: %s [correlation_id=%s]",
            tx_id, reason, exc, cid,
        )
        # Returns False indicating inventory release failed.
        return False


# =============================================================================
# PUBLIC API ENDPOINTS
# =============================================================================

# verified
# Restricts health check endpoint strictly to HTTP GET requests.
@api_view(["GET"])
# Endpoint handler for service liveness and orchestration readiness probes.
def health_check(request):
    """Liveness probe returning healthy service status."""
    # Provides a zero-dependency liveness probe for container orchestrators (Kubernetes/Docker) to verify coordinator process responsiveness.
    return Response({"status": "healthy", "service": "coordinator"})

# verified
# Restricts transaction creation and booking dispatch to HTTP POST method.
@api_view(["POST"])
# Enforces booking authentication requiring valid caller JWT or session identity.
@permission_classes([IsBookingAuthenticated])
# Enforces booking rate limits to mitigate denial-of-service and ticket scalping.
@throttle_classes([BookingRateThrottle])
# Primary public gateway endpoint routing transaction creation and processing.
def transactions_endpoint(request):
    """Route POST to create or pay transaction."""
    # Delegates payload parsing, concurrency guards, and saga dispatch to _create_txn.
    return _create_txn(request)


# verified
# Restricts transaction list endpoint strictly to HTTP GET requests.
@api_view(["GET"])
# Requires caller to possess verified authentication credentials.
@permission_classes([IsBookingAuthenticated])
# Throttles high-frequency read traffic to protect coordinator database replicas.
@throttle_classes([TransactionReadRateThrottle])
# Public endpoint listing authenticated caller transactions with pagination.
def list_transactions(request):
    """Public GET endpoint to list transactions with filtering and pagination."""
    # Delegates query filtering and pagination assembly to _list_txns.
    return _list_txns(request)


# verified
# Determines whether requesting identity is authorized to inspect or modify target transaction.
def _can_access(txn, user_id, is_staff=False):
    """Check if caller has permission to view or modify transaction."""
    # Enforces multi-tenant data isolation: grants unrestricted read access to staff members while restricting regular buyers strictly to their own transactions.
    if is_staff:
        # Unconditionally permits operations requested by verified staff administrators.
        return True
    # Extracts user ID bound to transaction instance with safe None default.
    txn_uid = getattr(txn, "user_id", None)
    # Verifies that caller user ID matches transaction owner identifier.
    return bool(txn_uid and user_id and str(txn_uid).strip() == str(user_id).strip())


# verified
@api_view(["GET"])
@throttle_classes([TransactionReadRateThrottle])
def get_transaction(request, transaction_id):
    """Retrieve single transaction details with ownership check."""
    # Injects target transaction ID into thread-local logging context to correlate all downstream SQL and HTTP operations.
    set_correlation_id(str(transaction_id))

    # Resolves caller authentication identity, user ID, and staff privilege flag.
    is_authenticated, auth_user_id, is_staff = _get_caller(request)
    # Verifies caller authentication status before granting transaction lookup.
    if not is_authenticated:
        # Rejects unauthenticated request with HTTP 401 Unauthorized response.
        return Response(
            {"error": "Authentication required.", "code": "AUTHENTICATION_REQUIRED"},
            status=401,
        )

    # Queries database for transaction record by primary UUID identifier.
    txn = Transaction.objects.filter(transaction_id=transaction_id).first()
    # Checks whether transaction record was found in database.
    if not txn:
        # Returns HTTP 404 Not Found error when transaction ID does not exist.
        return Response(
            {"error": "Transaction not found", "code": "TRANSACTION_NOT_FOUND"},
            status=404,
        )

    # Verifies multi-tenant data access authorization for target transaction.
    if not _can_access(txn, auth_user_id, is_staff):
        # Returns HTTP 403 Forbidden preventing unauthorized record inspection.
        return Response(
            {"error": "You do not have permission to view this transaction.", "code": "FORBIDDEN"},
            status=403,
        )

    # Returns serialized transaction state and metadata with HTTP 200 OK.
    return Response(_txn_json(txn), status=200)


# verified
# Restricts transaction audit event inspection strictly to HTTP GET method.
@api_view(["GET"])
# Enforces rate limiting on audit trail queries to prevent database degradation.
@throttle_classes([TransactionReadRateThrottle])
# Endpoint handler retrieving immutable chronological saga event history.
def list_transaction_events(request, transaction_id):
    """List saga audit events for transaction in chronological order."""
    # Sets transaction ID as correlation ID for request lifecycle tracing.
    set_correlation_id(str(transaction_id))

    # Extracts requester authentication credentials and administrative staff status.
    is_authenticated, auth_user_id, is_staff = _get_caller(request)
    # Validates that caller identity is authenticated.
    if not is_authenticated:
        # Rejects unauthenticated request with HTTP 401 response.
        return Response(
            {"error": "Authentication required.", "code": "AUTHENTICATION_REQUIRED"},
            status=401,
        )

    # Retrieves transaction record by primary key UUID.
    txn = Transaction.objects.filter(transaction_id=transaction_id).first()
    # Verifies whether transaction exists in coordinator database.
    if not txn:
        # Returns HTTP 404 Not Found error with empty events array.
        return Response(
            {"error": "Transaction not found", "code": "TRANSACTION_NOT_FOUND", "events": []},
            status=404,
        )

    # Enforces transaction ownership check to prevent tenant data leakage.
    if not _can_access(txn, auth_user_id, is_staff):
        # Returns HTTP 403 Forbidden preventing access to transaction audit history.
        return Response(
            {"error": "You do not have permission to view this transaction's events.", "code": "FORBIDDEN"},
            status=403,
        )

    # Queries chronological saga journal events by sequence number to render an immutable audit timeline of state transitions.
    events = txn.events.order_by("seq")
    # Returns HTTP 200 OK enclosing formatted saga event transition timeline.
    return Response({
        "transaction_id": str(txn.transaction_id),
        "status": txn.status,
        "events": [_event_json(event) for event in events],
    }, status=200)

# verified
# Real-time Server-Sent Events stream delivering live transaction state changes via Redis pub/sub.
def transaction_stream(request, transaction_id):
    """Server-Sent Events endpoint streaming transaction transitions via Redis pubsub."""
    # Handles CORS preflight OPTIONS request immediately without overhead.
    if request.method == "OPTIONS":
        # Returns HTTP 204 No Content confirming allowed CORS preflight.
        return HttpResponse(status=204)

    # Enforces HTTP GET method requirement for SSE stream subscriptions.
    if request.method != "GET":
        # Rejects non-GET HTTP methods with 405 Method Not Allowed.
        return HttpResponse(status=405)

    # Resolves caller authentication identity and administrative permissions.
    is_authenticated, auth_user_id, is_staff = _get_caller(request)
    # Verifies caller authentication status before opening persistent stream.
    if not is_authenticated:
        # Rejects unauthenticated connection with HTTP 401 Unauthorized.
        return JsonResponse({"error": "Authentication required."}, status=401)

    # Protects database record retrieval against DoesNotExist exceptions.
    try:
        # Fetches target transaction instance by UUID primary key.
        txn = Transaction.objects.get(transaction_id=transaction_id)
    # Catches non-existent transaction identifier query errors.
    except Transaction.DoesNotExist:
        # Returns HTTP 404 Not Found error response.
        return JsonResponse({"detail": "Transaction not found"}, status=404)

    # Verifies caller authorization to monitor real-time transaction events.
    if not _can_access(txn, auth_user_id, is_staff):
        # Returns HTTP 403 Forbidden preventing unauthorized stream subscription.
        return JsonResponse({"error": "You do not have permission to view this transaction."}, status=403)

    # Loads immutable terminal status constants (CONFIRMED, FAILED, COMPENSATED).
    terminal_statuses = Transaction.TERMINAL_STATUSES

    # Immediately streams final state and closes the connection if the transaction has already reached an immutable terminal status.
    if txn.status in terminal_statuses:
        # Generator producing single terminal event and closing connection immediately.
        def terminal_generator():
            # Wraps terminal event emission and database connection cleanup in try-finally.
            try:
                # Formats final immutable transaction state into JSON string.
                initial_msg = json.dumps({
                    "transaction_id": str(txn.transaction_id),
                    "status": txn.status,
                    "is_terminal": True,
                    "needs_recovery": txn.status in Transaction.RECOVERABLE_STATUSES,
                })
                # Emits SSE data payload formatted with standard newline terminators.
                yield f"data: {initial_msg}\n\n"
            # Cleans up database connections when stream finishes or client disconnects.
            finally:
                # Wraps database connection closure in try-except block.
                try:
                    # Imports connection teardown helper to prevent connection leaks.
                    from django.db import close_old_connections
                    # Terminates dead or idle database connections.
                    close_old_connections()
                # Catches connection cleanup exceptions silently.
                except Exception:
                    # Suppresses cleanup errors to avoid generator termination abort.
                    pass

        # Constructs streaming HTTP response with text/event-stream mime type.
        response = StreamingHttpResponse(terminal_generator(), content_type="text/event-stream")
        # Disables downstream proxy and browser caching on SSE connection.
        response["Cache-Control"] = "no-cache, no-transform"
        # Disables Nginx response buffering to ensure immediate chunk flushing.
        response["X-Accel-Buffering"] = "no"
        # Requests persistent HTTP connection for streaming chunks.
        response["Connection"] = "keep-alive"
        # Returns streaming response delivering immediate terminal payload.
        return response

    # Generator yielding live transaction state transitions from Redis Pub/Sub.
    def event_generator():
        # Formats dedicated Redis Pub/Sub topic string for target transaction ID.
        channel_name = f"dtc:tx_stream:{transaction_id}"
        # Resolves Redis broker connection URL from Celery settings.
        broker_url = getattr(settings, "CELERY_BROKER_URL", "redis://localhost:6379/0")

        # Initializes Redis connection handle variable.
        redis_client = None
        # Initializes Pub/Sub subscription handle variable.
        pubsub = None
        # Protects Redis client connection and stream lifecycle with try-finally.
        try:
            # Creates Redis client configured with string decoding and 2.0s connect timeout.
            redis_client = redis.Redis.from_url(
                broker_url,
                decode_responses=True,
                socket_connect_timeout=2.0,
            )
            # Creates Pub/Sub subscriber object attached to Redis client.
            pubsub = redis_client.pubsub()
            # Subscribes to transaction-specific Redis Pub/Sub channel (dtc:tx_stream:<id>) to push live state updates to connected frontend clients.
            pubsub.subscribe(channel_name)

            # Emit current state immediately to connected client
            current_txn = Transaction.objects.filter(transaction_id=transaction_id).first()
            # Verifies whether transaction record exists in coordinator database.
            if current_txn:
                # Checks whether current transaction status has already reached terminal completion.
                is_term = current_txn.status in terminal_statuses
                # Formats initial transaction state snapshot as JSON payload.
                initial_msg = json.dumps({
                    "transaction_id": str(current_txn.transaction_id),
                    "status": current_txn.status,
                    "is_terminal": is_term,
                    "needs_recovery": current_txn.status in Transaction.RECOVERABLE_STATUSES,
                })
                # Sends initial transaction snapshot event to client.
                yield f"data: {initial_msg}\n\n"
                # Terminates generator stream immediately if transaction is already in terminal state.
                if is_term:
                    # Returns immediately to close terminal stream connection.
                    return

            # Captures starting monotonic timestamp for stream timeout enforcement.
            start_time = time.monotonic()
            # Caps maximum event stream duration at 30 seconds to prevent lingering sockets.
            max_duration = 30.0
            # Initializes timestamp for periodic fallback database poll intervals.
            last_db_check = start_time

            # Continually listens for Pub/Sub messages until completion or timeout.
            while True:
                # Reads current monotonic timestamp for elapsed duration calculation.
                now = time.monotonic()
                # Enforces stream cutoff when elapsed listening duration exceeds max_duration.
                if now - start_time > max_duration:
                    # Formats stream timeout notification payload.
                    timeout_msg = json.dumps({
                        "transaction_id": str(transaction_id),
                        "status": "STREAM_TIMEOUT",
                        "is_terminal": False,
                        "needs_recovery": False,
                    })
                    # Emits timeout notification event before closing stream.
                    yield f"data: {timeout_msg}\n\n"
                    # Exits event loop upon reaching timeout limit.
                    break

                # Polls Redis Pub/Sub topic with 1-second socket read timeout.
                msg = pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                # Verifies that received item is a broadcast transaction message.
                if msg and msg.get("type") == "message":
                    # Extracts serialized string message data from Pub/Sub frame.
                    raw_data = msg.get("data")
                    # Pushes event message to connected client stream.
                    yield f"data: {raw_data}\n\n"
                    # Wraps JSON decoding in try-except block to prevent stream crashing on malformed payloads.
                    try:
                        # Deserializes message payload into dictionary to inspect terminal status.
                        parsed = json.loads(raw_data)
                        # Checks if incoming Pub/Sub message marks transaction as terminal.
                        if parsed.get("is_terminal"):
                            # Exits listening loop immediately upon terminal message delivery.
                            break
                    # Catches payload parsing errors gracefully.
                    except Exception:
                        # Continues listening to stream despite malformed frame.
                        pass
                # Executes heartbeat keep-alive and fallback database polling when no Pub/Sub message arrived.
                else:
                    # Emits SSE comment pings every second to keep intermediate reverse proxies and NAT firewalls from closing idle TCP sockets.
                    yield ": ping\n\n"

                    # Periodic DB check in case Redis message was dropped
                    # Periodically polls PostgreSQL as a fallback safety net to detect state completions if a Redis pub/sub packet was dropped.
                    if now - last_db_check >= 3.0:
                        # Updates timestamp of most recent database fallback poll.
                        last_db_check = now
                        # Queries database for latest transaction state snapshot.
                        db_txn = Transaction.objects.filter(transaction_id=transaction_id).first()
                        # Evaluates if database state has reached terminal completion.
                        if db_txn and db_txn.status in terminal_statuses:
                            # Encodes terminal state payload found in database.
                            term_msg = json.dumps({
                                "transaction_id": str(db_txn.transaction_id),
                                "status": db_txn.status,
                                "is_terminal": True,
                                "needs_recovery": db_txn.status in Transaction.RECOVERABLE_STATUSES,
                            })
                            # Emits terminal state event retrieved from fallback database poll.
                            yield f"data: {term_msg}\n\n"
                            # Exits loop following confirmed terminal state discovery.
                            break


        # Catches unexpected socket or stream serialization exceptions.
        except Exception as exc:
            # Logs warning detailing transaction ID and stream exception message.
            logger.warning("SSE stream error for tx %s: %s", transaction_id, exc)
            # Encodes STREAM_ERROR payload notifying client of failure.
            err_msg = json.dumps({
                "transaction_id": str(transaction_id),
                "status": "STREAM_ERROR",
                "is_terminal": False,
                "error": str(exc),
            })
            # Emits stream error notification before initiating connection teardown.
            yield f"data: {err_msg}\n\n"
        # Guaranteed cleanup block executed on completion, timeout, error, or disconnect.
        finally:
            # Checks if Redis Pub/Sub subscription was initialized.
            if pubsub:
                # Wraps Pub/Sub teardown operations in try-except block.
                try:
                    # Unsubscribes from transaction event channel.
                    pubsub.unsubscribe(channel_name)
                    # Closes Pub/Sub subscription connection.
                    pubsub.close()
                # Catches Pub/Sub cleanup failures silently.
                except Exception:
                    # Suppresses unsubscribe/close errors during socket teardown.
                    pass
            # Checks if Redis client connection handle was instantiated.
            if redis_client:
                # Wraps Redis client closure in try-except block.
                try:
                    # Closes Redis connection socket and releases pool resources.
                    redis_client.close()
                # Catches Redis connection cleanup failures silently.
                except Exception:
                    # Suppresses connection closure errors during teardown.
                    pass
            # Protects database connection cleanup with try-except block.
            try:
                # Imports connection teardown helper to prevent connection leaks.
                from django.db import close_old_connections
                # Terminates dead or idle database connections.
                close_old_connections()
            # Catches connection cleanup exceptions silently.
            except Exception:
                # Suppresses database cleanup errors during stream termination.
                pass

    # Instantiates streaming response delivering live SSE frames.
    response = StreamingHttpResponse(event_generator(), content_type="text/event-stream")
    # Disables downstream proxy and browser caching on SSE connection.
    response["Cache-Control"] = "no-cache, no-transform"
    # Disables Nginx response buffering to ensure immediate chunk flushing.
    response["X-Accel-Buffering"] = "no"
    # Requests persistent HTTP connection for streaming chunks.
    response["Connection"] = "keep-alive"
    # Returns streaming HTTP response to client.
    return response


# Tuple of transaction statuses eligible for staff manual compensation retry.
ALLOWED_RETRY_STATUSES = (
    Transaction.Status.COMPENSATION_FAILED,
    Transaction.Status.RETRY_COMPENSATION_FAILED,
    Transaction.Status.PAYMENT_TIMEOUT,
    Transaction.Status.PAYMENT_CONNECTION_ERROR,
    Transaction.Status.INVENTORY_TIMEOUT,
    Transaction.Status.INVENTORY_CONNECTION_ERROR,
)

# verified
# Restricts manual compensation retry endpoint strictly to HTTP POST method.
@api_view(["POST"])
# Staff-only administrative endpoint to trigger compensation recovery on failed sagas.
def retry_compensation(request, transaction_id):
    """Staff-only endpoint to re-trigger failed compensation for stuck transactions."""

    # Sets transaction ID as correlation ID for request tracing.
    set_correlation_id(str(transaction_id))
    
    # Extracts administrative authentication token from X-Staff-Key header.
    staff_key = request.headers.get("X-Staff-Key")
    # Validates presence of staff secret token.
    if not staff_key:
        # Rejects unauthenticated administrative request with HTTP 401 Unauthorized.
        return Response(
            {"error": "Authentication required: X-Staff-Key header missing.", "code": "STAFF_KEY_REQUIRED"},
            status=401,
        )
    # Verifies authenticity of submitted staff key using constant-time comparison.
    if not _verify_staff_key(staff_key):
        # Raises AuthenticationFailed exception on invalid administrative key.
        raise AuthenticationFailed({
            "error": "Invalid staff key provided",
            "code": "INVALID_STAFF_KEY"
        })

    # Queries database for target transaction by UUID primary key.
    txn = Transaction.objects.filter(transaction_id=transaction_id).first()
    # Checks whether target transaction exists in coordinator database.
    if not txn:
        # Returns HTTP 404 Not Found error response.
        return Response({"error": "Transaction not found"}, status=404)

    # Checks if transaction has already reached an idempotent compensated state.
    if txn.status in (Transaction.Status.COMPENSATED, Transaction.Status.COMPENSATED_ON_RETRY):
        # Returns HTTP 200 OK noting that compensation has already been performed.
        return Response({
            "transaction_id": str(transaction_id),
            "status": txn.status,
            "message": "Transaction is already compensated",
        }, status=200)

    # Verifies that only stuck, uncompleted transactions in recoverable error states can undergo compensation retries.
    if txn.status not in ALLOWED_RETRY_STATUSES:
        # Rejects retry request with HTTP 400 when transaction status is ineligible for compensation.
        return Response(
            {
                "transaction_id": str(transaction_id),
                "status": txn.status,
                "error": f"Transaction in status '{txn.status}' is not eligible for retry compensation",
            },
            status=400,
        )

    # CAS-claim to RECOVERY_IN_PROGRESS before invoking sweep
    # Performs optimistic compare-and-swap (CAS) to claim RECOVERY_IN_PROGRESS, preventing concurrent manual and automated recovery sweeps.
    claimed = _set_status_with_event(
        transaction_id,
        to_status=Transaction.Status.RECOVERY_IN_PROGRESS,
        expected_status=txn.status,
        actor=SagaEvent.ACTOR_RETRY,
        http_status_code=None,
        http_payload=None,
    )
    # Handles race condition when optimistic CAS status claim was rejected.
    if not claimed:
        # Reloads transaction record to discover concurrent status transition.
        current = Transaction.objects.filter(transaction_id=transaction_id).first()
        # Resolves latest status string or falls back to UNKNOWN.
        curr_status = current.status if current else "UNKNOWN"
        # Returns HTTP 409 Conflict indicating transaction was resolved by concurrent process.
        return Response({
            "transaction_id": str(transaction_id),
            "status": curr_status,
            "message": "Transaction was concurrently resolved by another process",
        }, status=409)

    # Wraps compensation sweep execution in try-except block to handle unexpected failures.
    try:
        # Executes downstream compensation sweep across payment and inventory services.
        outcome = execute_compensation_sweep(
            transaction_id=transaction_id,
            actor=SagaEvent.ACTOR_RETRY,
            original_status=txn.status,
            get_func=_http,
            post_func=_http,
        )
    # Catches unexpected exceptions raised during compensation execution.
    except Exception as exc:
        # Logs compensation sweep failure and initiates claim rollback.
        logger.error(
            "execute_compensation_sweep raised unexpectedly in retry_compensation for tx %s: %s; reverting claim",
            transaction_id,
            exc,
            exc_info=True,
        )
        # Reverts transaction status claim to allow future retry sweeps.
        _set_status_with_event(
            transaction_id=transaction_id,
            to_status=txn.status,
            expected_status=Transaction.Status.RECOVERY_IN_PROGRESS,
            actor=SagaEvent.ACTOR_RETRY,
            http_status_code=None,
            http_payload={"error": f"Internal error during compensation retry: {str(exc)}"},
        )
        # Queries current transaction status after claim reversion.
        current = Transaction.objects.filter(transaction_id=transaction_id).values_list("status", flat=True).first()
        # Returns HTTP 500 Internal Server Error notifying caller of sweep failure.
        return Response(
            {
                "transaction_id": str(transaction_id),
                "status": current or txn.status,
                "error": "Compensation retry encountered an unexpected error; claim released for retry",
            },
            status=500,
        )

    # Formats base response dictionary containing transaction ID and final status.
    response_data = {
        "transaction_id": str(transaction_id),
        "status": outcome["status"],
    }
    # Attaches inventory compensation service response if available.
    if outcome.get("compensation_response"):
        # Injects compensation payload into output response.
        response_data["compensation_response"] = outcome["compensation_response"]
    # Attaches payment refund service response if available.
    if outcome.get("refund_response"):
        # Injects refund payload into output response.
        response_data["refund_response"] = outcome["refund_response"]
    # Attaches error details if present in sweep outcome.
    if "error" in outcome:
        # Injects error string into output response.
        response_data["error"] = outcome["error"]

    # Returns formatted compensation sweep outcome and HTTP status code.
    return Response(response_data, status=outcome["status_code"])

# verified
# Restricts manual recovery sweep invocation strictly to HTTP POST method.
@api_view(["POST"])
# Administrative endpoint to execute on-demand crash-recovery sweep across stuck transactions.
def trigger_recovery_sweep(request):
    """Staff endpoint to execute an immediate on-demand crash-recovery sweep."""
    # Imports string stream buffer for capturing command output.
    import io
    # Imports management command runner utility.
    from django.core.management import call_command

    # Extracts administrative authentication token from X-Staff-Key header.
    staff_key = request.headers.get("X-Staff-Key")
    # Validates presence of staff secret token.
    if not staff_key:
        # Rejects unauthenticated recovery request with HTTP 401 Unauthorized.
        return Response(
            {"error": "Authentication required: X-Staff-Key header missing.", "code": "STAFF_KEY_REQUIRED"},
            status=401,
        )

    # Verifies authenticity of submitted staff key using constant-time comparison.
    if not _verify_staff_key(staff_key):
        # Raises AuthenticationFailed exception when staff verification fails.
        raise AuthenticationFailed({
            "error": "Invalid staff key provided",
            "code": "INVALID_STAFF_KEY "
        })

    
    # Initializes string buffer to capture output generated during sweep execution.
    out = io.StringIO()
    # Defaults crash recovery age threshold to 60 seconds.
    raw_threshold = 60
    # Inspects optional parameters provided in request body.
    if request.data:
        # Validates that request payload is structured as a JSON dictionary.
        if not isinstance(request.data, dict):
            # Rejects malformed non-dictionary request bodies with HTTP 400.
            return Response(
                {"error": "Request body must be a valid JSON object.", "code": "INVALID_BODY"},
                status=400,
            )
        # Checks for caller-specified threshold_seconds parameter.
        if "threshold_seconds" in request.data:
            # Extracts raw threshold_seconds parameter value.
            val = request.data["threshold_seconds"]
            # Verifies that threshold parameter is a valid numeric or string type rather than boolean.
            if isinstance(val, bool) or not isinstance(val, (int, str)):
                # Rejects invalid non-numeric threshold parameters with HTTP 400.
                return Response(
                    {"error": "threshold_seconds must be a valid integer.", "code": "INVALID_THRESHOLD_SECONDS"},
                    status=400,
                )
            # Protects integer casting against invalid conversion exceptions.
            try:
                # Converts threshold parameter string or float to integer.
                raw_threshold = int(val)
                # Verifies that recovery age threshold is non-negative.
                if raw_threshold < 0:
                    # Rejects negative threshold values with HTTP 400.
                    return Response(
                        {"error": "threshold_seconds must be a non-negative integer.", "code": "INVALID_THRESHOLD_SECONDS"},
                        status=400,
                    )
            # Catches type casting errors during integer conversion.
            except (ValueError, TypeError):
                # Rejects invalid non-integer inputs with HTTP 400.
                return Response(
                    {"error": "threshold_seconds must be a valid integer.", "code": "INVALID_THRESHOLD_SECONDS"},
                    status=400,
                )
    # Calculates minimum permissible age threshold based on environment setting.
    min_floor = 5 if getattr(settings, "DEBUG", False) else int(os.getenv("RECOVERY_MIN_THRESHOLD_SECONDS", "30"))
    # Enforces minimum floor to prevent overly aggressive recovery runs.
    threshold_seconds = max(raw_threshold, min_floor)
    # Imports Redis distributed locking helpers and scripts.
    from coordinator.tasks import get_redis_client, LOCK_KEY, RELEASE_LOCK_SCRIPT
    # Initializes Redis client handle variable.
    redis_client = None
    # Initializes distributed lock token variable.
    lock_token = None
    # Tracks whether recovery sweep mutex lock was successfully acquired.
    lock_acquired = False
    # Protects Redis lock acquisition against connection failures.
    try:
        # Retrieves Redis connection handle for lock acquisition.
        redis_client = get_redis_client()
        # Generates unique random token for distributed lock ownership.
        lock_token = str(uuid.uuid4())
        # Acquires a distributed Redis mutex lock with 120-second lease to ensure only one coordinator node runs recovery at any instant.
        lock_acquired = bool(redis_client.set(LOCK_KEY, lock_token, nx=True, ex=120))
        # Checks if distributed mutex lock acquisition failed.
        if not lock_acquired:
            # Returns HTTP 409 Conflict when another recovery sweep process holds lock.
            return Response(
                {"error": "Recovery sweep is already in progress.", "code": "RECOVERY_ALREADY_IN_PROGRESS"},
                status=409,
            )
    # Catches standard Redis connectivity and socket errors.
    except (redis.ConnectionError, redis.TimeoutError, ConnectionRefusedError, OSError) as exc:
        # Logs warning about Redis unavailability during lock attempt.
        logger.warning("Redis unavailable for recovery lock check: %s", exc)
        # Resets client handle to None on connectivity failure.
        redis_client = None
    # Catches unanticipated exceptions during Redis lock evaluation.
    except Exception as exc:
        # Logs unexpected error during distributed mutex acquisition.
        logger.warning("Redis lock check failed in trigger_recovery_sweep: %s", exc)
    # Wraps management command execution and lock release in try-finally.
    try:
        # Executes recovery management command with configured age threshold and string output buffer.
        call_command("recovery_stuck_transactions", threshold_seconds=threshold_seconds, stdout=out)
        # Checks if Redis client is available to record sweep timestamp.
        if redis_client:
            # Wraps timestamp recording in try-except block.
            try:
                # Records current Unix epoch timestamp as last successful recovery run.
                redis_client.set("dtc:recovery:last_run_timestamp", str(time.time()))
            # Catches timestamp update errors silently to avoid failing sweep.
            except Exception:
                # Suppresses timestamp persistence exceptions.
                pass
    # Guaranteed cleanup block to ensure distributed lock is released.
    finally:
        # Verifies that distributed mutex was acquired before attempting release.
        if redis_client and lock_acquired and lock_token:
            # Protects Redis lock release script execution against exceptions.
            try:
                # Executes atomic Lua unlock script to release lock token safely.
                redis_client.eval(RELEASE_LOCK_SCRIPT, 1, LOCK_KEY, lock_token)
            # Catches unlock script execution exceptions.
            except Exception as exc:
                # Logs error detailing failure to release distributed recovery lock.
                logger.error("Failed to release lock '%s': %s", LOCK_KEY, exc)
    # Returns HTTP 200 OK enclosing sweep execution log and applied threshold.
    return Response({
        "message": "Recovery sweep complete",
        "threshold_seconds_applied": threshold_seconds,
        "output": out.getvalue().strip(),
    })

# verified
# Restricts recovery health endpoint strictly to HTTP GET method.
@api_view(["GET"])
# Applies rate limiting to recovery status queries to protect Redis and DB.
@throttle_classes([RecoveryStatusRateThrottle])
# Staff inspection endpoint exposing recovery heartbeat and sweeper timeliness metrics.
def recovery_status(request):
    """Staff endpoint returning recovery sweeper timing and health metrics."""
    # Imports Redis client factory utility.
    from coordinator.tasks import get_redis_client

    # Initializes timestamp tracking variable for last recovery execution.
    last_run_ts = None
    # Tracks availability status of Redis backing infrastructure.
    redis_available = False
    # Protects Redis client connection and metric lookup with try-except.
    try:
        # Connects to Redis instance to query last run timestamp.
        client = get_redis_client()
        # Fetches raw timestamp value stored by previous recovery sweep.
        val = client.get("dtc:recovery:last_run_timestamp")
        # Verifies whether valid timestamp entry exists in Redis.
        if val:
            # Decodes byte string and converts value to float timestamp.
            last_run_ts = float(val.decode("utf-8") if isinstance(val, bytes) else val)
        # Sets Redis availability flag upon successful query.
        redis_available = True
    # Catches Redis connection or retrieval exceptions.
    except Exception:
        # Suppresses Redis failures to allow returning degraded health metrics.
        pass

    # Reads current Unix epoch wall-clock timestamp.
    now = time.time()
    # Expected Celery Beat background recovery cycle interval in seconds.
    cycle = 90.0
    # Defaults sweeper operational status to active.
    status = "active"

    # Verifies whether last recovery sweep timestamp exists.
    if last_run_ts:
        # Calculates elapsed seconds since last completed recovery sweep.
        elapsed = max(0.0, now - last_run_ts)
        # Evaluates background Celery Beat sweeper health by checking whether the elapsed time exceeds the 90-second scheduled sweep interval.
        if elapsed >= cycle:
            # Sets remaining seconds until next sweep to zero when overdue.
            next_in = 0
            # Marks background sweeper status as overdue.
            status = "overdue"
        # Branch executed when sweeper is running within normal schedule window.
        else:
            # Computes ceiling integer seconds until next scheduled recovery run.
            next_in = max(1, int(cycle - elapsed))
    # Branch executed when no previous recovery run timestamp was recorded in Redis.
    else:
        # Sets next run delay to None when run history is absent.
        next_in = None
        # Marks sweeper status as idle when awaiting first execution.
        status = "idle"

    # Checks whether Redis connection failure occurred during status inspection.
    if not redis_available:
        # Downgrades health status to degraded when Redis cache is unreachable.
        status = "degraded"

    # Returns HTTP 200 OK enclosing sweeper health metrics and countdown.
    return Response({
        "status": status,
        "service": "celery_beat",
        "schedule_seconds": int(cycle),
        "last_run_timestamp": last_run_ts,
        "seconds_until_next_run": next_in,
        "redis_connected": redis_available,
        "server_time": now,
    }, status=200)


# =============================================================================
# CONTROLLER REQUEST HANDLERS
# =============================================================================

# verified
# Helper function querying downstream Inventory service for seat prices and labels.
def _get_prices(seat_ids=None, transaction_id=None):
    """Query Inventory service for seat pricing and readable seat labels."""
    # Resolves correlation ID for distributed inventory tracing.
    cid = _corr_id(transaction_id)
    # Constructs HTTP headers with internal service authentication and correlation ID.
    headers = {
        "X-Internal-Service-Key": INTERNAL_SERVICE_KEY,
        "X-Correlation-ID": cid,
    }

    # Initializes seats pricing response holder variable.
    seats_list = None
    # Wraps inventory pricing HTTP call in try-except block.
    try:
        # Queries downstream Inventory service to fetch authoritative seat prices and row/seat labels before creating the transaction.
        resp = _http(
            "POST",
            INVENTORY_PRICING_URL,
            json={"seat_ids": seat_ids},
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        # Verifies whether Inventory service responded with HTTP 200 OK.
        if resp.status_code == 200:
            # Parses JSON response body containing seat metadata and pricing.
            seats_list = resp.json()
    # Catches HTTP network timeouts or connectivity failures reaching Inventory service.
    except Exception as exc:
        # Returns HTTP 503 Service Unavailable when Inventory pricing endpoint cannot be reached.
        return None, None, None, Response(
            {
                "error": "Could not connect to Inventory Service to verify seat pricing.",
                "code": "INVENTORY_UNAVAILABLE",
                "detail": str(exc),
            },
            status=503,
        )

    # Validates that Inventory service returned a valid non-empty list of seats.
    if seats_list and isinstance(seats_list, list):
        # Ensures all requested seats were successfully located in inventory catalog.
        if len(seats_list) == len(seat_ids):
            # Aggregates exact Decimal prices returned by Inventory to avoid floating-point rounding discrepancies during payment.
            total_amount = sum(Decimal(str(seat.get("price"))) for seat in seats_list)
            # Collects authoritative integer seat IDs resolved from Inventory service.
            resolved_seat_ids = [seat["id"] for seat in seats_list]
            # Formats comma-separated human-readable seat designators combining row and number.
            resolved_seat_numbers = ", ".join(f"{seat.get('row', '')}{seat.get('seat_number', '')}" for seat in seats_list)

            # Returns computed price and resolved seat details with null error.
            return total_amount, resolved_seat_ids, resolved_seat_numbers, None
        
        # Returns HTTP 404 when one or more seat IDs could not be resolved by Inventory.
        return None, None, None, Response(
            {
                "error": "One or more requested seats could not be found in inventory.",
                "code": "SEATS_NOT_FOUND",
            },
            status=404,
        )

    # Fallback return responding with HTTP 503 when inventory catalog query fails.
    return None, None, None, Response(
        {
            "error": "Could not retrieve seat catalog from Inventory Service.",
            "code": "INVENTORY_UNAVAILABLE",
        },
        status=503,
    )

# verified
# Helper validator verifying seat identifiers structure, uniqueness, and reservation limit.
def _validate_seats(seats):
    """Validate seat_ids list: integer types, no duplicates, max seat limit."""
    # Validates that seat_ids input is a non-empty list of integers.
    if not isinstance(seats, list) or not seats or any(type(s) is not int for s in seats):
        # Rejects invalid seat_ids format with HTTP 400 Bad Request.
        return Response({"error": "seat_ids is required and must be a non-empty list of integers.", "code": "INVALID_SEAT_IDS"}, status=400)
    # Verifies that all seat IDs in request are unique to prevent duplicate booking.
    if len(seats) != len(set(seats)):
        # Rejects duplicate seat reservations with HTTP 400 Bad Request.
        return Response({"error": "Duplicate seat_ids are not allowed.", "code": "DUPLICATE_SEATS"}, status=400)
    # Enforces system-wide seat booking ceiling per transaction to prevent bot scalping and inventory hoarding.
    max_seats = int(os.getenv("MAX_SEATS_PER_TRANSACTION", "5"))
    # Enforces configured maximum seat reservation limit.
    if len(seats) > max_seats:
        # Rejects bookings exceeding seat threshold with HTTP 400 Bad Request.
        return Response(
            {"error": f"Cannot reserve more than {max_seats} seats in a single transaction.", "code": "EXCEEDED_MAX_SEATS"},
            status=400,
        )
    # Returns None when all seat validations succeed.
    return None



import uuid

from rest_framework.response import Response

# verified
# Request payload validator verifying user, payment, and seat parameters.
def _check_body(request):
    """Validate the request payload for hold, pay, or one-shot saga."""
    # Extracts raw deserialized request payload dictionary.
    data = request.data

    # Validates that request data is formatted as a JSON object dictionary.
    if not isinstance(data, dict):
        # Rejects non-dictionary request payloads with HTTP 400 Bad Request.
        return None, None, None, Response(
            {
                "error": "Request body must be a valid JSON object.",
                "code": "INVALID_BODY",
            },
            status=400,
        )

    # None enables legacy full saga for live executives (For demo version)
    # Resolves optional saga action or defaults to None for full legacy saga flow.
    action = data.get("action") or None


    # Validates that requested action is one of the supported saga execution modes.
    if action not in (None, "hold", "pay"):
        # Rejects unsupported saga action types with HTTP 400 Bad Request.
        return None, None, None, Response(
            {
                "error": "Invalid action. Supported values are 'hold' or 'pay'.",
                "code": "INVALID_ACTION",
            },
            status=400,
        )

    # Resolves whitelist set of permissible payload fields based on specified action mode.
    allowed_fields = {
        None: {"seat_ids"},
        "hold": {"action", "seat_ids"},
        "pay": {"action", "transaction_id"},
    }[action]

    # Dynamically allows coordinator fault-injection parameter when chaos testing is enabled.
    if _faults_on():
        # Permits coordinator chaos injection parameter in allowed fields set.
        allowed_fields |= {
            "coordinator"
        }

    # Rejects unexpected payload keys in incoming requests to defend against mass assignment and parameter tampering vulnerabilities.
    invalid_fields = [
        field for field in data
        if field not in allowed_fields
    ]

    # Checks whether any unpermitted fields were detected in request body.
    if invalid_fields:
        # Rejects requests containing unauthorized or unknown fields with HTTP 400.
        return None, None, None, Response(
            {
                "error": (
                    "Invalid field(s) sent in payload: "
                    f"{', '.join(invalid_fields)}. "
                    "These fields cannot be supplied by the client."
                ),
                "code": "INVALID_FIELDS"
            },
            status=400,
        )

    # Evaluates whether request is for payment phase of two-phase checkout.
    if action == "pay":
        # Extracts transaction ID string from request payload for payment execution.
        raw_tid = data.get("transaction_id")

        # If provided {"transaction_id": True}
        # try ... except handles it.
        if not raw_tid:
            # Rejects payment phase requests lacking transaction_id with HTTP 400.
            return None, None, None, Response(
                {
                    "error": "transaction_id is required for action='pay'.",
                    "code": "TRANSACTION_ID_REQUIRED",
                },
                status=400,
            )

        # Protects UUID parsing against invalid string formats.
        try:
            # Parses raw string transaction ID into UUID object.
            pay_tid = uuid.UUID(str(raw_tid))

        # If the try block fails (other than normal exception), execution stops before the remaining code can handle an invalid pay_tid.
        except ValueError:
            # Rejects malformed non-UUID transaction identifiers with HTTP 400.
            return None, None, None, Response(
                {
                    "error": "transaction_id must be a valid UUID.",
                    "code": "INVALID_TRANSACTION_ID",
                },
                status=400,
            )

        # no seats_ids for action="pay"
        return None, action, pay_tid, None

    # Extracts requested seat IDs list for seat hold and reservation phases.
    raw_seats = data.get("seat_ids")

    # Validates seat identifiers list structure and bounds.
    seat_err = _validate_seats(raw_seats)
    # Verifies whether seat validation returned an error response.
    if seat_err:
        # Returns early if seat validation produced an error response.
        return None, None, None, seat_err

    # no pay_tid for action="hold"
    # Returns resolved seat list, action mode, and null payment transaction ID.
    return list(raw_seats), action, None, None


# verified
# Central transaction controller routing hold, pay, or full-saga execution flows.
def _create_txn(request):
    """Handle POST request to create hold, pay hold, or run full one-shot saga."""
    # Validates request body schema, actions, and seat parameters.
    seat_ids, action, pay_tid, invalid = _check_body(request)
    # Checks whether request payload validation failed.
    if invalid:
        # Returns early validation error response to client.
        return invalid

    # Resolves caller authentication identity, user ID, email, and staff permissions.
    ident = _get_caller(request)
    # Verifies caller authentication status before creating or advancing transactions.
    if not ident.is_authenticated:
        # Rejects unauthenticated request with HTTP 401 Unauthorized.
        return Response(
            {
                "error": "Authentication required. Your session has expired or you are not signed in. Please sign in to book seats.",
                "code": "AUTHENTICATION_REQUIRED",
            },
            status=401,
        )

    # Extracts authenticated caller user ID identifier.
    user_id = ident.user_id
    # Extracts administrative staff privilege status from caller identity.
    is_staff = ident.is_staff
    # Resolves caller email address for receipt and notification delivery.
    user_email = ident.user_email

    # Reads test configuration flag controlling synthetic payment failure injection.
    enable_test_payment_failure = bool(getattr(settings, "ENABLE_TEST_PAYMENT_FAILURE", False))
    # Initializes payment decline simulation flag to False.
    simulate_decline = False
    # Inspects test payment decline query parameter when failure simulation is enabled.
    if enable_test_payment_failure:
        # Parses truthy query parameter values to enable artificial payment decline.
        simulate_decline = (
            request.query_params.get("simulate_payment_decline", "").lower() in ("true", "1", "yes", "t")
        )

    # Checks if synchronous processing mode was requested via query parameter.
    is_sync = request.query_params.get("sync") == "true"

    # Phase 1: HOLD
    # Phase 1 branch executing seat hold reservation without immediate payment capture.
    if action == "hold":
        # Generates new unique UUID identifier for hold transaction.
        tx_id = str(uuid.uuid4())
        # Sets transaction ID as correlation ID for request tracing.
        set_correlation_id(tx_id)

        # Queries downstream Inventory service to calculate total price and seat designators.
        amount, seat_ids, seat_numbers, price_error = _get_prices(
            seat_ids=seat_ids,
            transaction_id=tx_id,
        )
        # Checks if price calculation or seat availability lookup produced an error.
        if price_error:
            # Returns pricing error response immediately to caller.
            return price_error

        # Computes total count of seats being held in reservation.
        quantity = len(seat_ids)
        # Atomically creates initial transaction record with status STARTED and requested seat identifiers before contacting downstream services.
        created, dup_response = _create_transaction(
            transaction_id=tx_id,
            seat_ids=seat_ids,
            seat_numbers=seat_numbers,
            amount=amount,
            quantity=quantity,
            user_id=user_id,
            user_email=user_email,
        )
        # Verifies whether initial transaction persistence was successful.
        if not created:
            # Returns error response when transaction initialization fails or duplicates exist.
            return dup_response

        # Calls downstream Inventory service to place temporary hold lock on selected seats.
        response, reserve_error = _reserve(
            transaction_id=tx_id,
            seat_ids=seat_ids,
            user_id=user_id,
            user_email=user_email,
        )
        # Checks if reserve HTTP request resulted in connection or network error.
        if reserve_error:
            # Releases any held seats upon inventory reserve communication failure.
            _release_inventory(tx_id, reason="on reserve failure")
            # Returns inventory reservation error response to client.
            return reserve_error

        # Deserializes JSON response payload from inventory reservation service.
        body = _parse_json_response(response)
        # Inspects downstream inventory response status for non-200 failure codes.
        if response.status_code != 200:
            # Releases held seats when inventory service responds with non-200 status code.
            _release_inventory(tx_id, reason="on reserve non-200")
            # Emits inventory reserve failed event to saga log and updates transaction status.
            _set_status_with_event(
                tx_id,
                Transaction.Status.INVENTORY_RESERVE_FAILED,
                expected_status=Transaction.Status.STARTED,
                actor=SagaEvent.ACTOR_REQUEST,
                http_status_code=response.status_code,
                http_payload=body,
            )
            # Returns reservation error payload with mapped upstream or bad request HTTP status code.
            return Response(
                body or {
                    "error": "Inventory reserve failed",
                    "code": "INVENTORY_RESERVE_FAILED",
                },
                status=response.status_code if response.status_code in (400, 404, 409, 429) else 400,
            )

        # Validates that inventory reservation response contains dictionary structure with held_until expiry.
        if not isinstance(body, dict) or not body.get("held_until"): 
            # Releases held inventory when upstream response lacks reservation expiry timestamp.
            _release_inventory(tx_id, reason="missing held_until")
            # Records inventory reserve failure in saga log due to missing hold expiry.
            _set_status_with_event(
                tx_id,
                Transaction.Status.INVENTORY_RESERVE_FAILED,
                expected_status=Transaction.Status.STARTED,
                actor=SagaEvent.ACTOR_REQUEST,
                http_status_code=response.status_code,
                http_payload=body,
            )
            # Rejects downstream contract violation with HTTP 502 Bad Gateway.
            return Response(
                {
                    "error": "Inventory did not return a hold expiry.",
                    "code": "INVENTORY_RESERVE_FAILED",
                },
                status=502,
            )

        # Extracts optional event metadata nested within inventory reservation response body.
        ev_info = body.get("event") if body else None
        # Initializes dictionary to capture metadata fields requiring database update.
        update_fields = {}
        # Checks if upstream inventory response contains authoritative total amount.
        if body and "total_amount" in body:
            # Initializes parsed authoritative amount placeholder.
            new_amount = None
            # Attempts to parse inventory total amount into Decimal object.
            try:
                # Converts inventory total amount to high-precision Decimal.
                new_amount = Decimal(str(body["total_amount"]))
            # Catches malformed numerical strings or type conversion failures.
            except (ValueError, TypeError):
                # Suppresses decimal conversion failure to retain precalculated price.
                pass
            # Verifies whether parsed inventory amount differs from precalculated total.
            if new_amount is not None and new_amount != amount:
                # Updates local transaction amount with inventory authoritative total.
                amount = new_amount
                # Stages amount field update for database persistence.
                update_fields["amount"] = amount

        # Validates that extracted event metadata is formatted as dictionary.
        if ev_info and isinstance(ev_info, dict):
            # Extracts event name string from event metadata dictionary.
            ev_name = ev_info.get("name")
            # Extracts venue location name from event metadata dictionary.
            ev_venue = ev_info.get("venue")
            # Extracts start datetime representation from event dictionary.
            raw_starts = ev_info.get("starts_at")
            # Normalizes ISO datetime string to timezone-aware datetime object.
            ev_starts = parse_datetime(raw_starts) if isinstance(raw_starts, str) else raw_starts
            # Checks if valid event name was provided in event payload.
            if ev_name:
                # Stages event name attribute for transaction database record update.
                update_fields["event_name"] = ev_name
            # Checks if valid venue name was provided in event payload.
            if ev_venue:
                # Stages venue location attribute for transaction record update.
                update_fields["venue"] = ev_venue
            # Checks if event start timestamp was provided in payload.
            if ev_starts:
                # Stages event start datetime for transaction record update.
                update_fields["starts_at"] = ev_starts

        # Records HOLDING status in the saga log along with the temporary reservation expiry timestamp returned by Inventory.
        transitioned = _set_status_with_event(
            tx_id,
            Transaction.Status.HOLDING,
            expected_status=Transaction.Status.STARTED,
            actor=SagaEvent.ACTOR_REQUEST,
            http_status_code=response.status_code,
            http_payload=body,
        )

        # Evaluates whether atomic status transition succeeded or encountered race condition.
        if not transitioned:
            # Rejects concurrent transaction modification attempts with HTTP 409 Conflict.
            return Response(
                {
                    "error": "Transaction was concurrently modified or resolved",
                    "transaction_id": str(tx_id),
                },
                status=409,
            )

        # Evaluates whether any staged metadata attributes need persisting to transaction record.
        if update_fields:
            # Sets update timestamp to current database timestamp.
            update_fields["updated_at"] = Now()
            # Atomically updates transaction attributes matching staged update fields.
            Transaction.objects.filter(transaction_id=tx_id).update(**update_fields)

        # Resolves hold expiration timestamp from inventory response payload.
        held_until = body.get("held_until") if body else None
        # Returns successful hold placement payload with reservation details and HTTP 200.
        return Response(
            {
                "transaction_id": str(tx_id),
                "status": Transaction.Status.HOLDING,
                "held_until": held_until,
                "seat_ids": seat_ids,
                "seat_numbers": seat_numbers,
                "amount": str(amount),
                "quantity": quantity,
                "user_id": user_id,
                "user_email": user_email,
                "message": f"{quantity} seat(s) held. Complete payment before the hold expires.",
            },
            status=200,
        )

    # Phase 2: PAY
    # Handles Phase 2 execution: captures payment and confirms temporary seat hold.
    if action == "pay":
        # Formats payment target transaction identifier as canonical string.
        tx_id = str(pay_tid)
        set_correlation_id(tx_id)

        # Tracks expired transaction identifier needing post-atomic inventory release.
        expired_tid = None
        # Enforces database transaction boundary for atomic payment status validation and transition.
        with transaction.atomic():
            # Acquires pessimistic database row lock (SELECT FOR UPDATE) to serialize concurrent payment attempts for the same transaction.
            txn = Transaction.objects.select_for_update().filter(transaction_id=pay_tid).first()
            # Validates that target transaction exists in database.
            if not txn:
                # Rejects nonexistent transaction with HTTP 404 Not Found.
                return Response(
                    {"error": "Transaction not found.", "code": "TRANSACTION_NOT_FOUND"},
                    status=404,
                )

            # Verifies that authenticated caller owns the transaction or possesses staff privileges.
            if not _can_access(txn, user_id, is_staff=is_staff):
                # Rejects unauthorized payment attempt with HTTP 403 Forbidden.
                return Response(
                    {"error": "You do not have permission to pay for this transaction.", "code": "FORBIDDEN"},
                    status=403,
                )

            # Idempotently handles already completed transactions to support safe client retries.
            if txn.status == Transaction.Status.COMPLETED:
                # Returns serialized transaction representation with HTTP 200 OK.
                return Response(_txn_json(txn), status=200)

            # Enforces that transaction must be in HOLDING state to accept payment.
            if txn.status != Transaction.Status.HOLDING:
                # Rejects payment attempts on non-holding transactions with HTTP 409 Conflict.
                return Response(
                    {
                        "error": f"Transaction cannot be paid in status '{txn.status}'.",
                        "code": "INVALID_TRANSACTION_STATUS",
                        "status": txn.status,
                        "transaction_id": str(txn.transaction_id),
                    },
                    status=409,
                )

            # Queries most recent HOLDING saga event to inspect original hold lease expiration.
            holding_event = (
                SagaEvent.objects.filter(
                    transaction=txn,
                    to_status=Transaction.Status.HOLDING,
                )
                .order_by("-seq")
                .first()
            )
            # Extracts payload dictionary from holding event if present.
            payload = holding_event.http_payload if (holding_event and holding_event.http_payload) else {}
            # Retrieves raw hold expiration timestamp string or object from event payload.
            raw_hold = payload.get("held_until")
            # Parses ISO string representation into Python datetime object.
            held_until_dt = parse_datetime(raw_hold) if isinstance(raw_hold, str) else raw_hold

            # Checks whether parsed datetime has tzinfo attribute and is timezone naive.
            if hasattr(held_until_dt, "tzinfo") and timezone.is_naive(held_until_dt):
                # Converts naive datetime to UTC timezone-aware datetime.
                held_until_dt = timezone.make_aware(held_until_dt)

            # Validates hold expiration against current UTC time: transitions to TIMEOUT and aborts payment if the reservation window has elapsed.
            if not hasattr(held_until_dt, "tzinfo") or held_until_dt < timezone.now():
                # Records TIMEOUT state in saga log when seat reservation window expires prior to payment.
                transitioned = _set_status_with_event(
                    txn.transaction_id,
                    Transaction.Status.TIMEOUT,
                    expected_status=Transaction.Status.HOLDING,
                    actor=SagaEvent.ACTOR_REQUEST,
                    http_status_code=409,
                    http_payload={"error": "Seat hold expired before payment attempt"},
                )
                # Verifies that timeout transition succeeded without race conditions.
                if not transitioned:
                    # Rejects concurrent conflict during timeout processing with HTTP 409.
                    return Response(
                        {
                            "error": "Transaction is already being processed or is not in an eligible state.",
                            "code": "CONCURRENT_PAYMENT_IN_PROGRESS",
                            "transaction_id": str(txn.transaction_id),
                        },
                        status=409,
                    )
                # Stores expired transaction ID to trigger post-transaction inventory release.
                expired_tid = txn.transaction_id
            # Proceeds with payment processing when hold has not expired.
            else:
                # Extracts canonical transaction identifier from active reservation model.
                tx_id = txn.transaction_id
                # Retrieves reserved seat IDs list from persisted transaction record.
                seat_ids = txn.seat_ids
                # Retrieves authorized total charge amount from transaction record.
                amount = txn.amount
                # Extracts customer user identifier associated with the reservation.
                pay_user_id = txn.user_id
                # Extracts customer email address for payment receipt notifications.
                pay_user_email = txn.user_email

                # Simulates synthetic payment failure in staging/testing environments when triggered.
                if simulate_decline and enable_test_payment_failure:
                    # Overrides payment amount to magical 9999 value triggering mock gateway decline.
                    amount = Decimal("9999")

                # Atomically transitions status to INVENTORY_RESERVED to begin payment authorization.
                transitioned = _set_status_with_event(
                    tx_id,
                    Transaction.Status.INVENTORY_RESERVED,
                    expected_status=Transaction.Status.HOLDING,
                    actor=SagaEvent.ACTOR_REQUEST,
                    http_status_code=200,
                    http_payload={
                        "message": f"{len(seat_ids) if seat_ids else 1} Seats reserved via coordinator hold",
                        "seat_ids": seat_ids,
                        "transaction_id": str(tx_id),
                    },
                )
                # Verifies that transition to INVENTORY_RESERVED succeeded without state conflict.
                if not transitioned:
                    # Rejects concurrent conflict when advancing transaction to reserved state with HTTP 409.
                    return Response(
                        {
                            "error": "Transaction is already being processed or is not in an eligible state for payment.",
                            "code": "CONCURRENT_PAYMENT_IN_PROGRESS",
                            "transaction_id": str(tx_id),
                        },
                        status=409,
                    )

        # Outside the lock: the release makes a network call
        # Checks whether hold expiration was detected during atomic lock evaluation.
        if expired_tid is not None:
            # Releases held inventory outside the database transaction lock.
            _release_inventory(expired_tid, reason="for expired hold")
            # Returns 409 Conflict informing client that reservation lease has elapsed.
            return Response(
                {
                    "error": "Seat hold has expired. Please select seats and try again.",
                    "code": "HOLD_EXPIRED",
                    "status": Transaction.Status.TIMEOUT,
                    "transaction_id": str(expired_tid),
                },
                status=409,
            )

        # Evaluates whether asynchronous background processing was requested or defaulted.
        if not is_sync:
            # Protects Celery task queue dispatch against broker connection failures.
            try:
                # Imports asynchronous Celery saga execution task.
                from .tasks import execute_saga_task
                # Dispatches payment execution to Celery background workers for asynchronous HTTP processing, returning 202 ACCEPTED with poll URLs.
                execute_saga_task.delay(
                    str(tx_id),
                    seat_ids=seat_ids,
                    amount=str(amount),
                    user_id=pay_user_id,
                    user_email=pay_user_email,
                    skip_reserve=True,
                    simulate_decline=simulate_decline,
                )
                # Returns HTTP 202 Accepted with polling location headers for background saga tracking.
                return Response(
                    {
                        "transaction_id": str(tx_id),
                        "status": "PENDING",
                        "poll_url": f"/transactions/{tx_id}/",
                        "stream_url": f"/transactions/{tx_id}/stream/",
                        "message": "Saga dispatched to Celery worker",
                    },
                    status=202,
                    headers={"Location": f"/transactions/{tx_id}/"},
                )
            # Intercepts queue connectivity or broker serialization exceptions.
            except Exception:
                # Logs detailed error traceback for failed Celery saga task enqueue.
                logger.exception("Failed to dispatch Saga task for pay action")
                # Marks transaction status as TIMEOUT in saga log following task queue failure.
                transitioned = _set_status_with_event(
                    tx_id,
                    to_status=Transaction.Status.TIMEOUT,
                    expected_status=Transaction.Status.INVENTORY_RESERVED,
                    actor=SagaEvent.ACTOR_REQUEST,
                    http_status_code=None,
                    http_payload={"error": "Celery dispatch failed; marked TIMEOUT"},
                )
                # Evaluates whether timeout transition succeeded before triggering inventory rollback.
                if transitioned:
                    # Gracefully rolls back transaction status to TIMEOUT and releases held inventory if Celery broker queue submission fails.
                    _release_inventory(tx_id, reason="celery dispatch failed")
                # Returns HTTP 503 Service Unavailable indicating saga enqueue failure.
                return Response(
                    {
                        "transaction_id": str(tx_id),
                        "status": Transaction.Status.TIMEOUT,
                        "error": "Saga could not be dispatched",
                    },
                    status=503,
                )

        # Executes saga synchronously inline when synchronous query parameter is specified.
        return _run_saga(
            transaction_id=tx_id,
            seat_ids=seat_ids,
            amount=amount,
            user_id=pay_user_id,
            user_email=pay_user_email,
            skip_reserve=True,
            simulate_decline=simulate_decline,
        )

    # One-shot legacy full saga path
    # Generates fresh UUID identifier for single-shot combined booking transaction.
    tx_id = str(uuid.uuid4())
    # Sets generated transaction ID into request thread-local correlation context.
    set_correlation_id(tx_id)

    # Looks up seat availability, numbering, and calculates aggregate booking price from Inventory.
    amount, seat_ids, seat_numbers, price_error = _get_prices(
        seat_ids=seat_ids,
        transaction_id=tx_id,
    )
    # Checks whether price resolution encountered missing seats or inventory outages.
    if price_error:
        # Returns early with inventory price error response to client.
        return price_error

    # Calculates aggregate count of seats selected for booking.
    quantity = len(seat_ids)
    # Checks if test payment decline simulation flag is active.
    if simulate_decline and enable_test_payment_failure:
        # Overrides booking price with trigger amount for payment decline testing.
        amount = Decimal("9999")

    # Persists initial transaction record with STARTED status before orchestrating saga steps.
    created, dup_response = _create_transaction(
        transaction_id=tx_id,
        seat_ids=seat_ids,
        seat_numbers=seat_numbers,
        amount=amount,
        quantity=quantity,
        user_id=user_id,
        user_email=user_email,
    )
    # Verifies whether transaction record persistence succeeded without idempotency collision.
    if not created:
        # Returns duplicate conflict or database error response to caller.
        return dup_response

    # Simulated coordinator crash test trigger
    # Intercepts request to simulate crash fault injection during chaos engineering tests.
    if _faults_on() and request.data and request.data.get("coordinator"):
        # Emits synthetic HTTP 500 server crash response leaving transaction orphaned for recovery tests.
        return Response(
            {
                "transaction_id": str(tx_id),
                "user_id": user_id,
                "user_email": user_email,
                "status": "STARTED",
                "error": "Coordinator process crashed mid-flight (simulated)",
                "orphaned": True,
            },
            status=500,
        )

    # Evaluates whether asynchronous saga execution was selected.
    if not is_sync:
        # Protects Celery task queue dispatch against broker connection failures.
        try:
            # Imports asynchronous Celery saga execution task.
            from .tasks import execute_saga_task
            # Enqueues asynchronous background task to execute saga orchestration steps.
            execute_saga_task.delay(
                str(tx_id),
                seat_ids=seat_ids,
                amount=str(amount),
                user_id=user_id,
                user_email=user_email,
                simulate_decline=simulate_decline,
            )
            # Returns HTTP 202 Accepted with polling URLs for tracking background execution.
            return Response(
                {
                    "transaction_id": str(tx_id),
                    "user_id": user_id,
                    "user_email": user_email,
                    "status": "PENDING",
                    "poll_url": f"/transactions/{tx_id}/",
                    "stream_url": f"/transactions/{tx_id}/stream/",
                    "message": "Saga dispatched to Celery worker",
                },
                status=202,
                headers={"Location": f"/transactions/{tx_id}/"},
            )
        # Intercepts Celery queue submission or broker connection failures.
        except Exception:
            # Logs detailed exception traceback for failed background task dispatch.
            logger.exception("Failed to dispatch Saga task")
            # Transitions transaction status to TIMEOUT in saga log following dispatch failure.
            _set_status_with_event(
                tx_id,
                to_status=Transaction.Status.TIMEOUT,
                expected_status=Transaction.Status.STARTED,
                actor=SagaEvent.ACTOR_REQUEST,
                http_status_code=None,
                http_payload={"error": "Celery dispatch failed; marked TIMEOUT"},
            )

            # Returns HTTP 503 Service Unavailable indicating saga task could not be enqueued.
            return Response(
                {
                    "transaction_id": str(tx_id),
                    "status": Transaction.Status.TIMEOUT,
                    "error": "Saga could not be dispatched",
                },
                status=503,
            )

    # Executes one-shot saga orchestration synchronously inline when sync query param is supplied.
    return _run_saga(
        transaction_id=tx_id,
        seat_ids=seat_ids,
        amount=amount,
        actor=SagaEvent.ACTOR_REQUEST,
        user_id=user_id,
        user_email=user_email,
        simulate_decline=simulate_decline,
    )

# verified
# Handles GET requests to list transactions with pagination, filtering, and IDOR isolation.
def _list_txns(request):
    """List transactions with pagination, filtering, and IDOR scoping."""
    # Resolves caller authentication identity, user identifier, and staff role permissions.
    is_authenticated, auth_user_id, is_staff = _get_caller(request)
    # Checks whether caller is authenticated before serving transaction listings.
    if not is_authenticated:
        # Rejects unauthenticated listing requests with HTTP 401 Unauthorized.
        return Response(
            {"error": "Authentication required.", "code": "AUTHENTICATION_REQUIRED"},
            status=401,
        )

    # Reads requested pagination limit parameter from query string defaulting to 10.
    limit_param = request.GET.get("limit", 10)
    # Reads requested pagination offset parameter from query string defaulting to 0.
    offset_param = request.GET.get("offset", 0)
    # Reads optional page number parameter from query string.
    page_param = request.GET.get("page")
    # Reads optional transaction status filter from query parameters.
    status_filter = request.GET.get("status")

    # Guards integer conversion of pagination limit parameter.
    try:
        # Clamps page size limit between minimum 1 and maximum 100 records.
        limit = max(1, min(int(limit_param), 100))
    # Catches non-integer or malformed limit query parameters.
    except (ValueError, TypeError):
        # Falls back to default page size limit of 10 items.
        limit = 10

    # Evaluates whether 1-indexed page parameter was provided instead of raw offset.
    if page_param:
        # Handles integer conversion of 1-indexed page parameter.
        try:
            # Clamps page number to positive integer floor of 1.
            page = max(1, int(page_param))
            # Computes zero-indexed database record offset from 1-indexed page number and limit.
            offset = (page - 1) * limit
        # Handles non-integer or malformed page query string values.
        except (ValueError, TypeError):
            # Resets offset to 0 upon page parsing failure.
            offset = 0
    # Falls back to standard offset-based pagination when page parameter is absent.
    else:
        # Parses explicit offset parameter into integer.
        try:
            # Clamps record offset to non-negative integer floor.
            offset = max(0, int(offset_param))
        # Catches malformed offset parameter formats.
        except (ValueError, TypeError):
            # Resets offset to 0 when offset parameter parsing fails.
            offset = 0

    # Initializes base transaction query ordered chronologically by newest records first.
    queryset = Transaction.objects.all().order_by("-created_at")

    # Applies tenant access control filters unless caller possesses administrative staff rights.
    if not is_staff:
        # Filters transaction queryset strictly by authenticated caller's user_id to prevent Insecure Direct Object Reference (IDOR) data leaks.
        # Checks if caller has a valid resolved user identifier for ownership filtering.
        if auth_user_id:
            # Constrains transaction results to records belonging to current caller.
            queryset = queryset.filter(user_id=auth_user_id)
        # Handles edge cases where authenticated caller lacks bound user identity.
        else:
            # Returns empty result set when caller user identity cannot be scoped.
            return Response({"count": 0, "limit": limit, "offset": offset, "results": []})

    # Evaluates whether caller provided transaction status query filter.
    if status_filter:
        # Normalizes status filter string by trimming whitespace and converting to uppercase.
        clean_status = status_filter.strip().upper()
        # Validates that supplied status string matches one of the canonical enum values.
        if clean_status in Transaction.Status.values:
            # Filters database query results by validated transaction status enum.
            queryset = queryset.filter(status=clean_status)
        # Rejects unrecognized transaction status filter values.
        else:
            # Emits HTTP 400 Bad Request listing allowed transaction status enum values.
            return Response(
                {
                    "error": f"Invalid status filter '{status_filter}'. Supported values are: {', '.join(sorted(Transaction.Status.values))}",
                    "code": "INVALID_STATUS_FILTER",
                },
                status=400,
            )

    # Computes total count of transactions matching filter criteria across all pages.
    total_count = queryset.count()
    # Applies SQL LIMIT and OFFSET slices to paginate transaction results efficiently without loading whole tables into memory.
    txs = queryset[offset:offset + limit]
    # Serializes transaction model instances into client-facing JSON dictionaries.
    data = [_txn_json(t) for t in txs]

    # Returns paginated results collection with count, limit, offset, and HTTP 200.
    return Response({
        "count": total_count,
        "limit": limit,
        "offset": offset,
        "results": data,
    }, status=200)


# =============================================================================
# SAGA ORCHESTRATION PIPELINE
# =============================================================================

# verified
# Core distributed Saga orchestrator coordinating two-phase commits across Inventory, Payment, and Ticket services.
def _run_saga(
    transaction_id,
    seat_ids=None,
    amount=None,
    actor=SagaEvent.ACTOR_REQUEST,
    user_id=None,
    user_email=None,
    skip_reserve=False,
    simulate_decline=False,
    is_sync=False,
    **kwargs,
):
    """Execute the core distributed Saga pipeline."""
    # Bypasses inventory reserve phase during two-phase pay action since seats are already held.
    if skip_reserve:
        # Fetches current transaction status string directly from database record.
        current_status = (
            Transaction.objects.filter(transaction_id=transaction_id)
            .values_list("status", flat=True)
            .first()
        )
        # Verifies that requested transaction identifier exists in database.
        if current_status is None:
            # Rejects nonexistent transaction identifiers with HTTP 404 Not Found.
            return Response(
                {
                    "error": "Transaction not found.",
                    "code": "TRANSACTION_NOT_FOUND",
                    "transaction_id": str(transaction_id),
                },
                status=404,
            )

        # Evaluates whether transaction is in temporary HOLDING state requiring advance to INVENTORY_RESERVED.
        if current_status == Transaction.Status.HOLDING:
            # Transitions transaction from HOLDING to INVENTORY_RESERVED to initiate payment authorization.
            transitioned = _set_status_with_event(
                transaction_id,
                Transaction.Status.INVENTORY_RESERVED,
                expected_status=Transaction.Status.HOLDING,
                actor=actor,
                http_status_code=200,
                http_payload={
                    "message": f"{len(seat_ids) if seat_ids else 1} Seats reserved via coordinator hold",
                    "seat_ids": seat_ids,
                    "transaction_id": str(transaction_id),
                },
            )
            # Checks if atomic transition to INVENTORY_RESERVED succeeded without concurrent status changes.
            if not transitioned:
                # Rejects concurrent conflict when advancing transaction to reserved state with HTTP 409.
                return Response(
                    {
                        "error": "Transaction is already being processed or is not in an eligible state for payment.",
                        "code": "CONCURRENT_PAYMENT_IN_PROGRESS",
                        "transaction_id": str(transaction_id),
                    },
                    status=409,
                )
        # Guards against paying transactions that are not in valid INVENTORY_RESERVED state.
        elif current_status != Transaction.Status.INVENTORY_RESERVED:
            # Rejects payment attempt on invalid transaction state with HTTP 409 Conflict.
            return Response(
                {
                    "error": "Transaction is already being processed or is not in an eligible state for payment.",
                    "code": "CONCURRENT_PAYMENT_IN_PROGRESS",
                    "transaction_id": str(transaction_id),
                },
                status=409,
            )

        # Advances saga state machine from INVENTORY_RESERVED to PAYMENT_PROCESSING before dispatching external financial payment requests.
        transitioned_pay = _set_status_with_event(
            transaction_id,
            Transaction.Status.PAYMENT_PROCESSING,
            expected_status=Transaction.Status.INVENTORY_RESERVED,
            actor=actor,
            http_status_code=None,
            http_payload=None,
        )
        # Evaluates whether transition to PAYMENT_PROCESSING succeeded without state conflict.
        if not transitioned_pay:
            # Rejects concurrent state collisions with HTTP 409 Conflict.
            return Response(
                {
                    "error": "Transaction was concurrently modified or resolved",
                    "code": "CONCURRENT_PAYMENT_IN_PROGRESS",
                    "transaction_id": str(transaction_id),
                },
                status=409,
            )
        # Dispatches payment charge request to downstream Payment service.
        return _charge(
            transaction_id,
            amount,
            seat_ids=seat_ids,
            user_id=user_id,
            user_email=user_email,
        )

    # Dispatches seat reservation request to downstream Inventory service.
    response, reserve_error = _reserve(
        transaction_id,
        seat_ids,
        user_id=user_id,
        user_email=user_email,
    )
    # Checks whether inventory reserve request produced connection or network error.
    if reserve_error:
        # Returns early with reservation network or communication failure.
        return reserve_error

    # Evaluates downstream inventory response code for reservation rejections.
    if response.status_code != 200:
        # Deserializes error payload from downstream inventory response.
        body = _parse_json_response(response)
        # Records INVENTORY_RESERVE_FAILED status and upstream error payload in saga log.
        transitioned = _set_status_with_event(
            transaction_id,
            Transaction.Status.INVENTORY_RESERVE_FAILED,
            expected_status=Transaction.Status.STARTED,
            actor=actor,
            http_status_code=response.status_code,
            http_payload=body,
        )
        # Evaluates whether status transition succeeded without concurrent interference.
        if not transitioned:
            # Rejects concurrent transaction modification race with HTTP 409 Conflict.
            return Response(
                {
                    "error": "Transaction was concurrently modified or resolved",
                    "transaction_id": str(transaction_id),
                },
                status=409,
            )
        # Returns reservation failure response with downstream inventory error payload.
        return Response(
            {
                "transaction_id": str(transaction_id),
                "error": Transaction.Status.INVENTORY_RESERVE_FAILED,
                "inventory_response": body,
            },
            status=400,
        )

    # Deserializes successful inventory reservation response containing event and hold details.
    body = _parse_json_response(response)

    # Atomically transitions transaction status to INVENTORY_RESERVED upon successful hold.
    transitioned_res = _set_status_with_event(
        transaction_id,
        Transaction.Status.INVENTORY_RESERVED,
        expected_status=Transaction.Status.STARTED,
        actor=actor,
        http_status_code=response.status_code,
        http_payload=body,
    )
    # Checks whether atomic status advancement succeeded without concurrent conflict.
    if not transitioned_res:
        # Rejects concurrent reservation state race with HTTP 409 Conflict.
        return Response(
            {
                "error": "Transaction was concurrently modified or resolved",
                "transaction_id": str(transaction_id),
            },
            status=409,
        )

    # Initializes dictionary mapping database fields to update on the transaction record.
    update_fields = {}
    # Validates that inventory response is structured as a dictionary.
    if isinstance(body, dict):
        # Checks whether authoritative total price was provided in inventory payload.
        if "total_amount" in body:
            # Sets placeholder for converted authoritative price decimal.
            actual_amount = None
            # Attempts to parse inventory total amount into Decimal object.
            try:
                # Converts raw total amount string to high-precision Decimal.
                actual_amount = Decimal(str(body["total_amount"]))
            # Catches invalid numerical formats or casting exceptions.
            except (ValueError, TypeError):
                # Suppresses casting failure to preserve initial precalculated amount.
                pass
            # Verifies that valid total amount was parsed and decline simulation is not active.
            if actual_amount is not None and not simulate_decline:
                # Overrides precalculated amount with authoritative amount from inventory.
                amount = actual_amount
                # Stages updated transaction amount for batch database persistence.
                update_fields["amount"] = amount

        # Extracts optional event details dictionary from inventory reservation payload.
        ev_info = body.get("event")
        # Verifies that event metadata is structured as a dictionary.
        if isinstance(ev_info, dict):
            # Reads event title or description from event payload.
            ev_name = ev_info.get("name")
            # Reads event venue or location name from event payload.
            ev_venue = ev_info.get("venue")
            # Retrieves scheduled start timestamp string from event payload.
            raw_starts = ev_info.get("starts_at")
            # Parses ISO format timestamp string into timezone-aware datetime instance.
            ev_starts = parse_datetime(raw_starts) if isinstance(raw_starts, str) else raw_starts
            # Checks if valid event name was extracted from payload.
            if ev_name:
                # Stages event name to be persisted on the transaction.
                update_fields["event_name"] = ev_name
            # Checks if valid event venue was extracted from payload.
            if ev_venue:
                # Stages event venue to be persisted on the transaction.
                update_fields["venue"] = ev_venue
            # Checks if valid start timestamp was parsed from payload.
            if ev_starts:
                # Stages event start timestamp to be persisted on the transaction.
                update_fields["starts_at"] = ev_starts

    # Checks whether any event or price fields need to be persisted to database.
    if update_fields:
        # Stamps current database server timestamp for update tracking.
        update_fields["updated_at"] = Now()
        # Persists updated transaction metadata in a single database query.
        Transaction.objects.filter(transaction_id=transaction_id).update(**update_fields)

    # Atomically transitions status to PAYMENT_PROCESSING prior to calling payment service.
    transitioned_pay = _set_status_with_event(
        transaction_id,
        Transaction.Status.PAYMENT_PROCESSING,
        expected_status=Transaction.Status.INVENTORY_RESERVED,
        actor=actor,
        http_status_code=None,
        http_payload=None,
    )
    # Checks if payment processing transition succeeded without race condition.
    if not transitioned_pay:
        # Rejects concurrent transaction modification race with HTTP 409 Conflict.
        return Response(
            {
                "error": "Transaction was concurrently modified or resolved",
                "transaction_id": str(transaction_id),
            },
            status=409,
        )

    # Dispatches payment processing for reserved seats.
    return _charge(
        transaction_id,
        amount,
        seat_ids=seat_ids,
        user_id=user_id,
        user_email=user_email,
    )


# =============================================================================
# MICROSERVICE REMOTE CALLS
# =============================================================================

# verified
# Invokes Inventory service API to place temporary hold on requested seat IDs.
def _reserve(transaction_id, seat_ids, user_id=None, user_email=None):
    """Call downstream Inventory service to reserve seats."""
    # Generates or extracts correlation ID for end-to-end distributed tracing.
    cid = _corr_id(transaction_id)
    # Constructs HTTP headers carrying correlation tracing ID and internal service authentication key.
    headers = {
        "X-Correlation-ID": cid,
        "X-Internal-Service-Key": INTERNAL_SERVICE_KEY,
    }

    # Wraps inventory reserve HTTP invocation in exception handler for network timeouts and transport errors.
    try:
        # Calls Inventory service endpoint to place an exclusive temporary hold on requested seats with correlation ID tracking.
        response = _http(
            "POST",
            INVENTORY_RESERVE_URL,
            json={
                "seat_ids": seat_ids,
                "transaction_id": str(transaction_id),
                "user_id": user_id,
                "user_email": user_email,
            },
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        # Returns successful HTTP response and None error tuple.
        return response, None
    # Catches network connectivity failures, timeouts, and connection errors to inventory service.
    except RequestException as exc:
        # Determines appropriate failure status (TIMEOUT vs CONNECTION_ERROR) based on exception type.
        status = _err_status(
            exc, Transaction.Status.INVENTORY_TIMEOUT, Transaction.Status.INVENTORY_CONNECTION_ERROR
        )
        # Records inventory reserve failure in saga log and transitions transaction state.
        transitioned = _set_status_with_event(
            transaction_id,
            status,
            expected_status=Transaction.Status.STARTED,
            actor=SagaEvent.ACTOR_REQUEST,
            http_status_code=None, # explains no http response arrived
            http_payload={"error": str(exc)},
        )
        # Checks whether atomic failure state transition succeeded without concurrent race.
        if not transitioned:
            # Rejects concurrent transaction modification race with HTTP 409 Conflict.
            return None, Response(
                {
                    "error": "Transaction was concurrently modified or resolved",
                    "transaction_id": str(transaction_id),
                },
                status=409,
            )
        # Returns 504 Gateway Timeout or Gateway Error response for downstream inventory failure.
        return None, Response({"transaction_id": str(transaction_id), "status": status}, status=504)


# verified
# Retrieves shared Redis client instance configured for coordinator background tasks.
def _get_coordinator_redis_client():
    """Return a Redis client instance from Celery task configuration."""
    # Attempts to lazily import and obtain Redis client connection.
    try:
        # Imports Redis client factory from coordinator tasks module.
        from coordinator.tasks import get_redis_client
        # Returns active Redis client connection instance.
        return get_redis_client()
    # Catches any Redis connection or import errors gracefully.
    except Exception:
        # Returns None fallback when Redis client cannot be initialized.
        return None


# verified
# Sets temporary Redis heartbeat presence key to prevent concurrent checkout expiration.
def _set_checkout_presence(transaction_id):
    """Set Redis checkout presence key with TTL to protect seat holds during payment."""
    # Verifies transaction identifier is provided before attempting Redis operation.
    if not transaction_id:
        # Exits early if transaction ID is missing or invalid.
        return
    # Safely wraps Redis presence key registration in error handler.
    try:
        # Obtains Redis client instance for caching and locking operations.
        client = _get_coordinator_redis_client()
        # Checks whether active Redis client connection was successfully retrieved.
        if client:
            # Calculates key time-to-live based on maximum read timeout plus safety buffer.
            ttl = int(REQUEST_READ_TIMEOUT + 60)
            # Stores presence marker in Redis with automatic TTL expiration.
            client.set(f"dtc:checkout:{transaction_id}", "1", ex=ttl)
    # Catches any unexpected network or operational Redis exceptions.
    except Exception as exc:
        # Logs warning with transaction identifier and exception details without failing saga.
        logger.warning("Failed to set checkout presence key for tx %s: %s", transaction_id, exc)


# verified
# Removes temporary Redis checkout presence key when transaction completes or aborts.
def _clear_checkout_presence(transaction_id):
    """Clear Redis checkout presence key once transaction reaches terminal state."""
    # Verifies transaction identifier is provided before attempting deletion.
    if not transaction_id:
        # Exits early when transaction ID is missing or empty.
        return
    # Safely wraps Redis key deletion in error handler.
    try:
        # Obtains Redis client instance to remove checkout presence.
        client = _get_coordinator_redis_client()
        # Checks whether active Redis client connection was retrieved.
        if client:
            # Deletes presence marker key from Redis to unblock recovery sweepers.
            client.delete(f"dtc:checkout:{transaction_id}")
    # Catches any unexpected errors during Redis key deletion.
    except Exception as exc:
        # Logs warning with transaction identifier without raising exception.
        logger.warning("Failed to clear checkout presence key for tx %s: %s", transaction_id, exc)

# verified
# Entry point for charging payment with automatic presence lock protection.
def _charge(
    transaction_id,
    amount,
    seat_ids=None,
    user_id=None,
    user_email=None,
):
    """Charge payment with presence lock protection."""
    # Registers active payment checkout presence in Redis so background recovery sweepers do not prematurely release holds during network latency.
    _set_checkout_presence(transaction_id)
    # Wraps charge execution to ensure checkout presence key is reliably cleared on failure.
    try:
        # Calls internal payment execution routine with provided booking parameters.
        return _do_charge(
            transaction_id,
            amount,
            seat_ids=seat_ids,
            user_id=user_id,
            user_email=user_email,
        )
    # Catches any unexpected failure during payment execution to ensure cleanup.
    except Exception:
        # Ensures checkout presence key is reliably cleared from Redis upon saga completion or unexpected exception handling.
        _clear_checkout_presence(transaction_id)
        # Re-raises error after guaranteed presence key deletion.
        raise

# verified
# Dispatches HTTP charge request to Payment service and resolves uncertain outcomes.
def _do_charge(
    transaction_id,
    amount,
    seat_ids=None,
    user_id=None,
    user_email=None,
):
    """Execute payment charge HTTP call and handle transport or 5xx verification."""
    # Generates or retrieves correlation ID for tracking payment charge request.
    cid = _corr_id(transaction_id)
    # Constructs HTTP headers containing correlation ID and internal service key.
    headers = {
        "X-Correlation-ID": cid,
        "X-Internal-Service-Key": INTERNAL_SERVICE_KEY,
    }

    # Protects remote payment charge HTTP invocation against connection and timeout errors.
    try:
        # Dispatches payment deduction request to downstream Payment service with strict connect and read timeouts.
        payment_response = _http(
            "POST",
            PAYMENT_CHARGE_URL,
            json={
                "transaction_id": str(transaction_id),
                "amount": str(amount),
                "user_id": user_id,
                "user_email": user_email,
            },
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
    # Catches network drops, connect timeouts, and transport errors during payment charge.
    except RequestException as exc:
        # Determines uncertain status (TIMEOUT vs CONNECTION_ERROR) based on network exception.
        uncertain_status = _err_status(
            exc, Transaction.Status.PAYMENT_TIMEOUT, Transaction.Status.PAYMENT_CONNECTION_ERROR
        )
        # Transitions transaction to uncertain payment status in saga log pending verification.
        transitioned = _set_status_with_event(
            transaction_id,
            uncertain_status,
            expected_status=Transaction.Status.PAYMENT_PROCESSING,
            actor=SagaEvent.ACTOR_REQUEST,
            http_status_code=None,
            http_payload=None,
        )
        # Verifies that uncertain status transition succeeded without concurrent resolution.
        if not transitioned:
            # Returns 409 Conflict if another worker concurrently altered transaction state.
            return Response(
                {
                    "error": "Transaction was concurrently modified or resolved",
                    "transaction_id": str(transaction_id),
                },
                status=409,
            )

        # Wraps verification check HTTP request to handle network errors during query.
        try:
            # Probes Payment service check endpoint upon timeout or connection drop to resolve ambiguous transaction outcomes before initiating compensation.
            payment_check = _http(
                "GET",
                PAYMENT_CHECK_URL,
                params={"transaction_id": str(transaction_id)},
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
        # Catches network errors when attempting to probe Payment service verification endpoint.
        except RequestException:
            # Returns 503 Service Unavailable when payment verification request fails.
            return Response(
                {
                    "transaction_id": str(transaction_id),
                    "status": uncertain_status,
                    "error": "Payment outcome could not be determined",
                },
                status=503,
            )

        # Checks if payment service returned 200 OK indicating successful check retrieval.
        if payment_check.status_code == 200:
            # Deserializes JSON verification payload from payment service.
            check_data = _parse_json_response(payment_check)
            # Concludes saga processing based on verified payment status.
            return _finish_payment(
                transaction_id,
                check_data or {},
                payment_status_code=payment_check.status_code,
                seat_ids=seat_ids,
            )

        # Returns 503 Service Unavailable when payment check returns non-200 status.
        return Response(
            {
                "transaction_id": str(transaction_id),
                "status": uncertain_status,
                "error": "Payment outcome could not be determined",
            },
            status=503,
        )

    # Checks whether payment service returned a 5xx server-side error.
    if payment_response.status_code >= 500:
        # Sets uncertain status to PAYMENT_TIMEOUT for server error retry tracking.
        uncertain_status = Transaction.Status.PAYMENT_TIMEOUT
        # Records 5xx server error and transitions status in saga log.
        transitioned = _set_status_with_event(
            transaction_id,
            uncertain_status,
            expected_status=Transaction.Status.PAYMENT_PROCESSING,
            actor=SagaEvent.ACTOR_REQUEST,
            http_status_code=payment_response.status_code,
            http_payload=_parse_json_response(payment_response),
        )
        # Verifies that atomic failure state transition completed without concurrent conflict.
        if not transitioned:
            # Rejects concurrent modification with HTTP 409 Conflict.
            return Response(
                {
                    "error": "Transaction was concurrently modified or resolved",
                    "transaction_id": str(transaction_id),
                },
                status=409,
            )

        # Wraps verification query to probe Payment service after 5xx error.
        try:
            # Probes Payment service check endpoint upon timeout or connection drop to resolve ambiguous transaction outcomes before initiating compensation.
            payment_check = _http(
                "GET",
                PAYMENT_CHECK_URL,
                params={"transaction_id": str(transaction_id)},
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
        # Catches network errors encountered during post-5xx verification query.
        except RequestException:
            # Returns 503 Service Unavailable when payment check call fails.
            return Response(
                {
                    "transaction_id": str(transaction_id),
                    "status": uncertain_status,
                    "error": "Payment outcome could not be determined",
                },
                status=503,
            )

        # Deserializes JSON verification payload if payment service returned 200 OK.
        check_data = _parse_json_response(payment_check) if payment_check.status_code == 200 else None
        # Checks whether payment check verified the transaction as processed.
        if payment_check.status_code == 200:
            # Finalizes payment handling using verified check data.
            return _finish_payment(
                transaction_id,
                check_data or {},
                payment_status_code=payment_check.status_code,
                seat_ids=seat_ids,
            )
        # Returns 503 Service Unavailable when 5xx payment check is non-200.
        return Response(
            {
                "transaction_id": str(transaction_id),
                "status": uncertain_status,
                "error": "Payment outcome could not be determined",
            },
            status=503,
        )

    # Deserializes normal payment service JSON response payload.
    resp_data = _parse_json_response(payment_response)
    # Concludes payment processing and triggers booking confirmation or compensation.
    return _finish_payment(
        transaction_id,
        resp_data or {},
        payment_status_code=payment_response.status_code,
        seat_ids=seat_ids,
    )


# verified
# Calls downstream Inventory service to confirm reserved seats upon successful payment.
def _confirm(transaction_id, seat_ids=None, correlation_id=None, **kwargs):
    """Call downstream Inventory service to confirm booked seats."""
    # Verifies if seat IDs were passed or need to be loaded from database.
    if not seat_ids:
        # Queries transaction record from database to retrieve booked seat IDs.
        seat_ids = (
            Transaction.objects.filter(transaction_id=transaction_id)
            .values_list("seat_ids", flat=True)
            .first()
        )
    # Resolves correlation ID from argument or derives it from transaction ID.
    cid = correlation_id or _corr_id(transaction_id)
    # Constructs HTTP headers carrying correlation tracing ID and internal service key.
    headers = {
        "X-Correlation-ID": cid,
        "X-Internal-Service-Key": INTERNAL_SERVICE_KEY
    }
    # Wraps downstream inventory confirmation HTTP call in exception handler.
    try:
        # Issues POST request to Inventory confirmation endpoint with booked seat IDs.
        response = _http(
            "POST",
            INVENTORY_CONFIRM_URL,
            json={"seat_ids": seat_ids, "transaction_id": str(transaction_id)},
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        # Returns successful inventory confirmation response tuple.
        return response, None
    # Catches network connectivity and timeout exceptions during inventory confirmation.
    except RequestException as exc:
        # Returns None response and caught exception tuple to caller.
        return None, exc

# verified
# Evaluates payment outcome and completes saga through seat confirmation or compensation.
def _finish_payment(transaction_id, payment_data, payment_status_code=200, seat_ids=None):
    """Finalize transaction following payment response (confirm inventory or rollback)."""
    # Checks if payment service returned 409 Conflict indicating idempotency violation.
    if payment_status_code == 409:
        # Extracts specific payment error code from response dictionary.
        code = payment_data.get("code") if isinstance(payment_data, dict) else None
        # Detects critical idempotency payload mismatch indicating request payload reuse.
        if code == "IDEMPOTENCY_PAYLOAD_MISMATCH":
            # Logs critical alert when idempotency key is reused with mismatched parameters.
            logger.critical(
                "Idempotency conflict detected for transaction %s: %s",
                transaction_id,
                payment_data.get("error"),
            )
        # Detects attempt to process payment for an already voided transaction.
        elif code == "TRANSACTION_VOIDED":
            # Logs warning when payment is rejected due to voided transaction state.
            logger.warning(
                "Payment rejected because transaction %s was previously voided.",
                transaction_id,
            )

    # Checks if payment charge succeeded and was authorized by payment gateway.
    if payment_data.get("status") == "CHARGED":
        # Calls Inventory service confirm endpoint to permanently finalize reserved seats following successful payment charge.
        confirm_resp, confirm_err = _confirm(transaction_id, seat_ids=seat_ids)

        # Retry confirm once on transport failure or 5xx before giving up
        if (confirm_resp is None and confirm_err) or (confirm_resp is not None and confirm_resp.status_code in (502, 503, 504)):
            # Logs warning for transient inventory confirmation failure before retrying.
            logger.warning(
                "Inventory confirm timed out or returned gateway error for tx %s (%s); retrying confirm...",
                transaction_id,
                confirm_err or getattr(confirm_resp, "status_code", None),
            )
            # Automatically retries seat confirmation once on 5xx or gateway errors before falling back to background recovery sweeper delegation.
            confirm_resp, confirm_err = _confirm(transaction_id, seat_ids=seat_ids)

        # Checks if inventory confirmation succeeded with HTTP 200 OK.
        if confirm_resp and confirm_resp.status_code == 200:
            # Deserializes inventory confirmation JSON response.
            confirm_json = _parse_json_response(confirm_resp)

            # Records transaction completion event and updates status to COMPLETED.
            transitioned = _set_status_with_event(
                transaction_id,
                Transaction.Status.COMPLETED,
                expected_status=(
                    Transaction.Status.PAYMENT_PROCESSING,
                    Transaction.Status.PAYMENT_TIMEOUT,
                    Transaction.Status.PAYMENT_CONNECTION_ERROR,
                ),
                actor=SagaEvent.ACTOR_REQUEST,
                http_status_code=payment_status_code,
                http_payload={"payment": payment_data, "inventory": confirm_json},
            )
            # Clears checkout presence key from Redis upon terminal transaction state.
            _clear_checkout_presence(transaction_id)
            # Verifies that atomic transition to COMPLETED succeeded without concurrent conflict.
            if not transitioned:
                # Fetches current transaction record to obtain latest status for conflict response.
                current = Transaction.objects.filter(transaction_id=transaction_id).first()
                # Reads current transaction status string from query result or falls back to UNKNOWN.
                curr_status = current.status if current else "UNKNOWN"
                # Rejects concurrent modification with HTTP 409 Conflict.
                return Response(
                    {
                        "error": "Transaction was concurrently modified or resolved",
                        "status": curr_status,
                        "transaction_id": str(transaction_id),
                    },
                    status=409,
                )
            # Loads updated transaction model instance with final database fields.
            txn = Transaction.objects.filter(transaction_id=transaction_id).first()
            # Serializes transaction instance to dictionary or constructs default completed dictionary.
            data = _txn_json(txn) if txn else {
                "transaction_id": str(transaction_id),
                "status": Transaction.Status.COMPLETED,
            }
            # Attaches downstream payment and inventory confirmation details to response dictionary.
            data.update({
                "payment_response": payment_data,
                "inventory_response": confirm_json,
            })
            # Returns HTTP 200 OK with complete transaction booking details.
            return Response(data)

        # Transport failure or gateway errors after retries: leave in PAYMENT_PROCESSING for recovery sweep
        if confirm_resp is None or confirm_resp.status_code in (502, 503, 504):
            # Logs warning that inventory confirmation is deferred to background recovery sweep.
            logger.warning(
                "Inventory confirm timed out or returned gateway error twice for tx %s; leaving in PAYMENT_PROCESSING for sweep retry.",
                transaction_id,
            )
            # Returns 503 Service Unavailable indicating confirmation retry is deferred to recovery sweep.
            return Response(
                {
                    "transaction_id": str(transaction_id),
                    "status": Transaction.Status.PAYMENT_PROCESSING,
                    "error": "Inventory confirm timed out or returned gateway error; will be retried by recovery sweep.",
                    "needs_recovery": True,
                },
                status=503,
            )

        # Deserializes rejected inventory confirmation response payload.
        confirm_json = _parse_json_response(confirm_resp)

        # Constructs payload containing rejection error details and downstream responses for compensation.
        decline_payload = {
            "error": "Seat hold expired or confirmation failed",
            "payment": payment_data,
            "inventory_confirm": confirm_json if confirm_json is not None else {"error": "Inventory confirmation failed"},
        }
        # Initiates compensation rollback after rejected inventory confirmation.
        return _compensate(
            transaction_id,
            decline_payload,
            payment_status_code=confirm_resp.status_code,
        )

    # Initiates compensation rollback for failed or declined payment charges.
    return _compensate(
        transaction_id,
        payment_data,
        payment_status_code=payment_status_code,
    )


# verified
# Executes compensation logic by voiding or refunding payment and releasing seat reservations.
def _compensate(
    transaction_id,
    payment_data,
    payment_status_code=None,
    correlation_id=None,
):
    """Compensate failed transaction (void/refund payment and release reserved seats)."""
    # Obtains correlation ID for distributed compensation tracing across services.
    cid = correlation_id or _corr_id(transaction_id)
    # Prepares authorization and correlation headers for compensation requests.
    headers = {
        "X-Correlation-ID": cid,
        "X-Internal-Service-Key": INTERNAL_SERVICE_KEY
    }

    # Atomically transitions status to COMPENSATING to lock transaction against concurrent actions.
    claimed = _set_status_with_event(
        transaction_id,
        Transaction.Status.COMPENSATING,
        expected_status=(
            Transaction.Status.PAYMENT_PROCESSING,
            Transaction.Status.PAYMENT_TIMEOUT,
            Transaction.Status.PAYMENT_CONNECTION_ERROR,
        ),
        actor=SagaEvent.ACTOR_REQUEST,
        http_status_code=payment_status_code,
        http_payload=payment_data,
    )
    # Checks whether atomic claim to COMPENSATING succeeded without concurrent conflict.
    if not claimed:
        # Queries current transaction record to retrieve latest state upon conflict.
        current = Transaction.objects.filter(transaction_id=transaction_id).first()
        # Extracts status string from transaction record or defaults to UNKNOWN.
        curr_status = current.status if current else "UNKNOWN"
        # Rejects concurrent modification with HTTP 409 Conflict.
        return Response(
            {
                "error": "Transaction was concurrently modified or resolved",
                "status": curr_status,
                "transaction_id": str(transaction_id),
            },
            status=409,
        )

    # Checks whether payment was successfully charged in downstream service or nested payload.
    was_charged = isinstance(payment_data, dict) and (
        payment_data.get("status") == "CHARGED"
        or (isinstance(payment_data.get("payment"), dict) and payment_data["payment"].get("status") == "CHARGED")
    )

    # Fence payment by voiding in-flight charge before releasing inventory
    if not was_charged:
        # Initializes void outcome flag to False pending verification.
        void_ok = False
        # Wraps payment void HTTP invocation in exception handler.
        try:
            # Fences payment by issuing void request before releasing inventory to prevent phantom charges if the payment request arrives late.
            void_resp = _http(
                "POST",
                PAYMENT_VOID_URL,
                json={"transaction_id": str(transaction_id)},
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            # Checks if payment void request returned HTTP 200 OK.
            if void_resp.status_code == 200:
                # Deserializes JSON response from payment void endpoint.
                v_data = _parse_json_response(void_resp)
                # Inspects void response to verify if payment was actually charged.
                if v_data and v_data.get("status") == "CHARGED":
                    # Updates was_charged flag if payment service indicates charge succeeded.
                    was_charged = True
                # Marks void operation as successful.
                void_ok = True
        # Catches network and transport errors during payment void attempt.
        except RequestException:
            # Sets void_ok to False when network error interrupts void attempt.
            void_ok = False

        # Checks if void failed and payment was not confirmed charged to avoid unfenced release.
        if not void_ok and not was_charged:
            # Logs warning for failed void fence and defers seat release to recovery sweep.
            logger.warning(
                "Payment void failed for tx %s during compensation; aborting seat release to prevent unfenced release.",
                transaction_id,
            )
            # Returns 503 Service Unavailable when payment void fence cannot be confirmed.
            return Response(
                {
                    "transaction_id": str(transaction_id),
                    "status": Transaction.Status.COMPENSATING,
                    "error": "Payment void failed; compensation will be retried by recovery sweep.",
                    "needs_recovery": True,
                },
                status=503,
            )

    # 1. Release inventory
    # Initializes inventory release result tracking variables.
    release_ok, release_data, release_status_code, release_transport_error = False, None, None, None
    # Wraps inventory release HTTP request in exception handler.
    try:
        # Calls Inventory service release endpoint to cancel seat reservations.
        release_response = _http(
            "POST",
            INVENTORY_RELEASE_URL,
            json={"transaction_id": str(transaction_id)},
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        # Captures HTTP status code from inventory release response.
        release_status_code = release_response.status_code
        # Deserializes JSON response payload from inventory release call.
        release_data = _parse_json_response(release_response)
        # Evaluates whether inventory release returned successful HTTP 200 status.
        release_ok = (release_status_code == 200)
        # Checks if release response indicates an expected idempotent release condition.
        if not release_ok and isinstance(release_data, dict):
            # Normalizes error message text to lowercase for string matching.
            msg = str(release_data.get("message", "")).lower() + " " + str(release_data.get("error", "")).lower()
            # Normalizes error code string to uppercase for pattern comparison.
            code = str(release_data.get("code", "")).upper()
            # Checks whether inventory was already released, cancelled, or expired.
            if (
                "already released" in msg
                or "nothing to release" in msg
                or "holds may have already been cancelled or expired" in msg
                or code in ("ALREADY_RELEASED", "NOTHING_TO_RELEASE", "NOT_FOUND")
            ):
                # Treats idempotent release conditions as successfully released.
                release_ok = True
    # Catches network and transport errors during inventory release attempt.
    except RequestException as exc:
        # Stores transport exception for downstream error attribution.
        release_transport_error = exc

    # 2. Refund payment if charged
    # Initializes refund outcome tracking variables based on was_charged status.
    refund_ok, refund_data, refund_status_code, refund_transport_error = not was_charged, None, None, None
    # Checks whether payment charge succeeded and requires refund reversal.
    if was_charged:
        # Protects payment refund HTTP invocation against network and connection errors.
        try:
            # Issues refund request to Payment service for captured funds when downstream confirmation fails, guaranteeing saga atomicity.
            refund_response = _http(
                "POST",
                PAYMENT_REFUND_URL,
                json={"transaction_id": str(transaction_id)},
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            # Extracts HTTP status code from payment refund response.
            refund_status_code = refund_response.status_code
            # Verifies whether payment refund returned HTTP 200 OK.
            refund_ok = (refund_status_code == 200)
            # Deserializes JSON response payload from payment refund endpoint.
            refund_data = _parse_json_response(refund_response)
            # Checks if refund response indicates an already refunded idempotent condition.
            if not refund_ok and isinstance(refund_data, dict):
                # Combines and lowercases refund error message strings for matching.
                msg = str(refund_data.get("message", "")).lower() + " " + str(refund_data.get("error", "")).lower()
                # Uppercases error code string for idempotent refund status comparison.
                code = str(refund_data.get("code", "")).upper()
                # Checks if payment was already refunded or record was not found.
                if "already refunded" in msg or code in ("ALREADY_REFUNDED", "NOT_FOUND"):
                    # Treats idempotent refund responses as successfully refunded.
                    refund_ok = True
        # Catches network and transport errors during payment refund HTTP call.
        except RequestException as exc:
            # Stores refund transport error for error payload and status attribution.
            refund_transport_error = exc

    # 3. Finalize outcome
    # Checks if both seat release and payment refund completed successfully.
    if release_ok and refund_ok:
        # Atomically transitions transaction status to COMPENSATED in saga log.
        transitioned = _set_status_with_event(
            transaction_id,
            Transaction.Status.COMPENSATED,
            expected_status=Transaction.Status.COMPENSATING,
            actor=SagaEvent.ACTOR_REQUEST,
            http_status_code=release_status_code or 200,
            http_payload=release_data,
        )
        # Removes presence lock from Redis upon reaching COMPENSATED terminal state.
        _clear_checkout_presence(transaction_id)
        # Verifies that atomic transition to COMPENSATED succeeded without race condition.
        if not transitioned:
            # Queries latest transaction record to extract current status for conflict response.
            current = Transaction.objects.filter(transaction_id=transaction_id).first()
            # Resolves current status string from query or defaults to UNKNOWN.
            curr_status = current.status if current else "UNKNOWN"
            # Rejects concurrent modification with HTTP 409 Conflict.
            return Response(
                {
                    "error": "Transaction was concurrently modified or resolved",
                    "status": curr_status,
                    "transaction_id": str(transaction_id),
                },
                status=409,
            )
        # Retrieves final compensated transaction model instance from database.
        txn = Transaction.objects.filter(transaction_id=transaction_id).first()
        # Serializes transaction instance or creates default dictionary representation.
        data = _txn_json(txn) if txn else {
            "transaction_id": str(transaction_id),
            "status": Transaction.Status.COMPENSATED,
        }
        # Attaches payment and release confirmation payloads to response dictionary.
        data.update({
            "payment_response": payment_data,
            "compensation_response": release_data,
        })
        # Checks whether refund payload exists to include in response dictionary.
        if refund_data:
            # Attaches refund response details to compensated response dictionary.
            data["refund_response"] = refund_data
        # Returns HTTP 200 OK with complete compensation summary.
        return Response(data, status=200)

    # Partial or complete failure during compensation
    # Selects relevant failure payload from refund or release responses.
    err_payload = refund_data if not refund_ok else release_data
    # Fallback check to construct error payload from transport exceptions.
    if not err_payload and (refund_transport_error or release_transport_error):
        # Populates error dictionary with transport exception message.
        err_payload = {"error": str(refund_transport_error or release_transport_error)}

    # Transitions transaction status to COMPENSATION_FAILED in saga log.
    transitioned = _set_status_with_event(
        transaction_id,
        Transaction.Status.COMPENSATION_FAILED,
        expected_status=Transaction.Status.COMPENSATING,
        actor=SagaEvent.ACTOR_REQUEST,
        http_status_code=refund_status_code if not refund_ok else release_status_code,
        http_payload=err_payload,
    )
    # Clears checkout presence key from Redis on compensation failure.
    _clear_checkout_presence(transaction_id)
    # Verifies atomic transition to COMPENSATION_FAILED completed without race.
    if not transitioned:
        # Loads current transaction instance to retrieve status for conflict response.
        current = Transaction.objects.filter(transaction_id=transaction_id).first()
        # Extracts status from transaction or defaults to UNKNOWN.
        curr_status = current.status if current else "UNKNOWN"
        # Rejects concurrent modification with HTTP 409 Conflict.
        return Response(
            {
                "error": "Transaction was concurrently modified or resolved",
                "status": curr_status,
                "transaction_id": str(transaction_id),
            },
            status=409,
        )
    # Retrieves final failed transaction record from database.
    txn = Transaction.objects.filter(transaction_id=transaction_id).first()
    # Serializes transaction instance or creates default dictionary representation.
    data = _txn_json(txn) if txn else {
        "transaction_id": str(transaction_id),
        "status": Transaction.Status.COMPENSATION_FAILED,
    }
    # Attaches failure payment and compensation details to response dictionary.
    data.update({
        "payment_response": payment_data,
        "compensation_response": release_data,
    })
    # Checks whether refund payload is available to include in response.
    if refund_data:
        # Attaches refund response details to failure response dictionary.
        data["refund_response"] = refund_data

    # Checks if failure was caused by network transport or connection errors.
    if release_transport_error or refund_transport_error:
        # Identifies active transport exception for error code resolution.
        active_err = release_transport_error or refund_transport_error
        # Maps transport exception to TIMEOUT or CONNECTION_FAILED cause.
        cause = _err_status(active_err, Transaction.Status.TIMEOUT, Transaction.Status.CONNECTION_FAILED)
        # Attaches mapped root cause status to response dictionary.
        data["cause"] = cause
        # Sets human-readable error description for network transport failure.
        data["error"] = "Network error during compensation"
        # Returns 503 Service Unavailable for transport error during compensation.
        return Response(data, status=503)

    # Sets error message for non-transport compensation rejection.
    data["error"] = "Compensation failed"
    # Returns 500 Internal Server Error when compensation could not complete.
    return Response(data, status=500)


# =============================================================================
# SERIALIZATION, IDENTITY & INFRASTRUCTURE HELPERS
# =============================================================================



# verified
# Atomically creates a new Transaction record in STARTED status.
def _create_transaction(transaction_id, seat_ids=None, seat_numbers=None, amount=500, quantity=1, user_id=None, user_email=None):
    """Atomically create a new Transaction row with status=STARTED."""
    # Wraps transaction creation in database atomic transaction block.
    try:
        # Opens atomic database transaction block to guarantee isolation.
        with transaction.atomic():
            # Inserts new Transaction row into database with initial booking parameters.
            Transaction.objects.create(
                transaction_id=transaction_id,
                user_id=user_id,
                user_email=user_email,
                status=Transaction.Status.STARTED,
                seat_ids=seat_ids,
                seat_numbers=seat_numbers,
                quantity=quantity,
                amount=amount,
            )
        # Returns success boolean and None response tuple upon successful creation.
        return True, None
    # Catches database uniqueness or primary key integrity violation.
    except IntegrityError:
        # Fetches existing transaction record to handle idempotent duplicate creation.
        existing = Transaction.objects.get(transaction_id=transaction_id)
        # Returns existing transaction status with HTTP 200 OK for idempotent repeat.
        return False, Response(
            {
                "transaction_id": str(existing.transaction_id),
                "user_id": existing.user_id,
                "user_email": existing.user_email,
                "status": existing.status,
            },
            status=200,
        )
    # Catches general database or operational errors during transaction creation.
    except Exception as exc:
        # Logs critical database error with traceback details.
        logger.error(f"Failed to create transaction record: {exc}", exc_info=True)
        # Returns 500 Internal Server Error when transaction persistence fails.
        return False, Response(
            {
                "error": "Database error creating transaction record",
                "code": "DB_ERROR",
            },
            status=500,
        )


# verified
# Serializes Transaction model instance to JSON-serializable dictionary.
def _txn_json(txn):
    """Serialize Transaction model instance to JSON-serializable dict."""
    # Guards against None transaction argument.
    if not txn:
        # Returns empty dictionary when transaction instance is None.
        return {}
    # Returns comprehensive dictionary containing all transaction attributes.
    return {
        "transaction_id": str(txn.transaction_id),
        "user_id": txn.user_id,
        "user_email": txn.user_email,
        "status": txn.status,
        "is_terminal": txn.status in Transaction.TERMINAL_STATUSES,
        "needs_recovery": txn.status in Transaction.RECOVERABLE_STATUSES,
        "seat_ids": txn.seat_ids,
        "seat_numbers": txn.seat_numbers,
        "quantity": txn.quantity,
        "amount": str(txn.amount) if txn.amount is not None else "0",
        "event_name": getattr(txn, "event_name", None),
        "venue": getattr(txn, "venue", None),
        "starts_at": getattr(txn, "starts_at", None),
        "created_at": txn.created_at,
        "updated_at": txn.updated_at,
    }


# verified
# Serializes SagaEvent model instance to JSON-serializable dictionary.
def _event_json(event):
    """Serialize SagaEvent model instance to JSON-serializable dict."""
    # Guards against None event argument.
    if not event:
        # Returns empty dictionary when saga event is None.
        return {}
    # Returns dictionary containing all saga event audit fields.
    return {
        "seq": event.seq,
        "from_status": event.from_status,
        "to_status": event.to_status,
        "actor": event.actor,
        "http_status_code": event.http_status_code,
        "http_payload": event.http_payload,
        "created_at": event.created_at,
    }

# verified
# Maps request exception type to corresponding transaction status.
def _err_status(exc, timeout_status, conn_status):
    """Map request exception type to corresponding transaction status."""
    # Returns timeout status for Timeout exception or conn_status otherwise.
    return timeout_status if isinstance(exc, Timeout) else conn_status

# verified
# Safely decodes JSON payload from HTTP response object.
def _parse_json_response(response):
    """Safely decode JSON payload from HTTP response."""
    # Attempts to parse JSON body from response.
    try:
        # Returns parsed JSON body.
        return response.json()
    # Catches parsing or attribute errors if response is not valid JSON.
    except (ValueError, AttributeError):
        # Returns None fallback when JSON decoding fails.
        return None
