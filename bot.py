import asyncio
import json
import os
import random
import sqlite3
import time

from aiogram import Bot, Dispatcher, F
from aiogram.enums import DiceEmoji
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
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
    11: ("🤖 Робот-курьер", 10_000, 60),
    12: ("🦾 Робот-механик", 50_000, 330),
    13: ("🛸 Робот-дрон", 250_000, 1_800),
    14: ("🧠 ИИ-робот", 1_000_000, 7_500),
    15: ("🚀 Робот-титан", 10_000_000, 85_000),
}
ITEMS = {**ESTATE, **ROBOTS}
SHOPS = {
    "estate": ("🏘 <b>Недвижимость</b>\nСдаётся в аренду и приносит доход.", ESTATE),
    "robots": ("🤖 <b>Роботы</b>\nРаботают на тебя и приносят монеты.", ROBOTS),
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
try:  # миграция для старых баз
    db.execute("ALTER TABLE users ADD COLUMN last_collect REAL NOT NULL DEFAULT 0")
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
        return "Такого товара нет. Списки: /estate и /robots"
    name, price, income = ITEMS[pid]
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
    return (
        f"✅ Куплено: {name} x{qty} за {fmt(cost)}.\n"
        f"Доход +{fmt(income * qty)}/ч. Баланс: {fmt(get_balance(uid))}{extra}"
    )


def sell_property(user, pid: int, qty: int = 1) -> str:
    uid = user.id
    ensure_user(user)
    have = owned(uid).get(pid, 0)
    if pid not in ITEMS or qty < 1 or have < qty:
        return f"Столько нет в наличии (у тебя: {have}). Списки: /estate и /robots"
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
    lines = [
        title,
        f"Доход копится до {COLLECT_CAP_HOURS} ч, забирай кнопкой или /collect. "
        f"Продажа: {int(SELL_RATE * 100)}% цены.\n",
    ]
    for pid, (name, price, income) in catalog.items():
        lines.append(
            f"{pid}. {name} — {fmt(price)}, +{fmt(income)}/ч (у тебя: {mine.get(pid, 0)})"
        )
    lines.append(
        f"\n📈 Общий доход (недвижимость + роботы): {fmt(hourly_income(uid))}/ч\n"
        f"💼 Накоплено: {fmt(pending_income(uid))}\n"
        f"Продать: /sell номер [количество]"
    )
    rows = [
        [InlineKeyboardButton(text=f"Купить {catalog[pid][0]}", callback_data=f"buy:{pid}")]
        for pid in catalog
    ]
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
        [KeyboardButton(text="💰 Баланс"), KeyboardButton(text="🎁 Бонус")],
        [KeyboardButton(text="🏠 Недвижимость"), KeyboardButton(text="🤖 Роботы")],
        [KeyboardButton(text="💸 Собрать"), KeyboardButton(text="🏆 Топ")],
        [KeyboardButton(text="ℹ️ Помощь")],
    ],
    resize_keyboard=True,
)

