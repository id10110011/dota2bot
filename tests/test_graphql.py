import asyncio
import json

import httpx
import pytest

from dota_bot.errors import ApiError
from dota_bot.stratz import Stratz


@pytest.fixture
def delays(monkeypatch):
    waits = []

    async def record(delay):
        waits.append(delay)

    monkeypatch.setattr("dota_bot.stratz.asyncio.sleep", record)
    return waits


async def run_query(respond):
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        return await Stratz(client, "private-key").match(9180705618)


@pytest.mark.parametrize("status", [200, 400])
def test_field_errors_are_detailed_redacted_and_not_retried(status, delays):
    def respond(request):
        return httpx.Response(
            status,
            json={
                "errors": [
                    {
                        "message": "Cannot query field award\nprivate-key",
                        "path": ["match", "players", 2, "award"],
                        "locations": [{"line": 12, "column": 3}],
                        "extensions": {"code": "GRAPHQL_VALIDATION_FAILED", "stacktrace": "hidden-trace"},
                    },
                    {"message": "Bearer another-key"},
                ]
            },
        )

    with pytest.raises(ApiError) as caught:
        asyncio.run(run_query(respond))
    message = str(caught.value)
    for expected in (
        "MatchDetails",
        f"HTTP {status}",
        "Cannot query field award",
        "GRAPHQL_VALIDATION_FAILED",
        "match.players.2.award",
        "строка 12, столбец 3",
    ):
        assert expected in message
    for secret in ("private-key", "another-key", "hidden-trace", "\n"):
        assert secret not in message
    assert not delays


def test_transient_failures_repeat_same_request_then_recover(delays, caplog):
    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        if len(calls) == 1:
            raise httpx.ReadTimeout("private-key")
        if len(calls) == 2:
            return httpx.Response(
                200,
                json={
                    "errors": [
                        {"message": "temporary private-key", "extensions": {"code": "INTERNAL_SERVER_ERROR"}}
                    ]
                },
            )
        return httpx.Response(200, json={"data": {"match": {"match_id": 9180705618}}})

    assert asyncio.run(run_query(respond))["match_id"] == 9180705618
    assert len(calls) == 3 and calls[0] == calls[1] == calls[2]
    assert delays == [1, 3]
    assert "private-key" not in caplog.text
    assert "ReadTimeout" in caplog.text and "INTERNAL_SERVER_ERROR" in caplog.text


@pytest.mark.parametrize(
    ("status", "delay", "expected"),
    [(401, 0, []), (403, 0, []), (502, 0, [1, 3]), (503, 5, [5, 5]), (503, 90, []), (429, 10, [])],
)
def test_http_retry_limits(status, delay, expected, delays):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(status, headers={"Retry-After": str(delay)})

    with pytest.raises(ApiError) as caught:
        asyncio.run(run_query(respond))
    assert caught.value.status == status
    assert len(calls) == len(expected) + 1 and delays == expected


def test_graphql_quota_exhaustion_pauses_all_queries(delays):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(
            200, json={"errors": [{"message": "Quota exceeded", "extensions": {"code": "RATE_LIMITED"}}]}
        )

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            dota = Stratz(client, "private-key")
            with pytest.raises(ApiError, match="Quota exceeded"):
                await dota.history(1, None)
            with pytest.raises(ApiError) as caught:
                await dota.current_rank(2)
            assert caught.value.status == 429

    asyncio.run(scenario())
    assert len(calls) == 1 and not delays


def test_server_error_with_graphql_body_retries_and_keeps_reason(delays):
    def respond(request):
        return httpx.Response(503, json={"errors": [{"message": "Maintenance"}]})

    with pytest.raises(ApiError, match="Maintenance"):
        asyncio.run(run_query(respond))
    assert delays == [1, 3]


def test_npgsql_history_error_retries_despite_http_success(delays):
    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        if len(calls) < 3:
            return httpx.Response(
                200,
                json={
                    "data": {"player": {"matches": None}},
                    "errors": [
                        {
                            "message": "Error trying to resolve field 'matches'.",
                            "path": ["player", "matches"],
                            "locations": [{"line": 2, "column": 52}],
                            "extensions": {"code": "NPGSQL"},
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"data": {"player": {"matches": [{"id": 42}]}}})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await Stratz(client, "private-key").history(7, None)

    assert asyncio.run(scenario()) == [42]
    assert delays == [1, 3]
    assert calls == [calls[0]] * 3
