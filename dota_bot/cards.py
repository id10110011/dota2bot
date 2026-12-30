"""Render match cards from hero and inventory assets."""

import asyncio
import io
import math
import os
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

from .artwork import load_artwork

GPM_GOLD = "#f6ca63"
GPM_LABEL = "#cfad6f"
ROLE_BLUE = "#97c9e6"
STATS_WHITE = "#f3f5ff"
STATS_MUTED = "#a9b9de"
ASSETS = Path(__file__).resolve().parents[1] / "assets"
RANK_ART = ASSETS / "ranks"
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


@lru_cache(maxsize=32)
def font(size, bold=False):
    for family in (
        "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
        os.path.join(os.environ.get("WINDIR", "C:/Windows"), "Fonts", "arialbd.ttf" if bold else "arial.ttf"),
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf"
        if bold
        else "/System/Library/Fonts/Supplemental/Arial.ttf",
    ):
        try:
            return ImageFont.truetype(family, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


@lru_cache(maxsize=24)
def display_font(size):
    return ImageFont.truetype(ASSETS / "fonts" / "RussoOne-Regular.ttf", size)


def fit(draw, text, size, width, bold=False):
    face = font(size, bold)
    if draw.textlength(text, font=face) <= width:
        return text, face
    while text and draw.textlength(text + "…", font=face) > width:
        text = text[:-1]
    return text + "…", face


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
    medal.thumbnail((126, 118), Image.Resampling.LANCZOS)
    return medal


def draw_rank_badge(draw, x, y, rank):
    _, color, symbol = rank_badge(rank)
    outline = (
        (x, y + 6),
        (x + 17, y),
        (x + 34, y + 6),
        (x + 34, y + 24),
        (x + 17, y + 36),
        (x, y + 24),
    )
    draw.polygon(outline, fill="#131b30", outline=color, width=2)
    draw.text((x + 17, y + 17), symbol, anchor="mm", font=font(17, True), fill=color)


def draw_networth(draw, x, y, networth):
    for offset in (4, 0, -4):
        draw.ellipse((x, y + offset - 3, x + 20, y + offset + 3), fill=GPM_GOLD, outline="#a87431", width=1)
    amount = f"{networth:,}".replace(",", " ") if type(networth) is int else "—"
    draw.text((x + 29, y), amount, anchor="lm", font=display_font(27), fill=GPM_GOLD)


AWARDS = {
    "MVP": ("MVP", "#dfb1ff"),
    "TOP_CORE": ("Лучшая основа", "#ffad90"),
    "TOP_SUPPORT": ("Лучшая поддержка", "#80e6ff"),
}


AWARD_ICON_SIZE = 60


@lru_cache(maxsize=3)
def _award_badge(award):
    label, color = AWARDS[award]
    face = font(32, True)
    icon_size = AWARD_ICON_SIZE * 2
    height = icon_size + 12
    center = height // 2
    width = height + 32 + round(face.getlength(label))
    badge = Image.new("RGBA", (width, height))
    draw = ImageDraw.Draw(badge)
    draw.rounded_rectangle(
        (center, height - 68, width - 1, height - 1), radius=16, fill="#101426", outline=color, width=2
    )
    draw.ellipse((0, 0, height - 1, height - 1), fill="#101426", outline=color, width=2)
    with Image.open(ASSETS / "awards" / f"{award.lower()}.png") as source:
        icon = source.convert("RGBA")
    # Fit the visible artwork by radius so even diagonal tips clear the ring.
    alpha = icon.getchannel("A")
    radius = max(
        math.hypot(x + 0.5 - icon.width / 2, y + 0.5 - icon.height / 2)
        for y in range(icon.height)
        for x in range(icon.width)
        if alpha.getpixel((x, y))
    )
    scale = (center - 9) / radius
    icon = icon.resize((round(icon.width * scale), round(icon.height * scale)), Image.Resampling.LANCZOS)
    layer = Image.new("RGBA", (height, height))
    layer.paste(icon, (center - icon.width // 2, center - icon.height // 2))
    mask = Image.new("L", layer.size)
    ImageDraw.Draw(mask).ellipse((8, 8, height - 9, height - 9), fill=255)
    layer.putalpha(ImageChops.multiply(layer.getchannel("A"), mask))
    badge.alpha_composite(layer)
    draw.text((height + 10, height - 35), label, font=face, anchor="lm", fill=color)
    return badge.resize((width // 2, height // 2), Image.Resampling.LANCZOS)


def _draw_stats(draw, x, top, player):
    draw_networth(draw, x, top + 144, player.networth)
    gpm = str(player.gpm) if player.gpm is not None else "—"
    face = display_font(28)
    draw.text((x + 176, top + 144), gpm, anchor="lm", font=face, fill=GPM_GOLD)
    draw.text(
        (x + 185 + face.getlength(gpm), top + 144), "GPM", anchor="lm", font=font(17, True), fill=GPM_LABEL
    )
    draw.line((x, top + 173, x + 416, top + 173), fill="#8597bc")

    def stat(offset, width, title, value, color):
        draw.text((x + offset, top + 195), title, anchor="lm", font=font(17, True), fill=STATS_MUTED)
        size = 27
        while size > 12 and display_font(size).getlength(value) > width:
            size -= 1
        draw.text((x + offset, top + 226), value, anchor="lm", font=display_font(size), fill=color)

    stat(0, 164, "K/D/A", player.kda, STATS_WHITE)
    damage = player.hero_damage
    amount = f"{damage:,}".replace(",", " ") if type(damage) is int else "—"
    stat(178, 127, "Урон", amount, "#ff9985")
    healing = player.hero_healing
    if type(healing) is int and healing > 0:
        stat(318, 106, "Лечение", f"+{healing:,}".replace(",", " "), "#68e7bd")


def _draw_inventory(image, draw, assets, slots, x, y):
    # Match the order of ITEM_SLOTS without moving items across empty slots.
    main, backpack, neutral = slots[:6], slots[6:9], slots[9] if len(slots) > 9 else None
    for i, path in enumerate(main):
        _tile(image, draw, assets, x + i % 3 * 70, y + i // 3 * 53, 65, 48, path)

    center = (x + 241, y + 50)
    source = assets.get(neutral)
    circle = Image.new("RGB", (192, 192), "#26314c")
    if source is not None:
        circle = ImageOps.fit(source, circle.size, Image.Resampling.LANCZOS)
    outline = "#dbbb78" if neutral else "#495979"
    ImageDraw.Draw(circle).ellipse((0, 0, 191, 191), outline=outline, width=6)
    mask = Image.new("L", circle.size)
    ImageDraw.Draw(mask).ellipse((0, 0, 191, 191), fill=255)
    circle.putalpha(mask)
    icon = circle.resize((60, 60), Image.Resampling.LANCZOS)
    image.paste(icon, (center[0] - 30, center[1] - 30), icon)
    if neutral and source is None:
        draw.text(center, "?", anchor="mm", font=font(19, True), fill=STATS_MUTED)

    for i, path in enumerate(backpack):
        _tile(image, draw, assets, x + 280, y + i * 35, 52, 31, path)


def _tile(image, draw, assets, x, y, w, h, path, label=None):
    source = assets.get(path)
    if source is not None:
        image.paste(ImageOps.fit(source, (w, h), Image.Resampling.LANCZOS), (x, y))
    else:
        draw.rectangle((x, y, x + w - 1, y + h - 1), fill="#222e49")
        if label or path:
            draw.text((x + w // 2, y + h // 2), label or "?", anchor="mm", font=font(18), fill=STATS_MUTED)


ROLE_ORDER = ("Керри", "Мидер", "Офлейнер", "Саппорт", "Хард-саппорт")


def team_rows(team):
    """Reserve known positions first, then fill gaps in player-slot order."""
    rows = [None] * len(ROLE_ORDER)
    remaining = []
    for player in team:
        if player.role in ROLE_ORDER:
            index = ROLE_ORDER.index(player.role)
            if rows[index] is None:
                rows[index] = player
                continue
        remaining.append(player)
    extras = iter(remaining)
    rows = [player or next(extras, None) for player in rows]
    rows.extend(extras)
    while rows and rows[-1] is None:
        rows.pop()
    return rows


async def render_card(client, radiant_win, match_header, players):
    paths = (path for p in players for path in (p.portrait, *p.slots) if path)
    assets = await load_artwork(client, paths)
    return await asyncio.to_thread(_draw_match, radiant_win, match_header, players, assets)


def _draw_match(radiant_win, match_header, players, assets):
    teams = [team_rows(p for p in players if p.radiant == side) for side in (True, False)]
    panel, header, row = 860, 132, 278
    width, height = panel * 2, header + row * max(map(len, teams)) + 18
    colors = ("#68e7bd", "#ff818e")
    image = Image.new("RGB", (width, height), "#101426")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, width, 8), fill=colors[0 if radiant_win else 1])
    draw.text((36, 39), match_header.start, anchor="lm", font=font(21), fill=STATS_MUTED)
    mode_color = {
        "Рейтинг": GPM_GOLD,
        "Турбо": "#85e0f6",
        "Ивент": "#d2afff",
        "Без рейтинга": "#b9c9ed",
    }.get(match_header.mode, STATS_MUTED)
    labels = [(match_header.mode, display_font(30), mode_color)]
    if match_header.duration:
        labels.extend(
            [
                ("  ·  ", font(23), STATS_MUTED),
                (match_header.duration, display_font(29), STATS_WHITE),
            ]
        )
    widths = [draw.textlength(label, font=face) for label, face, _ in labels]
    x = (width - sum(widths)) / 2
    for (label, face, color), label_width in zip(labels, widths, strict=True):
        draw.text((x, 39), label, anchor="lm", font=face, fill=color)
        x += label_width

    if match_header.score is not None:
        radiant, dire = match_header.score
        score_face = display_font(40)
        draw.text((panel - 18, 87), str(radiant), anchor="rm", font=score_face, fill=colors[0])
        draw.text((panel, 87), ":", anchor="mm", font=display_font(30), fill=STATS_MUTED)
        draw.text((panel + 18, 87), str(dire), anchor="lm", font=score_face, fill=colors[1])

    party_colors = ("#ffce80", "#c5a5ff", "#7ee1ff", "#ffaacc", "#d0e786")
    for team_index, team in enumerate(teams):
        x0 = team_index * panel
        accent = colors[team_index]
        if (team_index == 0) == radiant_win:
            title = ("Победа сил Света", "Победа сил Тьмы")[team_index]
            draw.text((x0 + panel // 2, 91), title, anchor="mm", font=display_font(39), fill=accent)
        draw.line((x0 + 34, 116, x0 + panel - 28, 116), fill=accent, width=2)
        for index, player in enumerate(team):
            if player is None:
                continue
            top = header + index * row
            draw.rounded_rectangle(
                (x0 + 22, top, x0 + 838, top + row - 12),
                radius=20,
                fill="#1a223a",
                outline=accent if player.tracked else None,
                width=2,
            )
            name_limit = 160 if player.display_name else 290
            name, face = fit(draw, player.name, 35, name_limit, bold=True)
            draw.text((x0 + 42, top + 34), name, anchor="lm", font=face, fill=accent)
            if player.display_name:
                name_width = draw.textlength(name, font=face)
                display, display_face = fit(draw, player.display_name, 25, 280 - name_width)
                draw.text(
                    (x0 + 52 + name_width, top + 34),
                    display,
                    anchor="lm",
                    font=display_face,
                    fill=STATS_WHITE,
                )

            hero, face = fit(draw, player.hero, 25, 290)
            hero_y = top + (73 if player.role else 88)
            draw.text((x0 + 42, hero_y), hero, anchor="lm", font=face, fill=STATS_MUTED)
            if player.role:
                role, role_face = fit(draw, player.role, 21, 290, bold=True)
                draw.text((x0 + 42, top + 105), role, anchor="lm", font=role_face, fill=ROLE_BLUE)
            _draw_stats(draw, x0 + 42, top, player)

            medal_center = x0 + 403
            medal = rank_medal(player.season_rank)
            if medal is not None:
                image.paste(medal, (medal_center - medal.width // 2, top + 74 - medal.height // 2), medal)
            else:
                draw_rank_badge(draw, medal_center - 17, top + 56, player.season_rank)

            _tile(image, draw, assets, x0 + 488, top + 15, 332, 122, player.portrait, "Нет портрета")
            _draw_inventory(image, draw, assets, player.slots, x0 + 488, top + 145)
            if player.award in AWARDS:
                badge = _award_badge(player.award)
                image.paste(badge, (x0 + 495, top + 130 - badge.height), badge)
            if player.party_number is not None:
                party_color = party_colors[(player.party_number - 1) % len(party_colors)]
                badge_right = x0 + 813
                marker_bottom = top + 60
                draw.ellipse(
                    (badge_right - 42, marker_bottom - 42, badge_right, marker_bottom),
                    fill="#101426",
                    outline=party_color,
                    width=2,
                )
                draw.text(
                    (badge_right - 21, marker_bottom - 21),
                    str(player.party_number),
                    anchor="mm",
                    font=font(22, True),
                    fill=party_color,
                )

    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    return output.getvalue()


async def render_history(client, name, rows):
    portraits = await load_artwork(client, (row.portrait for row in rows if row.portrait))
    return await asyncio.to_thread(_draw_history, name, rows, portraits)


def _draw_history(name, rows, portraits):
    width, header, row_height = 1024, 134, 68
    image = Image.new("RGB", (width, header + row_height * len(rows) + 10), "#101523")
    draw = ImageDraw.Draw(image)
    title, face = fit(draw, name, 34, width - 48, True)
    draw.text((24, 23), title, font=face, fill=STATS_WHITE)
    wins = sum(row.won is True for row in rows)
    losses = sum(row.won is False for row in rows)
    accent = "#ff768a" if wins < losses else "#78dbc3"
    draw.rectangle((0, 0, width, 5), fill=accent)
    summary = f"Последние матчи: {len(rows)}   ·   Победы: {wins}   ·   Поражения: {losses}"
    draw.text((24, 70), summary, font=font(19), fill=STATS_MUTED)

    mode_x = 716
    columns = (
        (39, "№", "mm"),
        (62, "Герой и роль" if any(row.role for row in rows) else "Герой", "lm"),
        (343, "Итог", "lm"),
        (454, "K/D/A", "lm"),
        (562, "IMP", "lm"),
        (mode_x, "Режим", "mm"),
        (995, "Длительность / дата", "rm"),
    )
    for x, label, anchor in columns:
        draw.text((x, 115), label, anchor=anchor, font=font(15, True), fill=STATS_MUTED)
    for index, row in enumerate(rows):
        top = header + index * row_height
        middle = top + row_height // 2
        draw.rounded_rectangle(
            (14, top, width - 14, top + row_height - 4),
            radius=9,
            fill="#1b2336" if index % 2 == 0 else "#171e2e",
        )
        draw.text((39, middle), str(index + 1), anchor="mm", font=font(17, True), fill=STATS_MUTED)
        draw.rounded_rectangle((62, top + 8, 149, top + 55), radius=5, fill="#29344d")
        portrait = portraits.get(row.portrait)
        if portrait is not None:
            image.paste(ImageOps.fit(portrait, (88, 48), Image.Resampling.LANCZOS), (62, top + 8))
        hero, face = fit(draw, row.hero, 18, 158, True)
        hero_y = middle - 13 if row.role else middle
        draw.text((163, hero_y), hero, anchor="lm", fill=STATS_WHITE, font=face)
        if row.role:
            role, face = fit(draw, row.role, 16, 158)
            draw.text((163, middle + 12), role, anchor="lm", fill=STATS_MUTED, font=face)
        result, background, color = (
            ("Победа", "#193a34", "#83ebc7")
            if row.won is True
            else ("Поражение", "#462630", "#ff9aa9")
            if row.won is False
            else ("—", "#29344d", STATS_MUTED)
        )
        draw.rounded_rectangle((327, middle - 17, 430, middle + 16), radius=8, fill=background)
        draw.text((378, middle), result, anchor="mm", fill=color, font=font(14, True))
        kda_size = 14 if len(row.kda) > 13 else 17
        draw.text((485, middle), row.kda, anchor="mm", fill=STATS_WHITE, font=font(kda_size, True))
        impact = row.impact
        if type(impact) is int:
            color = "#c69bff" if impact > 0 else "#ff9aa9" if impact < 0 else STATS_MUTED
            draw.text(
                (577, middle - 9),
                f"{impact:+d}" if impact else "0",
                anchor="mm",
                fill=color,
                font=font(16, True),
            )
            draw.rectangle((538, middle + 10, 616, middle + 14), fill="#30394c")
            end = 577 + round(max(-50, min(50, impact)) * 39 / 50)
            draw.rectangle((min(577, end), middle + 10, max(577, end), middle + 14), fill=color)
        else:
            draw.text((577, middle), "—", anchor="mm", fill=STATS_MUTED, font=font(16))
        mode, face = fit(draw, row.mode, 16, 118)
        draw.text((mode_x, middle), mode, anchor="mm", fill=ROLE_BLUE, font=face)
        draw.text((995, middle - 12), row.duration, anchor="rm", fill=STATS_WHITE, font=font(17, True))
        start, face = fit(draw, row.start, 14, 155)
        draw.text((995, middle + 12), start, anchor="rm", fill=STATS_MUTED, font=face)

    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    return output.getvalue()


def render_report(rows, *, day=None, offset=0):
    ranks = day is None
    width, header, step = 960, 122, 82
    image = Image.new("RGB", (width, header + step * len(rows) + 14), "#101523")
    draw = ImageDraw.Draw(image)
    accent = "#ffd572" if ranks else "#78dbc3"
    draw.rectangle((0, 0, width, 5), fill=accent)
    title = "Звания игроков" if ranks else f"Сегодня  ·  {day:%d.%m.%Y}  ·  МСК"
    draw.text((28, 24), title, font=display_font(32), fill=STATS_WHITE)
    labels = [(35, "№"), (86, "Игрок")]
    if ranks:
        labels.append((572, "Звание"))
    else:
        labels.extend([(433, "Игры"), (550, "Победы"), (680, "Поражения"), (844, "Винрейт")])
    for x, label in labels:
        draw.text((x, 95), label, anchor="lm", font=font(16, True), fill=STATS_MUTED)
    for i, (name, value) in enumerate(rows):
        top = header + step * i
        y = top + 38
        draw.rounded_rectangle(
            (14, top, width - 14, top + 76), radius=10, fill="#1b2336" if i % 2 == 0 else "#171e2e"
        )
        draw.text((36, y), str(offset + i + 1), font=font(19), fill=accent, anchor="lm")
        label, face = fit(draw, name, 22, 370 if ranks else 320, True)
        draw.text((86, y), label, font=face, fill=STATS_WHITE, anchor="lm")
        if ranks:
            medal = rank_medal(value)
            if medal is not None:
                icon = ImageOps.contain(medal, (82, 72), Image.Resampling.LANCZOS)
                image.paste(icon, (516 - icon.width // 2, y - icon.height // 2), icon)
            label, color, _ = rank_badge(value)
            draw.text((572, y), label, font=font(22, True), fill=color, anchor="lm")
        elif value is None:
            draw.text((433, y), "Данные недоступны", font=font(18), fill=STATS_MUTED, anchor="lm")
        else:
            games, wins, losses = value
            rate = f"{wins / games:.0%}" if games and wins + losses == games else "—"
            for x, stat, color in [
                (456, games, STATS_WHITE),
                (584, wins, "#83ebc7"),
                (733, losses, "#ff9aa9"),
                (882, rate, STATS_WHITE),
            ]:
                draw.text((x, y), str(stat), font=font(22, True), fill=color, anchor="mm")
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()
