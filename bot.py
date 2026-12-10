import asyncio
import os

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

# Токен берём из переменной окружения: export BOT_TOKEN="123:ABC..."
TOKEN = os.getenv("BOT_TOKEN")

bot = Bot(token=TOKEN)
dp = Dispatcher()

menu = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="Привет"), KeyboardButton(text="Помощь")]],
    resize_keyboard=True,
)


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(
        f"Привет, {message.from_user.first_name}! Я простой бот.",
        reply_markup=menu,
    )


@dp.message(Command("help"))
@dp.message(F.text == "Помощь")
async def help_cmd(message: Message):
    await message.answer("Команды:\n/start — начать\n/help — помощь")


@dp.message(F.text == "Привет")
async def hello(message: Message):
    await message.answer("Привет! 👋")


@dp.message()
async def echo(message: Message):
    # Повторяет любой другой текст
    if message.text:
        await message.answer(message.text)


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
