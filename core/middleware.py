import contextlib
import logging
import os
import time
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

from django.conf import settings
from django.db import OperationalError, connection, connections, transaction
from django.http import HttpResponse, JsonResponse
from django.utils.cache import patch_vary_headers

logger = logging.getLogger(__name__)
STARTUP_TEAM_PREFIX = "/api/v1/my-startup/team/"
SENSITIVE_QUERY_PARAMETERS = {
    "access_token",
    "client_secret",
    "code",
    "error_description",
    "error_uri",
    "id_token",
    "refresh_token",
    "state",
    "ticket",
    "token",
}


class DesktopAuthCorsMiddleware:
    """Allow exact Tauri origins to call Chat account APIs without cookies."""

    _ALLOWED_ORIGINS = {"http://tauri.localhost", "tauri://localhost"}
    _ALLOWED_PATH_PREFIXES = (
        "/api/v1/community-chat/",
        "/api/v1/my-startup/",
        "/api/v1/agent-runtime/",
    )
    # Agent runtime routes that only services or agents call, never the app.
    _AGENT_RUNTIME = "/api/v1/agent-runtime/"
    _AGENT_RUNTIME_EXCLUDED = (
        "/api/v1/agent-runtime/internal/",
        "/api/v1/agent-runtime/model/",
        "/api/v1/agent-runtime/oauth/",
        "/api/v1/agent-runtime/mcp/",
    )
    _ALLOWED_METHODS = {"DELETE", "GET", "HEAD", "PATCH", "POST", "PUT"}
    _ALLOWED_REQUEST_HEADERS = {"authorization", "content-type", "x-request-id"}

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        origin = str(request.headers.get("Origin") or "").strip().rstrip("/")
        if (
            not request.path.startswith(self._ALLOWED_PATH_PREFIXES)
            or request.path.startswith(self._AGENT_RUNTIME_EXCLUDED)
            or origin not in self._ALLOWED_ORIGINS
        ):
            return self.get_response(request)

        allowed_headers = self._ALLOWED_REQUEST_HEADERS
        if request.path.startswith("/api/v1/community-chat/slack/"):
            allowed_headers = allowed_headers | {"x-mlai-slack-catalog-kinds"}
        if request.path.startswith("/api/v1/my-startup/"):
            allowed_headers = allowed_headers | {"idempotency-key"}
        if request.path.startswith(self._AGENT_RUNTIME):
            # Device-bound agent calls name the signed-in desktop key.
            allowed_headers = allowed_headers | {"x-mlai-public-key"}

        is_preflight = request.method == "OPTIONS" and bool(
            request.headers.get("Access-Control-Request-Method")
        )
        if is_preflight:
            requested_method = str(
                request.headers.get("Access-Control-Request-Method") or ""
            ).upper()
            requested_headers = {
                item.strip().lower()
                for item in str(
                    request.headers.get("Access-Control-Request-Headers") or ""
                ).split(",")
                if item.strip()
            }
            if requested_method not in self._ALLOWED_METHODS or not requested_headers.issubset(
                allowed_headers
            ):
                return HttpResponse(status=204)
            response = HttpResponse(status=204)
        else:
            response = self.get_response(request)

        # Fail closed if a deployment accidentally adds a Tauri origin to the
        # global credentialed django-cors-headers allowlist.
        if "Access-Control-Allow-Credentials" in response:
            del response["Access-Control-Allow-Credentials"]
        response["Access-Control-Allow-Origin"] = origin
        response["Access-Control-Allow-Methods"] = (
            "DELETE, GET, HEAD, PATCH, POST, PUT, OPTIONS"
        )
        response["Access-Control-Allow-Headers"] = ", ".join(sorted(allowed_headers))
        response["Access-Control-Expose-Headers"] = "X-Request-ID, Retry-After"
        response["Access-Control-Max-Age"] = "600"
        patch_vary_headers(response, ("Origin",))
        return response


def _team_log_path(path):
    for section in ("invitations/", "requests/"):
        prefix = STARTUP_TEAM_PREFIX + section
        if path.startswith(prefix) and path not in {prefix, prefix + "status/"}:
            return prefix + "<redacted>"
    return path


class StartupTeamRequestFilter(logging.Filter):
    """Keep invitation and request references out of Django's HTTP error logs."""

    def filter(self, record):
        path = getattr(getattr(record, "request", None), "path", "")
        if path.startswith(STARTUP_TEAM_PREFIX):
            record.msg = "Startup team request status=%s path=%s"
            record.args = (getattr(record, "status_code", None), _team_log_path(path))
        return True


