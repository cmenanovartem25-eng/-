import asyncio
import json
import os
import random
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.enums import DiceEmoji
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    LabeledPrice,
    PreCheckoutQuery,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

TOKEN = os.getenv("BOT_TOKEN")
DB_PATH = os.getenv("DB_PATH", "casino.db")
# Telegram ID админов через запятую, например: ADMIN_IDS="123456789,987654321"
ADMIN_IDS = {
    int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()
}

COIN = "🪙"
START_BALANCE = 1000
DAILY_BONUS = 500
DAILY_COOLDOWN = 24 * 60 * 60
MIN_BET = 10
MAX_AMOUNT = 10**12

# Слоты: значение Telegram-кубика -> множитель выигрыша
SLOT_PAYOUTS = {64: 30, 1: 10, 22: 10, 43: 10}  # 64 = три семёрки

# Недвижимость и роботы: id -> (название, цена, доход в час)
ESTATE = {
    1: ("🛏 Комната", 5_000, 25),
    2: ("🏢 Квартира", 25_000, 140),
    3: ("🏡 Дом", 100_000, 600),
    4: ("🏰 Вилла", 500_000, 3_200),
    5: ("🏙 Небоскрёб", 5_000_000, 38_000),
}
ROBOTS = {
    11: ("🏭 Робот-заводчанин", 10_000, 30),
    12: ("🚕 Робот-таксист", 50_000, 165),
    13: ("🚛 Робот-мусоровоз", 250_000, 900),
    14: ("🚚 Робот-дальнобойщик", 1_000_000, 3_750),
}
# Машины из автосалона (доход 0) и лимитированная машина (только из кейса)
CARS = {
    21: ("🚗 Седан", 20_000, 0),
    22: ("🚙 Внедорожник", 60_000, 0),
    23: ("🏎 Спорткар", 200_000, 0),
    24: ("💎 Суперкар", 750_000, 0),
}
LIMITED_ID = 29
LIMITED_CAR = ("🏆 Лимитированный суперкар «26»", 5_000_000, 0)
# Яхты: сдаются в чартер и приносят доход
YACHTS = {
    31: ("⛵ Парусная яхта", 400_000, 2_400),
    32: ("🛥 Моторная яхта", 1_500_000, 9_500),
    33: ("🚢 Мега-яхта", 8_000_000, 55_000),
}
ITEMS = {**ESTATE, **ROBOTS, **CARS, **YACHTS, LIMITED_ID: LIMITED_CAR}
# С какого уровня доступен товар (по умолчанию с 1-го)
LEVEL_REQ = {11: 1, 12: 2, 13: 4, 14: 5, 31: 3, 32: 5, 33: 8}
SHOPS = {
    "estate": ("🏘 <b>Дома и недвижимость</b>\nСдаётся в аренду и приносит доход.", ESTATE),
    "robots": (
        "🤖 <b>Роботы</b>\nРаботают на тебя и приносят монеты. Новые открываются с ростом уровня.",
        ROBOTS,
    ),
    "cars": ("🚗 <b>Автосалон</b>\nС машиной поездки между городами дешевле.", CARS),
    "yachts": ("⛵ <b>Яхты</b>\nСдаются в чартер и приносят доход.", YACHTS),
}
SELL_RATE = 0.7  # при продаже возвращается 70% цены
COLLECT_CAP_HOURS = 24  # доход копится не дольше 24 часов

HL_MAX_STREAK = 8  # «Больше/меньше»: после стольких побед выплата автоматически

bot = Bot(token=TOKEN)
dp = Dispatcher()

# ---------- База данных ----------
db = sqlite3.connect(DB_PATH)
db.execute(
    """CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        balance INTEGER NOT NULL,
        last_daily REAL NOT NULL DEFAULT 0
    )"""
)
for _col in (
    "last_collect REAL NOT NULL DEFAULT 0",
    "last_tree REAL NOT NULL DEFAULT 0",
    "cases INTEGER NOT NULL DEFAULT 0",
    "xp INTEGER NOT NULL DEFAULT 0",
    "city TEXT NOT NULL DEFAULT 'ls'",
    "last_mine REAL NOT NULL DEFAULT 0",
    "vip TEXT NOT NULL DEFAULT ''",
    "pickaxe INTEGER NOT NULL DEFAULT 1",
    "admin_level INTEGER NOT NULL DEFAULT 0",
    "last_admin_daily REAL NOT NULL DEFAULT 0",
):
    try:  # миграция для старых баз
        db.execute(f"ALTER TABLE users ADD COLUMN {_col}")
    except sqlite3.OperationalError:
        pass
db.execute(
    """CREATE TABLE IF NOT EXISTS properties (
        user_id INTEGER NOT NULL,
        prop_id INTEGER NOT NULL,
        qty INTEGER NOT NULL,
        PRIMARY KEY (user_id, prop_id)
    )"""
)
db.execute(
    """CREATE TABLE IF NOT EXISTS games (
        user_id INTEGER PRIMARY KEY,
        kind TEXT NOT NULL,
        state TEXT NOT NULL
    )"""
)
db.execute(
    """CREATE TABLE IF NOT EXISTS limited (
        key TEXT PRIMARY KEY,
        owner_id INTEGER NOT NULL
    )"""
)
# Старый робот-титан (id 15) убран: возвращаем деньги владельцам
for _uid, _qty in db.execute("SELECT user_id, qty FROM properties WHERE prop_id=15").fetchall():
    db.execute("UPDATE users SET balance = balance + ? WHERE id=?", (10_000_000 * _qty, _uid))
db.execute("DELETE FROM properties WHERE prop_id=15")
db.commit()


def ensure_user_id(uid: int, name: str, update_name: bool = True) -> int:
    row = db.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()
    if row is None:
        db.execute(
            "INSERT INTO users (id, name, balance) VALUES (?, ?, ?)",
            (uid, name, START_BALANCE),
        )
        db.commit()
        return START_BALANCE
    if update_name:
        db.execute("UPDATE users SET name=? WHERE id=?", (name, uid))
        db.commit()
    return row[0]


def ensure_user(user) -> int:
    """Создаёт игрока при первом обращении, возвращает баланс."""
    return ensure_user_id(user.id, user.full_name)


def get_balance(uid: int) -> int:
    return db.execute("SELECT balance FROM users WHERE id=?", (uid,)).fetchone()[0]


def add_balance(uid: int, delta: int) -> int:
    db.execute("UPDATE users SET balance = balance + ? WHERE id=?", (delta, uid))
    db.commit()
    return get_balance(uid)


def fmt(n: int) -> str:
    return f"{n:,}".replace(",", " ") + f" {COIN}"


def check_bet(user, arg):
    """Возвращает (ставка, ошибка). Ставка уже проверена по балансу."""
    balance = ensure_user(user)
    if not arg:
        return None, f"Укажи ставку, например: 100 или all. Минимум {MIN_BET}."
    arg = arg.lower()
    if arg in ("all", "все", "всё"):
        bet = balance
    elif arg.isdigit():
        bet = int(arg)
    else:
        return None, "Ставка должна быть числом или all."
    if bet < MIN_BET:
        return None, f"Минимальная ставка — {fmt(MIN_BET)}."
    if bet > balance:
        return None, f"Не хватает монет. Твой баланс: {fmt(balance)}."
    return bet, None


def first_arg(command: CommandObject):
    return command.args.split()[0] if command.args else None


# ---------- Уровни и опыт ----------
MAX_LEVEL = 10
XP_LEVELS = [0, 50, 150, 300, 500, 800, 1200, 1800, 2600, 3600]  # опыт для уровней 1..10
LEVEL_REWARD = 15_000  # награда за каждый новый уровень
CASINO_LEVEL = 2  # казино доступно со 2 уровня
XP_TREE, XP_DAILY, XP_BUY, XP_COLLECT, XP_TAXI, XP_CASE, XP_GAME = 10, 20, 30, 10, 20, 15, 5
UNLOCKS = {
    2: "🎰 казино и 🚕 робот-таксист",
    4: "🚛 робот-мусоровоз",
    5: "🚚 робот-дальнобойщик",
}


def level_for_xp(xp: int) -> int:
    level = 1
    for i, need in enumerate(XP_LEVELS, start=1):
        if xp >= need:
            level = i
    return min(level, MAX_LEVEL)


def get_xp(uid: int) -> int:
    return db.execute("SELECT xp FROM users WHERE id=?", (uid,)).fetchone()[0]


def get_level(uid: int) -> int:
    return level_for_xp(get_xp(uid))


def add_xp(uid: int, amount: int) -> str:
    """Добавляет опыт. Если уровень вырос, начисляет награду и возвращает текст."""
    old = get_xp(uid)
    db.execute("UPDATE users SET xp=? WHERE id=?", (old + amount, uid))
    db.commit()
    old_level, new_level = level_for_xp(old), level_for_xp(old + amount)
    lines = []
    for level in range(old_level + 1, new_level + 1):
        add_balance(uid, LEVEL_REWARD)
        line = f"🎉 Новый уровень: {level}! Награда +{fmt(LEVEL_REWARD)}"
        if level in UNLOCKS:
            line += f"\n🔓 Открыто: {UNLOCKS[level]}"
        lines.append(line)
    return "\n".join(lines)


GAMBLE_XP_DAILY_CAP = 50  # опыт за казино и гонки в сутки (чтобы не «фармить» уровни)

db.execute(
    """CREATE TABLE IF NOT EXISTS xpcap (
        user_id INTEGER PRIMARY KEY,
        day TEXT NOT NULL,
        amount INTEGER NOT NULL
    )"""
)
db.commit()


def add_xp_capped(uid: int, amount: int) -> str:
    """Опыт за азартные игры и гонки: не больше GAMBLE_XP_DAILY_CAP в сутки."""
    day = today_key()
    row = db.execute("SELECT day, amount FROM xpcap WHERE user_id=?", (uid,)).fetchone()
    used = row[1] if row and row[0] == day else 0
    grant = min(amount, GAMBLE_XP_DAILY_CAP - used)
    if grant <= 0:
        return ""
    db.execute(
        "INSERT OR REPLACE INTO xpcap (user_id, day, amount) VALUES (?, ?, ?)",
        (uid, day, used + grant),
    )
    db.commit()
    return add_xp(uid, grant)


def level_text(uid: int) -> str:
    xp = get_xp(uid)
    level = level_for_xp(xp)
    if level >= MAX_LEVEL:
        return f"⭐ Уровень {level}/{MAX_LEVEL} (максимальный), опыта: {xp}"
    cur, nxt = XP_LEVELS[level - 1], XP_LEVELS[level]
    filled = int(10 * (xp - cur) / (nxt - cur))
    bar = "▰" * filled + "▱" * (10 - filled)
    return f"⭐ Уровень {level}/{MAX_LEVEL}\n{bar} {xp}/{nxt} опыта"


def casino_locked_text(uid: int) -> str:
    return (
        f"🔒 Казино открывается со {CASINO_LEVEL} уровня. Твой уровень: {get_level(uid)}.\n"
        "Опыт дают: работа (/work), ёлка (/tree), бонус (/daily), такси (/map), покупки."
    )


# ---------- Недвижимость и роботы: логика ----------
def owned(uid: int) -> dict:
    rows = db.execute(
        "SELECT prop_id, qty FROM properties WHERE user_id=?", (uid,)
    ).fetchall()
    return {pid: qty for pid, qty in rows if pid in ITEMS}


def hourly_income(uid: int) -> int:
    return sum(ITEMS[pid][2] * qty for pid, qty in owned(uid).items())


def pending_income(uid: int) -> int:
    income = hourly_income(uid)
    if not income:
        return 0
    last = db.execute("SELECT last_collect FROM users WHERE id=?", (uid,)).fetchone()[0]
    hours = min(max(time.time() - last, 0) / 3600, COLLECT_CAP_HOURS)
    return int(income * hours)


def settle(uid: int) -> int:
    """Забирает накопленный доход и сбрасывает таймер."""
    amount = pending_income(uid)
    db.execute("UPDATE users SET last_collect=? WHERE id=?", (time.time(), uid))
    if amount:
        add_balance(uid, amount)
    else:
        db.commit()
    return amount


def buy_property(user, pid: int, qty: int = 1) -> str:
    uid = user.id
    ensure_user(user)
    if pid not in ITEMS or qty < 1:
        return "Такого товара нет. Списки: /estate, /robots, /cars"
    name, price, income = ITEMS[pid]
    if pid == LIMITED_ID:
        return "Эту машину нельзя купить: она выпадает только из кейса."
    need = LEVEL_REQ.get(pid, 1)
    if get_level(uid) < need:
        return f"🔒 {name} доступен с {need} уровня. Твой уровень: {get_level(uid)}."
    collected = settle(uid)
    extra = f"\n💸 Заодно собран доход: {fmt(collected)}" if collected else ""
    cost = price * qty
    balance = get_balance(uid)
    if cost > balance:
        return f"Не хватает монет: нужно {fmt(cost)}, у тебя {fmt(balance)}.{extra}"
    add_balance(uid, -cost)
    db.execute(
        """INSERT INTO properties (user_id, prop_id, qty) VALUES (?, ?, ?)
           ON CONFLICT(user_id, prop_id) DO UPDATE SET qty = qty + excluded.qty""",
        (uid, pid, qty),
    )
    db.commit()
    add_quest_progress(uid, "buy")
    level_up = add_xp(uid, XP_BUY)
    income_text = f"Доход +{fmt(income * qty)}/ч. " if income else ""
    text = (
        f"✅ Куплено: {name} x{qty} за {fmt(cost)}.\n"
        f"{income_text}Баланс: {fmt(get_balance(uid))}{extra}"
    )
    return text + (f"\n\n{level_up}" if level_up else "")


def sell_property(user, pid: int, qty: int = 1) -> str:
    uid = user.id
    ensure_user(user)
    if pid == LIMITED_ID:
        return "Лимитированную машину нельзя продать."
    have = owned(uid).get(pid, 0)
    if pid not in ITEMS or qty < 1 or have < qty:
        return f"Столько нет в наличии (у тебя: {have}). Списки: /estate, /robots, /cars"
    name, price, _ = ITEMS[pid]
    settle(uid)
    revenue = int(price * SELL_RATE) * qty
    add_balance(uid, revenue)
    if have == qty:
        db.execute("DELETE FROM properties WHERE user_id=? AND prop_id=?", (uid, pid))
    else:
        db.execute(
            "UPDATE properties SET qty = qty - ? WHERE user_id=? AND prop_id=?",
            (qty, uid, pid),
        )
    db.commit()
    return f"💰 Продано: {name} x{qty} за {fmt(revenue)}. Баланс: {fmt(get_balance(uid))}"


def render_shop(uid: int, shop: str):
    title, catalog = SHOPS[shop]
    mine = owned(uid)
    level = get_level(uid)
    lines = [title, f"⭐ Твой уровень: {level}"]
    if shop == "cars":
        lines.append(
            f"Поездка на своей машине стоит {fmt(CAR_TRIP_PRICE)} вместо такси. "
            f"Продажа: {int(SELL_RATE * 100)}% цены.\n"
        )
    else:
        lines.append(
            f"Доход копится до {COLLECT_CAP_HOURS} ч, забирай кнопкой или /collect. "
            f"Продажа: {int(SELL_RATE * 100)}% цены.\n"
        )
    for pid, (name, price, income) in catalog.items():
        need = LEVEL_REQ.get(pid, 1)
        lock = f" 🔒 с {need} ур." if need > level else ""
        inc = f", +{fmt(income)}/ч" if income else ""
        lines.append(f"{pid}. {name} — {fmt(price)}{inc} (у тебя: {mine.get(pid, 0)}){lock}")
    if shop != "cars":
        lines.append(
            f"\n📈 Общий доход (дома, яхты, роботы): {fmt(hourly_income(uid))}/ч\n"
            f"💼 Накоплено: {fmt(pending_income(uid))}"
        )
    lines.append("Продать: /sell номер [количество]")
    rows = []
    for pid, (name, _, _) in catalog.items():
        need = LEVEL_REQ.get(pid, 1)
        label = f"Купить {name}" if need <= level else f"🔒 {name} (с {need} ур.)"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"buy:{pid}")])
    if shop != "cars":
        rows.append(
            [InlineKeyboardButton(text="💸 Собрать доход", callback_data=f"collect:{shop}")]
        )
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- Карты: общее ----------
SUITS = "♠♥♦♣"
RANKS = ["2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A"]


def new_deck():
    deck = [r + s for r in RANKS for s in SUITS]
    random.shuffle(deck)
    return deck


def rank_of(card: str) -> str:
    return card[:-1]


def save_game(uid: int, kind: str, state: dict):
    db.execute(
        "INSERT OR REPLACE INTO games (user_id, kind, state) VALUES (?, ?, ?)",
        (uid, kind, json.dumps(state)),
    )
    db.commit()


def load_game(uid: int):
    row = db.execute("SELECT kind, state FROM games WHERE user_id=?", (uid,)).fetchone()
    return (row[0], json.loads(row[1])) if row else None


def delete_game(uid: int):
    db.execute("DELETE FROM games WHERE user_id=?", (uid,))
    db.commit()


# ---------- Блэкджек ----------
def bj_value(hand) -> int:
    total, aces = 0, 0
    for card in hand:
        r = rank_of(card)
        if r == "A":
            total += 11
            aces += 1
        elif r in ("J", "Q", "K"):
            total += 10
        else:
            total += int(r)
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total


def bj_markup():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🃏 Взять", callback_data="bj:hit"),
                InlineKeyboardButton(text="✋ Хватит", callback_data="bj:stand"),
            ]
        ]
    )


def bj_text(state: dict, reveal: bool = False, footer: str = "") -> str:
    player, dealer = state["player"], state["dealer"]
    if reveal:
        dealer_line = f"{' '.join(dealer)} = {bj_value(dealer)}"
    else:
        dealer_line = f"{dealer[0]} 🂠"
    text = (
        f"🃏 Блэкджек, ставка {fmt(state['bet'])}\n\n"
        f"Дилер: {dealer_line}\n"
        f"Ты: {' '.join(player)} = {bj_value(player)}"
    )
    return text + (f"\n\n{footer}" if footer else "")


