import asyncio
import io
import json
from contextlib import closing
from dataclasses import replace

import httpx
import pytest
from PIL import Image, ImageDraw

from dota_bot.cards import ROLE_ORDER, rank_badge, rank_medal, render_card, render_history, team_rows
from dota_bot.matches import history_row, match_type, notifications
from dota_bot.models import Catalogs, HistoryRow, MatchHeader, PlayerCard
from dota_bot.schema import open_database
from dota_bot.stratz import Stratz

from .helpers import make_monitor, player


@pytest.mark.parametrize(
    ("game_mode", "lobby_type", "label"),
    [
        (23, 0, "Турбо"),
        (22, 7, "Рейтинг"),
        (22, 0, "Без рейтинга"),
        (19, 0, "Ивент"),
        (22, 12, "Ивент"),
        ("ALL_PICK_RANKED", "RANKED", "Рейтинг"),
        ("ALL_PICK", "UNRANKED", "Без рейтинга"),
        ("TURBO", "UNRANKED", "Турбо"),
        ("THE_DIRETIDE", "UNRANKED", "Ивент"),
        ("ALL_PICK", "EVENT", "Ивент"),
        ("UNKNOWN", "UNKNOWN", "Тип матча неизвестен"),
    ],
)
def test_match_type(game_mode, lobby_type, label):
    assert match_type({"game_mode": game_mode, "lobby_type": lobby_type}) == label


def test_combines_teammates_even_if_party_unknown_and_separates_opposing_teams():
    match = {
        "match_id": 10,
        "radiant_win": False,
        "players": [
            player(1, 0, None),
            player(2, 1, None),
            player(3, 2, 9),
            player(4, 128, 9),
        ],
    }
    names = {1: "A", 2: "B", 3: "C", 4: "D"}
    [(_, _, _, _, cards, caption)] = notifications(match, names, Catalogs({}, {}, {}))
    assert [(card.radiant, card.party_number) for card in cards] == [
        (True, None),
        (True, None),
        (True, 1),
        (False, 2),
    ]
    assert "<b>C</b> · поражение" in caption
    assert "<b>D</b> · победа" in caption


def test_card_subtitle_and_player_label_with_missing_fields():
    match = {
        "match_id": 60,
        "radiant_win": False,
        "game_mode": 23,
        "lobby_type": 0,
        "players": [{**player(1, 0, None), "personaname": " ", "name": "Alias"}],
    }
    _, body, won, subtitle, cards, caption = next(notifications(match, {1: "Игрок"}, Catalogs({}, {}, {})))
    assert not won
    assert subtitle.summary().startswith("Время начала неизвестно · Турбо")
    assert "60" not in subtitle.summary()
    assert cards[0].name == "Alias"
    assert cards[0].display_name == "Игрок"
    assert caption == "🔻 Поражение\n🎮 Alias  <b>Игрок</b>\n🕒 Время начала неизвестно"
    assert "600 GPM" in body


def test_card_includes_untracked_party_members_by_nickname_only():
    match = {
        "match_id": 60,
        "radiant_win": True,
        "game_mode": 23,
        "lobby_type": 0,
        "players": [
            {**player(1, 0, 7), "personaname": "Danya"},
            {**player(2, 1, 7), "personaname": "Sasha"},
            {**player(3, 2, 7), "personaname": "Guest"},
            {**player(4, 3, None), "personaname": "Random"},
            {**player(5, 128, 7), "personaname": "Enemy"},
        ],
    }
    [(key, body, won, subtitle, cards, caption)] = notifications(
        match, {1: "Данек", 2: "Саша"}, Catalogs({}, {}, {})
    )
    assert key == "match"
    assert won
    assert [(card.name, card.display_name, card.party_number) for card in cards] == [
        ("Danya", "Данек", 1),
        ("Sasha", "Саша", 1),
        ("Guest", None, 1),
        ("Random", None, None),
        ("Enemy", None, 2),
    ]
    assert "Guest" not in caption
    assert "Guest" not in body
    assert "Danya  <b>Данек</b>" in caption
    assert "Sasha  <b>Саша</b>" in caption


