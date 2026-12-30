"""Render match cards from hero and inventory assets."""

import asyncio
import io
import os
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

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


@lru_cache(maxsize=4)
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
    "MVP": ("MVP", "#ffd465"),
    "TOP_CORE": ("Лучшая основа", "#ffab82"),
    "TOP_SUPPORT": ("Лучшая поддержка", "#80e6ff"),
}


@lru_cache(maxsize=3)
def _award_badge(award):
    """Render the icon at double resolution for smooth edges without emoji fonts."""
    label, color = AWARDS[award]
    face = font(34, True)
    width = 94 + round(face.getlength(label))
    badge = Image.new("RGBA", (width, 68))
    draw = ImageDraw.Draw(badge)
    background = "#101426"
    draw.rounded_rectangle((0, 0, width - 1, 67), radius=16, fill=background, outline=color, width=2)
    if award == "MVP":
        draw.polygon([(14, 19), (28, 30), (39, 13), (50, 30), (64, 19), (58, 44), (20, 44)], fill=color)
        draw.rectangle((21, 48, 57, 52), fill=color)
    elif award == "TOP_CORE":
        draw.polygon([(28, 35), (49, 14), (62, 12), (60, 25), (39, 46)], fill=color)
        draw.line((20, 31, 43, 54), fill=color, width=6)
        draw.line((30, 44, 18, 56), fill=color, width=7)
    else:
        draw.polygon(
            [(39, 10), (61, 18), (58, 40), (51, 50), (39, 58), (27, 50), (20, 40), (17, 18)], fill=color
        )
        draw.rectangle((35, 21, 43, 45), fill=background)
        draw.rectangle((27, 29, 51, 37), fill=background)
    draw.text((74, 33), label, font=face, anchor="lm", fill=color)
    return badge.resize((width // 2, 34), Image.Resampling.LANCZOS)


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

    def tile(x, y, w, h, path, label=""):
        source = assets.get(path)
        if source is not None:
            image.paste(ImageOps.fit(source, (w, h), Image.Resampling.LANCZOS), (x, y))
        else:
            draw.rectangle((x, y, x + w - 1, y + h - 1), fill="#26314c")
            if label:
                draw.text((x + w // 2, y + h // 2), label, anchor="mm", font=font(18), fill="#9baac8")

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
            name_limit = 220 if player.display_name else 428
            has_nickname = bool(player.display_name) or not player.tracked
            name, face = fit(draw, player.name, 32, name_limit, bold=has_nickname)
            draw.text(
                (x0 + 42, top + 36), name, anchor="lm", font=face, fill=accent if has_nickname else "#f3f5ff"
            )
            if player.display_name:
                name_width = draw.textlength(name, font=face)
                display, display_face = fit(draw, player.display_name, 29, 428 - name_width - 15)
                draw.text(
                    (x0 + 57 + name_width, top + 36), display, anchor="lm", font=display_face, fill="#f3f5ff"
                )
            damage = player.hero_damage
            amount = f"{damage:,}".replace(",", " ") if type(damage) is int else "—"
            draw.text(
                (x0 + 396, top + 74), "Урон по героям", anchor="mm", font=font(17, True), fill=STATS_MUTED
            )
            draw.text((x0 + 396, top + 106), amount, anchor="mm", font=display_font(26), fill="#ff9985")

            hero, face = fit(draw, player.hero, 25, 255)
            hero_y = top + (84 if player.role else 101)
            draw.text((x0 + 42, hero_y), hero, anchor="lm", font=face, fill="#a9b9de")
            if player.role:
                role, role_face = fit(draw, player.role, 20, 255, bold=True)
                draw.text((x0 + 42, top + 119), role, anchor="lm", font=role_face, fill=ROLE_BLUE)
            draw_networth(draw, x0 + 42, top + 151, player.networth)

            healing = player.hero_healing
            if type(healing) is int and healing > 0:
                draw.text(
                    (x0 + 269, top + 153), "Лечение", anchor="mm", font=font(17, True), fill=STATS_MUTED
                )
                draw.text(
                    (x0 + 269, top + 187),
                    f"+{healing:,}".replace(",", " "),
                    anchor="mm",
                    font=display_font(24),
                    fill="#68e7bd",
                )

            gpm = str(player.gpm) if player.gpm is not None else "—"
            gpm_face = display_font(30)
            draw.text((x0 + 42, top + 190), gpm, anchor="lm", font=gpm_face, fill=GPM_GOLD)
            gpm_end = x0 + 42 + draw.textlength(gpm, font=gpm_face)
            draw.text((gpm_end + 10, top + 190), "GPM", anchor="lm", font=font(17, True), fill=GPM_LABEL)

            draw.text((x0 + 42, top + 231), "K/D/A", anchor="lm", font=font(17, True), fill=STATS_MUTED)
            draw.text((x0 + 113, top + 231), player.kda, anchor="lm", font=font(24, True), fill=STATS_WHITE)
            marker_bottom = top + 250
            medal_center = x0 + 420
            medal = rank_medal(player.season_rank)
            if medal is not None:
                image.paste(medal, (medal_center - medal.width // 2, marker_bottom - medal.height), medal)
            else:
                draw_rank_badge(draw, medal_center - 17, marker_bottom - 36, player.season_rank)
            if player.party_number is not None:
                party_color = party_colors[(player.party_number - 1) % len(party_colors)]
                badge_right = x0 + 820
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
            tile(x0 + 488, top + 15, 332, 122, player.portrait, "Нет портрета")
            if player.award in AWARDS:
                badge = _award_badge(player.award)
                image.paste(badge, (x0 + 495, top + 96), badge)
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
        (24, "Герой и роль" if any(row.role for row in rows) else "Герой", "lm"),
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
        draw.rounded_rectangle((24, top + 8, 111, top + 55), radius=5, fill="#29344d")
        portrait = portraits.get(row.portrait)
        if portrait is not None:
            image.paste(ImageOps.fit(portrait, (88, 48), Image.Resampling.LANCZOS), (24, top + 8))
        hero, face = fit(draw, row.hero, 19, 196, True)
        hero_y = middle - 13 if row.role else middle
        draw.text((125, hero_y), hero, anchor="lm", fill=STATS_WHITE, font=face)
        if row.role:
            role, face = fit(draw, row.role, 16, 196)
            draw.text((125, middle + 12), role, anchor="lm", fill=STATS_MUTED, font=face)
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