def bj_finish(uid: int, state: dict) -> str:
    """Дилер добирает до 17, подводим итог."""
    dealer = state["dealer"]
    while bj_value(dealer) < 17:
        dealer.append(state["deck"].pop())
    p_val, d_val, bet = bj_value(state["player"]), bj_value(dealer), state["bet"]
    if d_val > 21 or p_val > d_val:
        payout, result = bet * 2, "🎉 Победа!"
    elif p_val == d_val:
        payout, result = bet, "🤝 Ничья, ставка возвращена."
    else:
        payout, result = 0, "😔 Дилер выиграл."
    delete_game(uid)
    new = add_balance(uid, payout) if payout else get_balance(uid)
    return bj_text(
        state, reveal=True, footer=f"{result} Выплата: {fmt(payout)}\nБаланс: {fmt(new)}"
    )


# ---------- «Больше или меньше» ----------
def hl_value(card: str) -> int:
    r = rank_of(card)
    return {"J": 11, "Q": 12, "K": 13, "A": 14}.get(r) or int(r)


def hl_odds(state: dict):
    """Множители за шаг для «выше» и «ниже» (None, если вариант невозможен)."""
    cur, deck = hl_value(state["card"]), state["deck"]
    higher = sum(1 for c in deck if hl_value(c) > cur)
    lower = sum(1 for c in deck if hl_value(c) < cur)

    def step(count):
        return round(0.95 * len(deck) / count, 2) if count else None

    return step(higher), step(lower)


def hl_render(state: dict):
    up, down = hl_odds(state)
    lines = [
        f"🔼 Больше или меньше, ставка {fmt(state['bet'])}",
        f"\nКарта: {state['card']}",
        f"Серия побед: {state['streak']}, множитель x{state['mult']:.2f}",
        "\nСледующая карта выше или ниже? Равная карта — проигрыш.",
    ]
    row = []
    if up:
        row.append(InlineKeyboardButton(text=f"⬆️ Выше x{up}", callback_data="hl:up"))
    if down:
        row.append(InlineKeyboardButton(text=f"⬇️ Ниже x{down}", callback_data="hl:down"))
    rows = [row]
    if state["streak"] >= 1:
        payout = int(state["bet"] * state["mult"])
        rows.append(
            [InlineKeyboardButton(text=f"💰 Забрать {fmt(payout)}", callback_data="hl:cash")]
        )
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def hl_cash(uid: int, state: dict, auto: bool = False) -> str:
    payout = int(state["bet"] * state["mult"])
    delete_game(uid)
    new = add_balance(uid, payout)
    prefix = f"🏆 Максимальная серия ({HL_MAX_STREAK})! " if auto else "💰 "
    return (
        f"{prefix}Выплата: {fmt(payout)} (x{state['mult']:.2f}, серия {state['streak']}).\n"
        f"Баланс: {fmt(new)}"
    )


# ---------- Меню ----------
menu = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🎮 Игры"), KeyboardButton(text="👤 Профиль")],
        [KeyboardButton(text="💼 Работа"), KeyboardButton(text="⛏ Шахта"), KeyboardButton(text="🌾 Ферма")],
        [KeyboardButton(text="🐾 Питомцы"), KeyboardButton(text="🛒 Рынок")],
        [KeyboardButton(text="🏁 Гонки"), KeyboardButton(text="🎄 Ёлка")],
        [KeyboardButton(text="🗺 Карта"), KeyboardButton(text="📋 Задания")],
        [KeyboardButton(text="🏠 Дома"), KeyboardButton(text="🚗 Машины")],
        [KeyboardButton(text="⛵ Яхты"), KeyboardButton(text="🤖 Роботы")],
        [KeyboardButton(text="💸 Собрать"), KeyboardButton(text="🎁 Бонус")],
        [KeyboardButton(text="💰 Баланс"), KeyboardButton(text="🏆 Топ")],
        [KeyboardButton(text="ℹ️ Помощь"), KeyboardButton(text="💎 VIP")],
    ],
    resize_keyboard=True,
)

HELP = (
    "🎰 <b>Виртуальный город</b>\n"
    "Монеты ненастоящие и не имеют реальной стоимости, это просто игра.\n\n"
    "<b>Уровни 1–10</b>\n"
    "Опыт дают работа, ёлка, бонус, такси, покупки и сбор дохода. "
    "За каждый новый уровень: +15 000 🪙. Казино открывается со 2 уровня. "
    "/profile — уровень и имущество.\n\n"
    "<b>Игры</b> (меню с кнопками: /games)\n"
    "/slots 100 — автомат (три одинаковых: x10, три семёрки: x30)\n"
    "/dice 100 — кубик против бота (победа x2)\n"
    "/coin 100 орёл — монетка (победа x2)\n"
    "/blackjack 100 — блэкджек (победа x2, блэкджек x2.5)\n"
    "/hilo 100 — карты: выше или ниже, множитель растёт\n"
    "/wheel 100 — колесо фортуны: 💀 проигрыш, 🤝 возврат ставки, 🎉 выигрыш x3 (по трети шансов)\n\n"
    "<b>Работа</b>\n"
    "/work — смены: завод (1 ур.), такси (2), мусоровоз (4), дальнобойщик (5). "
    "Выбираешь работу, ждёшь конца смены и забираешь зарплату.\n\n"
    "<b>Доходы и покупки</b>\n"
    "/estate — дома, /cars — автосалон, /robots — роботы "
    "(завод с 1 ур., такси со 2, мусоровоз с 4, дальнобойщик с 5)\n"
    "/buy 1 [кол-во] — купить, /sell 1 [кол-во] — продать\n"
    "/collect — забрать накопленный доход\n\n"
    "<b>Карта</b>\n"
    "/map — Лос-Сантос, Лас-Вентурас, Сан-Фиерро: поездки на такси\n\n"
    "<b>Шахта, питомцы, рынок</b>\n"
    "/mine — шахта: открывай клетки, добывай руду, но не попади на обвал\n"
    "/pickaxe — улучшить кирку (меньше обвалов, больше золота), 🧨 динамит на рынке\n"
    "/pets — питомцы: 🐔 курица 3 000, 🐖 свинья 5 000, 🐉 дракон 7 000, 🦖 птеродактиль 10 000. "
    "Добывают металлолом и свой товар (яйца, трюфели, чешую, перья), растут в уровне от ухода. Нужны еда (СВОЙ корм!), вода и ласка. "
    "Без еды 10 часов умирают, чужой корм тоже убивает\n"
    "/market — рынок: продажа металлолома, руды и урожая, корм по 300 🪙\n"
    "/farm — ферма: сажай культуры, собирай урожай, 3% шанс редкой ткани 🧵\n"
    "/yachts — яхты (доход в час)\n\n"
    "<b>Гонки</b>\n"
    "/race 100 — гонка (нужна машина). В группе: набор участников, в личке: заезд с ботами\n\n"
    "<b>Задания</b>\n"
    "/quests — 3 задания в день с наградой и бонусом за все\n\n"
    "<b>Ёлка и кейсы</b>\n"
    "/tree — подарок раз в 30 минут (100–15 000 🪙)\n"
    "/buycase 25 или /buycase max — купить кейсы (12 000 🪙 штука), /case 10 или /case all — открыть\n\n"
    "<b>Прочее</b>\n"
    "/vip — VIP-статусы: подсветка, +зарплата, +удача\n"
    "/balance — баланс, /daily — бонус раз в 24 часа\n"
    "/give 100 — перевод (ответом на сообщение игрока)\n"
    "/top — топ 100 по богатству и уровню, /myid — твой Telegram ID\n"
    "/admin — твой уровень админки (1-5), /adminbonus — бонус 3 000 🪙 в день\n"
    "/addmoney (3+ ур.), /beta (4+ ур.), /addxp, /ban, /unban, /banlist, /setvip, /setadmin (5 ур.)\n\n"
    "Вместо суммы можно писать all (всё)."
)


@dp.message(CommandStart())
async def start(message: Message):
    ensure_user(message.from_user)
    await message.answer(
        f"Привет, {message.from_user.first_name}! Стартовый баланс: {fmt(START_BALANCE)}.\n\n"
        + HELP,
        reply_markup=menu,
        parse_mode="HTML",
    )


@dp.message(Command("help"))
@dp.message(F.text == "ℹ️ Помощь")
async def help_cmd(message: Message):
    await message.answer(HELP, parse_mode="HTML")


@dp.message(Command("myid"))
async def myid(message: Message):
    await message.answer(f"Твой Telegram ID: {message.from_user.id}")


@dp.message(Command("balance", "bal"))
@dp.message(F.text == "💰 Баланс")
async def balance(message: Message):
    await message.answer(f"💰 Твой баланс: {fmt(ensure_user(message.from_user))}")


@dp.message(Command("daily"))
@dp.message(F.text == "🎁 Бонус")
async def daily(message: Message):
    ensure_user(message.from_user)
    uid = message.from_user.id
    last = db.execute("SELECT last_daily FROM users WHERE id=?", (uid,)).fetchone()[0]
    left = DAILY_COOLDOWN - (time.time() - last)
    if left > 0:
        h, m = int(left // 3600), int(left % 3600 // 60)
        await message.answer(f"⏳ Бонус уже получен. Следующий через {h} ч {m} мин.")
        return
    db.execute("UPDATE users SET last_daily=? WHERE id=?", (time.time(), uid))
    bonus = int(DAILY_BONUS * gift_mult(uid))
    add_balance(uid, bonus)
    level_up = add_xp(uid, XP_DAILY)
    text = f"🎁 Бонус {fmt(bonus)}! Баланс: {fmt(get_balance(uid))}"
    await message.answer(text + (f"\n\n{level_up}" if level_up else ""))


@dp.message(Command("top"))
@dp.message(F.text == "🏆 Топ")
async def top(message: Message):
    ensure_user(message.from_user)
    text, markup = top_view("money", 0, message.from_user.id)
    await message.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith("top:"))
async def top_callback(call: CallbackQuery):
    _, mode, page = call.data.split(":")
    ensure_user(call.from_user)
    await call.answer()
    if mode not in TOP_MODES:
        return
    text, markup = top_view(mode, int(page), call.from_user.id)
    await edit_or_send(call, text, markup)


# ---------- Новогодняя ёлка и кейсы ----------
TREE_COOLDOWN = 30 * 60  # подарок раз в 30 минут
TREE_MIN, TREE_MAX = 100, 15_000
CASE_CHANCE = 0.01  # 1% шанс получить кейс вместе с подарком
CASE_PRICE = 12_000
CASE_PRIZES = [(5_000, 65), (10_000, 30), (30_000, 8)]  # (монеты, вес)
LIMITED_WEIGHT = 1  # вес лимитированной машины
LIMITED_KEY = "car26"


def get_cases(uid: int) -> int:
    return db.execute("SELECT cases FROM users WHERE id=?", (uid,)).fetchone()[0]


def limited_owner_name():
    row = db.execute("SELECT owner_id FROM limited WHERE key=?", (LIMITED_KEY,)).fetchone()
    if not row:
        return None
    name = db.execute("SELECT name FROM users WHERE id=?", (row[0],)).fetchone()
    return name[0] if name else f"игрок {row[0]}"


def case_info_text() -> str:
    prizes = ", ".join(f"{fmt(p)} ({w}%)" for p, w in CASE_PRIZES)
    owner = limited_owner_name()
    if owner:
        limited = f"{LIMITED_CAR[0]} уже выбил игрок {owner}, больше такой нет."
    else:
        limited = f"{LIMITED_CAR[0]}: {LIMITED_WEIGHT}% (в единственном экземпляре)."
    return (
        f"🎁 Кейс стоит {fmt(CASE_PRICE)}.\n"
        f"Призы: {prizes}.\n🏆 Лимитка: {limited}\n\n"
        "Кейсы можно купить сразу пачкой (/buycase 25 или /buycase max) или получить с шансом 1% при сборе подарка с ёлки."
    )


