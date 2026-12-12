import asyncio
import json
import os
import random
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.enums import DiceEmoji
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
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
    11: ("🏭 Робот-заводчанин", 10_000, 60),
    12: ("🚕 Робот-таксист", 50_000, 330),
    13: ("🚛 Робот-мусоровоз", 250_000, 1_800),
    14: ("🚚 Робот-дальнобойщик", 1_000_000, 7_500),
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
ITEMS = {**ESTATE, **ROBOTS, **CARS, LIMITED_ID: LIMITED_CAR}
# С какого уровня доступен товар (по умолчанию с 1-го)
LEVEL_REQ = {11: 1, 12: 2, 13: 4, 14: 5}
SHOPS = {
    "estate": ("🏘 <b>Дома и недвижимость</b>\nСдаётся в аренду и приносит доход.", ESTATE),
    "robots": (
        "🤖 <b>Роботы</b>\nРаботают на тебя и приносят монеты. Новые открываются с ростом уровня.",
        ROBOTS,
    ),
    "cars": ("🚗 <b>Автосалон</b>\nС машиной поездки между городами дешевле.", CARS),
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
            f"\n📈 Общий доход (дома + роботы): {fmt(hourly_income(uid))}/ч\n"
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
        [KeyboardButton(text="💼 Работа"), KeyboardButton(text="🎄 Ёлка")],
        [KeyboardButton(text="🗺 Карта"), KeyboardButton(text="🏠 Дома")],
        [KeyboardButton(text="🚗 Машины"), KeyboardButton(text="🤖 Роботы")],
        [KeyboardButton(text="💸 Собрать"), KeyboardButton(text="📋 Задания")],
        [KeyboardButton(text="💰 Баланс"), KeyboardButton(text="🎁 Бонус")],
        [KeyboardButton(text="🏆 Топ"), KeyboardButton(text="ℹ️ Помощь")],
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
    "/hilo 100 — карты: выше или ниже, множитель растёт\n\n"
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
    "<b>Задания</b>\n"
    "/quests — 3 задания в день с наградой и бонусом за все\n\n"
    "<b>Ёлка и кейсы</b>\n"
    "/tree — подарок раз в 30 минут (100–15 000 🪙)\n"
    "/buycase [кол-во] — купить кейс (12 000 🪙), /case — открыть\n\n"
    "<b>Прочее</b>\n"
    "/balance — баланс, /daily — бонус раз в 24 часа\n"
    "/give 100 — перевод (ответом на сообщение игрока)\n"
    "/top — богатейшие игроки, /myid — твой Telegram ID\n"
    "/addmoney, /addxp — выдача монет и опыта (только админ)\n\n"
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
    add_balance(uid, DAILY_BONUS)
    level_up = add_xp(uid, XP_DAILY)
    text = f"🎁 Бонус {fmt(DAILY_BONUS)}! Баланс: {fmt(get_balance(uid))}"
    await message.answer(text + (f"\n\n{level_up}" if level_up else ""))


@dp.message(Command("top"))
@dp.message(F.text == "🏆 Топ")
async def top(message: Message):
    rows = db.execute(
        "SELECT name, balance FROM users ORDER BY balance DESC LIMIT 10"
    ).fetchall()
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, (name, bal) in enumerate(rows):
        place = medals[i] if i < 3 else f"{i + 1}."
        lines.append(f"{place} {name} — {fmt(bal)}")
    await message.answer("🏆 Топ игроков:\n\n" + "\n".join(lines))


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
        "Кейс можно купить или получить с шансом 1% при сборе подарка с ёлки."
    )


