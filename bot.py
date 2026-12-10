import asyncio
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

# Слоты: значение Telegram-кубика -> множитель выигрыша
SLOT_PAYOUTS = {64: 30, 1: 10, 22: 10, 43: 10}  # 64 = три семёрки

# Недвижимость: id -> (название, цена, доход в час)
ESTATE = {
    1: ("🛏 Комната", 5_000, 25),
    2: ("🏢 Квартира", 25_000, 140),
    3: ("🏡 Дом", 100_000, 600),
    4: ("🏰 Вилла", 500_000, 3_200),
    5: ("🏙 Небоскрёб", 5_000_000, 38_000),
}
SELL_RATE = 0.7  # при продаже возвращается 70% цены
COLLECT_CAP_HOURS = 24  # доход копится не дольше 24 часов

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


# ---------- Недвижимость: логика ----------
def owned(uid: int) -> dict:
    rows = db.execute(
        "SELECT prop_id, qty FROM properties WHERE user_id=?", (uid,)
    ).fetchall()
    return {pid: qty for pid, qty in rows if pid in ESTATE}


def hourly_income(uid: int) -> int:
    return sum(ESTATE[pid][2] * qty for pid, qty in owned(uid).items())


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
    if pid not in ESTATE or qty < 1:
        return "Такой недвижимости нет. Список: /estate"
    name, price, income = ESTATE[pid]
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
    if pid not in ESTATE or qty < 1 or have < qty:
        return f"Столько нет в наличии (у тебя: {have}). Список: /estate"
    name, price, _ = ESTATE[pid]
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


def render_estate(uid: int):
    mine = owned(uid)
    lines = [
        "🏘 <b>Недвижимость</b>",
        f"Приносит доход каждый час, копится до {COLLECT_CAP_HOURS} ч. "
        f"Продажа: {int(SELL_RATE * 100)}% цены.\n",
    ]
    for pid, (name, price, income) in ESTATE.items():
        lines.append(
            f"{pid}. {name} — {fmt(price)}, +{fmt(income)}/ч (у тебя: {mine.get(pid, 0)})"
        )
    lines.append(
        f"\n📈 Твой доход: {fmt(hourly_income(uid))}/ч\n"
        f"💼 Накоплено: {fmt(pending_income(uid))}\n"
        f"Продать: /sell номер [количество]"
    )
    rows = [
        [InlineKeyboardButton(text=f"Купить {ESTATE[pid][0]}", callback_data=f"buy:{pid}")]
        for pid in ESTATE
    ]
    rows.append([InlineKeyboardButton(text="💸 Собрать доход", callback_data="collect")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- Меню ----------
menu = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="💰 Баланс"), KeyboardButton(text="🎁 Бонус")],
        [KeyboardButton(text="🏠 Недвижимость"), KeyboardButton(text="💸 Собрать")],
        [KeyboardButton(text="🏆 Топ"), KeyboardButton(text="ℹ️ Помощь")],
    ],
    resize_keyboard=True,
)

HELP = (
    "🎰 <b>Виртуальное казино</b>\n"
    "Монеты ненастоящие и не имеют реальной стоимости, это просто игра.\n\n"
    "<b>Игры</b>\n"
    "/slots 100 — автомат (три одинаковых: x10, три семёрки: x30)\n"
    "/dice 100 — кубик против бота (победа x2, ничья: возврат)\n"
    "/coin 100 орёл — монетка (победа x2)\n\n"
    "<b>Недвижимость</b>\n"
    "/estate — магазин и твои объекты\n"
    "/buy 1 [кол-во] — купить, /sell 1 [кол-во] — продать\n"
    "/collect — забрать доход\n\n"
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
    current = ensure_user_id(target_id, name, update_name=(target_id == message.from_user.id or bool(reply)))
    delta = max(amount, -current)  # баланс не уходит в минус
    new = add_balance(target_id, delta)
    sign = "+" if delta >= 0 else ""
    await message.answer(f"✅ Игроку {target_id}: {sign}{fmt(delta)}. Новый баланс: {fmt(new)}")


# ---------- Недвижимость: команды ----------
@dp.message(Command("estate"))
@dp.message(F.text == "🏠 Недвижимость")
async def estate(message: Message):
    ensure_user(message.from_user)
    text, markup = render_estate(message.from_user.id)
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
        await message.answer("Пример: /buy 1 или /buy 2 3. Номера: /estate")
        return
    await message.answer(buy_property(message.from_user, pid, qty))


@dp.message(Command("sell"))
async def sell_cmd(message: Message, command: CommandObject):
    pid, qty = parse_prop_args(command)
    if pid is None:
        await message.answer("Пример: /sell 1 или /sell 2 3. Номера: /estate")
        return
    await message.answer(sell_property(message.from_user, pid, qty))


@dp.message(Command("collect"))
@dp.message(F.text == "💸 Собрать")
async def collect_cmd(message: Message):
    ensure_user(message.from_user)
    uid = message.from_user.id
    if not hourly_income(uid):
        await message.answer("У тебя нет недвижимости. Загляни в /estate")
        return
    amount = settle(uid)
    await message.answer(f"💸 Собрано: {fmt(amount)}. Баланс: {fmt(get_balance(uid))}")


async def refresh_estate(call: CallbackQuery):
    text, markup = render_estate(call.from_user.id)
    try:
        await call.message.edit_text(text, reply_markup=markup, parse_mode="HTML")
    except Exception:
        pass  # текст не изменился


@dp.callback_query(F.data.startswith("buy:"))
async def buy_callback(call: CallbackQuery):
    pid = int(call.data.split(":")[1])
    result = buy_property(call.from_user, pid, 1)
    await call.answer(result[:190], show_alert=True)
    await refresh_estate(call)


@dp.callback_query(F.data == "collect")
async def collect_callback(call: CallbackQuery):
    ensure_user(call.from_user)
    uid = call.from_user.id
    if not hourly_income(uid):
        await call.answer("У тебя пока нет недвижимости.", show_alert=True)
        return
    amount = settle(uid)
    await call.answer(f"Собрано: {fmt(amount)}", show_alert=True)
    await refresh_estate(call)


# ---------- Игры ----------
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