def tree_markup(uid: int):
    rows = [[InlineKeyboardButton(text="🎄 Собрать подарок", callback_data="tree:collect")]]
    cases = get_cases(uid)
    if cases:
        open_row = [InlineKeyboardButton(text=f"🎁 Открыть ({cases})", callback_data="case:open:1")]
        if cases >= 10:
            open_row.append(InlineKeyboardButton(text="Открыть 10", callback_data="case:open:10"))
        if cases > 1:
            open_row.append(InlineKeyboardButton(text="Все", callback_data="case:open:all"))
        rows.append(open_row)
    rows.append(
        [
            InlineKeyboardButton(text=f"🛒 Кейс {fmt(CASE_PRICE)}: x1", callback_data="case:buy:1"),
            InlineKeyboardButton(text="x5", callback_data="case:buy:5"),
            InlineKeyboardButton(text="x10", callback_data="case:buy:10"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="x50", callback_data="case:buy:50"),
            InlineKeyboardButton(text="🛒 Максимум", callback_data="case:buy:max"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tree_collect(uid: int) -> str:
    last = db.execute("SELECT last_tree FROM users WHERE id=?", (uid,)).fetchone()[0]
    left = TREE_COOLDOWN - (time.time() - last)
    if left > 0:
        minutes, seconds = divmod(int(left), 60)
        return f"🎄 Подарков под ёлкой пока нет. Следующий через {minutes} мин {seconds} сек."
    reward = int(random.randint(TREE_MIN, TREE_MAX) * gift_mult(uid))
    db.execute("UPDATE users SET last_tree=? WHERE id=?", (time.time(), uid))
    add_balance(uid, reward)
    add_quest_progress(uid, "tree")
    text = f"🎄 Под ёлкой подарок: +{fmt(reward)}!"
    if random.random() < CASE_CHANCE * luck_mult(uid):
        db.execute("UPDATE users SET cases = cases + 1 WHERE id=?", (uid,))
        db.commit()
        text += "\n🎁 А ещё выпал кейс! Открой его кнопкой ниже или командой /case"
    level_up = add_xp(uid, XP_TREE)
    text += f"\nБаланс: {fmt(get_balance(uid))}\nСледующий подарок через 30 минут."
    return text + (f"\n\n{level_up}" if level_up else "")


CASE_BUY_LIMIT = 1000  # за одну покупку
CASE_XP_LIMIT = 20  # опыт засчитывается не больше чем за 20 кейсов за раз
MAX_WORDS = {"all", "max", "все", "всё", "макс"}


def parse_count(arg, maximum: int, default: int = 1) -> int:
    """Число из команды или кнопки; слова all/max/все означают «максимум»."""
    if not arg:
        return default
    if arg.lower() in MAX_WORDS:
        return maximum
    return int(arg) if arg.isdigit() else default


def buy_case(uid: int, qty: int = 1) -> str:
    balance = get_balance(uid)
    if qty < 1:
        if balance < CASE_PRICE:
            return f"Не хватает монет: кейс стоит {fmt(CASE_PRICE)}, у тебя {fmt(balance)}."
        return f"Можно купить от 1 до {CASE_BUY_LIMIT} кейсов за раз."
    qty = min(qty, CASE_BUY_LIMIT)
    cost = CASE_PRICE * qty
    if cost > balance:
        return f"Не хватает монет: кейсов x{qty} стоят {fmt(cost)}, у тебя {fmt(balance)}."
    add_balance(uid, -cost)
    db.execute("UPDATE users SET cases = cases + ? WHERE id=?", (qty, uid))
    db.commit()
    return (
        f"🛒 Куплено кейсов: {qty} за {fmt(cost)}.\n"
        f"Баланс: {fmt(get_balance(uid))}. Всего кейсов: {get_cases(uid)}"
    )


def open_cases(uid: int, qty: int = 1) -> str:
    have = get_cases(uid)
    if have < 1:
        return "У тебя нет кейсов.\n\n" + case_info_text()
    qty = max(1, min(qty, have))
    db.execute("UPDATE users SET cases = cases - ? WHERE id=?", (qty, uid))
    won, total, got_car = {}, 0, False
    for _ in range(qty):
        pool = [("coin", prize, weight) for prize, weight in CASE_PRIZES]
        if limited_owner_name() is None:
            pool.append(("car", LIMITED_ID, LIMITED_WEIGHT))
        kind, value, _ = random.choices(pool, weights=[w for _, _, w in pool])[0]
        if kind == "car":
            claimed = db.execute(
                "INSERT OR IGNORE INTO limited (key, owner_id) VALUES (?, ?)", (LIMITED_KEY, uid)
            ).rowcount
            if claimed:
                db.execute(
                    """INSERT INTO properties (user_id, prop_id, qty) VALUES (?, ?, 1)
                       ON CONFLICT(user_id, prop_id) DO UPDATE SET qty = qty + 1""",
                    (uid, LIMITED_ID),
                )
                got_car = True
                continue
            value = CASE_PRIZES[0][0]
        won[value] = won.get(value, 0) + 1
        total += value
    db.commit()
    if total:
        add_balance(uid, total)
    lines = [f"🎁 Открыто кейсов: {qty}"]
    if won:
        lines.append(", ".join(f"{fmt(p)} x{n}" for p, n in sorted(won.items())))
        lines.append(f"💰 Итого: +{fmt(total)}")
    if got_car:
        lines.append(
            f"🏆 НЕВЕРОЯТНО! Выпала {LIMITED_CAR[0]}!\n"
            "Такая машина существует в единственном экземпляре, и она теперь твоя. "
            "Ездишь по городам бесплатно."
        )
    add_quest_progress(uid, "case", qty)
    level_up = add_xp(uid, XP_CASE * min(qty, CASE_XP_LIMIT))
    lines.append(f"Баланс: {fmt(get_balance(uid))}. Кейсов осталось: {get_cases(uid)}")
    return "\n".join(lines) + (f"\n\n{level_up}" if level_up else "")


@dp.message(Command("tree"))
@dp.message(F.text == "🎄 Ёлка")
async def tree_cmd(message: Message):
    ensure_user(message.from_user)
    uid = message.from_user.id
    await message.answer(tree_collect(uid), reply_markup=tree_markup(uid))


@dp.message(Command("case"))
async def case_cmd(message: Message, command: CommandObject):
    ensure_user(message.from_user)
    uid = message.from_user.id
    qty = parse_count(first_arg(command), get_cases(uid))
    await message.answer(open_cases(uid, qty), reply_markup=tree_markup(uid))


@dp.message(Command("buycase"))
async def buycase_cmd(message: Message, command: CommandObject):
    ensure_user(message.from_user)
    uid = message.from_user.id
    affordable = min(get_balance(uid) // CASE_PRICE, CASE_BUY_LIMIT)
    qty = parse_count(first_arg(command), affordable)
    await message.answer(buy_case(uid, qty), reply_markup=tree_markup(uid))


@dp.callback_query(F.data == "tree:collect")
async def tree_callback(call: CallbackQuery):
    ensure_user(call.from_user)
    uid = call.from_user.id
    await call.answer()
    await call.message.answer(tree_collect(uid), reply_markup=tree_markup(uid))


@dp.callback_query(F.data.startswith("case:"))
async def case_callback(call: CallbackQuery):
    parts = call.data.split(":")
    action = parts[1]
    arg = parts[2] if len(parts) > 2 else "1"
    ensure_user(call.from_user)
    uid = call.from_user.id
    await call.answer()
    if action == "buy":
        affordable = min(get_balance(uid) // CASE_PRICE, CASE_BUY_LIMIT)
        text = buy_case(uid, parse_count(arg, affordable))
    elif action == "open":
        text = open_cases(uid, parse_count(arg, get_cases(uid)))
    else:
        return
    await call.message.answer(text, reply_markup=tree_markup(uid))


@dp.callback_query(F.data == "tree:case")  # кнопка из старых сообщений
async def old_case_callback(call: CallbackQuery):
    ensure_user(call.from_user)
    uid = call.from_user.id
    await call.answer()
    await call.message.answer(open_cases(uid, 1), reply_markup=tree_markup(uid))


# ---------- Профиль ----------
def owned_lines(uid: int, catalog: dict) -> str:
    mine = owned(uid)
    items = [f"{catalog[pid][0]} x{qty}" for pid, qty in mine.items() if pid in catalog]
    return ", ".join(items) if items else "нет"


def get_city(uid: int) -> str:
    return db.execute("SELECT city FROM users WHERE id=?", (uid,)).fetchone()[0]


@dp.message(Command("profile", "me", "level"))
@dp.message(F.text == "👤 Профиль")
async def profile_cmd(message: Message):
    user = message.from_user
    ensure_user(user)
    uid = user.id
    city_name, city_emoji = CITIES[get_city(uid)]
    text = (
        f"👤 {vip_name(uid, user.full_name)}\n"
        f"{level_text(uid)}\n\n"
        f"💰 Баланс: {fmt(get_balance(uid))}\n"
        f"💎 VIP: {VIP[vip_tier(uid)]['name'] if vip_tier(uid) else 'нет (/vip)'}\n"
        f"{admin_line(uid)}"
        f"⛏ Кирка: ур. {get_pickaxe(uid)}/{len(PICKAXE)}\n"
        f"📍 Город: {city_emoji} {city_name}\n"
        f"🎁 Кейсов: {get_cases(uid)}\n"
        f"🚗 Машины: {owned_lines(uid, {**CARS, LIMITED_ID: LIMITED_CAR})}\n"
        f"🏠 Дома: {owned_lines(uid, ESTATE)}\n"
        f"⛵ Яхты: {owned_lines(uid, YACHTS)}\n"
        f"🤖 Роботы: {owned_lines(uid, ROBOTS)}\n"
        f"🐾 Питомцы: {', '.join(PETS[k][0] for k in PETS if (pet_get(uid, k) or {}).get('alive')) or 'нет'}\n"
        f"🎒 Склад: {inv_summary(uid)}\n"
        f"📈 Доход: {fmt(hourly_income(uid))}/ч"
    )
    status = job_status_line(uid)
    if status:
        text += "\n" + status
    next_unlock = next((lvl for lvl in sorted(UNLOCKS) if lvl > get_level(uid)), None)
    if next_unlock:
        text += f"\n\n🔓 На {next_unlock} уровне откроется: {UNLOCKS[next_unlock]}"
    await message.answer(text)


# ---------- Карта и такси ----------
CITIES = {
    "ls": ("Лос-Сантос", "🌴"),
    "lv": ("Лас-Вентурас", "🎰"),
    "sf": ("Сан-Фиерро", "🌉"),
}
CITY_INFO = {
    "ls": "Лос-Сантос: пляжи, Гроув-стрит и бесконечные пробки.",
    "lv": "Лас-Вентурас: неоновые казино и пустыня вокруг.",
    "sf": "Сан-Фиерро: туман, крутые холмы и мост через залив.",
}
TAXI_PRICES = {
    frozenset(("ls", "sf")): 1_500,
    frozenset(("ls", "lv")): 2_500,
    frozenset(("sf", "lv")): 2_000,
}
CAR_TRIP_PRICE = 300  # поездка на собственной машине


def travel_option(uid: int, here: str, dest: str):
    """Возвращает (цена, способ): лимитка бесплатно, своя машина дёшево, иначе такси."""
    mine = owned(uid)
    if LIMITED_ID in mine:
        return 0, "🏆 на лимитированном суперкаре"
    if any(pid in CARS for pid in mine):
        return CAR_TRIP_PRICE, "🚗 на своей машине"
    return TAXI_PRICES[frozenset((here, dest))], "🚕 на такси"


def map_text(uid: int) -> str:
    here = get_city(uid)
    mark = {key: ("◉" if key == here else "○") for key in CITIES}
    art = (
        "┌─ САН-АНДРЕАС ──────────\n"
        f"│               {mark['lv']} Лас-Вентурас\n"
        "│           ╱\n"
        f"│  {mark['sf']} Сан-Фиерро\n"
        "│           ╲\n"
        "│             ╲\n"
        f"│    {mark['ls']} Лос-Сантос\n"
        "└────────────────────────"
    )
    name, emoji = CITIES[here]
    return (
        f"🗺 <b>Карта</b>\n<pre>{art}</pre>\n"
        f"📍 Ты в городе: {emoji} {name}\n{CITY_INFO[here]}\n\nКуда поедем? (◉ ты здесь)"
    )


def map_markup(uid: int):
    here = get_city(uid)
    rows = []
    for key, (name, emoji) in CITIES.items():
        if key == here:
            continue
        cost, how = travel_option(uid, here, key)
        price = fmt(cost) if cost else "бесплатно"
        rows.append(
            [InlineKeyboardButton(text=f"{how.split()[0]} {name}: {price}", callback_data=f"go:{key}")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command("map", "taxi"))
@dp.message(F.text == "🗺 Карта")
async def map_cmd(message: Message):
    ensure_user(message.from_user)
    uid = message.from_user.id
    await message.answer(map_text(uid), reply_markup=map_markup(uid), parse_mode="HTML")


@dp.callback_query(F.data.startswith("go:"))
async def go_callback(call: CallbackQuery):
    dest = call.data.split(":")[1]
    ensure_user(call.from_user)
    uid = call.from_user.id
    if dest not in CITIES:
        await call.answer()
        return
    here = get_city(uid)
    if dest == here:
        await call.answer("Ты уже в этом городе.", show_alert=True)
        return
    cost, how = travel_option(uid, here, dest)
    if cost > get_balance(uid):
        await call.answer(f"Не хватает монет: поездка стоит {fmt(cost)}.", show_alert=True)
        return
    await call.answer()
    if cost:
        add_balance(uid, -cost)
    db.execute("UPDATE users SET city=? WHERE id=?", (dest, uid))
    db.commit()
    name = CITIES[dest][0]
    await edit_or_send(call, f"{how.split()[0]} Едем в {name}...")
    await asyncio.sleep(2)
    add_quest_progress(uid, "taxi")
    level_up = add_xp(uid, XP_TAXI)
    price = fmt(cost) if cost else "бесплатно"
    text = (
        f"✅ Приехали в {name} {how[2:]}. Поездка: {price}.\n"
        f"Баланс: {fmt(get_balance(uid))}\n\n" + map_text(uid)
    )
    await call.message.answer(text, reply_markup=map_markup(uid), parse_mode="HTML")
    if level_up:
        await call.message.answer(level_up)


# ---------- Работы ----------
# ключ: (название, уровень, длительность смены в секундах, (мин. зарплата, макс. зарплата),
#        опыт за смену, бонус за наличие машины)
JOBS = {
    "factory": ("🏭 Завод", 1, 45, (200, 400), 10, False),
    "taxi": ("🚕 Таксист", 2, 90, (600, 1_100), 15, True),
    "garbage": ("🚛 Мусоровоз", 4, 150, (1_800, 3_000), 20, False),
    "trucker": ("🚚 Дальнобойщик", 5, 240, (5_000, 8_000), 30, True),
}
JOB_CAR_BONUS = 1.25  # +25% к зарплате такси и дальнобойщика, если есть машина
JOB_PREMIUM_CHANCE = 0.15  # шанс премии +50%
JOB_FLAVOR = {
    "factory": "Ты отработал смену на заводе.",
    "taxi": "Ты развёз пассажиров по городу.",
    "garbage": "Улицы города стали чище.",
    "trucker": "Груз доставлен точно в срок.",
}

db.execute(
    """CREATE TABLE IF NOT EXISTS jobs (
        user_id INTEGER PRIMARY KEY,
        job TEXT NOT NULL,
        ends REAL NOT NULL
    )"""
)
db.commit()

_job_tasks = set()  # чтобы фоновые уведомления не удалялись сборщиком мусора


def get_shift(uid: int):
    return db.execute("SELECT job, ends FROM jobs WHERE user_id=?", (uid,)).fetchone()


def has_car(uid: int) -> bool:
    return any(pid in CARS or pid == LIMITED_ID for pid in owned(uid))


def job_status_line(uid: int) -> str:
    shift = get_shift(uid)
    if not shift:
        return ""
    name = JOBS[shift[0]][0]
    left = int(shift[1] - time.time())
    if left > 0:
        return f"💼 На смене: {name}, ещё {left} сек."
    return f"💼 Смена закончена: {name}. Забери зарплату в /work"


def jobs_view(uid: int):
    level = get_level(uid)
    shift = get_shift(uid)
    lines = ["💼 Работа", f"⭐ Твой уровень: {level}"]
    status = job_status_line(uid)
    if status:
        lines.append("\n" + status)
    lines.append("")
    for name, need, duration, (low, high), _, car_bonus in JOBS.values():
        lock = f" 🔒 с {need} ур." if need > level else ""
        bonus = " (+25% с машиной)" if car_bonus else ""
        lines.append(f"{name}: {duration} сек, {fmt(low)}–{fmt(high)}{bonus}{lock}")
    lines.append("\nВыбери работу, дождись конца смены и забери зарплату.")
    rows = []
    if shift:
        rows.append([InlineKeyboardButton(text="💰 Забрать зарплату", callback_data="job:claim")])
    else:
        for key, (name, need, *_rest) in JOBS.items():
            label = f"Работать: {name}" if need <= level else f"🔒 {name} (с {need} ур.)"
            rows.append([InlineKeyboardButton(text=label, callback_data=f"job:start:{key}")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def notify_shift_end(target: Message, uid: int, delay: float):
    await asyncio.sleep(delay + 1)
    shift = get_shift(uid)
    if shift and shift[1] <= time.time():
        try:
            await target.answer(
                f"✅ Смена закончена: {JOBS[shift[0]][0]}. Забирай зарплату!",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="💰 Забрать зарплату", callback_data="job:claim")]
                    ]
                ),
            )
        except Exception:
            pass


@dp.message(Command("work", "job"))
@dp.message(F.text == "💼 Работа")
async def work_cmd(message: Message):
    ensure_user(message.from_user)
    text, markup = jobs_view(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith("job:start:"))
async def job_start(call: CallbackQuery):
    key = call.data.split(":")[2]
    ensure_user(call.from_user)
    uid = call.from_user.id
    if key not in JOBS:
        await call.answer()
        return
    name, need, duration, *_rest = JOBS[key]
    if get_level(uid) < need:
        await call.answer(f"🔒 {name} доступна с {need} уровня.", show_alert=True)
        return
    if get_shift(uid):
        await call.answer("Ты уже на смене. Сначала забери зарплату.", show_alert=True)
        return
    db.execute(
        "INSERT OR REPLACE INTO jobs (user_id, job, ends) VALUES (?, ?, ?)",
        (uid, key, time.time() + duration),
    )
    db.commit()
    await call.answer(f"Смена началась: {name}")
    text, markup = jobs_view(uid)
    await edit_or_send(call, text, markup)
    task = asyncio.create_task(notify_shift_end(call.message, uid, duration))
    _job_tasks.add(task)
    task.add_done_callback(_job_tasks.discard)


@dp.callback_query(F.data == "job:claim")
async def job_claim(call: CallbackQuery):
    ensure_user(call.from_user)
    uid = call.from_user.id
    shift = get_shift(uid)
    if not shift:
        await call.answer("Ты сейчас не на смене.", show_alert=True)
        return
    key, ends = shift
    left = ends - time.time()
    if left > 0:
        await call.answer(f"Смена ещё идёт: осталось {int(left) + 1} сек.", show_alert=True)
        return
    name, _, _, (low, high), xp, car_bonus = JOBS[key]
    db.execute("DELETE FROM jobs WHERE user_id=?", (uid,))
    db.commit()
    pay = random.randint(low, high)
    notes = []
    if car_bonus and has_car(uid):
        pay = int(pay * JOB_CAR_BONUS)
        notes.append("🚗 +25% за машину")
    if random.random() < JOB_PREMIUM_CHANCE * luck_mult(uid):
        pay = int(pay * 1.5)
        notes.append("⭐ Премия +50%")
    if salary_mult(uid) > 1:
        pay = int(pay * salary_mult(uid))
        notes.append(f"{VIP[vip_tier(uid)]['icon']} VIP: +{int(perk(uid, 'salary') * 100)}% к зарплате")
    add_balance(uid, pay)
    add_quest_progress(uid, "shifts")
    level_up = add_xp(uid, xp)
    await call.answer()
    text = f"✅ {JOB_FLAVOR[key]}\n💰 Зарплата: {fmt(pay)}"
    if notes:
        text += "\n" + "\n".join(notes)
    text += f"\nОпыт: +{xp}\nБаланс: {fmt(get_balance(uid))}"
    if level_up:
        text += "\n\n" + level_up
    _, markup = jobs_view(uid)
    await call.message.answer(text, reply_markup=markup)


# ---------- Ежедневные задания ----------
# ключ: (описание, сколько нужно сделать, награда, с какого уровня)
QUESTS = {
    "tree": ("🎄 Собрать подарок с ёлки", 3, 2_000, 1),
    "shifts": ("💼 Отработать смены", 3, 2_500, 1),
    "taxi": ("🗺 Съездить в другой город", 2, 3_000, 1),
    "buy": ("🛒 Купить что-нибудь в магазине", 1, 3_000, 1),
    "games": ("🎰 Сыграть в казино", 5, 3_000, 2),
    "case": ("🎁 Открыть кейс", 1, 4_000, 2),
    "mine": ("⛏ Сходить в шахту", 1, 2_500, 1),
    "farm": ("🌾 Собрать урожай на ферме", 6, 2_500, 1),
}
QUESTS_PER_DAY = 3
QUEST_XP = 10
ALL_DONE_BONUS = 5_000

db.execute(
    """CREATE TABLE IF NOT EXISTS quests (
        user_id INTEGER NOT NULL,
        day TEXT NOT NULL,
        quest TEXT NOT NULL,
        progress INTEGER NOT NULL DEFAULT 0,
        claimed INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, day, quest)
    )"""
)
db.commit()


def today_key() -> str:
    """Новый день начинается по московскому времени (UTC+3)."""
    return datetime.now(timezone(timedelta(hours=3))).strftime("%Y-%m-%d")


def ensure_quests(uid: int) -> str:
    """Выдаёт 3 задания на сегодня, если их ещё нет. Возвращает ключ дня."""
    day = today_key()
    has = db.execute(
        "SELECT 1 FROM quests WHERE user_id=? AND day=? LIMIT 1", (uid, day)
    ).fetchone()
    if has:
        return day
    db.execute("DELETE FROM quests WHERE user_id=?", (uid,))  # старые дни не нужны
    level = get_level(uid)
    eligible = [key for key, (_, _, _, need) in QUESTS.items() if need <= level]
    for key in random.sample(eligible, min(QUESTS_PER_DAY, len(eligible))):
        db.execute("INSERT INTO quests (user_id, day, quest) VALUES (?, ?, ?)", (uid, day, key))
    db.commit()
    return day


def add_quest_progress(uid: int, key: str, amount: int = 1):
    day = ensure_quests(uid)
    db.execute(
        "UPDATE quests SET progress = MIN(progress + ?, ?) "
        "WHERE user_id=? AND day=? AND quest=? AND claimed=0",
        (amount, QUESTS[key][1], uid, day, key),
    )
    db.commit()


def quests_view(uid: int):
    day = ensure_quests(uid)
    rows = db.execute(
        "SELECT quest, progress, claimed FROM quests WHERE user_id=? AND day=?", (uid, day)
    ).fetchall()
    lines = ["📋 Задания на сегодня (обновятся в полночь по Москве)\n"]
    buttons = []
    for key, progress, claimed in rows:
        title, goal, reward, _ = QUESTS[key]
        if claimed:
            mark = "✅"
        elif progress >= goal:
            mark = "🎁"
            buttons.append(
                [
                    InlineKeyboardButton(
                        text=f"🎁 Забрать {fmt(reward)}: {title}", callback_data=f"q:claim:{key}"
                    )
                ]
            )
        else:
            mark = "⬜"
        lines.append(f"{mark} {title}: {progress}/{goal}, награда {fmt(reward)}")
    if rows and all(claimed for _, _, claimed in rows):
        lines.append(f"\n🏆 Все задания выполнены! На сегодня всё, бонус {fmt(ALL_DONE_BONUS)} получен.")
    else:
        lines.append(f"\nЗа все задания сразу: бонус {fmt(ALL_DONE_BONUS)} и +{QUEST_XP} опыта за каждое.")
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


@dp.message(Command("quests", "tasks"))
@dp.message(F.text == "📋 Задания")
async def quests_cmd(message: Message):
    ensure_user(message.from_user)
    text, markup = quests_view(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith("q:claim:"))
async def quest_claim(call: CallbackQuery):
    key = call.data.split(":")[2]
    ensure_user(call.from_user)
    uid = call.from_user.id
    day = ensure_quests(uid)
    row = db.execute(
        "SELECT progress, claimed FROM quests WHERE user_id=? AND day=? AND quest=?",
        (uid, day, key),
    ).fetchone()
    if key not in QUESTS or not row:
        await call.answer("Это задание уже недоступно.", show_alert=True)
        return
    _, goal, reward, _ = QUESTS[key]
    if row[1]:
        await call.answer("Награда уже получена.", show_alert=True)
        return
    if row[0] < goal:
        await call.answer("Задание ещё не выполнено.", show_alert=True)
        return
    db.execute(
        "UPDATE quests SET claimed=1 WHERE user_id=? AND day=? AND quest=?", (uid, day, key)
    )
    db.commit()
    add_balance(uid, reward)
    notes = [f"🎁 Награда: {fmt(reward)}"]
    left = db.execute(
        "SELECT COUNT(*) FROM quests WHERE user_id=? AND day=? AND claimed=0", (uid, day)
    ).fetchone()[0]
    if left == 0:
        add_balance(uid, ALL_DONE_BONUS)
        notes.append(f"🏆 Все задания выполнены! Бонус: {fmt(ALL_DONE_BONUS)}")
    level_up = add_xp(uid, QUEST_XP)
    await call.answer("\n".join(notes)[:190], show_alert=True)
    text, markup = quests_view(uid)
    await edit_or_send(call, text, markup)
    if level_up:
        await call.message.answer(level_up)


# ---------- Склад, рынок, питомцы ----------
RESOURCES = {
    "scrap": ("🔩 Металлолом", 12),
    "coal": ("🪨 Уголь", 30),
    "iron": ("⛓ Железо", 90),
    "gold": ("🥇 Золото", 400),
    "diamond": ("💎 Алмаз", 2_000),
    "egg": ("🥚 Яйцо", 40),
    "truffle": ("🍄 Трюфель", 120),
    "scale": ("🐲 Чешуя", 400),
    "feather": ("🪶 Перо", 250),
    "wheat": ("🌾 Пшеница", 15),
    "cotton": ("🧶 Хлопок", 45),
    "flax": ("🪢 Лён", 100),
    "fabric": ("🧵 Редкая ткань", 5_000),
}
# вид: (название, цена, металлолома в час при полной сытости/воде/ласке, ключ корма)
PETS = {
    "chicken": ("🐔 Курица", 3_000, 5, "grain"),
    "pig": ("🐖 Свинья", 5_000, 7, "veggies"),
    "dragon": ("🐉 Дракон", 7_000, 9, "meat"),
    "ptero": ("🦖 Птеродактиль", 10_000, 14, "fish"),
}
FEEDS = {"grain": "🌾 Зерно", "veggies": "🥕 Овощи", "meat": "🥩 Мясо", "fish": "🐟 Рыба"}
FEED_PRICE = 300
PET_FOOD_SPAN = 10 * 3600  # без еды 10 часов питомец умирает
PET_WATER_SPAN = 6 * 3600  # вода заканчивается за 6 часов
PET_LOVE_SPAN = 8 * 3600  # ласка заканчивается за 8 часов
PET_STEP = 300
PET_WARN_LEFT = 2 * 3600  # предупреждаем за 2 часа до голодной смерти
# Свой товар питомца: вид -> (ресурс, штук в час при полном уходе)
PET_PRODUCTS = {
    "chicken": ("egg", 0.5),
    "pig": ("truffle", 0.3),
    "dragon": ("scale", 0.2),
    "ptero": ("feather", 0.25),
}
PET_LEVEL_CARE = [0, 10, 30, 60, 100]  # очки ухода для уровней 1..5
PET_MAX_LEVEL = 5
PET_LEVEL_BONUS = 0.10  # +10% к добыче за каждый уровень выше первого
CARE_POINTS = {"feed": 2, "water": 1, "love": 1}
CARE_THRESHOLD = 0.7  # ухаживать можно, когда потребность ниже 70%

db.execute(
    """CREATE TABLE IF NOT EXISTS inventory (
        user_id INTEGER NOT NULL,
        item TEXT NOT NULL,
        qty INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, item)
    )"""
)
db.execute(
    """CREATE TABLE IF NOT EXISTS pets (
        user_id INTEGER NOT NULL,
        kind TEXT NOT NULL,
        last_fed REAL NOT NULL,
        last_water REAL NOT NULL,
        last_love REAL NOT NULL,
        last_settle REAL NOT NULL,
        stash REAL NOT NULL DEFAULT 0,
        alive INTEGER NOT NULL DEFAULT 1,
        warned INTEGER NOT NULL DEFAULT 0,
        note TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (user_id, kind)
    )"""
)
for _col in ("care INTEGER NOT NULL DEFAULT 0", "stash2 REAL NOT NULL DEFAULT 0"):
    try:
        db.execute(f"ALTER TABLE pets ADD COLUMN {_col}")
    except sqlite3.OperationalError:
        pass
db.execute(
    """CREATE TABLE IF NOT EXISTS mines (
        user_id INTEGER PRIMARY KEY,
        state TEXT NOT NULL
    )"""
)
db.commit()


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def inv_get(uid: int, item: str) -> int:
    row = db.execute("SELECT qty FROM inventory WHERE user_id=? AND item=?", (uid, item)).fetchone()
    return row[0] if row else 0


def inv_add(uid: int, item: str, qty: int):
    db.execute(
        """INSERT INTO inventory (user_id, item, qty) VALUES (?, ?, ?)
           ON CONFLICT(user_id, item) DO UPDATE SET qty = qty + excluded.qty""",
        (uid, item, qty),
    )
    db.commit()


def inv_take(uid: int, item: str, qty: int) -> bool:
    if qty < 1 or inv_get(uid, item) < qty:
        return False
    db.execute("UPDATE inventory SET qty = qty - ? WHERE user_id=? AND item=?", (qty, uid, item))
    db.commit()
    return True


def inv_summary(uid: int) -> str:
    parts = [f"{RESOURCES[k][0]} x{inv_get(uid, k)}" for k in RESOURCES if inv_get(uid, k)]
    return ", ".join(parts) if parts else "пусто"


def market_price(item: str) -> int:
    """Цена сырья меняется каждый день (от -20% до +25% к базовой)."""
    rnd = random.Random(f"{today_key()}:{item}")
    return max(1, int(RESOURCES[item][1] * rnd.uniform(0.8, 1.25)))


def market_view(uid: int):
    lines = ["🛒 Рынок", "Цены на сырьё меняются каждый день.\n", "📦 Цены сегодня и твой склад:"]
    rows = []
    total = 0
    for key, (name, _) in RESOURCES.items():
        qty, price = inv_get(uid, key), market_price(key)
        lines.append(f"{name}: {fmt(price)} за шт. (у тебя: {qty})")
        if qty:
            total += qty * price
            rows.append([btn(f"Продать {name} x{qty} = {fmt(qty * price)}", f"m:sell:{key}")])
    if total:
        rows.append([btn(f"💰 Продать всё = {fmt(total)}", "m:all")])
    have = ", ".join(f"{FEEDS[k]} x{inv_get(uid, 'feed_' + k)}" for k in FEEDS if inv_get(uid, "feed_" + k))
    lines.append(f"\n🐾 Корм для питомцев: {fmt(FEED_PRICE)} за порцию.")
    lines.append(f"Твой корм: {have or 'нет'}")
    lines.append(
        f"🧨 Динамит: {fmt(DYNAMITE_PRICE)} (у тебя: {inv_get(uid, 'dynamite')}). "
        "В шахте открывает 3 безопасные клетки."
    )
    for key, name in FEEDS.items():
        rows.append(
            [btn(f"Купить {name} — {fmt(FEED_PRICE)}", f"m:buy:{key}:1"), btn("x5", f"m:buy:{key}:5")]
        )
    rows.append([btn(f"🧨 Динамит — {fmt(DYNAMITE_PRICE)}", "m:buy:dyn:1"), btn("x5", "m:buy:dyn:5")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def sell_item(uid: int, item: str) -> str:
    qty = inv_get(uid, item)
    if not qty:
        return "У тебя нечего продавать."
    total = qty * market_price(item)
    inv_take(uid, item, qty)
    add_balance(uid, total)
    return f"💰 Продано: {RESOURCES[item][0]} x{qty} за {fmt(total)}. Баланс: {fmt(get_balance(uid))}"


@dp.message(Command("market", "inventory"))
@dp.message(F.text == "🛒 Рынок")
async def market_cmd(message: Message):
    ensure_user(message.from_user)
    text, markup = market_view(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith("m:"))
async def market_callback(call: CallbackQuery):
    parts = call.data.split(":")
    ensure_user(call.from_user)
    uid = call.from_user.id
    action = parts[1]
    if action == "sell" and parts[2] in RESOURCES:
        result = sell_item(uid, parts[2])
    elif action == "all":
        sold = [sell_item(uid, key) for key in RESOURCES if inv_get(uid, key)]
        result = "\n".join(sold) if sold else "У тебя нечего продавать."
    elif action == "buy" and parts[2] == "dyn":
        qty = int(parts[3])
        cost = DYNAMITE_PRICE * qty
        if cost > get_balance(uid):
            result = f"Не хватает монет: нужно {fmt(cost)}."
        else:
            add_balance(uid, -cost)
            inv_add(uid, "dynamite", qty)
            result = f"🛒 Куплено: 🧨 Динамит x{qty} за {fmt(cost)}."
    elif action == "buy" and parts[2] in FEEDS:
        qty = int(parts[3])
        cost = FEED_PRICE * qty
        if cost > get_balance(uid):
            result = f"Не хватает монет: нужно {fmt(cost)}."
        else:
            add_balance(uid, -cost)
            inv_add(uid, "feed_" + parts[2], qty)
            result = f"🛒 Куплено: {FEEDS[parts[2]]} x{qty} за {fmt(cost)}."
    else:
        await call.answer()
        return
    await call.answer(result[:190], show_alert=True)
    text, markup = market_view(uid)
    await edit_or_send(call, text, markup)


# ---------- Питомцы ----------
def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def pet_get(uid: int, kind: str):
    row = db.execute(
        "SELECT last_fed, last_water, last_love, last_settle, stash, alive, warned, note, care, stash2 "
        "FROM pets WHERE user_id=? AND kind=?",
        (uid, kind),
    ).fetchone()
    if not row:
        return None
    keys = ("fed", "water", "love", "settle", "stash", "alive", "warned", "note", "care", "stash2")
    return dict(zip(keys, row))


def pet_level(care: int) -> int:
    level = 1
    for i, need in enumerate(PET_LEVEL_CARE, start=1):
        if care >= need:
            level = i
    return min(level, PET_MAX_LEVEL)


def add_care(uid: int, kind: str, points: int) -> str:
    """Очки ухода повышают уровень питомца. Возвращает текст, если уровень вырос."""
    pet = pet_get(uid, kind)
    old_level = pet_level(pet["care"])
    new_care = pet["care"] + points
    db.execute("UPDATE pets SET care=? WHERE user_id=? AND kind=?", (new_care, uid, kind))
    db.commit()
    new_level = pet_level(new_care)
    if new_level > old_level:
        return f"\n⭐ Питомец {PETS[kind][0]} вырос до {new_level} уровня! Добыча +{int(PET_LEVEL_BONUS * 100)}%."
    return ""


def pet_needs(pet: dict, t: float):
    """Сытость, вода и ласка (0..1) в момент t."""
    return (
        _clamp(1 - (t - pet["fed"]) / PET_FOOD_SPAN),
        _clamp(1 - (t - pet["water"]) / PET_WATER_SPAN),
        _clamp(1 - (t - pet["love"]) / PET_LOVE_SPAN),
    )


def pet_settle(uid: int, kind: str):
    """Начисляет металлолом и товар питомца. Возвращает 'alive', 'died', 'dead' или None."""
    pet = pet_get(uid, kind)
    if not pet:
        return None
    if not pet["alive"]:
        return "dead"
    now = time.time()
    death = pet["fed"] + PET_FOOD_SPAN
    end = min(now, death)
    rate = PETS[kind][2]
    product_rate = PET_PRODUCTS[kind][1]
    level_mult = 1 + PET_LEVEL_BONUS * (pet_level(pet["care"]) - 1)
    t, scrap, product = pet["settle"], 0.0, 0.0
    while t < end:
        seg = min(t + PET_STEP, end)
        food, water, love = pet_needs(pet, (t + seg) / 2)
        part = (food + water + love) / 3 * level_mult * (seg - t) / 3600
        scrap += rate * part
        product += product_rate * part
        t = seg
    stash, stash2 = pet["stash"] + scrap, pet["stash2"] + product
    if now >= death:
        db.execute(
            "UPDATE pets SET alive=0, stash=?, stash2=?, last_settle=?, note=? WHERE user_id=? AND kind=?",
            (stash, stash2, death, "погиб от голода", uid, kind),
        )
        db.commit()
        return "died"
    db.execute(
        "UPDATE pets SET stash=?, stash2=?, last_settle=? WHERE user_id=? AND kind=?",
        (stash, stash2, now, uid, kind),
    )
    db.commit()
    return "alive"


def pet_buy(user, kind: str) -> str:
    uid = user.id
    ensure_user(user)
    name, price, _, _ = PETS[kind]
    pet_settle(uid, kind)
    pet = pet_get(uid, kind)
    if pet and pet["alive"]:
        return f"У тебя уже есть {name}."
    if price > get_balance(uid):
        return f"Не хватает монет: {name} стоит {fmt(price)}."
    add_balance(uid, -price)
    now = time.time()
    db.execute("DELETE FROM pets WHERE user_id=? AND kind=?", (uid, kind))
    db.execute(
        "INSERT INTO pets (user_id, kind, last_fed, last_water, last_love, last_settle) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (uid, kind, now, now, now, now),
    )
    db.commit()
    add_quest_progress(uid, "buy")
    level_up = add_xp(uid, XP_BUY)
    text = (
        f"✅ Куплено: {name} за {fmt(price)}.\n"
        f"Корм: {FEEDS[PETS[kind][3]]} (чужой корм убьёт питомца!). "
        "Корми, пои и гладь его, тогда он добывает металлолом."
    )
    return text + (f"\n\n{level_up}" if level_up else "")


def pet_care(uid: int, kind: str, action: str) -> str:
    if pet_settle(uid, kind) != "alive":
        return "Питомец уже не жив."
    pet = pet_get(uid, kind)
    _, water, love = pet_needs(pet, time.time())
    need = water if action == "water" else love
    name = PETS[kind][0]
    if need >= CARE_THRESHOLD:
        what = "в воде" if action == "water" else "в ласке"
        return f"Питомец {name} пока не нуждается {what} ({int(need * 100)}%)."
    column = "last_water" if action == "water" else "last_love"
    db.execute(f"UPDATE pets SET {column}=? WHERE user_id=? AND kind=?", (time.time(), uid, kind))
    db.commit()
    base = f"💧 Питомец напоён: {name}." if action == "water" else f"🤗 Питомец обласкан: {name}."
    return base + add_care(uid, kind, CARE_POINTS[action])


def pet_feed(uid: int, kind: str, feed_key: str) -> str:
    if feed_key not in FEEDS or pet_settle(uid, kind) != "alive":
        return "Питомец уже не жив."
    name = PETS[kind][0]
    if feed_key != PETS[kind][3]:  # чужой корм убивает
        if not inv_take(uid, "feed_" + feed_key, 1):
            return "У тебя нет такого корма. Купи на рынке: /market"
        db.execute(
            "UPDATE pets SET alive=0, note=? WHERE user_id=? AND kind=?",
            (f"погиб от чужого корма ({FEEDS[feed_key]})", uid, kind),
        )
        db.commit()
        return f"💀 Питомец {name} погиб: {FEEDS[feed_key]} не его корм!"
    pet = pet_get(uid, kind)
    food = pet_needs(pet, time.time())[0]
    if food >= CARE_THRESHOLD:
        return f"Питомец {name} ещё сыт ({int(food * 100)}%). Корм не потрачен."
    if not inv_take(uid, "feed_" + feed_key, 1):
        return "У тебя нет такого корма. Купи на рынке: /market"
    db.execute(
        "UPDATE pets SET last_fed=?, warned=0 WHERE user_id=? AND kind=?", (time.time(), uid, kind)
    )
    db.commit()
    return f"🍖 Питомец накормлен: {name} ({FEEDS[feed_key]})." + add_care(uid, kind, CARE_POINTS["feed"])


def pets_collect(uid: int) -> str:
    got = {}
    for kind in PETS:
        pet_settle(uid, kind)
        pet = pet_get(uid, kind)
        if not pet:
            continue
        scrap, product = int(pet["stash"]), int(pet["stash2"])
        if scrap:
            got["scrap"] = got.get("scrap", 0) + scrap
            db.execute("UPDATE pets SET stash = stash - ? WHERE user_id=? AND kind=?", (scrap, uid, kind))
        if product:
            item = PET_PRODUCTS[kind][0]
            got[item] = got.get(item, 0) + product
            db.execute("UPDATE pets SET stash2 = stash2 - ? WHERE user_id=? AND kind=?", (product, uid, kind))
    db.commit()
    if not got:
        return "Пока нечего собирать: добыча копится, пока питомцы сыты, напоены и обласканы."
    for item, qty in got.items():
        inv_add(uid, item, qty)
    return f"📦 Собрано: {haul_text(got)}. Продай на рынке (/market)."


def pets_view(uid: int):
    lines = ["🐾 Питомцы", "Добывают металлолом и свой товар, растут в уровне от ухода.\n"]
    rows, stash_total = [], 0
    now = time.time()
    for kind, (name, price, rate, feed) in PETS.items():
        pet_settle(uid, kind)
        pet = pet_get(uid, kind)
        emoji = name.split()[0]
        if pet and pet["alive"]:
            food, water, love = pet_needs(pet, now)
            left_h = max(0, pet["fed"] + PET_FOOD_SPAN - now) / 3600
            level = pet_level(pet["care"])
            product, product_rate = PET_PRODUCTS[kind]
            stash_total += int(pet["stash"]) + int(pet["stash2"])
            next_care = f"{pet['care']}/{PET_LEVEL_CARE[level]}" if level < PET_MAX_LEVEL else "макс"
            lines.append(
                f"{name}, ур. {level} (ухода {next_care})\n"
                f"Добывает: 🔩 {rate}/ч, {RESOURCES[product][0]} {product_rate}/ч\n"
                f"🍖 {int(food * 100)}%  💧 {int(water * 100)}%  🤗 {int(love * 100)}%\n"
                f"📦 Накоплено: 🔩 {int(pet['stash'])}, {RESOURCES[product][0]} {int(pet['stash2'])}\n"
                f"⏳ Голодная смерть через {left_h:.1f} ч. Корм: {FEEDS[feed]}"
            )
            rows.append(
                [btn(f"🍖 {emoji}", f"pet:fm:{kind}"), btn(f"💧 {emoji}", f"pet:w:{kind}"), btn(f"🤗 {emoji}", f"pet:l:{kind}")]
            )
        else:
            if pet:
                lines.append(f"☠️ {name}: {pet['note']}")
            rows.append([btn(f"Купить {name} — {fmt(price)}", f"pet:buy:{kind}")])
    if stash_total:
        rows.insert(0, [btn(f"📦 Забрать добычу ({stash_total})", "pet:collect")])
    lines.append(
        "\n🍖 покормить (только своим кормом!), 💧 напоить, 🤗 погладить. "
        "Уход засчитывается, когда потребность ниже 70%. Корм: /market"
    )
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command("pets", "pet"))
@dp.message(F.text == "🐾 Питомцы")
async def pets_cmd(message: Message):
    ensure_user(message.from_user)
    text, markup = pets_view(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith("pet:"))
async def pet_callback(call: CallbackQuery):
    parts = call.data.split(":")
    ensure_user(call.from_user)
    uid = call.from_user.id
    action = parts[1]
    kind = parts[2] if len(parts) > 2 else ""
    if action not in ("collect", "back") and kind not in PETS:
        await call.answer()
        return
    if action == "fm":  # меню выбора корма
        pet_settle(uid, kind)
        pet = pet_get(uid, kind)
        if not pet or not pet["alive"]:
            await call.answer("Питомец не жив.", show_alert=True)
            return
        owned_feeds = [(k, inv_get(uid, "feed_" + k)) for k in FEEDS if inv_get(uid, "feed_" + k)]
        if not owned_feeds:
            await call.answer("У тебя нет корма. Купи на рынке: /market", show_alert=True)
            return
        await call.answer()
        text = (
            f"🍖 Чем кормить {PETS[kind][0]}?\n"
            f"⚠️ Его корм: {FEEDS[PETS[kind][3]]}. Любой другой корм убьёт питомца!"
        )
        rows = [[btn(f"{FEEDS[k]} (x{q})", f"pet:feed:{kind}:{k}")] for k, q in owned_feeds]
        rows.append([btn("⬅️ Назад", "pet:back")])
        await edit_or_send(call, text, InlineKeyboardMarkup(inline_keyboard=rows))
        return
    if action == "feed":
        result = pet_feed(uid, kind, parts[3])
    elif action == "w":
        result = pet_care(uid, kind, "water")
    elif action == "l":
        result = pet_care(uid, kind, "love")
    elif action == "buy":
        result = pet_buy(call.from_user, kind)
    elif action == "collect":
        result = pets_collect(uid)
    else:
        result = ""
    await call.answer(result[:190] if result else None, show_alert=bool(result))
    text, markup = pets_view(uid)
    await edit_or_send(call, text, markup)
    if len(result) > 190:
        await call.message.answer(result)


async def pet_watcher():
    """Раз в 10 минут: предупреждает о голоде и сообщает о смерти питомцев."""
    while True:
        await asyncio.sleep(600)
        try:
            for uid, kind in db.execute("SELECT user_id, kind FROM pets WHERE alive=1").fetchall():
                state = pet_settle(uid, kind)
                name = PETS[kind][0]
                if state == "died":
                    await bot.send_message(uid, f"☠️ Питомец {name} погиб от голода. Купить нового: /pets")
                    continue
                pet = pet_get(uid, kind)
                left = pet["fed"] + PET_FOOD_SPAN - time.time()
                if pet and left < PET_WARN_LEFT and not pet["warned"]:
                    db.execute("UPDATE pets SET warned=1 WHERE user_id=? AND kind=?", (uid, kind))
                    db.commit()
                    await bot.send_message(
                        uid,
                        f"⚠️ Питомец {name} голоден! Он погибнет через {int(left // 60)} мин. "
                        f"Покорми его: {FEEDS[PETS[kind][3]]} (/pets)",
                    )
        except Exception as e:
            print("pet_watcher:", e)


# ---------- Шахта ----------
MINE_SIZE = 16  # поле 4x4
MINE_COLLAPSES = 3
MINE_EMPTY = 4
MINE_COOLDOWN = 5 * 60
XP_MINE = 8
ORES = [("coal", 50), ("iron", 30), ("gold", 15), ("diamond", 5)]
CELL_EMOJI = {
    "coal": "🪨", "iron": "⛓", "gold": "🥇", "diamond": "💎", "empty": "⬛", "collapse": "💥",
}


def mine_new(uid: int) -> dict:
    level = get_pickaxe(uid)
    collapses, rare = PICKAXE[level][1], PICKAXE[level][2] * luck_mult(uid)
    weights = [w * rare if ore in ("gold", "diamond") else w for ore, w in ORES]
    ores = random.choices([o for o, _ in ORES], weights=weights, k=MINE_SIZE - collapses - MINE_EMPTY)
    cells = ["collapse"] * collapses + ["empty"] * MINE_EMPTY + ores
    random.shuffle(cells)
    return {"cells": cells, "open": [False] * MINE_SIZE, "haul": {}}


def mine_load(uid: int):
    row = db.execute("SELECT state FROM mines WHERE user_id=?", (uid,)).fetchone()
    return json.loads(row[0]) if row else None


def mine_save(uid: int, state: dict):
    db.execute("INSERT OR REPLACE INTO mines (user_id, state) VALUES (?, ?)", (uid, json.dumps(state)))
    db.commit()


def mine_delete(uid: int):
    db.execute("DELETE FROM mines WHERE user_id=?", (uid,))
    db.commit()


def haul_text(haul: dict) -> str:
    parts = [f"{RESOURCES[k][0]} x{q}" for k, q in haul.items() if q]
    return ", ".join(parts) if parts else "пока пусто"


def mine_view(state: dict, final: bool = False, uid: int = 0):
    haul_value = sum(market_price(k) * q for k, q in state["haul"].items())
    lines = [
        "⛏ Шахта",
        f"Открыто {sum(state['open'])}/{MINE_SIZE}. Обвалов на поле: {state['cells'].count('collapse')}. "
        "Попадёшь на обвал, и вся добыча потеряна.",
        f"🎒 Добыча: {haul_text(state['haul'])} (≈ {fmt(haul_value)})",
    ]
    rows = []
    for r in range(4):
        row = []
        for c in range(4):
            i = r * 4 + c
            if state["open"][i] or final:
                row.append(btn(CELL_EMOJI[state["cells"][i]], "mine:x"))
            else:
                row.append(btn("❓", f"mine:{i}"))
        rows.append(row)
    if not final:
        dynamite = inv_get(uid, "dynamite") if uid else 0
        if dynamite:
            rows.append([btn(f"🧨 Динамит ({dynamite}): открыть 3 безопасные клетки", "mine:dyn")])
        rows.append([btn("🚪 Выйти с добычей", "mine:exit")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def mine_finish(uid: int, state: dict, collapsed: bool, cleared: bool = False) -> str:
    mine_delete(uid)
    add_quest_progress(uid, "mine")
    level_up = add_xp(uid, XP_MINE)
    if collapsed:
        text = f"💥 ОБВАЛ! Вся добыча потеряна: {haul_text(state['haul'])}."
    else:
        for item, qty in state["haul"].items():
            if qty:
                inv_add(uid, item, qty)
        value = sum(market_price(k) * q for k, q in state["haul"].items())
        head = "🏆 Шахта зачищена! " if cleared else "🚪 Ты вышел из шахты. "
        text = f"{head}Добыча: {haul_text(state['haul'])} (≈ {fmt(value)}). Продай на рынке: /market"
    return text + (f"\n\n{level_up}" if level_up else "")


@dp.message(Command("mine"))
@dp.message(F.text == "⛏ Шахта")
async def mine_cmd(message: Message):
    ensure_user(message.from_user)
    uid = message.from_user.id
    state = mine_load(uid)
    if state:
        text, markup = mine_view(state, uid=uid)
        await message.answer("Ты уже в шахте:\n\n" + text, reply_markup=markup)
        return
    last = db.execute("SELECT last_mine FROM users WHERE id=?", (uid,)).fetchone()[0]
    left = MINE_COOLDOWN * mine_cd_mult(uid) - (time.time() - last)
    if left > 0:
        minutes, seconds = divmod(int(left), 60)
        await message.answer(f"⛏ Шахта на отдыхе. Открытие через {minutes} мин {seconds} сек.")
        return
    state = mine_new(uid)
    mine_save(uid, state)
    db.execute("UPDATE users SET last_mine=? WHERE id=?", (time.time(), uid))
    db.commit()
    text, markup = mine_view(state, uid=uid)
    await message.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith("mine:"))
async def mine_callback(call: CallbackQuery):
    arg = call.data.split(":")[1]
    ensure_user(call.from_user)
    uid = call.from_user.id
    if arg == "x":
        await call.answer()
        return
    state = mine_load(uid)
    if not state:
        await call.answer("Ты не в шахте. Открой её: /mine", show_alert=True)
        return
    if arg == "dyn":
        if inv_get(uid, "dynamite") < 1:
            await call.answer("У тебя нет динамита. Купи на рынке: /market", show_alert=True)
            return
        inv_take(uid, "dynamite", 1)
        await call.answer("🧨 Бабах!")
        safe = [i for i, c in enumerate(state["cells"]) if c != "collapse" and not state["open"][i]]
        for i in random.sample(safe, min(3, len(safe))):
            state["open"][i] = True
            cell = state["cells"][i]
            if cell != "empty":
                state["haul"][cell] = state["haul"].get(cell, 0) + 1
        if sum(state["open"]) >= MINE_SIZE - state["cells"].count("collapse"):
            await edit_or_send(call, mine_finish(uid, state, collapsed=False, cleared=True))
            return
        mine_save(uid, state)
        text, markup = mine_view(state, uid=uid)
        await edit_or_send(call, text, markup)
        return
    await call.answer()
    if arg == "exit":
        await edit_or_send(call, mine_finish(uid, state, collapsed=False))
        return
    i = int(arg)
    if state["open"][i]:
        return
    state["open"][i] = True
    cell = state["cells"][i]
    if cell == "collapse":
        board, markup = mine_view(state, final=True)
        text = mine_finish(uid, state, collapsed=True)
        await edit_or_send(call, text + "\n\n" + board, markup)
        return
    if cell != "empty":
        state["haul"][cell] = state["haul"].get(cell, 0) + 1
    if sum(state["open"]) >= MINE_SIZE - state["cells"].count("collapse"):  # все безопасные клетки открыты
        await edit_or_send(call, mine_finish(uid, state, collapsed=False, cleared=True))
        return
    mine_save(uid, state)
    text, markup = mine_view(state, uid=uid)
    await edit_or_send(call, text, markup)


# ---------- Гонки ----------
CAR_POWER = {21: 1, 22: 2, 23: 4, 24: 6, LIMITED_ID: 9}
RACE_LAPS = 3
RACE_JOIN_SECONDS = 60
RACE_MAX_PLAYERS = 6
RACE_FEE = 0.05  # 5% призового фонда сгорает
XP_RACE = 10
RACES = {}  # chat_id -> набор участников
NPC_NAMES = ["🤖 Гонщик Макс", "🤖 Гонщик Рик", "🤖 Гонщица Зара"]
RACE_HELP = (
    "🏁 Гонки: нужна хотя бы одна машина (/cars). Чем лучше машина, тем выше шанс, но удача тоже решает.\n\n"
    "В группе: добавь бота в чат с друзьями и напиши /race 100. Откроется набор участников, "
    "ставки собираются в призовой фонд, победитель забирает его (минус 5%).\n"
    "В личных сообщениях: /race 100 запускает заезд против ботов."
)


def best_car(uid: int):
    options = [(CAR_POWER[pid], ITEMS[pid][0]) for pid in owned(uid) if pid in CAR_POWER]
    return max(options) if options else None


def lobby_text(lobby: dict) -> str:
    lines = [f"🏁 Уличная гонка! Ставка: {fmt(lobby['bet'])} с каждого\n"]
    for i, (name, _, car) in enumerate(lobby["players"].values(), 1):
        lines.append(f"{i}. {name} — {car}")
    lines.append(
        f"\nУчастников: {len(lobby['players'])}/{RACE_MAX_PLAYERS}. "
        f"Старт через {RACE_JOIN_SECONDS} сек или по кнопке хозяина."
    )
    return "\n".join(lines)


def lobby_markup(lobby: dict):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn(f"🏎 Участвовать ({fmt(lobby['bet'])})", "race:join")],
            [btn("🚦 Старт (хозяин)", "race:start")],
        ]
    )


async def safe_edit(msg, text: str, markup=None):
    try:
        await msg.edit_text(text, reply_markup=markup)
    except Exception:
        pass


async def run_race(msg: Message, players: dict, bet: int):
    totals = {uid: 0.0 for uid in players}
    order = list(players)
    for lap in range(1, RACE_LAPS + 1):
        for uid, (_, power, _) in players.items():
            totals[uid] += power + random.uniform(0, 8)
        order = sorted(players, key=lambda u: totals[u], reverse=True)
        lines = [f"🏁 Круг {lap}/{RACE_LAPS}\n"]
        for place, uid in enumerate(order, 1):
            name, _, car = players[uid]
            lines.append(f"{place}. {name} ({car}): {int(totals[uid])} оч.")
        await safe_edit(msg, "\n".join(lines))
        if lap < RACE_LAPS:
            await asyncio.sleep(2)
    winner = order[0]
    prize = int(bet * len(players) * (1 - RACE_FEE))
    if winner > 0:
        add_balance(winner, prize)
    await safe_edit(
        msg, "\n".join(lines) + f"\n\n🏆 Победитель: {players[winner][0]}! Приз: {fmt(prize)}"
    )
    for uid in players:
        if uid > 0:
            level_up = add_xp_capped(uid, XP_RACE)
            if level_up:
                await msg.answer(f"{players[uid][0]}:\n{level_up}")


async def start_lobby(chat_id: int):
    lobby = RACES.pop(chat_id, None)
    if not lobby or not lobby["open"]:
        return
    lobby["open"] = False
    if len(lobby["players"]) < 2:
        for uid in lobby["players"]:
            add_balance(uid, lobby["bet"])
        await safe_edit(lobby["msg"], "🏁 Гонка отменена: не нашлось соперников. Ставки возвращены.")
        return
    await run_race(lobby["msg"], lobby["players"], lobby["bet"])


async def race_timer(chat_id: int, lobby: dict):
    await asyncio.sleep(RACE_JOIN_SECONDS)
    if RACES.get(chat_id) is lobby:
        await start_lobby(chat_id)


@dp.message(Command("race"))
@dp.message(F.text == "🏁 Гонки")
async def race_cmd(message: Message, command: CommandObject = None):
    user = message.from_user
    ensure_user(user)
    uid = user.id
    arg = first_arg(command) if command else None
    if not arg:
        await message.answer(RACE_HELP)
        return
    car = best_car(uid)
    if not car:
        await message.answer("Для гонок нужна машина. Купи её в автосалоне: /cars")
        return
    bet, err = check_bet(user, arg)
    if err:
        await message.answer(err)
        return
    power, car_name = car
    if message.chat.type == "private":  # заезд против ботов
        add_balance(uid, -bet)
        players = {uid: (vip_name(uid, user.full_name), power, car_name)}
        for i, npc in enumerate(NPC_NAMES, 1):
            players[-i] = (npc, random.randint(1, 6), "🚗")
        msg = await message.answer("🏁 Заезд начинается...")
        await run_race(msg, players, bet)
        return
    chat_id = message.chat.id
    if chat_id in RACES:
        await message.answer("В этом чате уже идёт набор на гонку.")
        return
    add_balance(uid, -bet)
    lobby = {"bet": bet, "host": uid, "open": True, "players": {uid: (vip_name(uid, user.full_name), power, car_name)}}
    lobby["msg"] = await message.answer(lobby_text(lobby), reply_markup=lobby_markup(lobby))
    RACES[chat_id] = lobby
    task = asyncio.create_task(race_timer(chat_id, lobby))
    _job_tasks.add(task)
    task.add_done_callback(_job_tasks.discard)


@dp.callback_query(F.data == "race:join")
async def race_join(call: CallbackQuery):
    chat_id = call.message.chat.id
    lobby = RACES.get(chat_id)
    if not lobby or not lobby["open"]:
        await call.answer("Набор на гонку уже закончен.", show_alert=True)
        return
    user = call.from_user
    ensure_user(user)
    uid = user.id
    if uid in lobby["players"]:
        await call.answer("Ты уже участвуешь.", show_alert=True)
        return
    car = best_car(uid)
    if not car:
        await call.answer("Нужна машина. Купи в автосалоне: /cars", show_alert=True)
        return
    if lobby["bet"] > get_balance(uid):
        await call.answer("Не хватает монет на ставку.", show_alert=True)
        return
    add_balance(uid, -lobby["bet"])
    lobby["players"][uid] = (vip_name(uid, user.full_name), car[0], car[1])
    await call.answer("Ты в гонке!")
    await safe_edit(lobby["msg"], lobby_text(lobby), lobby_markup(lobby))
    if len(lobby["players"]) >= RACE_MAX_PLAYERS:
        await start_lobby(chat_id)


@dp.callback_query(F.data == "race:start")
async def race_start(call: CallbackQuery):
    chat_id = call.message.chat.id
    lobby = RACES.get(chat_id)
    if not lobby or not lobby["open"]:
        await call.answer("Набор на гонку уже закончен.", show_alert=True)
        return
    if call.from_user.id != lobby["host"]:
        await call.answer("Стартовать может только хозяин гонки.", show_alert=True)
        return
    if len(lobby["players"]) < 2:
        await call.answer("Нужен хотя бы один соперник.", show_alert=True)
        return
    await call.answer()
    await start_lobby(chat_id)


# ---------- Топ 100 ----------
TOP_LIMIT = 100
TOP_PAGE = 20
TOP_MODES = {"money": ("💰 Богатство", "balance"), "level": ("⭐ Уровень", "xp")}


def top_rows(mode: str):
    column = TOP_MODES[mode][1]
    return db.execute(
        f"SELECT id, name, balance, xp, vip FROM users "
        f"WHERE id NOT IN (SELECT user_id FROM bans) "
        f"ORDER BY {column} DESC, id LIMIT {TOP_LIMIT}"
    ).fetchall()


def top_view(mode: str, page: int, uid: int):
    rows = top_rows(mode)
    pages = max(1, -(-len(rows) // TOP_PAGE))
    page = max(0, min(page, pages - 1))
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = [f"🏆 Топ {TOP_LIMIT}: {TOP_MODES[mode][0]} (стр. {page + 1}/{pages})\n"]
    for place, (row_id, name, balance, xp, vip) in enumerate(rows[page * TOP_PAGE:(page + 1) * TOP_PAGE], page * TOP_PAGE + 1):
        value = fmt(balance) if mode == "money" else f"ур. {level_for_xp(xp)} ({xp} оп.)"
        icons = " ".join(i for i in (admin_icon(row_id), VIP[vip]["icon"] if vip in VIP else "") if i)
        icon = f"{icons} " if icons else ""
        lines.append(f"{medals.get(place, f'{place}.')} {icon}{name[:22]} — {value}")
    column = TOP_MODES[mode][1]
    mine = db.execute(
        f"SELECT COUNT(*) + 1 FROM users WHERE id NOT IN (SELECT user_id FROM bans) "
        f"AND {column} > (SELECT {column} FROM users WHERE id=?)",
        (uid,),
    ).fetchone()[0]
    lines.append(f"\n📍 Твоё место: {mine}")
    mode_row = [
        btn(("• " if key == mode else "") + title, f"top:{key}:0") for key, (title, _) in TOP_MODES.items()
    ]
    nav = []
    if page > 0:
        nav.append(btn("◀️ Назад", f"top:{mode}:{page - 1}"))
    if page < pages - 1:
        nav.append(btn("Вперёд ▶️", f"top:{mode}:{page + 1}"))
    keyboard = [mode_row] + ([nav] if nav else [])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=keyboard)


# ---------- Уровни админки (1-5) ----------
# Каждый следующий уровень включает всё, что есть у предыдущих.
ADMIN_MAX = 5
ADMIN_DAILY_BONUS = 3000  # с 1 уровня: ежедневные монеты
ADMIN_LEVELS = {
    1: {"icon": "", "perks": "каждый день 3 000 🪙 (/adminbonus)"},
    2: {"icon": "🛡", "perks": "подсветка 🛡 возле ника"},
    3: {"icon": "⚔️", "perks": "выдача монет (/addmoney), подсветка ⚔️"},
    4: {"icon": "🧪", "perks": "бета-тест (/beta), подсветка 🧪"},
    5: {"icon": "🔱", "perks": "все возможности: баны, VIP, опыт, назначение админов, подсветка 🔱"},
}


def admin_level(uid: int) -> int:
    """Уровень админки 0-5. Владельцы из ADMIN_IDS всегда имеют 5-й."""
    if uid in ADMIN_IDS:
        return ADMIN_MAX
    row = db.execute("SELECT admin_level FROM users WHERE id=?", (uid,)).fetchone()
    return max(0, min(row[0], ADMIN_MAX)) if row else 0


def admin_icon(uid: int) -> str:
    return ADMIN_LEVELS[admin_level(uid)]["icon"] if admin_level(uid) else ""


def can_give_money(uid: int) -> bool:
    return admin_level(uid) >= 3


def is_beta(uid: int) -> bool:
    return admin_level(uid) >= 4


def is_full_admin(uid: int) -> bool:
    return admin_level(uid) >= ADMIN_MAX


def admin_line(uid: int) -> str:
    level = admin_level(uid)
    return f"🛠 Админка: {level} ур.\n" if level else ""


def admin_levels_text() -> str:
    return "\n".join(f"{lvl} ур. — {info['perks']}" for lvl, info in ADMIN_LEVELS.items())


@dp.message(Command("admin"))
async def admin_cmd(message: Message):
    ensure_user(message.from_user)
    level = admin_level(message.from_user.id)
    if not level:
        await message.answer("У тебя нет админки.")
        return
    text = f"🛠 Твоя админка: {level} ур.\n\nУровни:\n{admin_levels_text()}"
    if level >= 5:
        text += "\n\nНазначить: /setadmin ID уровень (0 — снять). Список: /admins"
    await message.answer(text)


@dp.message(Command("adminbonus", "abonus"))
async def adminbonus_cmd(message: Message):
    ensure_user(message.from_user)
    uid = message.from_user.id
    if admin_level(uid) < 1:
        await message.answer("⛔ Бонус доступен с 1 уровня админки.")
        return
    last = db.execute("SELECT last_admin_daily FROM users WHERE id=?", (uid,)).fetchone()[0]
    left = DAILY_COOLDOWN - (time.time() - last)
    if left > 0:
        h, m = int(left // 3600), int(left % 3600 // 60)
        await message.answer(f"⏳ Админ-бонус уже получен. Следующий через {h} ч {m} мин.")
        return
    db.execute("UPDATE users SET last_admin_daily=? WHERE id=?", (time.time(), uid))
    new = add_balance(uid, ADMIN_DAILY_BONUS)
    await message.answer(f"🛠 Админ-бонус {fmt(ADMIN_DAILY_BONUS)}! Баланс: {fmt(new)}")


@dp.message(Command("beta"))
async def beta_cmd(message: Message):
    ensure_user(message.from_user)
    if not is_beta(message.from_user.id):
        await message.answer("🧪 Бета-тест доступен с 4 уровня админки.")
        return
    await message.answer(
        "🧪 Ты бета-тестер: новые функции будут открываться тебе раньше остальных.\n"
        "Сейчас бета-функций нет."
    )


@dp.message(Command("admins"))
async def admins_cmd(message: Message):
    ensure_user(message.from_user)
    if admin_level(message.from_user.id) < 1:
        await message.answer("⛔ Команда только для администраторов.")
        return
    rows = db.execute(
        "SELECT id, name, admin_level FROM users WHERE admin_level > 0 ORDER BY admin_level DESC, id"
    ).fetchall()
    lines = [f"{lvl} ур. — {name} ({uid})" for uid, name, lvl in rows]
    lines += [f"5 ур. — владелец ({uid})" for uid in sorted(ADMIN_IDS)]
    await message.answer("🛠 Администраторы:\n" + "\n".join(lines) if lines else "Админов нет.")


@dp.message(Command("setadmin"))
async def setadmin_cmd(message: Message, command: CommandObject):
    uid = message.from_user.id
    if admin_level(uid) < ADMIN_MAX:
        await message.answer("⛔ Команда только для администратора 5 уровня.")
        return
    usage = (
        "Как пользоваться:\n"
        "/setadmin ID уровень — уровень от 1 до 5, 0 снимает админку\n"
        "/setadmin уровень — ответом на сообщение игрока\n"
        "5 уровень выдают и снимают только владельцы бота (ADMIN_IDS)."
    )
    args = command.args.split() if command.args else []
    reply = message.reply_to_message
    try:
        if reply and reply.from_user and not reply.from_user.is_bot and len(args) == 1:
            target, name, level = reply.from_user.id, reply.from_user.full_name, int(args[0])
        elif len(args) == 2:
            target, level = int(args[0]), int(args[1])
            name = f"Игрок {target}"
        else:
            await message.answer(usage)
            return
    except ValueError:
        await message.answer(usage)
        return
    if not 0 <= level <= ADMIN_MAX:
        await message.answer(usage)
        return
    if target in ADMIN_IDS:
        await message.answer("Владелец бота всегда имеет 5 уровень, его не изменить.")
        return
    if uid not in ADMIN_IDS and (level == ADMIN_MAX or admin_level(target) == ADMIN_MAX):
        await message.answer("⛔ 5 уровень выдают и снимают только владельцы бота.")
        return
    ensure_user_id(target, name, update_name=bool(reply))
    db.execute("UPDATE users SET admin_level=? WHERE id=?", (level, target))
    db.commit()
    if level:
        await message.answer(f"✅ Игроку {target}: админка {level} ур.\n{ADMIN_LEVELS[level]['perks']}")
    else:
        await message.answer(f"✅ У игрока {target} снята админка.")


# ---------- Блокировка игроков ----------
db.execute(
    """CREATE TABLE IF NOT EXISTS bans (
        user_id INTEGER PRIMARY KEY,
        reason TEXT NOT NULL DEFAULT '',
        ts REAL NOT NULL
    )"""
)
db.commit()


def ban_info(uid: int):
    return db.execute("SELECT reason FROM bans WHERE user_id=?", (uid,)).fetchone()


class BanMiddleware(BaseMiddleware):
    """Не пускает забаненных игроков ни к командам, ни к кнопкам."""

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user and not is_full_admin(user.id):
            info = ban_info(user.id)
            if info is not None:
                reason = f" Причина: {info[0]}" if info[0] else ""
                text = f"⛔ Ты заблокирован в этом боте.{reason}"
                try:
                    if isinstance(event, CallbackQuery):
                        await event.answer(text, show_alert=True)
                    else:
                        await event.answer(text)
                except Exception:
                    pass
                return None
        return await handler(event, data)


dp.message.outer_middleware(BanMiddleware())
dp.callback_query.outer_middleware(BanMiddleware())


@dp.message(Command("ban"))
async def ban_cmd(message: Message, command: CommandObject):
    if not is_full_admin(message.from_user.id):
        await message.answer("⛔ Команда только для администратора 5 уровня.")
        return
    usage = "Как пользоваться:\n/ban ID причина\n/ban причина (ответом на сообщение игрока)\n/unban ID — разбанить\n/banlist — список"
    args = command.args.split() if command.args else []
    reply = message.reply_to_message
    try:
        if reply and reply.from_user and not reply.from_user.is_bot:
            target, reason = reply.from_user.id, " ".join(args)
        elif args:
            target, reason = int(args[0]), " ".join(args[1:])
        else:
            await message.answer(usage)
            return
    except ValueError:
        await message.answer(usage)
        return
    if admin_level(target) >= 1:
        await message.answer("Нельзя забанить администратора.")
        return
    db.execute(
        "INSERT OR REPLACE INTO bans (user_id, reason, ts) VALUES (?, ?, ?)",
        (target, reason[:200], time.time()),
    )
    db.commit()
    shown = f" Причина: {reason}" if reason else ""
    await message.answer(f"⛔ Игрок {target} забанен.{shown}")


@dp.message(Command("unban"))
async def unban_cmd(message: Message, command: CommandObject):
    if not is_full_admin(message.from_user.id):
        await message.answer("⛔ Команда только для администратора 5 уровня.")
        return
    args = command.args.split() if command.args else []
    reply = message.reply_to_message
    try:
        if reply and reply.from_user and not reply.from_user.is_bot:
            target = reply.from_user.id
        elif args:
            target = int(args[0])
        else:
            await message.answer("Как пользоваться: /unban ID")
            return
    except ValueError:
        await message.answer("Как пользоваться: /unban ID")
        return
    if ban_info(target) is None:
        await message.answer(f"Игрок {target} не в бане.")
        return
    db.execute("DELETE FROM bans WHERE user_id=?", (target,))
    db.commit()
    await message.answer(f"✅ Игрок {target} разбанен.")


@dp.message(Command("banlist"))
async def banlist_cmd(message: Message):
    if not is_full_admin(message.from_user.id):
        await message.answer("⛔ Команда только для администратора 5 уровня.")
        return
    rows = db.execute(
        "SELECT b.user_id, b.reason, u.name FROM bans b LEFT JOIN users u ON u.id = b.user_id "
        "ORDER BY b.ts DESC LIMIT 50"
    ).fetchall()
    if not rows:
        await message.answer("Список банов пуст.")
        return
    lines = [f"{uid} ({name or 'неизвестно'})" + (f": {reason}" if reason else "") for uid, reason, name in rows]
    await message.answer("⛔ Забаненные игроки:\n" + "\n".join(lines))


# ---------- Ферма ----------
FARM_PLOTS = 6
# культура: (название, цена семян, секунд до урожая)
FARM_CROPS = {
    "wheat": ("🌾 Пшеница", 20, 180),
    "cotton": ("🧶 Хлопок", 60, 300),
    "flax": ("🪢 Лён", 150, 480),
}
FARM_YIELD = (2, 4)  # штук с грядки
RARE_FABRIC_CHANCE = 0.03  # 3% найти редкую ткань при сборе урожая
XP_FARM = 2

db.execute(
    """CREATE TABLE IF NOT EXISTS farm (
        user_id INTEGER NOT NULL,
        plot INTEGER NOT NULL,
        crop TEXT NOT NULL,
        ready REAL NOT NULL,
        PRIMARY KEY (user_id, plot)
    )"""
)
db.commit()


def farm_state(uid: int) -> dict:
    rows = db.execute("SELECT plot, crop, ready FROM farm WHERE user_id=?", (uid,)).fetchall()
    return {plot: (crop, ready) for plot, crop, ready in rows}


def fmt_clock(seconds: float) -> str:
    minutes, secs = divmod(int(max(0, seconds)), 60)
    return f"{minutes}:{secs:02d}"


def farm_view(uid: int):
    state, now = farm_state(uid), time.time()
    lines = [
        "🌾 Ферма",
        f"Сажай культуры, жди урожай и собирай. С каждой грядки {int(RARE_FABRIC_CHANCE * 100)}% шанс найти "
        f"{RESOURCES['fabric'][0]} (сегодня на рынке: {fmt(market_price('fabric'))}).",
        "",
    ]
    for key, (name, cost, grow) in FARM_CROPS.items():
        lines.append(f"{name}: семена {fmt(cost)}, растёт {fmt_clock(grow)} мин, урожай {FARM_YIELD[0]}–{FARM_YIELD[1]} шт.")
    lines.append(f"\n🧵 Редкой ткани у тебя: {inv_get(uid, 'fabric')}")
    cells = []
    for plot in range(FARM_PLOTS):
        if plot in state:
            crop, ready = state[plot]
            emoji = FARM_CROPS[crop][0].split()[0]
            if ready <= now:
                cells.append(btn(f"✅ {emoji} собрать", f"farm:h:{plot}"))
            else:
                cells.append(btn(f"⏳ {emoji} {fmt_clock(ready - now)}", f"farm:w:{plot}"))
        else:
            cells.append(btn("🟫 Посадить", f"farm:p:{plot}"))
    rows = [cells[i:i + 2] for i in range(0, FARM_PLOTS, 2)]
    rows.append([btn("🧺 Собрать всё", "farm:all"), btn("🔄 Обновить", "farm:r")])
    rows.append(
        [btn(f"{name.split()[0]} на все: {fmt(cost)}", f"farm:fill:{key}") for key, (name, cost, _) in FARM_CROPS.items()]
    )
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def farm_harvest(uid: int, plots):
    state, now = farm_state(uid), time.time()
    got, fabric, done = {}, 0, 0
    for plot in plots:
        if plot in state and state[plot][1] <= now:
            crop = state[plot][0]
            got[crop] = got.get(crop, 0) + random.randint(*FARM_YIELD)
            if random.random() < RARE_FABRIC_CHANCE * luck_mult(uid):
                fabric += 1
            db.execute("DELETE FROM farm WHERE user_id=? AND plot=?", (uid, plot))
            done += 1
    db.commit()
    for item, qty in got.items():
        inv_add(uid, item, qty)
    if fabric:
        inv_add(uid, "fabric", fabric)
    level_up = ""
    if done:
        add_quest_progress(uid, "farm", done)
        level_up = add_xp(uid, XP_FARM * done)
    return done, got, fabric, level_up


def farm_plant(uid: int, plot: int, crop: str) -> bool:
    cost, grow = FARM_CROPS[crop][1], FARM_CROPS[crop][2]
    add_balance(uid, -cost)
    db.execute(
        "INSERT OR REPLACE INTO farm (user_id, plot, crop, ready) VALUES (?, ?, ?, ?)",
        (uid, plot, crop, time.time() + grow),
    )
    db.commit()
    return True


@dp.message(Command("farm"))
@dp.message(F.text == "🌾 Ферма")
async def farm_cmd(message: Message):
    ensure_user(message.from_user)
    text, markup = farm_view(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith("farm:"))
async def farm_callback(call: CallbackQuery):
    parts = call.data.split(":")
    action = parts[1]
    ensure_user(call.from_user)
    uid = call.from_user.id
    state, now = farm_state(uid), time.time()
    if action == "w":
        plot = int(parts[2])
        left = state[plot][1] - now if plot in state else 0
        await call.answer(f"Ещё растёт: осталось {fmt_clock(left)}", show_alert=True)
        return
    if action == "p":  # меню выбора культуры
        plot = int(parts[2])
        if plot in state:
            await call.answer("Грядка занята.", show_alert=True)
            return
        await call.answer()
        rows = [
            [btn(f"{name} — семена {fmt(cost)}", f"farm:plant:{plot}:{key}")]
            for key, (name, cost, _) in FARM_CROPS.items()
        ]
        rows.append([btn("⬅️ Назад", "farm:r")])
        await edit_or_send(call, "🌱 Что посадить на эту грядку?", InlineKeyboardMarkup(inline_keyboard=rows))
        return
    if action == "plant":
        plot, crop = int(parts[2]), parts[3]
        if crop not in FARM_CROPS or plot in state or not 0 <= plot < FARM_PLOTS:
            await call.answer("Нельзя посадить сюда.", show_alert=True)
        elif FARM_CROPS[crop][1] > get_balance(uid):
            await call.answer(f"Не хватает монет: семена стоят {fmt(FARM_CROPS[crop][1])}.", show_alert=True)
        else:
            farm_plant(uid, plot, crop)
            await call.answer("Посажено!")
    elif action == "fill":
        crop = parts[2]
        if crop not in FARM_CROPS:
            await call.answer()
            return
        empty = [p for p in range(FARM_PLOTS) if p not in state]
        affordable = min(len(empty), get_balance(uid) // FARM_CROPS[crop][1])
        if not empty:
            await call.answer("Свободных грядок нет.", show_alert=True)
        elif affordable < 1:
            await call.answer("Не хватает монет на семена.", show_alert=True)
        else:
            for plot in empty[:affordable]:
                farm_plant(uid, plot, crop)
            await call.answer(f"Посажено грядок: {affordable}")
    elif action in ("h", "all"):
        plots = [int(parts[2])] if action == "h" else list(range(FARM_PLOTS))
        done, got, fabric, level_up = farm_harvest(uid, plots)
        if not done:
            await call.answer("Урожай ещё не созрел.", show_alert=True)
        else:
            await call.answer(f"Собрано грядок: {done}. {haul_text(got)}"[:190], show_alert=True)
            if fabric:
                await call.message.answer(
                    f"🧵 РЕДКАЯ ТКАНЬ! Ты нашёл её на ферме: x{fabric}. Продай на рынке (/market) "
                    f"за {fmt(market_price('fabric') * fabric)}."
                )
            if level_up:
                await call.message.answer(level_up)
    else:
        await call.answer()
    text, markup = farm_view(uid)
    await edit_or_send(call, text, markup)


@dp.message(Command("wheel"))
async def wheel_cmd(message: Message, command: CommandObject):
    await run_game(message, message.from_user, "wheel", first_arg(command) or "")


# ---------- VIP ----------
# coins: цена в монетах, stars: цена в Telegram Stars; остальное: бонусы (доли: 0.15 = +15%)
VIP = {
    "titan": {"name": "🔆 Титан VIP", "icon": "🔆", "coins": 20_000, "stars": 0},
    "premium": {
        "name": "💎 Премиум VIP", "icon": "💎", "coins": 35_000, "stars": 0,
        "salary": 0.15, "luck": 0.03,
    },
    "add": {
        "name": "👑 ADD VIP", "icon": "👑", "coins": 0, "stars": 15,
        "salary": 0.30, "luck": 0.06, "gift": 0.25, "mine_cd": 0.5,
    },
}
VIP_ORDER = ["titan", "premium", "add"]

db.execute(
    """CREATE TABLE IF NOT EXISTS payments (
        charge_id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        amount INTEGER NOT NULL,
        payload TEXT NOT NULL,
        ts REAL NOT NULL
    )"""
)
db.commit()


def vip_tier(uid: int) -> str:
    row = db.execute("SELECT vip FROM users WHERE id=?", (uid,)).fetchone()
    return row[0] if row and row[0] in VIP else ""


def perk(uid: int, key: str) -> float:
    tier = vip_tier(uid)
    return VIP[tier].get(key, 0.0) if tier else 0.0


def salary_mult(uid: int) -> float:
    return 1 + perk(uid, "salary")


def luck_mult(uid: int) -> float:
    """Удача: множитель шансов редких находок (ткань, кейс с ёлки, руда). На казино не влияет."""
    return 1 + perk(uid, "luck")


def gift_mult(uid: int) -> float:
    return 1 + perk(uid, "gift")


def mine_cd_mult(uid: int) -> float:
    return 1 - perk(uid, "mine_cd")


def vip_name(uid: int, name: str) -> str:
    tier = vip_tier(uid)
    icons = " ".join(i for i in (admin_icon(uid), VIP[tier]["icon"] if tier else "") if i)
    return f"{icons} {name}" if icons else name


def vip_rank(tier: str) -> int:
    return VIP_ORDER.index(tier) if tier in VIP_ORDER else -1


def vip_perks_text(key: str) -> str:
    v = VIP[key]
    parts = [f"подсветка имени {v['icon']} в топе, гонках и профиле"]
    if v.get("salary"):
        parts.append(f"+{int(v['salary'] * 100)}% к зарплате")
    if v.get("luck"):
        parts.append(
            f"+{int(v['luck'] * 100)}% к удаче (редкие находки: ткань, кейс с ёлки, руда; на казино не влияет)"
        )
    if v.get("gift"):
        parts.append(f"+{int(v['gift'] * 100)}% к подаркам ёлки и ежедневному бонусу")
    if v.get("mine_cd"):
        parts.append("шахта восстанавливается в 2 раза быстрее")
    return "• " + "\n• ".join(parts)


def vip_view(uid: int):
    tier = vip_tier(uid)
    lines = ["💎 VIP-статусы", f"Твой статус: {VIP[tier]['name'] if tier else 'нет'}\n"]
    rows = []
    for key in VIP_ORDER:
        v = VIP[key]
        price = f"{v['stars']} ⭐ Telegram Stars" if v["stars"] else fmt(v["coins"])
        lines.append(f"{v['name']} — {price}\n{vip_perks_text(key)}\n")
        if vip_rank(tier) >= vip_rank(key):
            continue
        if v["stars"]:
            rows.append([btn(f"⭐ Купить {v['name']} — {v['stars']} Stars", "vip:stars")])
        else:
            rows.append([btn(f"Купить {v['name']} — {fmt(v['coins'])}", f"vip:buy:{key}")])
    lines.append("Статусы выдаются навсегда. Выше статус заменяет ниже.")
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def buy_vip(user, key: str) -> str:
    uid = user.id
    ensure_user(user)
    if key not in VIP or VIP[key]["stars"]:
        return "Этот статус покупается не за монеты."
    if vip_rank(vip_tier(uid)) >= vip_rank(key):
        return "У тебя уже есть этот или более высокий статус."
    cost = VIP[key]["coins"]
    if cost > get_balance(uid):
        return f"Не хватает монет: {VIP[key]['name']} стоит {fmt(cost)}."
    add_balance(uid, -cost)
    db.execute("UPDATE users SET vip=? WHERE id=?", (key, uid))
    db.commit()
    return f"🎉 Куплено: {VIP[key]['name']}!\n{vip_perks_text(key)}"


@dp.message(Command("vip"))
@dp.message(F.text == "💎 VIP")
async def vip_cmd(message: Message):
    ensure_user(message.from_user)
    text, markup = vip_view(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@dp.callback_query(F.data.startswith("vip:"))
async def vip_callback(call: CallbackQuery):
    parts = call.data.split(":")
    ensure_user(call.from_user)
    uid = call.from_user.id
    if parts[1] == "buy":
        result = buy_vip(call.from_user, parts[2])
        await call.answer(result[:190], show_alert=True)
        text, markup = vip_view(uid)
        await edit_or_send(call, text, markup)
        if len(result) > 190:
            await call.message.answer(result)
    elif parts[1] == "stars":
        if vip_rank(vip_tier(uid)) >= vip_rank("add"):
            await call.answer("У тебя уже есть ADD VIP.", show_alert=True)
            return
        if call.message.chat.type != "private":
            await call.answer("Оплата Stars работает в личных сообщениях с ботом. Открой /vip там.", show_alert=True)
            return
        await call.answer()
        stars = VIP["add"]["stars"]
        await call.message.answer_invoice(
            title="👑 ADD VIP",
            description="Навсегда: подсветка, +30% к зарплате, +6% к удаче, +25% к подаркам, быстрая шахта.",
            payload="vip_add",
            currency="XTR",
            prices=[LabeledPrice(label="ADD VIP", amount=stars)],
            provider_token="",
        )
    else:
        await call.answer()


@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    ok = (
        query.invoice_payload == "vip_add"
        and query.currency == "XTR"
        and query.total_amount == VIP["add"]["stars"]
        and ban_info(query.from_user.id) is None
    )
    await query.answer(ok=ok, error_message=None if ok else "Покупка сейчас недоступна.")


@dp.message(F.successful_payment)
async def successful_payment(message: Message):
    pay = message.successful_payment
    user = message.from_user
    ensure_user(user)
    if (
        pay.invoice_payload != "vip_add"
        or pay.currency != "XTR"
        or pay.total_amount != VIP["add"]["stars"]
    ):
        await message.answer("Платёж получен, но не распознан. Напиши администратору.")
        return
    added = db.execute(
        "INSERT OR IGNORE INTO payments (charge_id, user_id, amount, payload, ts) VALUES (?, ?, ?, ?, ?)",
        (pay.telegram_payment_charge_id, user.id, pay.total_amount, pay.invoice_payload, time.time()),
    ).rowcount
    db.commit()
    if not added:
        return  # этот платёж уже обработан
    db.execute("UPDATE users SET vip='add' WHERE id=?", (user.id,))
    db.commit()
    await message.answer(f"🎉 Спасибо за покупку! Тебе выдан {VIP['add']['name']}.\n{vip_perks_text('add')}")


@dp.message(Command("setvip"))
async def setvip_cmd(message: Message, command: CommandObject):
    if not is_full_admin(message.from_user.id):
        await message.answer("⛔ Команда только для администратора 5 уровня.")
        return
    args = command.args.split() if command.args else []
    usage = "Как пользоваться: /setvip ID titan|premium|add|none"
    if len(args) != 2 or not args[0].lstrip("-").isdigit() or args[1] not in (*VIP_ORDER, "none"):
        await message.answer(usage)
        return
    target = int(args[0])
    ensure_user_id(target, f"Игрок {target}", update_name=False)
    db.execute("UPDATE users SET vip=? WHERE id=?", ("" if args[1] == "none" else args[1], target))
    db.commit()
    await message.answer(f"✅ Игроку {target}: VIP = {args[1]}")


# ---------- Кирка ----------
# уровень: (цена улучшения, обвалов на поле, множитель шанса золота и алмазов)
PICKAXE = {1: (0, 3, 1.0), 2: (5_000, 3, 1.3), 3: (20_000, 2, 1.6), 4: (80_000, 2, 2.2), 5: (250_000, 1, 3.0)}
DYNAMITE_PRICE = 500


def get_pickaxe(uid: int) -> int:
    row = db.execute("SELECT pickaxe FROM users WHERE id=?", (uid,)).fetchone()
    return row[0] if row else 1


def pickaxe_view(uid: int):
    level = get_pickaxe(uid)
    _, collapses, rare = PICKAXE[level]
    lines = [
        f"⛏ Кирка: уровень {level}/{len(PICKAXE)}",
        f"Обвалов на поле: {collapses}, шанс золота и алмазов x{rare}",
    ]
    rows = []
    if level < len(PICKAXE):
        cost, nxt_collapses, nxt_rare = PICKAXE[level + 1]
        lines.append(
            f"\nСледующий уровень: обвалов {nxt_collapses}, золото и алмазы x{nxt_rare}. Цена: {fmt(cost)}"
        )
        rows.append([btn(f"⬆️ Улучшить за {fmt(cost)}", "axe:up")])
    else:
        lines.append("\nМаксимальный уровень кирки!")
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command("pickaxe"))
async def pickaxe_cmd(message: Message):
    ensure_user(message.from_user)
    text, markup = pickaxe_view(message.from_user.id)
    await message.answer(text, reply_markup=markup)


@dp.callback_query(F.data == "axe:up")
async def pickaxe_callback(call: CallbackQuery):
    ensure_user(call.from_user)
    uid = call.from_user.id
    level = get_pickaxe(uid)
    if level >= len(PICKAXE):
        await call.answer("Кирка уже на максимуме.", show_alert=True)
        return
    cost = PICKAXE[level + 1][0]
    if cost > get_balance(uid):
        await call.answer(f"Не хватает монет: улучшение стоит {fmt(cost)}.", show_alert=True)
        return
    add_balance(uid, -cost)
    db.execute("UPDATE users SET pickaxe=? WHERE id=?", (level + 1, uid))
    db.commit()
    await call.answer(f"⛏ Кирка улучшена до уровня {level + 1}!", show_alert=True)
    text, markup = pickaxe_view(uid)
    await edit_or_send(call, text, markup)


# ---------- Админ ----------
@dp.message(Command("addmoney"))
async def addmoney(message: Message, command: CommandObject):
    if not can_give_money(message.from_user.id):
        await message.answer("⛔ Выдавать монеты можно с 3 уровня админки.")
        return
    usage = (
        "Как пользоваться:\n"
        "/addmoney 1000 — себе\n"
        "/addmoney 1000 — ответом на сообщение игрока\n"
        "/addmoney ID 1000 — игроку по Telegram ID\n"
        "Отрицательная сумма забирает монеты (только 5 уровень)."
    )
    args = command.args.split() if command.args else []
    reply = message.reply_to_message
    try:
        if reply and reply.from_user and not reply.from_user.is_bot and len(args) == 1:
            target_id, name, amount = reply.from_user.id, reply.from_user.full_name, int(args[0])
        elif len(args) == 2:
            target_id, amount = int(args[0]), int(args[1])
            name = f"Игрок {target_id}"
        elif len(args) == 1:
            target_id, name, amount = (
                message.from_user.id,
                message.from_user.full_name,
                int(args[0]),
            )
        else:
            await message.answer(usage)
            return
    except ValueError:
        await message.answer(usage)
        return
    if amount < 0 and not is_full_admin(message.from_user.id):
        await message.answer("⛔ Забирать монеты может только админ 5 уровня.")
        return
    if abs(amount) > MAX_AMOUNT:
        await message.answer(f"Слишком большая сумма (максимум {fmt(MAX_AMOUNT)}).")
        return
    current = ensure_user_id(
        target_id, name, update_name=(target_id == message.from_user.id or bool(reply))
    )
    delta = max(amount, -current)  # баланс не уходит в минус
    new = add_balance(target_id, delta)
    sign = "+" if delta >= 0 else ""
    await message.answer(f"✅ Игроку {target_id}: {sign}{fmt(delta)}. Новый баланс: {fmt(new)}")


@dp.message(Command("addxp"))
async def addxp(message: Message, command: CommandObject):
    if not is_full_admin(message.from_user.id):
        await message.answer("⛔ Команда только для администратора 5 уровня.")
        return
    usage = (
        "Как пользоваться:\n"
        "/addxp 100 — себе\n"
        "/addxp 100 — ответом на сообщение игрока\n"
        "/addxp ID 100 — игроку по Telegram ID"
    )
    args = command.args.split() if command.args else []
    reply = message.reply_to_message
    try:
        if reply and reply.from_user and not reply.from_user.is_bot and len(args) == 1:
            target_id, name, amount = reply.from_user.id, reply.from_user.full_name, int(args[0])
        elif len(args) == 2:
            target_id, amount = int(args[0]), int(args[1])
            name = f"Игрок {target_id}"
        elif len(args) == 1:
            target_id, name = message.from_user.id, message.from_user.full_name
            amount = int(args[0])
        else:
            await message.answer(usage)
            return
    except ValueError:
        await message.answer(usage)
        return
    if not 0 < amount <= 100_000:
        await message.answer("Опыт: число от 1 до 100 000.")
        return
    ensure_user_id(target_id, name, update_name=(target_id == message.from_user.id or bool(reply)))
    level_up = add_xp(target_id, amount)
    text = f"✅ Игроку {target_id}: +{amount} опыта. Уровень: {get_level(target_id)}"
    await message.answer(text + (f"\n\n{level_up}" if level_up else ""))


# ---------- Недвижимость и роботы: команды ----------
@dp.message(Command("estate"))
@dp.message(F.text.in_({"🏠 Недвижимость", "🏠 Дома"}))
async def estate(message: Message):
    ensure_user(message.from_user)
    text, markup = render_shop(message.from_user.id, "estate")
    await message.answer(text, reply_markup=markup, parse_mode="HTML")


@dp.message(Command("robots"))
@dp.message(F.text == "🤖 Роботы")
async def robots(message: Message):
    ensure_user(message.from_user)
    text, markup = render_shop(message.from_user.id, "robots")
    await message.answer(text, reply_markup=markup, parse_mode="HTML")


@dp.message(Command("yachts"))
@dp.message(F.text == "⛵ Яхты")
async def yachts_cmd(message: Message):
    ensure_user(message.from_user)
    text, markup = render_shop(message.from_user.id, "yachts")
    await message.answer(text, reply_markup=markup, parse_mode="HTML")


@dp.message(Command("cars"))
@dp.message(F.text.in_({"🚗 Машины", "🚗 Автосалон"}))
async def cars_cmd(message: Message):
    ensure_user(message.from_user)
    text, markup = render_shop(message.from_user.id, "cars")
    await message.answer(text, reply_markup=markup, parse_mode="HTML")


def parse_prop_args(command: CommandObject):
    parts = command.args.split() if command.args else []
    if not parts or not parts[0].isdigit():
        return None, None
    qty = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
    return int(parts[0]), qty


@dp.message(Command("buy"))
async def buy_cmd(message: Message, command: CommandObject):
    pid, qty = parse_prop_args(command)
    if pid is None:
        await message.answer("Пример: /buy 1 или /buy 11 3. Номера: /estate и /robots")
        return
    await message.answer(buy_property(message.from_user, pid, qty))


@dp.message(Command("sell"))
async def sell_cmd(message: Message, command: CommandObject):
    pid, qty = parse_prop_args(command)
    if pid is None:
        await message.answer("Пример: /sell 1 или /sell 11 3. Номера: /estate и /robots")
        return
    await message.answer(sell_property(message.from_user, pid, qty))


@dp.message(Command("collect"))
@dp.message(F.text == "💸 Собрать")
async def collect_cmd(message: Message):
    ensure_user(message.from_user)
    uid = message.from_user.id
    if not hourly_income(uid):
        await message.answer("Пока нечего собирать. Загляни в /estate и /robots")
        return
    amount = settle(uid)
    level_up = add_xp(uid, XP_COLLECT) if amount else ""
    text = f"💸 Собрано: {fmt(amount)}. Баланс: {fmt(get_balance(uid))}"
    await message.answer(text + (f"\n\n{level_up}" if level_up else ""))


async def refresh_shop(call: CallbackQuery, shop: str):
    text, markup = render_shop(call.from_user.id, shop)
    try:
        await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except Exception:
        pass  # текст не изменился


@dp.callback_query(F.data.startswith("buy:"))
async def buy_callback(call: CallbackQuery):
    pid = int(call.data.split(":")[1])
    result = buy_property(call.from_user, pid, 1)
    await call.answer(result[:190], show_alert=True)
    if len(result) > 190:
        await call.message.answer(result)
    await refresh_shop(
        call,
        "robots" if pid in ROBOTS else "cars" if pid in CARS else "yachts" if pid in YACHTS else "estate",
    )


@dp.callback_query(F.data.startswith("collect:"))
async def collect_callback(call: CallbackQuery):
    shop = call.data.split(":")[1]
    if shop not in SHOPS:
        shop = "estate"
    ensure_user(call.from_user)
    uid = call.from_user.id
    if not hourly_income(uid):
        await call.answer("Пока нечего собирать.", show_alert=True)
        return
    amount = settle(uid)
    await call.answer(f"Собрано: {fmt(amount)}", show_alert=True)
    level_up = add_xp(uid, XP_COLLECT) if amount else ""
    if level_up:
        await call.message.answer(level_up)
    await refresh_shop(call, shop)


# ---------- Игры: общий запуск и меню с кнопками ----------
BET_PRESETS = [50, 100, 500, 1000, 5000]
GAME_TITLES = {
    "slots": "🎰 Слоты",
    "dice": "🎲 Кубик против бота",
    "coin": "🪙 Монетка",
    "bj": "🃏 Блэкджек",
    "hilo": "🔼 Больше или меньше",
    "wheel": "🎡 Колесо фортуны",
}


def game_title(game: str) -> str:
    if game == "coin_h":
        return "🪙 Монетка: орёл"
    if game == "coin_t":
        return "🪙 Монетка: решка"
    return GAME_TITLES.get(game, game)


def games_markup():
    rows = [
        [InlineKeyboardButton(text=title, callback_data=f"pick:{key}")]
        for key, title in GAME_TITLES.items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def coin_side_markup():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🦅 Орёл", callback_data="pick:coin_h"),
                InlineKeyboardButton(text="🌑 Решка", callback_data="pick:coin_t"),
            ],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="games")],
        ]
    )


def bet_markup(game: str):
    buttons = [
        InlineKeyboardButton(text=str(b), callback_data=f"play:{game}:{b}")
        for b in BET_PRESETS
    ]
    buttons.append(InlineKeyboardButton(text="Всё", callback_data=f"play:{game}:all"))
    return InlineKeyboardMarkup(
        inline_keyboard=[
            buttons[:3],
            buttons[3:],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="games")],
        ]
    )