def tree_markup(uid: int):
    rows = [[InlineKeyboardButton(text="🎄 Собрать подарок", callback_data="tree:collect")]]
    cases = get_cases(uid)
    if cases:
        rows.append(
            [InlineKeyboardButton(text=f"🎁 Открыть кейс ({cases})", callback_data="tree:case")]
        )
    rows.append(
        [InlineKeyboardButton(text=f"🛒 Купить кейс — {fmt(CASE_PRICE)}", callback_data="case:buy")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def tree_collect(uid: int) -> str:
    last = db.execute("SELECT last_tree FROM users WHERE id=?", (uid,)).fetchone()[0]
    left = TREE_COOLDOWN - (time.time() - last)
    if left > 0:
        minutes, seconds = divmod(int(left), 60)
        return f"🎄 Подарков под ёлкой пока нет. Следующий через {minutes} мин {seconds} сек."
    reward = random.randint(TREE_MIN, TREE_MAX)
    db.execute("UPDATE users SET last_tree=? WHERE id=?", (time.time(), uid))
    add_balance(uid, reward)
    add_quest_progress(uid, "tree")
    text = f"🎄 Под ёлкой подарок: +{fmt(reward)}!"
    if random.random() < CASE_CHANCE:
        db.execute("UPDATE users SET cases = cases + 1 WHERE id=?", (uid,))
        db.commit()
        text += "\n🎁 А ещё выпал кейс! Открой его кнопкой ниже или командой /case"
    level_up = add_xp(uid, XP_TREE)
    text += f"\nБаланс: {fmt(get_balance(uid))}\nСледующий подарок через 30 минут."
    return text + (f"\n\n{level_up}" if level_up else "")


def buy_case(uid: int, qty: int = 1) -> str:
    if qty < 1 or qty > 1000:
        return "Можно купить от 1 до 1000 кейсов за раз."
    cost = CASE_PRICE * qty
    balance = get_balance(uid)
    if cost > balance:
        return f"Не хватает монет: кейсов x{qty} стоят {fmt(cost)}, у тебя {fmt(balance)}."
    add_balance(uid, -cost)
    db.execute("UPDATE users SET cases = cases + ? WHERE id=?", (qty, uid))
    db.commit()
    return f"🛒 Куплено кейсов: {qty} за {fmt(cost)}. Открыть: /case\nБаланс: {fmt(get_balance(uid))}"


def open_case(uid: int) -> str:
    if get_cases(uid) < 1:
        return "У тебя нет кейсов.\n\n" + case_info_text()
    db.execute("UPDATE users SET cases = cases - 1 WHERE id=?", (uid,))
    db.commit()
    pool = [("coin", prize, weight) for prize, weight in CASE_PRIZES]
    if limited_owner_name() is None:
        pool.append(("car", LIMITED_ID, LIMITED_WEIGHT))
    kind, value, _ = random.choices(pool, weights=[w for _, _, w in pool])[0]
    text = ""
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
            db.commit()
            text = (
                f"🏆 НЕВЕРОЯТНО! Из кейса выпала {LIMITED_CAR[0]}!\n"
                "Такая машина существует в единственном экземпляре, и она теперь твоя. "
                "Ездишь по городам бесплатно."
            )
        else:
            kind, value = "coin", CASE_PRIZES[0][0]
    if kind == "coin":
        add_balance(uid, value)
        text = f"🎁 Из кейса выпало {fmt(value)}!"
    add_quest_progress(uid, "case")
    level_up = add_xp(uid, XP_CASE)
    text += f"\nБаланс: {fmt(get_balance(uid))}. Кейсов осталось: {get_cases(uid)}"
    return text + (f"\n\n{level_up}" if level_up else "")


@dp.message(Command("tree"))
@dp.message(F.text == "🎄 Ёлка")
async def tree_cmd(message: Message):
    ensure_user(message.from_user)
    uid = message.from_user.id
    await message.answer(tree_collect(uid), reply_markup=tree_markup(uid))


@dp.message(Command("case"))
async def case_cmd(message: Message):
    ensure_user(message.from_user)
    uid = message.from_user.id
    await message.answer(open_case(uid), reply_markup=tree_markup(uid))


@dp.message(Command("buycase"))
async def buycase_cmd(message: Message, command: CommandObject):
    ensure_user(message.from_user)
    uid = message.from_user.id
    arg = first_arg(command)
    qty = int(arg) if arg and arg.isdigit() else 1
    await message.answer(buy_case(uid, qty), reply_markup=tree_markup(uid))


@dp.callback_query(F.data == "tree:collect")
async def tree_callback(call: CallbackQuery):
    ensure_user(call.from_user)
    uid = call.from_user.id
    await call.answer()
    await call.message.answer(tree_collect(uid), reply_markup=tree_markup(uid))


@dp.callback_query(F.data == "tree:case")
async def case_callback(call: CallbackQuery):
    ensure_user(call.from_user)
    uid = call.from_user.id
    await call.answer()
    await call.message.answer(open_case(uid), reply_markup=tree_markup(uid))


@dp.callback_query(F.data == "case:buy")
async def buycase_callback(call: CallbackQuery):
    ensure_user(call.from_user)
    uid = call.from_user.id
    await call.answer()
    await call.message.answer(buy_case(uid, 1), reply_markup=tree_markup(uid))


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
        f"👤 {user.full_name}\n"
        f"{level_text(uid)}\n\n"
        f"💰 Баланс: {fmt(get_balance(uid))}\n"
        f"📍 Город: {city_emoji} {city_name}\n"
        f"🎁 Кейсов: {get_cases(uid)}\n"
        f"🚗 Машины: {owned_lines(uid, {**CARS, LIMITED_ID: LIMITED_CAR})}\n"
        f"🏠 Дома: {owned_lines(uid, ESTATE)}\n"
        f"🤖 Роботы: {owned_lines(uid, ROBOTS)}\n"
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
    if random.random() < JOB_PREMIUM_CHANCE:
        pay = int(pay * 1.5)
        notes.append("⭐ Премия +50%")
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


# ---------- Админ ----------
@dp.message(Command("addmoney"))
async def addmoney(message: Message, command: CommandObject):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Команда только для администратора.")
        return
    usage = (
        "Как пользоваться:\n"
        "/addmoney 1000 — себе\n"
        "/addmoney 1000 — ответом на сообщение игрока\n"
        "/addmoney ID 1000 — игроку по Telegram ID\n"
        "Отрицательная сумма забирает монеты."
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
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Команда только для администратора.")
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
    await refresh_shop(call, "robots" if pid in ROBOTS else ("cars" if pid in CARS else "estate"))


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
    else:
        return
    add_quest_progress(uid, "games")
    level_up = add_xp(uid, XP_GAME)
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
    BotCommand(command="top", description="🏆 Топ игроков"),
    BotCommand(command="give", description="Перевод монет (ответом на сообщение)"),
    BotCommand(command="help", description="ℹ️ Помощь"),
]


async def main():
    try:
        await bot.set_my_commands(BOT_COMMANDS)  # кнопка «Меню» в Telegram
    except Exception as e:
        print("Не удалось установить меню команд:", e)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