@pytest.mark.parametrize(
    ("party", "manual", "numbers"),
    [
        (0, False, [1, 1, 1, 1, 1, 2]),
        (None, True, [1, 1, 1, 1, 1, None]),
        (None, False, [None] * 6),
    ],
)
def test_stratz_party_zero_and_solo_are_distinct(tmp_path, monkeypatch, party, manual, numbers):

    rendered = []
    match_id = 8526162623
    players = {1: "Данек", 2: "Никитос"}
    role_data = [
        {"position": "POSITION_1", "role": "CORE", "lane": "MID_LANE"},
        {"position": "UNKNOWN", "role": "CORE", "lane": "MID_LANE"},
        {"role": 0, "lane": 3},
        {"position": "UNKNOWN", "role": "UNKNOWN", "roleBasic": "LIGHT_SUPPORT"},
        {"position": "POSITION_5"},
    ]

    def respond(request):
        body = json.loads(request.content)
        assert "item_neutral: neutral0Id" in body["query"]
        for slot in range(3):
            assert f"backpack_{slot}: backpack{slot}Id" in body["query"]
        assert "hero_healing: heroHealing award" in body["query"]
        assert "hero_damage: heroDamage" in body["query"]
        assert "party_id: partyId" in body["query"]
        assert "duration_seconds: durationSeconds" in body["query"]
        assert "position role roleBasic lane networth" in body["query"]
        assert body["variables"]["id"] == match_id
        return httpx.Response(
            200,
            json={
                "data": {
                    "match": {
                        "match_id": match_id,
                        "radiant_win": True,
                        "duration_seconds": 2254,
                        "players": [
                            {
                                **player(index + 1, index, party),
                                "isRadiant": True,
                                "steamAccount": {"name": f"Nick{index + 1}", "seasonRank": 34 + index},
                                **role_data[index],
                                "award": ["MVP", "TOP_CORE", "NONE", "TOP_SUPPORT", None][index],
                                "hero_healing": index * 100,
                                "hero_damage": index * 10000,
                                "networth": 25340 + index * 500,
                            }
                            for index in range(5)
                        ]
                        + [{**player(9, 5, party), "isRadiant": False}],
                    }
                }
            },
        )

    async def render(client, won, subtitle, cards):
        rendered.append((subtitle, cards))
        return b"photo"

    monkeypatch.setattr("dota_bot.monitor.render_card", render)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with closing(open_database(tmp_path / "party.sqlite3")) as db:
                monitor = make_monitor(db, Stratz(client, "test-stratz-token"), None, players)
                monitor.catalogs = Catalogs({}, {}, {})
                await monitor.prepare(match_id, replay=manual, full_party=manual)
                [(caption,)] = db.execute("SELECT caption FROM outbox").fetchall()
                assert "Данек" in caption and "Никитос" in caption
                assert "Nick3" not in caption

    asyncio.run(scenario())
    [(subtitle, cards)] = rendered
    assert subtitle.duration == "37:34"
    assert [card.role for card in cards[:5]] == [
        "Керри",
        "Мидер",
        "Офлейнер",
        "Саппорт",
        "Хард-саппорт",
    ]
    assert cards[-1].role == ""
    assert [card.award for card in cards] == ["MVP", "TOP_CORE", "NONE", "TOP_SUPPORT", None, None]
    assert [card.hero_healing for card in cards] == [0, 100, 200, 300, 400, None]
    assert [card.hero_damage for card in cards] == [0, 10000, 20000, 30000, 40000, None]
    assert [card.networth for card in cards] == [25340, 25840, 26340, 26840, 27340, None]
    assert [card.party_number for card in cards] == numbers
    assert [card.season_rank for card in cards] == [34, 35, 36, 37, 38, None]
    assert [card.name for card in cards[2:5]] == ["Nick3", "Nick4", "Nick5"]


@pytest.mark.parametrize(
    ("rank", "label"),
    [
        (34, "Рыцарь 4"),
        (62, "Властелин 2"),
        (80, "Титан"),
        (None, "Звание неизвестно"),
        (0, "Звание неизвестно"),
    ],
)
def test_rank_badge_uses_individual_season_tier(rank, label):

    assert rank_badge(rank)[0] == label


def test_rank_medals_combine_original_tier_and_star_assets():

    herald = rank_medal(11)
    knight_one = rank_medal(31)
    knight_four = rank_medal(34)
    assert all(
        medal is not None and medal.mode == "RGBA"
        for medal in (herald, knight_one, knight_four, rank_medal(80), rank_medal(None))
    )
    assert knight_one.tobytes() != knight_four.tobytes()
    assert herald.tobytes() != knight_one.tobytes()
    assert knight_four.getchannel("A").getextrema() == (0, 255)


@pytest.mark.parametrize(
    ("results", "accent"),
    [
        ([True, False, False], (255, 118, 138)),
        ([True, False, None], (120, 219, 195)),
        ([True, True, False], (120, 219, 195)),
    ],
)
def test_history_card_accent_uses_win_rate(results, accent):

    rows = [
        HistoryRow("Weaver", None, "Мидер", won, "1 / 2 / 3", 0, "Рейтинг", "37:58", "13.10.2025 23:31")
        for won in results
    ]
    photo = asyncio.run(render_history(None, "Данек", rows))
    with Image.open(io.BytesIO(photo)) as image:
        assert image.getpixel((512, 2)) == accent


def test_card_role_rows_keep_both_sides_aligned():

    def card(role, side):
        return PlayerCard(role, "Hero", None, None, "", (), side, role=role)

    for side, order in [(True, [3, 0, 4, 2, 1]), (False, [1, 4, 0, 3, 2])]:
        rows = team_rows([card(ROLE_ORDER[i], side) for i in order])
        assert [p.role for p in rows] == list(ROLE_ORDER)
    partial = [card("Мидер", True), card("Хард-саппорт", True)]
    assert team_rows(partial) == [None, partial[0], None, None, partial[1]]
    extra = [card("Мидер", True), card("Кор", True)]
    assert team_rows(partial + extra) == [extra[0], partial[0], extra[1], None, partial[1]]


