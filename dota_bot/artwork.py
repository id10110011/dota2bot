"""Bound the network and decoding work for optional Valve images."""

import asyncio
import io

import httpx
from PIL import Image

CDN = "https://cdn.cloudflare.steamstatic.com"
MAX_DOWNLOADS = 8
MAX_IMAGE_BYTES = 2 * 1024 * 1024


def _decode(data):
    # Select decoders by content. Never rely on the CDN file extension or MIME header.
    with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as source:
        if source.width * source.height > 2_000_000:
            return None
        return source.convert("RGB")


async def load_artwork(client: httpx.AsyncClient, paths) -> dict[str, Image.Image]:
    images = {}
    limit = asyncio.Semaphore(MAX_DOWNLOADS)

    async def load(path):
        if not isinstance(path, str) or not path.startswith("/apps/dota2/images/"):
            return
        async with limit:
            try:
                async with client.stream("GET", CDN + path, timeout=8) as response:
                    response.raise_for_status()
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                            return
                        data.extend(chunk)
                image = await asyncio.to_thread(_decode, data)
                if image is not None:
                    images[path] = image
            except (httpx.HTTPError, OSError, ValueError, Image.DecompressionBombError):
                return

    # An unavailable CDN must not stall a whole match for one timeout per batch.
    try:
        async with asyncio.timeout(12), asyncio.TaskGroup() as tasks:
            for path in dict.fromkeys(paths):
                tasks.create_task(load(path))
    except TimeoutError:
        pass
    return images