HELP = (
    "🎰 <b>Виртуальное казино</b>\n"
    "Монеты ненастоящие и не имеют реальной стоимости, это просто игра.\n\n"
    "<b>Игры</b>\n"
    "/slots 100 — автомат (три одинаковых: x10, три семёрки: x30)\n"
    "/dice 100 — кубик против бота (победа x2, ничья: возврат)\n"
    "/coin 100 орёл — монетка (победа x2)\n"
    "/blackjack 100 — блэкджек (победа x2, блэкджек x2.5)\n"
    "/hilo 100 — карты: угадывай выше или ниже, множитель растёт\n\n"
    "<b>Доходы</b>\n"
    "/estate — недвижимость, /robots — роботы\n"
    "/buy 1 [кол-во] — купить, /sell 1 [кол-во] — продать\n"
    "/collect — забрать накопленный доход\n\n"
    "<b>Прочее</b>\n"
    "/balance — баланс, /daily — бонус раз в 24 часа\n"
    "/give 100 — перевод (ответом на сообщение игрока)\n"
    "/top — богатейшие игроки, /myid — твой Telegram ID\n"
    "/addmoney — выдача монет (только админ)\n\n"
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
    new = add_balance(uid, DAILY_BONUS)
    await message.answer(f"🎁 Бонус {fmt(DAILY_BONUS)}! Баланс: {fmt(new)}")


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


# ---------- Недвижимость и роботы: команды ----------
@dp.message(Command("estate"))
@dp.message(F.text == "🏠 Недвижимость")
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
    await message.answer(f"💸 Собрано: {fmt(amount)}. Баланс: {fmt(get_balance(uid))}")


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
    await refresh_shop(call, "robots" if pid in ROBOTS else "estate")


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
    await refresh_shop(call, shop)


# ---------- Карточные игры: команды ----------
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


@dp.message(Command("blackjack", "bj"))
async def blackjack(message: Message, command: CommandObject):
    ensure_user(message.from_user)
    uid = message.from_user.id
    game = load_game(uid)
    if game:
        await send_existing_game(message, game)
        return
    bet, err = check_bet(message.from_user, first_arg(command))
    if err:
        await message.answer(err)
        return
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
        await message.answer(bj_text(state, reveal=True, footer=footer))
        return
    save_game(uid, "bj", state)
    await message.answer(bj_text(state), reply_markup=bj_markup())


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


@dp.message(Command("hilo"))
async def hilo(message: Message, command: CommandObject):
    ensure_user(message.from_user)
    uid = message.from_user.id
    game = load_game(uid)
    if game:
        await send_existing_game(message, game)
        return
    bet, err = check_bet(message.from_user, first_arg(command))
    if err:
        await message.answer(err)
        return
    add_balance(uid, -bet)
    deck = new_deck()
    state = {"bet": bet, "deck": deck, "card": deck.pop(), "mult": 1.0, "streak": 0}
    save_game(uid, "hl", state)
    text, markup = hl_render(state)
    await message.answer(text, reply_markup=markup)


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


# ---------- Простые игры ----------
@dp.message(Command("slots"))
async def slots(message: Message, command: CommandObject):
    bet, err = check_bet(message.from_user, first_arg(command))
    if err:
        await message.answer(err)
        return
    uid = message.from_user.id
    add_balance(uid, -bet)  # ставка списывается сразу
    dice = await message.answer_dice(emoji=DiceEmoji.SLOT_MACHINE)
    await asyncio.sleep(3)  # ждём окончания анимации
    mult = SLOT_PAYOUTS.get(dice.dice.value, 0)
    if mult:
        new = add_balance(uid, bet * mult)
        text = f"🎉 Выигрыш x{mult}: +{fmt(bet * mult)}!"
    else:
        new = get_balance(uid)
        text = f"😔 Не повезло: -{fmt(bet)}."
    await message.answer(f"{text}\nБаланс: {fmt(new)}")


@dp.message(Command("dice"))
async def dice_game(message: Message, command: CommandObject):
    bet, err = check_bet(message.from_user, first_arg(command))
    if err:
        await message.answer(err)
        return
    uid = message.from_user.id
    add_balance(uid, -bet)
    mine = await message.answer_dice(emoji=DiceEmoji.DICE)
    theirs = await message.answer_dice(emoji=DiceEmoji.DICE)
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
    await message.answer(f"{text}\nБаланс: {fmt(new)}")


@dp.message(Command("coin"))
async def coin(message: Message, command: CommandObject):
    parts = command.args.split() if command.args else []
    if len(parts) < 2 or parts[1].lower() not in ("орёл", "орел", "решка"):
        await message.answer("Пример: /coin 100 орёл (или решка)")
        return
    bet, err = check_bet(message.from_user, parts[0])
    if err:
        await message.answer(err)
        return
    pick = "решка" if parts[1].lower() == "решка" else "орёл"
    result = random.choice(["орёл", "решка"])
    uid = message.from_user.id
    if pick == result:
        new = add_balance(uid, bet)
        text = f"🪙 Выпал {result}! Выигрыш +{fmt(bet)}."
    else:
        new = add_balance(uid, -bet)
        text = f"🪙 Выпал {result}. Проигрыш -{fmt(bet)}."
    await message.answer(f"{text}\nБаланс: {fmt(new)}")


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


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
