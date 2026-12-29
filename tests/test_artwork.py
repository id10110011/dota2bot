import asyncio
import io
from collections import Counter

import httpx
from PIL import Image

from dota_bot.artwork import MAX_DOWNLOADS, MAX_IMAGE_BYTES, load_artwork


def test_bounded_downloads_deduplicate_and_ignore_bad_images():
    photo = io.BytesIO()
    Image.new("RGB", (4, 4), "#135cb5").save(photo, "PNG")
    paths = [f"/apps/dota2/images/{index}.png" for index in range(25)]
    active = peak = 0
    calls = Counter()

    async def respond(request):
        nonlocal active, peak
        assert request.url.host == "cdn.cloudflare.steamstatic.com"
        calls[request.url.path] += 1
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        if request.url.path == paths[0]:
            return httpx.Response(404)
        if request.url.path == paths[1]:
            return httpx.Response(200, content=b"broken")
        if request.url.path == paths[2]:
            return httpx.Response(200, content=photo.getvalue() + bytes(MAX_IMAGE_BYTES))
        return httpx.Response(200, content=photo.getvalue())

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            images = await load_artwork(client, [*paths, *paths, "https://invalid.example/"])
            assert set(images) == set(paths[3:])
            assert all(image.size == (4, 4) for image in images.values())

    asyncio.run(scenario())
    assert calls == Counter(paths)
    assert 1 < peak <= MAX_DOWNLOADS


def test_cdn_rejects_unexpected_image_formats_even_with_png_extension():
    other = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(other, "BMP")

    def respond(request):
        return httpx.Response(200, content=other.getvalue(), headers={"Content-Type": "image/png"})

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            assert await load_artwork(client, ["/apps/dota2/images/hero.png"]) == {}

    asyncio.run(scenario())
