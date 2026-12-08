"""Render match cards from hero and inventory assets."""

import asyncio
import io
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

CDN = "https://cdn.cloudflare.steamstatic.com"
GPM_GOLD = "#f6ca63"
RANK_ART = Path(__file__).resolve().parent / "assets" / "ranks"
RANKS = {
    1: ("Рекрут", "#a9b393"),
    2: ("Страж", "#b3c998"),
    3: ("Рыцарь", "#daae78"),
    4: ("Герой", "#80d9ac"),
    5: ("Легенда", "#8ad7ed"),
    6: ("Властелин", "#c5a5ff"),
    7: ("Божество", "#f0e2b9"),
    8: ("Титан", "#ffd572"),
}


@dataclass(frozen=True)
class PlayerCard:
    name: str
    hero: str
    portrait: str | None
    stats: str
    kda: str
    slots: tuple[str | None, ...]
    radiant: bool
    display_name: str | None = None
    party_number: int | None = None
    tracked: bool = False
    season_rank: int | None = None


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


def rank_badge(rank):
    if type(rank) is int:
        tier, stars = divmod(rank, 10)
        if tier in RANKS and (tier == 8 or 1 <= stars <= 5):
            name, color = RANKS[tier]
            return (name if tier == 8 else f"{name} {stars}"), color, "✦" if tier == 8 else str(stars)
    return "Звание неизвестно", "#8996b6", "?"


@lru_cache(maxsize=50)
def rank_medal(rank):
    tier, stars = divmod(rank, 10) if type(rank) is int else (0, 0)
    if tier not in RANKS or (tier != 8 and not 1 <= stars <= 5):
        tier, stars = 0, 0
    try:
        with Image.open(RANK_ART / f"rank_icon_{tier}.png") as source:
            medal = source.convert("RGBA")
        if 1 <= tier <= 7:
            with Image.open(RANK_ART / f"rank_star_{stars}.png") as source:
                medal.alpha_composite(source.convert("RGBA"))
    except OSError:
        return None
    box = medal.getbbox()
    if box is None:
        return None
    medal = medal.crop(box)
    medal.thumbnail((112, 106), Image.Resampling.LANCZOS)
    return medal


def draw_rank_badge(draw, x, y, rank):
    label, color, symbol = rank_badge(rank)
    outline = (
        (x, y + 6), (x + 17, y), (x + 34, y + 6), (x + 34, y + 24),
        (x + 17, y + 36), (x, y + 24),
    )
    draw.polygon(outline, fill="#131b30", outline=color, width=2)
    draw.text((x + 17, y + 17), symbol, anchor="mm", font=font(17, True), fill=color)
    draw.text((x + 45, y + 6), label, font=font(19, True), fill=color)


async def render_card(client, radiant_win, subtitle, players):
    paths = dict.fromkeys(path for p in players for path in (p.portrait, *p.slots) if path)
    results = await asyncio.gather(*(artwork(client, path) for path in paths))
    assets = dict(zip(paths, results, strict=True))
    teams = ([p for p in players if p.radiant], [p for p in players if not p.radiant])
    panel, header, row = 860, 132, 278
    width, height = panel * 2, header + row * max(map(len, teams)) + 18
    colors = ("#68e7bd", "#ff818e")
    image = Image.new("RGB", (width, height), "#101426")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width, 8), fill=colors[0 if radiant_win else 1])
    title, face = fit(draw, subtitle, 23, width - 72)
    draw.text((36, 27), title, font=face, fill="#acbad5")

    def tile(x, y, w, h, path, label=""):
        source = assets.get(path)
        if source is not None:
            image.paste(ImageOps.fit(source, (w, h), Image.Resampling.LANCZOS), (x, y))
        else:
            draw.rectangle((x, y, x + w - 1, y + h - 1), fill="#26314c")
            if label:
                draw.text((x + w // 2, y + h // 2), label, anchor="mm",
                          font=font(18), fill="#9baac8")

    party_colors = ("#ffce80", "#c5a5ff", "#7ee1ff", "#ffaacc", "#d0e786")
    for team_index, team in enumerate(teams):
        x0 = team_index * panel
        accent = colors[team_index]
        won = (team_index == 0) == radiant_win
        side = ("сил Света", "сил Тьмы")[team_index]
        title = f"{'Победа' if won else 'Поражение'} {side}"
        draw.text((x0 + 34, 76), title, font=font(30, True), fill=accent)
        draw.line((x0 + 34, 116, x0 + panel - 28, 116), fill=accent, width=2)
        for index, player in enumerate(team):
            top = header + index * row
            draw.rounded_rectangle(
                (x0 + 22, top, x0 + 838, top + row - 12), radius=20, fill="#1a223a",
                outline=accent if player.tracked else None, width=2,
            )
            name_limit = 220 if player.display_name else 428
            name, face = fit(draw, player.name, 32, name_limit, player.tracked and not player.display_name)
            draw.text((x0 + 42, top + 25), name, font=face, fill="#f3f5ff")
            if player.display_name:
                name_width = draw.textlength(name, font=face)
                display, display_face = fit(draw, player.display_name, 29, 428 - name_width - 15, True)
                draw.text((x0 + 57 + name_width, top + 27), display, font=display_face, fill=accent)
            hero, face = fit(draw, player.hero, 25, 428)
            draw.text((x0 + 42, top + 72), hero, font=face, fill="#a9b9de")
            draw.text((x0 + 42, top + 135), player.stats, font=font(32, True), fill=GPM_GOLD)
            draw.text((x0 + 42, top + 187), player.kda, font=font(23), fill="#f3f5ff")
            medal = rank_medal(player.season_rank)
            if medal is not None:
                image.paste(medal, (x0 + 354 - medal.width // 2, top + 160 - medal.height // 2), medal)
                rank_label, rank_color, _ = rank_badge(player.season_rank)
                draw.text((x0 + 42, top + 224), rank_label, font=font(19, True), fill=rank_color)
            else:
                draw_rank_badge(draw, x0 + 42, top + 218, player.season_rank)
            if player.party_number is not None:
                party_color = party_colors[(player.party_number - 1) % len(party_colors)]
                draw.ellipse((x0 + 413, top + 208, x0 + 455, top + 250), fill="#101426",
                             outline=party_color, width=2)
                draw.text((x0 + 434, top + 229), str(player.party_number), anchor="mm",
                          font=font(22, True), fill=party_color)
            tile(x0 + 488, top + 15, 332, 122, player.portrait, "Нет портрета")
            for slot, path in enumerate(player.slots):
                if slot < 6:
                    x, y = 488 + (slot % 3) * 70, top + 145 + (slot // 3) * 53
                elif slot < 9:
                    x, y = 698 + ((slot - 6) % 2) * 41, top + 145 + ((slot - 6) // 2) * 30
                else:
                    x, y = 780, top + 164
                large = slot < 6
                tile(x0 + x, y, 65 if large else 38, 48 if large else 27, path, "?" if path else "")

    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    return output.getvalue()
