"""Extract safe, actionable diagnostics from STRATZ GraphQL responses."""

import re

from .errors import ApiError
from .http import retry_after_seconds

TRANSIENT_HTTP = {408, 500, 502, 503, 504}
TRANSIENT_CODES = {
    "NPGSQL",
    "INTERNAL_SERVER_ERROR",
    "INTERNAL_ERROR",
    "TIMEOUT",
    "REQUEST_TIMEOUT",
    "SERVICE_UNAVAILABLE",
    "GATEWAY_TIMEOUT",
    "BAD_GATEWAY",
    "EXECUTION_TIMEOUT",
}
LIMIT_CODES = {"RATE_LIMITED", "TOO_MANY_REQUESTS", "RATE_LIMIT_EXCEEDED"}


def _describe(error, token, status):
    if not isinstance(error, dict):
        error = {"message": error}
    extensions = error.get("extensions")
    code = extensions.get("code") if isinstance(extensions, dict) else None
    code = code.replace(token, "[скрыто]").upper() if isinstance(code, str) else ""
    message = error.get("message")
    message = message if isinstance(message, str) else "без описания"
    parts = [f"[{code}]" if code else "", message]
    path = error.get("path")
    if isinstance(path, list):
        parts.append("путь " + ".".join(str(key) for key in path if type(key) in (str, int)))
    locations = error.get("locations")
    if isinstance(locations, list) and locations and isinstance(locations[0], dict):
        line, column = locations[0].get("line"), locations[0].get("column")
        if type(line) is int and type(column) is int:
            parts.append(f"строка {line}, столбец {column}")
    detail = " ".join(parts).replace(token, "[скрыто]")
    detail = re.sub(r"(?i)bearer\s+\S+", "Bearer [скрыто]", detail)
    transient = code in TRANSIENT_CODES
    if not code:
        transient = status in TRANSIENT_HTTP or bool(
            re.search(
                r"timed? out|timeout|temporarily unavailable|internal server error|unexpected execution error",
                message,
                re.I,
            )
        )
    return " ".join(detail.split())[:350], transient, code in LIMIT_CODES


def query_data(response, operation, token):
    """GraphQL errors can arrive with HTTP 200, HTTP 400 or a server failure."""
    status = response.status_code
    delay = retry_after_seconds(response)
    prefix = f"STRATZ GraphQL {operation} (HTTP {status})"
    if delay:
        prefix += f" Retry-After={delay}"
    try:
        payload = response.json()
    except ValueError:
        payload = None
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if errors:
        if not isinstance(errors, list):
            errors = [errors]
        details = [_describe(error, token, status) for error in errors]
        if response.is_success and any(limited for _, _, limited in details):
            status = 429
        reason = " | ".join(text for text, _, _ in details[:3])
        if len(details) > 3:
            reason += f" (+{len(details) - 3})"
        transient = (
            (response.is_success or status in TRANSIENT_HTTP)
            and status != 429
            and all(retryable for _, retryable, _ in details)
        )
        raise ApiError(f"{prefix}: {reason}", status, retry_after=delay, transient=transient)
    if not response.is_success:
        raise ApiError(prefix, status, retry_after=delay, transient=status in TRANSIENT_HTTP)
    if not isinstance(payload, dict):
        raise ApiError(f"{prefix}: некорректный ответ JSON", transient=True)
    if not isinstance(payload.get("data"), dict):
        raise ApiError(f"{prefix}: данные ответа недоступны")
    return payload["data"]