async def send_existing_game(message: Message, game):
    kind, state = game
    if kind == "bj":
        text, markup = bj_text(state), bj_markup()
    else:
        text, markup = hl_render(state)
    await message.answer("У тебя уже есть начатая игра:\n\n" + text, reply_markup=markup)


async def edit_or_send(call: CallbackQuery, text: str, markup=None):
    try:
        await call.message.edit_text(text, reply_markup=markup)
    except Exception:
        await call.message.answer(text, reply_markup=markup)


async def play_slots(target: Message, uid: int, bet: int):
    add_balance(uid, -bet)  # ставка списывается сразу
    dice = await target.answer_dice(emoji=DiceEmoji.SLOT_MACHINE)
    await asyncio.sleep(3)  # ждём окончания анимации
    mult = SLOT_PAYOUTS.get(dice.dice.value, 0)
    if mult:
        new = add_balance(uid, bet * mult)
        text = f"🎉 Выигрыш x{mult}: +{fmt(bet * mult)}!"
    else:
        new = get_balance(uid)
        text = f"😔 Не повезло: -{fmt(bet)}."
    await target.answer(f"{text}\nБаланс: {fmt(new)}")


async def play_dice(target: Message, uid: int, bet: int):
    add_balance(uid, -bet)
    mine = await target.answer_dice(emoji=DiceEmoji.DICE)
    theirs = await target.answer_dice(emoji=DiceEmoji.DICE)
    await asyncio.sleep(4)
    you, bot_roll = mine.dice.value, theirs.dice.value
    if you > bot_roll:
        new = add_balance(uid, bet * 2)
        text = f"🎉 {you} против {bot_roll}: ты выиграл +{fmt(bet)}!"
    elif you == bot_roll:
        new = add_balance(uid, bet)
        text = f"🤝 {you} против {bot_roll}: ничья, ставка возвращена."
    else:
        new = get_balance(uid)
        text = f"😔 {you} против {bot_roll}: проигрыш -{fmt(bet)}."
    await target.answer(f"{text}\nБаланс: {fmt(new)}")


