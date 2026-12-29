import asyncio
import json
from contextlib import closing

import httpx
import pytest

from dota_bot.schema import open_database
from dota_bot.stratz import PAGE_SIZE, Stratz

from .helpers import make_monitor


def test_pagination_fetches_every_new_match():
    ids = list(range(2 * PAGE_SIZE + 10, 0, -1))
    cursors = []

    def respond(request):
        assert request.url.host == "api.stratz.com"
        assert request.headers["Authorization"] == "Bearer test-stratz-token"
        body = json.loads(request.content)
        assert body["variables"]["id"] == 1
        page = body["variables"]["page"]
        before = page.get("before")
        cursors.append(before)
        batch = [i for i in ids if before is None or i < before][: page["take"]]
        return httpx.Response(
            200, json={"data": {"player": {"matches": [{"id": match_id} for match_id in batch]}}}
        )

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            assert await Stratz(client, "test-stratz-token").history(1, 3) == ids[:-3]

    asyncio.run(scenario())
    assert cursors == [None, ids[PAGE_SIZE - 1], ids[2 * PAGE_SIZE - 1]]


def test_recent_matches_skips_event_pages_and_fills_twenty():
    dota = Stratz(None, "test")
    pages = [
        [{"id": i, "lobby_type": "EVENT"} for i in range(60, 40, -1)],
        [{"id": i, "game_mode": "TURBO" if i != 33 else "MUTATION"} for i in range(40, 20, -1)],
        [{"id": i, "lobby_type": "RANKED"} for i in range(20, 0, -1)],
    ]

    expected = iter([{"take": 20}, {"take": 20, "before": 41}, {"take": 20, "before": 21}])

    async def query(query, id, page):
        assert page == next(expected)
        return {"player": {"matches": pages.pop(0)}}

    dota.query = query
    matches = asyncio.run(dota.recent_matches(7))
    assert [m["id"] for m in matches] == [i for i in range(40, 19, -1) if i != 33]


def test_short_event_only_history_is_empty():
    dota = Stratz(None, "test")

    async def query(query, id, page):
        assert page == {"take": 20}
        return {"player": {"matches": [{"id": 8, "game_mode": 19}]}}

    dota.query = query
    assert asyncio.run(dota.recent_matches(7)) == []


def test_recent_matches_counts_raw_page_before_deduplication():
    dota = Stratz(None, "test")

    async def query(query, id, page):
        if "before" in page:
            assert page["before"] == 2
            return {"player": {"matches": [{"id": 1}]}}
        matches = [{"id": i} for i in range(20, 1, -1)] + [{"id": 2}]
        return {"player": {"matches": matches}}

    dota.query = query
    matches = asyncio.run(dota.recent_matches(7))
    assert [m["id"] for m in matches] == list(range(20, 0, -1))


@pytest.mark.parametrize("checkpoint", [None, 0, 15])
def test_first_poll_takes_only_latest_non_event(tmp_path, checkpoint):
    pages = []

    def respond(request):
        page = json.loads(request.content)["variables"]["page"]
        pages.append(page)
        before = page.get("before", 4002)
        matches = [
            {"id": i, "game_mode": "EVENT" if i == 4001 else "TURBO"}
            for i in range(before - 1, max(0, before - 1 - page["take"]), -1)
        ]
        return httpx.Response(200, json={"data": {"player": {"matches": matches}}})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with closing(open_database(tmp_path / "history.sqlite3")) as db:
                if checkpoint is not None:
                    db.execute("INSERT INTO checkpoints VALUES (7, ?)", (checkpoint,))
                monitor = make_monitor(db, Stratz(client, "test"), None, {7: "Player"})
                await monitor.discover(7)
                assert pages == [{"take": 1}, {"take": PAGE_SIZE, "before": 4001}]
                assert db.execute("SELECT match_id FROM matches").fetchall() == [(4000,)]
                assert db.execute("SELECT match_id FROM checkpoints").fetchone() == (4000,)

    asyncio.run(scenario())


def test_today_includes_midnight_and_more_than_twenty_games():
    dota = Stratz(None, "test")
    pages = []
    midnight = 1767214800

    async def query(document, id, page):
        pages.append(page)
        if "before" not in page:
            rows = [{"id": i, "start_time": midnight + i, "game_mode": "TURBO"} for i in range(24, 4, -1)]
        else:
            rows = [
                {"id": 4, "start_time": midnight + 3, "lobby_type": "EVENT"},
                {"id": 3, "start_time": midnight + 2, "lobby_type": "RANKED"},
                {"id": 2, "start_time": midnight},
                {"id": 1, "start_time": midnight - 1},
            ]
        return {"player": {"matches": rows}}

    dota.query = query
    matches = asyncio.run(dota.recent_matches(7, since=midnight))
    assert [m["id"] for m in matches] == list(range(24, 4, -1)) + [3, 2]
    assert pages == [{"take": 20}, {"take": 20, "before": 5}]


def test_stratz_throttling_is_shared_by_reports_and_monitor(monkeypatch):
    from dota_bot.errors import ApiError

    requests = []
    now = 100
    monkeypatch.setattr("dota_bot.stratz.monotonic", lambda: now)

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "120"})
        return httpx.Response(200, json={"data": {"player": {"matches": []}}})

    async def scenario():
        nonlocal now
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            dota = Stratz(client, "test")
            with pytest.raises(ApiError) as first:
                await dota.history(1, None)
            assert first.value.retry_after == 120
            now += 90
            with pytest.raises(ApiError) as second:
                await dota.current_rank(2)
            assert second.value.status == 429 and second.value.retry_after == 30
            assert len(requests) == 1
            now += 30
            assert await dota.recent_matches(2) == []
            assert len(requests) == 2

    asyncio.run(scenario())
