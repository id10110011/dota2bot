import asyncio
import io
from collections import Counter
from contextlib import closing

import httpx
import pytest
from PIL import Image

from dota_bot import artwork
from dota_bot.artwork import MAX_DOWNLOADS, MAX_IMAGE_BYTES, ArtworkError, load_artwork
from dota_bot.models import Catalogs
from dota_bot.schema import open_database

from .helpers import make_monitor, player

HERO = "/apps/dota2/images/dota_react/heroes/axe.png"
ITEM = "/apps/dota2/images/dota_react/items/blink.png"


def picture(fmt="PNG"):
    photo = io.BytesIO()
    Image.new("RGB", (4, 4), "#135cb5").save(photo, fmt)
    return photo.getvalue()


def test_bounded_downloads_deduplicate_and_retry_only_failed_images(monkeypatch):
    monkeypatch.setattr(artwork, "RETRY_DELAYS", (0, 0))
    photo = picture()
    paths = [f"/apps/dota2/images/{index}.png" for index in range(25)]
    active = peak = 0
    calls = Counter()

    async def respond(request):
        nonlocal active, peak
        path = request.url.path
        calls[path] += 1
        host = artwork.FALLBACK_CDN if calls[path] == 2 else artwork.CDN
        assert str(request.url) == host + path
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        if path == paths[0] and calls[path] == 1:
            raise httpx.ReadTimeout("slow")
        if path == paths[1] and calls[path] == 1:
            return httpx.Response(503)
        if path == paths[1] and calls[path] == 2:
            return httpx.Response(200, content=b"broken")
        return httpx.Response(200, content=photo)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            images = await load_artwork(client, [*paths, *paths])
            assert set(images) == set(paths)
            assert all(image.size == (4, 4) for image in images.values())

    asyncio.run(scenario())
    assert calls == Counter([*paths, paths[0], paths[1], paths[1]])
    assert 1 < peak <= MAX_DOWNLOADS


@pytest.mark.parametrize("failure", ["404", "oversize", "bmp", "broken"])
def test_failed_download_never_returns_partial_images(monkeypatch, failure):
    monkeypatch.setattr(artwork, "RETRY_DELAYS", (0, 0))
    calls = Counter()

    def respond(request):
        calls[request.url.path] += 1
        if request.url.path == HERO:
            return httpx.Response(200, content=picture())
        if failure == "404":
            return httpx.Response(404)
        if failure == "oversize":
            return httpx.Response(200, content=picture() + bytes(MAX_IMAGE_BYTES))
        data = picture("BMP") if failure == "bmp" else b"broken"
        return httpx.Response(200, content=data, headers={"Content-Type": "image/png"})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with pytest.raises(ArtworkError):
                await load_artwork(client, ["https://invalid.example/"])
            with pytest.raises(ArtworkError, match="blink.png"):
                await load_artwork(client, [HERO, ITEM])

    asyncio.run(scenario())
    assert calls == {HERO: 1, ITEM: 3}


def test_batch_timeout_cancels_pending_downloads_without_partial_result(monkeypatch):
    monkeypatch.setattr(artwork, "BATCH_TIMEOUT", 0.05)
    cancelled = asyncio.Event()

    async def respond(request):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with pytest.raises(ArtworkError, match="сек"):
                await load_artwork(client, [HERO])
            assert cancelled.is_set()

    asyncio.run(scenario())


def test_notification_waits_for_last_image_and_recovers_next_cycle(tmp_path, monkeypatch):
    monkeypatch.setattr(artwork, "RETRY_DELAYS", (0, 0))
    available = asyncio.Event()
    started = asyncio.Event()
    release = asyncio.Event()

    async def respond(request):
        if request.url.path == ITEM:
            if not available.is_set():
                return httpx.Response(503)
            started.set()
            await release.wait()
        return httpx.Response(200, content=picture())

    class Dota:
        async def history(self, account, cursor):
            return [123]

        async def match(self, mid):
            return {"players": [player(1, 0, None)], "radiant_win": True}

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with closing(open_database(tmp_path / "bot.sqlite3")) as db:
                dota = Dota()
                dota.client = client
                monitor = make_monitor(db, dota, None, {1: "Данек"})
                monitor.catalogs = Catalogs({"1": {"img": HERO}}, {"1": "blink"}, {"blink": {"img": ITEM}})
                await monitor.cycle()
                assert monitor.store.pending(True) == [123]
                assert not monitor.delivery.ready.is_set()
                available.set()
                task = asyncio.create_task(monitor.cycle())
                await asyncio.wait_for(started.wait(), timeout=2)
                assert not db.execute("SELECT * FROM outbox").fetchall()
                release.set()
                await task
                assert monitor.delivery.ready.is_set()
                (photo,) = db.execute("SELECT photo FROM outbox").fetchone()
                with Image.open(io.BytesIO(photo)) as card:
                    assert card.getpixel((550, 159)) == (19, 92, 181)
                    assert card.getpixel((510, 294)) == (19, 92, 181)

    asyncio.run(scenario())


@pytest.mark.parametrize(("command", "args"), [("/info", "1"), ("/match", "123")])
def test_manual_request_reports_missing_artwork_without_sending_photo(tmp_path, monkeypatch, command, args):
    from unittest.mock import AsyncMock

    from dota_bot.reports import Reports
    from dota_bot.telegram import Reply

    monkeypatch.setattr(artwork, "RETRY_DELAYS", (0, 0))

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(503))
        ) as client:
            with closing(open_database(tmp_path / "bot.sqlite3")) as db:
                dota = AsyncMock(client=client)
                row = {**player(1, 0, None), "hero": {"name": "npc_dota_hero_axe"}}
                match = {"id": 123, "players": [row], "radiant_win": True}
                dota.recent_matches.return_value = [match]
                dota.match.return_value = match
                monitor = make_monitor(db, dota, None, {1: "Данек"})
                monitor.catalogs = Catalogs({"1": {"img": HERO}}, {}, {})
                reply = AsyncMock(spec=Reply)
                await Reports(monitor, None).handle(command, args, reply)
                reply.photo.assert_not_called()
                reply.text.assert_awaited_once()
                assert "изображения Valve" in reply.text.await_args.args[0]

    asyncio.run(scenario())