def test_unknown_role_is_omitted_in_history():
    assert history_row({}, 7).role == ""
    assert history_row({"players": [{"account_id": 7, "role": "UNKNOWN"}]}, 7).role == ""


def test_match_card_shows_damage_for_both_sides_and_distinguishes_zero(monkeypatch):
    labels = {}
    original = ImageDraw.ImageDraw.text

    def capture(self, xy, text, *args, **kwargs):
        labels[xy] = text
        return original(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture)
    players = [
        PlayerCard("Name", "Hero", None, 450, "1 / 2 / 3", (), side, hero_damage=damage)
        for side, damage in [(True, 123456), (False, 0), (False, None)]
    ]
    asyncio.run(render_card(None, True, MatchHeader("01.01.2026", "Рейтинг", "36:00"), players))
    assert labels[(220, 327)] == labels[(1080, 327)] == "Урон"
    assert labels[(220, 358)] == "123 456"
    assert labels[(1080, 358)] == "0"
    assert labels[(1080, 636)] == "—"


def test_match_score_and_positive_healing_only(monkeypatch):
    roster = [
        {**player(index + 1, slot, None), "kills": 0 if slot < 128 else index}
        for index, slot in enumerate([128, 0, 129, 1, 130, 2, 131, 3, 132, 4])
    ]

    def build():
        match = {"players": roster, "radiant_win": False}
        _, _, _, header, cards, _ = next(notifications(match, {1: "A"}, Catalogs({}, {}, {})))
        return header, cards

    header, cards = build()
    assert header.score == (0, 20)
    labels = {}
    original = ImageDraw.ImageDraw.text

    def capture(self, xy, text, *args, **kwargs):
        labels[xy] = text
        return original(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", capture)
    cards = [
        replace(card, hero_healing=value)
        for card, value in zip(cards, [0, None, 1, -3, 0, 12450, 0, None, 0, 0], strict=True)
    ]
    asyncio.run(render_card(None, False, header, cards))
    assert [labels[(x, 87)] for x in (842, 860, 878)] == ["0", ":", "20"]
    assert list(labels.values()).count("Лечение") == 2
    assert {text for text in labels.values() if text.startswith("+")} == {"+1", "+12 450"}
    roster[-1]["kills"] = None
    assert build()[0].score is None
    roster.pop()
    assert build()[0].score is None


def test_awards_are_drawn_only_on_the_winning_players_portraits():
    players = [
        PlayerCard("Name", "Hero", None, 450, "1 / 2 / 3", (), side, award=award)
        for side, awards in [(True, ["MVP", "TOP_CORE", "NONE"]), (False, ["TOP_SUPPORT", None, "UNKNOWN"])]
        for award in awards
    ]
    png = asyncio.run(render_card(None, False, MatchHeader("01.01.2026", "Рейтинг", "36:00"), players))
    with Image.open(io.BytesIO(png)) as image:

        def badge(side, row):
            x = 495 + side * 860
            y = 132 + row * 278 + 96
            return image.crop((x + 6, y + 5, x + 30, y + 29)).getcolors(1024)

        # The supplied glyphs are antialiased when scaled to the portrait.
        def has_color(colors, rgb):
            return any(max(abs(a - b) for a, b in zip(color, rgb, strict=True)) <= 8 for _, color in colors)

        assert has_color(badge(0, 0), (175, 90, 222))
        assert has_color(badge(0, 1), (241, 87, 40))
        assert has_color(badge(1, 0), (21, 214, 239))
        assert badge(0, 2) == badge(1, 1) == badge(1, 2)


def test_neutral_and_backpack_keep_their_own_slots():
    paths = {i: f"/apps/dota2/images/dota_react/items/test_{i}.png" for i in range(1, 11)}
    catalogs = Catalogs(
        {}, {str(i): str(i) for i in paths}, {str(i): {"img": path} for i, path in paths.items()}
    )
    row = {
        **player(1, 0, None),
        **{f"item_{i}": i + 1 for i in range(6)},
        "item_neutral": 7,
        "backpack_0": 8,
        "backpack_1": None,
        "backpack_2": 10,
    }
    match = {"players": [row, player(2, 128, None)], "radiant_win": True}
    _, _, won, header, cards, _ = next(notifications(match, {1: "A"}, catalogs))

    def respond(request):
        item = int(request.url.path.split("_")[-1].split(".")[0])
        data = io.BytesIO()
        Image.new("RGB", (80, 60), (item, 50, 100)).save(data, "PNG")
        return httpx.Response(200, content=data.getvalue())

    async def render():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await render_card(client, won, header, cards)

    with Image.open(io.BytesIO(asyncio.run(render()))) as image:
        for i in range(6):
            assert image.getpixel((520 + i % 3 * 70, 301 + i // 3 * 53)) == (i + 1, 50, 100)
        assert image.getpixel((729, 327)) == (7, 50, 100)
        assert image.getpixel((1589, 327)) == (38, 49, 76)
        assert image.getpixel((794, 292)) == (8, 50, 100)
        assert image.getpixel((794, 327)) == (34, 46, 73)
        assert image.getpixel((794, 362)) == (10, 50, 100)