async def play_coin(target: Message, uid: int, bet: int, pick: str):
    result = random.choice(["орёл", "решка"])
    landed = "Выпала решка" if result == "решка" else "Выпал орёл"
    if pick == result:
        new = add_balance(uid, bet)
        text = f"🪙 {landed}! Выигрыш +{fmt(bet)}."
    else:
        new = add_balance(uid, -bet)
        text = f"🪙 {landed}. Проигрыш -{fmt(bet)}."
    await target.answer(f"{text}\nБаланс: {fmt(new)}")


async def start_blackjack(target: Message, uid: int, bet: int):
    add_balance(uid, -bet)
    deck = new_deck()
    state = {
        "bet": bet,
        "deck": deck,
        "player": [deck.pop(), deck.pop()],
        "dealer": [deck.pop(), deck.pop()],
    }
    if bj_value(state["player"]) == 21:  # блэкджек с раздачи
        if bj_value(state["dealer"]) == 21:
            payout, result = bet, "🤝 У дилера тоже блэкджек: ничья."
        else:
            payout, result = int(bet * 2.5), "🎉 Блэкджек!"
        new = add_balance(uid, payout)
        footer = f"{result} Выплата: {fmt(payout)}\nБаланс: {fmt(new)}"
        await target.answer(bj_text(state, reveal=True, footer=footer))
        return
    save_game(uid, "bj", state)
    await target.answer(bj_text(state), reply_markup=bj_markup())


