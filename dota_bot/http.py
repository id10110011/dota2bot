"""Shared HTTP error handling. Never include request URLs with credentials in logs."""

import httpx

from .errors import ApiError


async def json_request(client, service, method, url, **kwargs):
    try:
        response = await client.request(method, url, **kwargs)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        detail = ""
        header = exc.response.headers.get("Retry-After", "").strip()
        retry_after = int(header) if header.isdecimal() and len(header) <= 9 else 0
        if service == "Telegram":
            try:
                payload = exc.response.json()
            except ValueError:
                payload = None
            if status == 429 and isinstance(payload, dict):
                parameters = payload.get("parameters")
                delay = parameters.get("retry_after") if isinstance(parameters, dict) else None
                if type(delay) is int and delay > 0:
                    retry_after = max(delay, retry_after)
            if isinstance(payload, dict) and isinstance(payload.get("description"), str):
                token = url.split("/bot", 1)[1].split("/", 1)[0]
                description = payload["description"].replace(token, "[скрыто]")
                detail = ": " + " ".join(description.split())[:200]
        raise ApiError(f"{service}: HTTP {status}{detail}", status, retry_after=retry_after) from None
    except (httpx.RequestError, httpx.InvalidURL, ValueError) as exc:
        raise ApiError(
            f"{service}: {type(exc).__name__}",
            connection_failed=isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)),
        ) from None
