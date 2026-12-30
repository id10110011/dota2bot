"""Values shared by the data providers and the presentation layer."""

from dataclasses import dataclass


@dataclass(frozen=True)
class MatchHeader:
    start: str
    mode: str
    duration: str | None
    score: tuple[int, int] | None = None

    def summary(self):
        title = f"{self.start} · {self.mode}"
        return f"{title} · Длительность {self.duration}" if self.duration else title


@dataclass(frozen=True)
class PlayerCard:
    name: str
    hero: str
    portrait: str | None
    gpm: int | None
    kda: str
    slots: tuple[str | None, ...]
    radiant: bool
    display_name: str | None = None
    party_number: int | None = None
    tracked: bool = False
    season_rank: int | None = None
    role: str = ""
    networth: int | None = None
    hero_damage: int | None = None
    hero_healing: int | None = None
    award: str | None = None


@dataclass(frozen=True)
class HistoryRow:
    hero: str
    portrait: str | None
    role: str
    won: bool | None
    kda: str
    impact: int | None
    mode: str
    duration: str
    start: str


@dataclass(frozen=True)
class Catalogs:
    heroes: dict
    item_ids: dict
    items: dict

    def hero_name(self, hero_id):
        return self.heroes.get(str(hero_id), {}).get("localized_name") or f"Герой #{hero_id}"

    def item_info(self, item_id):
        return self.items.get(self.item_ids.get(str(item_id), ""), {})

    def hero_art(self, hero_id):
        return self.heroes.get(str(hero_id), {}).get("img")

    def item_name(self, item_id):
        key = self.item_ids.get(str(item_id), "")
        return self.item_info(item_id).get("dname") or key.replace("_", " ") or f"#{item_id}"
