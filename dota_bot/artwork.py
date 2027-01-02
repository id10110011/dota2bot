"""Fetch and decode the complete set of Valve images before rendering."""

import asyncio
import io
import logging

import httpx
from PIL import Image

from .errors import ApiError

LOG = logging.getLogger(__name__)
CDN = "https://cdn.cloudflare.steamstatic.com"
FALLBACK_CDN = "https://cdn.akamai.steamstatic.com"
RETRY_DELAYS = (1, 3)
MAX_DOWNLOADS = 8
MAX_IMAGE_BYTES = 2 * 1024 * 1024
BATCH_TIMEOUT = 120


class ArtworkError(ApiError):
    """Some required images are unavailable. Do not send a partial card."""


def _decode(data):
    # Select decoders by content. Never rely on the CDN file extension or MIME header.
    with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as source:
        if source.width * source.height > 2_000_000:
            raise ValueError("изображение слишком большое")
        return source.convert("RGB")


async def _download(client: httpx.AsyncClient, url: str) -> Image.Image:
    async with client.stream("GET", url, timeout=15) as response:
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                raise ValueError("превышен лимит размера файла")
            data.extend(chunk)
    return await asyncio.to_thread(_decode, data)


async def load_artwork(client: httpx.AsyncClient, paths) -> dict[str, Image.Image]:
    required = dict.fromkeys(paths)
    if any(not isinstance(p, str) or not p.startswith("/apps/dota2/images/") for p in required):
        raise ArtworkError("Некорректный путь к изображению Valve")
    images = {}
    limit = asyncio.Semaphore(MAX_DOWNLOADS)

    async def load(path):
        for attempt, delay in enumerate((0, *RETRY_DELAYS)):
            if delay:
                await asyncio.sleep(delay)
            host = FALLBACK_CDN if attempt == 1 else CDN
            try:
                async with limit:
                    images[path] = await _download(client, host + path)
                return
            except (httpx.HTTPError, OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
                LOG.warning(
                    "Valve %s, попытка %d/%d: %s: %s",
                    path,
                    attempt + 1,
                    len(RETRY_DELAYS) + 1,
                    type(exc).__name__,
                    exc,
                )

    try:
        async with asyncio.timeout(BATCH_TIMEOUT), asyncio.TaskGroup() as tasks:
            for path in required:
                tasks.create_task(load(path))
    except TimeoutError as exc:
        raise ArtworkError(
            f"Valve: за {BATCH_TIMEOUT} сек. загружено {len(images)} из {len(required)} изображений",
            transient=True,
        ) from exc
    if missing := required.keys() - images.keys():
        raise ArtworkError(
            f"Valve: не загружено {len(missing)} из {len(required)} изображений: "
            + ", ".join(sorted(missing)[:5]),
            transient=True,
        )
    return images