def safe_request_path(request) -> str:
    """Return a log-safe path, omitting public Wrapped capabilities and OAuth credentials."""

    if getattr(request, "path", "").startswith("/wrapped/"):
        return "/wrapped/<redacted>"

    if request.path.startswith(STARTUP_TEAM_PREFIX):
        return _team_log_path(request.path)

    if request.path.startswith("/api/v1/auth/"):
        return request.path
    full_path = request.get_full_path()
    try:
        parsed = urlsplit(full_path)
        # Handoff URLs can contain arbitrary provider error text, personal
        # installation IDs and credentials. Log only the route and typed outcome.
        if parsed.path.rstrip("/").endswith(("/integrations/callback/github", "/startups/connect/browser")):
            return parsed.path
        query = [
            (key, "[REDACTED]" if key.lower() in SENSITIVE_QUERY_PARAMETERS else value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        ]
    except (TypeError, ValueError):
        return str(getattr(request, "path", "") or "")
    return parsed.path + ("?" + urlencode(query) if query else "")


class _QueryTimer:
    """Sum the database time and query count of one request, on every connection."""

    def __init__(self):
        self.seconds = 0.0
        self.count = 0
        self.slowest = 0.0
        self.slowest_sql = ""

    def __call__(self, execute, sql, params, many, context):
        started = time.monotonic()
        try:
            return execute(sql, params, many, context)
        finally:
            elapsed = time.monotonic() - started
            self.seconds += elapsed
            self.count += 1
            if elapsed > self.slowest:
                # The statement text only, never its parameters.
                self.slowest = elapsed
                self.slowest_sql = " ".join(str(sql).split())[:300]


def add_server_timing(request, name, duration_ms, desc=""):
    """Report one named step of this request in its ``Server-Timing`` header.

    ``desc`` must be a short token with no quotes; it is sent to the client.
    """
    if request is None:
        return
    # A DRF view gets a wrapper; the middleware reads the underlying request.
    request = getattr(request, "_request", request)
    timings = getattr(request, "_server_timings", None)
    if timings is None:
        timings = []
        request._server_timings = timings
    timings.append((name, duration_ms, desc) if desc else (name, duration_ms))


def step_clock(request, prefix):
    """Return ``lap(name)``, which reports the time since the previous lap as ``prefix_name``."""
    last = [time.perf_counter()]

    def lap(name):
        now = time.perf_counter()
        add_server_timing(request, f"{prefix}_{name}", (now - last[0]) * 1000)
        last[0] = now

    return lap


class RequestLoggingMiddleware:
    # Requests slower than this also log where their time went.
    SLOW_REQUEST_MS = 1000
    _REDACT_QUERY_PATH_PREFIXES = (
        "/api/v1/hackathons/hospital/sim-guess/status/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    @classmethod
    def _safe_path(cls, request):
        path = request.path
        if any(path.startswith(prefix) for prefix in cls._REDACT_QUERY_PATH_PREFIXES):
            return f"{path}?<redacted>" if request.META.get("QUERY_STRING") else path
        return safe_request_path(request)

    def __call__(self, request):
        started_at = time.monotonic()
        request_id = str(request.headers.get("X-Request-ID") or "").strip() or f"mlai-{uuid4().hex}"
        request.request_id = request_id
        worker_pid = os.getpid()
        safe_path = self._safe_path(request)
        logger.info(
            "request_started request_id=%s worker_pid=%s method=%s path=%s",
            request_id,
            worker_pid,
            request.method,
            safe_path,
        )

        timer = _QueryTimer()
        try:
            with contextlib.ExitStack() as stack:
                for alias in connections:
                    stack.enter_context(connections[alias].execute_wrapper(timer))
                response = self.get_response(request)
        except Exception as exc:
            duration_ms = (time.monotonic() - started_at) * 1000
            logger.exception(
                "request_failed request_id=%s worker_pid=%s method=%s path=%s duration_ms=%.2f exc_type=%s",
                request_id,
                worker_pid,
                request.method,
                safe_path,
                duration_ms,
                exc.__class__.__name__,
            )
            raise

        duration_ms = (time.monotonic() - started_at) * 1000
        response["X-Request-ID"] = request_id
        logger.info(
            "request_complete request_id=%s worker_pid=%s method=%s path=%s status=%s duration_ms=%.2f",
            request_id,
            worker_pid,
            request.method,
            safe_path,
            response.status_code,
            duration_ms,
        )
        db_ms = timer.seconds * 1000
        self._add_server_timing(request, response, duration_ms, db_ms, timer.count, timer.slowest * 1000)
        if duration_ms >= self.SLOW_REQUEST_MS:
            logger.info(
                "request_slow request_id=%s path=%s duration_ms=%.2f db_ms=%.2f queries=%s other_ms=%.2f steps=%s "
                "slowest_query_ms=%.2f slowest_query=%s",
                request_id,
                safe_path,
                duration_ms,
                db_ms,
                timer.count,
                duration_ms - db_ms,
                ",".join(f"{step[0]}:{step[1]:.0f}" for step in getattr(request, "_server_timings", ())),
                timer.slowest * 1000,
                timer.slowest_sql,
            )
        return response

    @staticmethod
    def _add_server_timing(request, response, duration_ms, db_ms, queries, slowest_ms):
        """Show the app where a request spent its time (total, database, named steps)."""
        parts = [f"app;dur={duration_ms:.1f}", f'db;dur={db_ms:.1f};desc="{queries} queries"',
                 f"dbmax;dur={slowest_ms:.1f}"]
        for name, ms, *desc in getattr(request, "_server_timings", ()):
            parts.append(f'{name};dur={ms:.1f};desc="{desc[0]}"' if desc else f"{name};dur={ms:.1f}")
        existing = response.get("Server-Timing")
        response["Server-Timing"] = ", ".join(([existing] if existing else []) + parts)
        origin = request.headers.get("Origin") or ""
        if origin and (origin in DesktopAuthCorsMiddleware._ALLOWED_ORIGINS
                       or origin in getattr(settings, "CORS_ALLOWED_ORIGINS", ())):
            # Browsers hide Server-Timing from cross-origin pages without this.
            response["Timing-Allow-Origin"] = origin
            patch_vary_headers(response, ("Origin",))


class PointsEndpointTimeoutMiddleware:
    """Apply scoped DB timeouts to points endpoints and fail fast on timeouts."""

    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def _is_points_path(path: str) -> bool:
        return path.startswith("/api/v1/points/") or path == "/healthz/points"

    @staticmethod
    def _is_timeout_error(exc: Exception) -> bool:
        message = str(exc).lower()
        timeout_markers = (
            "statement timeout",
            "lock timeout",
            "canceling statement due to",
        )
        return any(marker in message for marker in timeout_markers)

    @staticmethod
    def _is_connection_interruption_error(exc: Exception) -> bool:
        error_parts = [str(exc)]
        if exc.__cause__:
            error_parts.append(str(exc.__cause__))
        if exc.__context__:
            error_parts.append(str(exc.__context__))
        message = " ".join(error_parts).lower()
        interruption_markers = (
            "terminating connection due to administrator command",
            "server closed the connection unexpectedly",
            "connection already closed",
            "connection is closed",
            "connection not open",
            "connection reset by peer",
            "ssl connection has been closed unexpectedly",
            "ssl syscall error",
            "adminshutdown",
        )
        return any(marker in message for marker in interruption_markers)

    @staticmethod
    def _json_503_response(
        *,
        request_id: str,
        message: str,
        error_code: str,
        error: str,
        retryable: bool = True,
    ) -> JsonResponse:
        response = JsonResponse(
            {
                "status": "error",
                "message": message,
                "error_code": error_code,
                "retryable": retryable,
                "error": error,
            },
            status=503,
        )
        if request_id:
            response["X-Request-ID"] = request_id
        return response

    def __call__(self, request):
        if not self._is_points_path(request.path):
            return self.get_response(request)

        if connection.vendor != "postgresql":
            return self.get_response(request)

        statement_timeout_ms = int(getattr(settings, "POINTS_STATEMENT_TIMEOUT_MS", 12000))
        lock_timeout_ms = int(getattr(settings, "POINTS_LOCK_TIMEOUT_MS", 5000))
        started_at = time.monotonic()

        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(f"SET LOCAL statement_timeout = {statement_timeout_ms}")
                    cursor.execute(f"SET LOCAL lock_timeout = {lock_timeout_ms}")
                return self.get_response(request)
        except OperationalError as exc:
            is_timeout_error = self._is_timeout_error(exc)
            is_connection_interruption_error = self._is_connection_interruption_error(exc)
            if not is_timeout_error and not is_connection_interruption_error:
                raise

            if is_connection_interruption_error:
                try:
                    connection.close()
                except Exception:
                    logger.exception("points_connection_close_failed")

            request_id = getattr(request, "request_id", "")
            duration_ms = (time.monotonic() - started_at) * 1000
            if is_timeout_error:
                message = "Points subsystem timed out"
                error_code = "points_timeout"
            else:
                message = "Points subsystem is temporarily unavailable"
                error_code = "database_connection_interrupted"
            logger.warning(
                "points_request_failed request_id=%s worker_pid=%s method=%s path=%s duration_ms=%.2f exc_type=%s error_code=%s retryable=%s error=%s",
                request_id,
                os.getpid(),
                request.method,
                safe_request_path(request),
                duration_ms,
                exc.__class__.__name__,
                error_code,
                True,
                exc,
            )
            return self._json_503_response(
                request_id=request_id,
                message=message,
                error_code=error_code,
                retryable=True,
                error=str(exc),
            )
