"""Render match cards from OpenDota's hero and inventory assets."""

import asyncio
import io
import os
from dataclasses import dataclass
from functools import lru_cache

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

CDN = "https://cdn.cloudflare.steamstatic.com"


@dataclass(frozen=True)
class PlayerCard:
    name: str
    hero: str
    portrait: str | None
    stats: str
    kda: str
    slots: tuple[str | None, ...]
    nickname: str | None = None
    party_note: str = ""


@lru_cache(maxsize=32)
def font(size, bold=False):
    for family in (
        "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
        os.path.join(os.environ.get("WINDIR", "C:/Windows"), "Fonts",
                     "arialbd.ttf" if bold else "arial.ttf"),
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf" if bold
        else "/System/Library/Fonts/Supplemental/Arial.ttf",
    ):
        try:
            return ImageFont.truetype(family, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def fit(draw, text, size, width, bold=False):
    face = font(size, bold)
    if draw.textlength(text, font=face) <= width:
        return text, face
    while text and draw.textlength(text + "…", font=face) > width:
        text = text[:-1]
    return text + "…", face


async def artwork(client, path):
    if not isinstance(path, str) or not path.startswith("/apps/dota2/images/"):
        return None
    try:
        response = await client.get(CDN + path, timeout=8)
        response.raise_for_status()
        with Image.open(io.BytesIO(response.content)) as source:
            return source.convert("RGB")
    except (httpx.HTTPError, OSError, ValueError, Image.DecompressionBombError):
        return None


async def render_card(client, won, subtitle, players):
    paths = dict.fromkeys(path for p in players for path in (p.portrait, *p.slots) if path)
    results = await asyncio.gather(*(artwork(client, path) for path in paths))
    assets = dict(zip(paths, results, strict=True))
    width, header, row = 860, 144, 278
    height = header + row * len(players) + 18
    accent = "#68e7bd" if won else "#ff818e"
    image = Image.new("RGB", (width, height), "#101426")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width, 8), fill=accent)
    draw.text((34, 27), "ПОБЕДА" if won else "ПОРАЖЕНИЕ", font=font(48, True), fill=accent)
    title, face = fit(draw, subtitle, 22, 780)
    draw.text((36, 91), title, font=face, fill="#acbad5")

    def tile(x, y, w, h, path, label=""):
        source = assets.get(path)
        if source is not None:
            image.paste(ImageOps.fit(source, (w, h), Image.Resampling.LANCZOS), (x, y))
        else:
            draw.rectangle((x, y, x + w - 1, y + h - 1), fill="#26314c")
            if label:
                draw.text((x + w // 2, y + h // 2), label, anchor="mm",
                          font=font(18), fill="#9baac8")

    for index, player in enumerate(players):
        top = header + index * row
        draw.rounded_rectangle((22, top, 838, top + row - 12), radius=20, fill="#1a223a")
        name_limit = 250 if player.nickname else 428
        name, face = fit(draw, player.name, 32, name_limit)
        draw.text((42, top + 25), name, font=face, fill="#f3f5ff")
        if player.nickname:
            name_width = draw.textlength(name, font=face)
            nick, nick_face = fit(draw, player.nickname, 29, 428 - name_width - 15, True)
            draw.text((57 + name_width, top + 27), nick, font=nick_face, fill=accent)
        hero, face = fit(draw, player.hero, 25, 428)
        draw.text((42, top + 72), hero, font=face, fill="#a9b9de")
        draw.text((42, top + 135), player.stats, font=font(32, True), fill=accent)
        draw.text((42, top + 187), player.kda, font=font(23), fill="#f3f5ff")
        if player.party_note:
            draw.text((42, top + 223), player.party_note, font=font(18), fill="#a9b9de")
        tile(488, top + 15, 332, 122, player.portrait, "Нет портрета")
        for slot, path in enumerate(player.slots):
            if slot < 6:
                x, y = 488 + (slot % 3) * 70, top + 145 + (slot // 3) * 53
            elif slot < 9:
                x, y = 698 + ((slot - 6) % 2) * 41, top + 145 + ((slot - 6) // 2) * 30
            else:
                x, y = 780, top + 164
            large = slot < 6
            tile(x, y, 65 if large else 38, 48 if large else 27, path, "?" if path else "")

    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    return output.getvalue()