async def start_hilo(target: Message, uid: int, bet: int):
    add_balance(uid, -bet)
    deck = new_deck()
    state = {"bet": bet, "deck": deck, "card": deck.pop(), "mult": 1.0, "streak": 0}
    save_game(uid, "hl", state)
    text, markup = hl_render(state)
    await target.answer(text, reply_markup=markup)


WHEEL_MAX_BET = 50_000  # максимальная ставка в колесе (меняй при желании)
WHEEL_SECTORS = ["💀", "🤝", "🎉"]  # проигрыш, возврат, x3


async def play_wheel(target: Message, uid: int, bet: int):
    """Колесо фортуны: ~34% проигрыш, ~33% ставка возвращается, ~33% выигрыш x3."""
    add_balance(uid, -bet)
    roll = random.random()
    sector = 0 if roll < 0.34 else 1 if roll < 0.67 else 2

    def frame(pointer: int) -> str:
        cells = [f"[{s}]" if i == pointer else s for i, s in enumerate(WHEEL_SECTORS)]
        return "🎡 Колесо фортуны\n\n" + "  ".join(cells) + "\n💀 проигрыш · 🤝 возврат · 🎉 x3"

    msg = await target.answer(frame(random.randrange(3)))
    for pointer in (0, 1, 2, 0, 1, sector):
        await asyncio.sleep(0.7)
        await safe_edit(msg, frame(pointer))
    if sector == 0:
        text = f"💀 Проигрыш: -{fmt(bet)}."
    elif sector == 1:
        add_balance(uid, bet)
        text = f"🤝 Остался при своих: ставка {fmt(bet)} возвращена."
    else:
        add_balance(uid, bet * 3)
        text = f"🎉 Х3! Выплата {fmt(bet * 3)} (чистыми +{fmt(bet * 2)})."
    await target.answer(f"{text}\nБаланс: {fmt(get_balance(uid))}")


