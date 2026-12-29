from dota_bot.monitor import Monitor
from dota_bot.storage import Store


def make_monitor(db, dota, telegram, players, interval=240, *, chat_id=-100):
    store = Store(db)
    store.initialize_chats(chat_id)
    return Monitor(store, dota, telegram, players, interval)


def player(account, slot, party, gpm=600):
    return {
        "account_id": account,
        "player_slot": slot,
        "party_id": party,
        "hero_id": 1,
        "gold_per_min": gpm,
        "item_0": 1,
    }