async def run_game(target: Message, user, game: str, bet_arg: str):
    """Единая точка запуска игры: из команды или из кнопки."""
    ensure_user(user)
    uid = user.id
    if get_level(uid) < CASINO_LEVEL:
        await target.answer(casino_locked_text(uid))
        return
    if game in ("bj", "hilo"):
        existing = load_game(uid)
        if existing:
            await send_existing_game(target, existing)
            return
    bet, err = check_bet(user, bet_arg)
    if err:
        await target.answer(err)
        return
    if game == "wheel" and bet > WHEEL_MAX_BET:
        await target.answer(f"В колесе максимальная ставка: {fmt(WHEEL_MAX_BET)}.")
        return
    if game == "slots":
        await play_slots(target, uid, bet)
    elif game == "dice":
        await play_dice(target, uid, bet)
    elif game in ("coin_h", "coin_t"):
        await play_coin(target, uid, bet, "орёл" if game == "coin_h" else "решка")
    elif game == "bj":
        await start_blackjack(target, uid, bet)
    elif game == "hilo":
        await start_hilo(target, uid, bet)
    elif game == "wheel":
        await play_wheel(target, uid, bet)
    else:
        return
    add_quest_progress(uid, "games")
    level_up = add_xp_capped(uid, XP_GAME)
    if level_up:
        await target.answer(level_up)


@dp.message(Command("games"))
@dp.message(F.text == "🎮 Игры")
async def games_cmd(message: Message):
    ensure_user(message.from_user)
    if get_level(message.from_user.id) < CASINO_LEVEL:
        await message.answer(casino_locked_text(message.from_user.id))
        return
    await message.answer("🎮 Выбери игру:", reply_markup=games_markup())


@dp.callback_query(F.data == "games")
async def games_back(call: CallbackQuery):
    await call.answer()
    await edit_or_send(call, "🎮 Выбери игру:", games_markup())


@dp.callback_query(F.data.startswith("pick:"))
async def pick_game(call: CallbackQuery):
    game = call.data.split(":")[1]
    await call.answer()
    if game == "coin":
        await edit_or_send(call, "🪙 Монетка: на что ставишь?", coin_side_markup())
        return
    balance_now = ensure_user(call.from_user)
    await edit_or_send(
        call,
        f"{game_title(game)}\nБаланс: {fmt(balance_now)}\n\nВыбери ставку:",
        bet_markup(game),
    )


@dp.callback_query(F.data.startswith("play:"))
async def play_callback(call: CallbackQuery):
    _, game, bet = call.data.split(":")
    await call.answer()
    await run_game(call.message, call.from_user, game, bet)


# ---------- Команды игр ----------
@dp.message(Command("slots"))
async def slots_cmd(message: Message, command: CommandObject):
    await run_game(message, message.from_user, "slots", first_arg(command) or "")


@dp.message(Command("dice"))
async def dice_cmd(message: Message, command: CommandObject):
    await run_game(message, message.from_user, "dice", first_arg(command) or "")


@dp.message(Command("coin"))
async def coin_cmd(message: Message, command: CommandObject):
    parts = command.args.split() if command.args else []
    if len(parts) < 2 or parts[1].lower() not in ("орёл", "орел", "решка"):
        await message.answer("Пример: /coin 100 орёл (или решка)")
        return
    game = "coin_t" if parts[1].lower() == "решка" else "coin_h"
    await run_game(message, message.from_user, game, parts[0])


@dp.message(Command("blackjack", "bj"))
async def blackjack_cmd(message: Message, command: CommandObject):
    await run_game(message, message.from_user, "bj", first_arg(command) or "")


@dp.message(Command("hilo"))
async def hilo_cmd(message: Message, command: CommandObject):
    await run_game(message, message.from_user, "hilo", first_arg(command) or "")


@dp.callback_query(F.data.in_({"bj:hit", "bj:stand"}))
async def bj_callback(call: CallbackQuery):
    uid = call.from_user.id
    game = load_game(uid)
    if not game or game[0] != "bj":
        await call.answer("У тебя нет активной игры в блэкджек.", show_alert=True)
        return
    state = game[1]
    markup = None
    if call.data == "bj:hit":
        state["player"].append(state["deck"].pop())
        value = bj_value(state["player"])
        if value > 21:
            delete_game(uid)
            footer = f"💥 Перебор! Проигрыш {fmt(state['bet'])}\nБаланс: {fmt(get_balance(uid))}"
            text = bj_text(state, reveal=True, footer=footer)
        elif value == 21:
            text = bj_finish(uid, state)
        else:
            save_game(uid, "bj", state)
            text, markup = bj_text(state), bj_markup()
    else:
        text = bj_finish(uid, state)
    await call.answer()
    await edit_or_send(call, text, markup)


@dp.callback_query(F.data.in_({"hl:up", "hl:down", "hl:cash"}))
async def hl_callback(call: CallbackQuery):
    uid = call.from_user.id
    game = load_game(uid)
    if not game or game[0] != "hl":
        await call.answer("У тебя нет активной игры «Больше или меньше».", show_alert=True)
        return
    state = game[1]
    markup = None
    if call.data == "hl:cash":
        if state["streak"] < 1:
            await call.answer("Сначала угадай хотя бы раз.", show_alert=True)
            return
        text = hl_cash(uid, state)
    else:
        up, down = hl_odds(state)
        step = up if call.data == "hl:up" else down
        if not step:
            await call.answer("Так выбрать нельзя.", show_alert=True)
            return
        nxt = state["deck"].pop()
        cur, new_val = hl_value(state["card"]), hl_value(nxt)
        win = new_val > cur if call.data == "hl:up" else new_val < cur
        if win:
            state["card"] = nxt
            state["streak"] += 1
            state["mult"] = round(state["mult"] * step, 4)
            if state["streak"] >= HL_MAX_STREAK:
                text = hl_cash(uid, state, auto=True)
            else:
                save_game(uid, "hl", state)
                text, markup = hl_render(state)
        else:
            delete_game(uid)
            text = (
                f"❌ Выпала {nxt} (была {state['card']}). Проигрыш {fmt(state['bet'])}.\n"
                f"Баланс: {fmt(get_balance(uid))}"
            )
    await call.answer()
    await edit_or_send(call, text, markup)


@dp.message(Command("give"))
async def give(message: Message, command: CommandObject):
    target_msg = message.reply_to_message
    if not target_msg or not target_msg.from_user or target_msg.from_user.is_bot:
        await message.answer("Ответь командой /give 100 на сообщение игрока.")
        return
    target = target_msg.from_user
    if target.id == message.from_user.id:
        await message.answer("Нельзя переводить монеты самому себе.")
        return
    bet, err = check_bet(message.from_user, first_arg(command))
    if err:
        await message.answer(err)
        return
    ensure_user(target)
    add_balance(message.from_user.id, -bet)
    add_balance(target.id, bet)
    await message.answer(f"✅ {target.full_name} получил {fmt(bet)}.")


BOT_COMMANDS = [
    BotCommand(command="games", description="🎮 Меню игр (с 2 уровня)"),
    BotCommand(command="profile", description="👤 Профиль и уровень"),
    BotCommand(command="work", description="💼 Работа: смены и зарплата"),
    BotCommand(command="mine", description="⛏ Шахта: добыча руды"),
    BotCommand(command="pickaxe", description="⛏ Улучшение кирки"),
    BotCommand(command="vip", description="💎 VIP-статусы"),
    BotCommand(command="farm", description="🌾 Ферма и редкая ткань"),
    BotCommand(command="wheel", description="🎡 Колесо фортуны: /wheel 100"),
    BotCommand(command="pets", description="🐾 Питомцы: добывают металлолом"),
    BotCommand(command="market", description="🛒 Рынок: продажа и корм"),
    BotCommand(command="race", description="🏁 Гонка: /race 100"),
    BotCommand(command="yachts", description="⛵ Яхты"),
    BotCommand(command="quests", description="📋 Ежедневные задания"),
    BotCommand(command="tree", description="🎄 Ёлка: подарок раз в 30 минут"),
    BotCommand(command="map", description="🗺 Карта и такси между городами"),
    BotCommand(command="estate", description="🏠 Дома"),
    BotCommand(command="cars", description="🚗 Автосалон"),
    BotCommand(command="robots", description="🤖 Роботы"),
    BotCommand(command="collect", description="💸 Забрать доход"),
    BotCommand(command="buycase", description="🛒 Купить кейс: /buycase 1"),
    BotCommand(command="case", description="🎁 Открыть кейс"),
    BotCommand(command="blackjack", description="🃏 Блэкджек: /blackjack 100"),
    BotCommand(command="hilo", description="🔼 Больше или меньше: /hilo 100"),
    BotCommand(command="slots", description="🎰 Слоты: /slots 100"),
    BotCommand(command="dice", description="🎲 Кубик против бота: /dice 100"),
    BotCommand(command="coin", description="🪙 Монетка: /coin 100 орёл"),
    BotCommand(command="balance", description="💰 Баланс"),
    BotCommand(command="daily", description="🎁 Ежедневный бонус"),
    BotCommand(command="top", description="🏆 Топ 100 игроков"),
    BotCommand(command="give", description="Перевод монет (ответом на сообщение)"),
    BotCommand(command="help", description="ℹ️ Помощь"),
]


async def main():
    try:
        await bot.set_my_commands(BOT_COMMANDS)  # кнопка «Меню» в Telegram
    except Exception as e:
        print("Не удалось установить меню команд:", e)
    watcher = asyncio.create_task(pet_watcher())  # напоминания о голоде питомцев
    _job_tasks.add(watcher)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
