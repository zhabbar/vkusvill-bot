import os
os.environ["OPENAI_AGENTS_DISABLE_TRACING"] = "1"

import asyncio
import ast
import json
import re
import time
from pathlib import Path
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties

from config import create_mcp_server, create_agent, MODEL_NAME, MAX_TURNS
from agents import Runner
from agents.exceptions import MaxTurnsExceeded
from agents.stream_events import RunItemStreamEvent
from logging_config import setup_logging, get_logger

# Настройка логирования
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_FILE = os.getenv("LOG_FILE")  # например, /var/log/vkusvill-bot.log
logger = setup_logging(LOG_LEVEL, LOG_FILE)
log = get_logger(__name__)

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")

if not BOT_TOKEN:
    log.critical("BOT_TOKEN не задан в .env!")
    raise RuntimeError("BOT_TOKEN не задан в .env!")

ALLOWED_USERS_FILE = Path(__file__).parent / "allowed_users.txt"

# Файл-маркер готовности, который проверяет healthcheck в docker-compose
READY_FILE = Path(os.getenv("READY_FILE", "/tmp/vkusvill-bot-ready"))


def get_allowed_users() -> set[int]:
    ids: set[int] = set()
    try:
        with open(ALLOWED_USERS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                try:
                    ids.add(int(line))
                except ValueError:
                    log.warning(f"Некорректный ID в allowed_users.txt: {line!r}")
    except FileNotFoundError:
        log.warning(f"Файл {ALLOWED_USERS_FILE} не найден — доступ запрещён всем")
    except PermissionError as e:
        # Без этого бот падал бы на КАЖДОМ сообщении, оставаясь "healthy".
        log.critical(
            f"Нет доступа на чтение {ALLOWED_USERS_FILE}: {e}. "
            f"На хосте выполните: chmod 644 allowed_users.txt"
        )
        raise
    return ids


def validate_allowed_users_file() -> None:
    """
    Проверяем читаемость белого списка при старте.

    Файл монтируется в контейнер (bind mount) и принадлежит root на хосте.
    Если права 600, процесс под appuser не может его прочитать, и бот
    ломается на первом же сообщении. Лучше упасть сразу при запуске,
    чтобы это поймал healthcheck и CI, чем работать "здоровым" и молча
    отказывать всем.
    """
    if not ALLOWED_USERS_FILE.exists():
        return
    try:
        allowed = get_allowed_users()
    except PermissionError as e:
        raise RuntimeError(
            f"{ALLOWED_USERS_FILE} не читается пользователем контейнера ({e}). "
            f"Исправьте права на хосте: chmod 644 allowed_users.txt"
        ) from e

    if not allowed:
        log.warning(
            f"{ALLOWED_USERS_FILE} не содержит ни одного ID — "
            f"бот будет отказывать всем пользователям"
        )
    else:
        log.info(f"Белый список: {len(allowed)} пользовател(ь/я), файл доступен на чтение")


def human_tool_name(tool_name: str) -> str:
    mapping = {
        "vkusvill_recipes": "🔍 Ищу рецепт",
        "vkusvill_products_search": "🛒 Ищу товар",
        "vkusvill_product_details": "📋 Уточняю детали",
        "vkusvill_product_barcode": "📊 По штрихкоду",
        "vkusvill_product_analogs": "🔄 Ищу аналоги",
        "vkusvill_products_discount": "🏷 Ищу акции",
        "vkusvill_cart_link_create": "🛍 Собираю корзину",
        "vkusvill_shops": "📍 Ищу магазины",
    }
    return mapping.get(tool_name, f"🔧 {tool_name}")


def describe_args(tool_name: str, args: dict) -> str:
    if tool_name in ("vkusvill_products_search", "vkusvill_recipes"):
        q = args.get("q") or args.get("query")
        if q:
            return f"«{q}»"
    if tool_name == "vkusvill_product_details" and "id" in args:
        return f"id={args['id']}"
    if tool_name == "vkusvill_cart_link_create":
        items = args.get("products", [])
        return f"({len(items)} товаров)"
    return ""


def _get_text_from_mcp_output(output) -> str:
    """
    Извлекает текст из ответа MCP-инструмента.
    MCP возвращает объект ToolCallResult с полем .content (список TextContent).
    """
    # Случай 1: объект с .content (список элементов с .text)
    if hasattr(output, "content"):
        content = output.content
        if isinstance(content, list):
            texts = []
            for c in content:
                if hasattr(c, "text"):
                    texts.append(c.text)
                elif isinstance(c, dict) and "text" in c:
                    texts.append(c["text"])
            if texts:
                return "\n".join(texts)

    # Случай 2: список (list) элементов
    if isinstance(output, list):
        texts = []
        for c in output:
            if hasattr(c, "text"):
                texts.append(c.text)
            elif isinstance(c, dict) and "text" in c:
                texts.append(c["text"])
        if texts:
            return "\n".join(texts)

    # Случай 3: строка — возможно, это питоновский dict repr
    raw_str = str(output)
    try:
        d = ast.literal_eval(raw_str)
        if isinstance(d, dict):
            if "text" in d:
                return str(d["text"])
            if "content" in d and isinstance(d["content"], list) and d["content"]:
                c0 = d["content"][0]
                if isinstance(c0, dict) and "text" in c0:
                    return str(c0["text"])
    except (ValueError, SyntaxError):
        pass

    return raw_str


def format_tool_output(tool_name: str, output) -> str:
    """Превращает ответ MCP в читаемую строку."""
    payload_str = _get_text_from_mcp_output(output)

    try:
        data = json.loads(payload_str)
    except json.JSONDecodeError:
        preview = payload_str[:200].replace("<", "<").replace(">", ">")
        return f"<code>{preview}</code>"

    # --- Поиск товаров ---
    if tool_name == "vkusvill_products_search":
        items = data.get("data", {}).get("items", [])
        meta = data.get("data", {}).get("meta", {})
        if not items:
            return "❌ Ничего не найдено"
        lines = [f"Найдено {meta.get('total', '?')} товаров. Первые:"]
        for item in items[:3]:
            name = item.get("name", "?")
            price = item.get("price", {}).get("current", "?")
            unit = item.get("unit", "шт")
            if len(name) > 50:
                name = name[:50] + "…"
            lines.append(f"  • {name} — {price} ₽/{unit}")
        return "\n".join(lines)

    # --- Рецепты ---
    if tool_name == "vkusvill_recipes":
        recipes = data.get("data", {}).get("items", [])
        if not recipes:
            return "❌ Рецепты не найдены"
        first = recipes[0]
        name = first.get("name", "?")
        return f"📖 {name}"

    # --- Корзина ---
    if tool_name == "vkusvill_cart_link_create":
        link = data.get("data", {}).get("link", "")
        return f'🔗 Корзина создана: <a href="{link}">открыть</a>'

    # --- Детали товара ---
    if tool_name == "vkusvill_product_details":
        item = data.get("data", {})
        price = item.get("price", {}).get("current", "?")
        return f"📋 {item.get('name', '?')} — {price} ₽"

    # --- Fallback ---
    preview = payload_str[:200].replace("<", "<").replace(">", ">")
    return f"<code>{preview}</code>"


def clean_broken_html(text: str) -> str:
    """
    Убирает сломанные HTML-теги, но сохраняет URL как текст.
    Используется, если модель сгенерировала невалидный HTML.
    """
    # Сначала заменяем <a href="URL">текст</a> на "текст (URL)"
    clean = re.sub(
        r'<a\s+href="([^"]+)"[^>]*>(.*?)</a>',
        r"\2 (\1)",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    # Удаляем остальные теги
    clean = re.sub(r"<[^>]+>", "", clean)
    # Раскодируем HTML-энтити
    clean = clean.replace("<", "<").replace(">", ">").replace("&", "&")
    return clean


def truncate(text: str, limit: int = 1500) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n…<обрезано>"


# Создаём бота с настройками по умолчанию
bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML)
)
dp = Dispatcher()

mcp_server = None
agent = None


async def init_agent():
    global mcp_server, agent
    log.info("Инициализация MCP сервера и агента...")
    try:
        mcp_server = await create_mcp_server()
        await mcp_server.__aenter__()
        agent = await create_agent(mcp_server)
        log.info(f"✅ Агент инициализирован. Модель: {MODEL_NAME}. MAX_TURNS: {MAX_TURNS}")
    except Exception as e:
        log.exception("Ошибка инициализации агента")
        raise


@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    user_id = message.from_user.id
    if user_id not in get_allowed_users():
        log.warning(f"Попытка доступа от неавторизованного пользователя: {user_id}")
        await message.answer("🔒 Извините, бот работает только для избранных пользователей.")
        return
    
    log.info(f"Команда /start от пользователя {user_id}")
    short_model = MODEL_NAME.split("/")[-1].replace(":free", "")
    await message.answer(
        f"Привет! Я помогу собрать корзину во ВкусВилле.\n\n"
        f"Напиши, что хочешь приготовить. Например:\n"
        f"«Собери продукты для борща на 4 порции»\n\n"
        f"<i>Модель: {short_model}</i>",
        parse_mode="HTML",
    )


@dp.message(Command("model"))
async def cmd_model(message: types.Message):
    user_id = message.from_user.id
    if user_id not in get_allowed_users():
        await message.answer("🔒 Извините, бот работает только для избранных пользователей.")
        return
    await message.answer(f"🤖 Активная модель:\n<code>{MODEL_NAME}</code>", parse_mode="HTML")


@dp.message(Command("logs"))
async def cmd_logs(message: types.Message):
    """Показать последние логи (только для админов)"""
    user_id = message.from_user.id
    if user_id not in get_allowed_users():
        await message.answer("🔒 Нет доступа.")
        return
    
    if LOG_FILE and Path(LOG_FILE).exists():
        try:
            with open(LOG_FILE, "r", encoding="utf-8") as f:
                lines = f.readlines()[-50:]  # последние 50 строк
            await message.answer(f"<pre>{''.join(lines)}</pre>", parse_mode="HTML")
        except Exception as e:
            await message.answer(f"Ошибка чтения логов: {e}")
    else:
        await message.answer("Логи в файл не настроены (LOG_FILE).")


@dp.message()
async def handle_message(message: types.Message):
    user_id = message.from_user.id
    if user_id not in get_allowed_users():
        log.warning(f"Сообщение от неавторизованного пользователя {user_id}: {message.text[:50]}")
        await message.answer("🔒 Извините, бот работает только для избранных пользователей.")
        return

    if agent is None:
        log.warning("Агент ещё не готов")
        await message.answer("Агент ещё не готов, попробуйте через минуту.")
        return

    log.info(f"Новое сообщение от {user_id}: {message.text[:100]}")
    short_model = MODEL_NAME.split("/")[-1].replace(":free", "")
    start_time = time.time()

    await message.answer(
        f"🤔 Начинаю работу…\n<i>Модель: {short_model}, лимит шагов: {MAX_TURNS}</i>",
        parse_mode="HTML",
    )

    try:
        result = Runner.run_streamed(
            agent,
            input=message.text,
            max_turns=MAX_TURNS,
        )

        tools_used = {}
        step = 0
        last_tool_name = None

        async for event in result.stream_events():
            if isinstance(event, RunItemStreamEvent):
                item_type = getattr(event.item, "type", None)

                if item_type == "tool_call_item":
                    step += 1
                    tool_name = getattr(event.item.raw_item, "name", "инструмент")
                    last_tool_name = tool_name
                    tools_used[tool_name] = tools_used.get(tool_name, 0) + 1

                    args_display = ""
                    try:
                        raw_args = getattr(event.item.raw_item, "arguments", "{}")
                        args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                        args_display = describe_args(tool_name, args)
                    except Exception:
                        pass

                    elapsed = int(time.time() - start_time)
                    text = (
                        f"<b>Шаг {step}/{MAX_TURNS}</b> · {elapsed} сек\n"
                        f"{human_tool_name(tool_name)} {args_display}".strip()
                    )
                    await message.answer(text, parse_mode="HTML")

                elif item_type == "tool_call_output_item":
                    # Передаём сам объект, а не str()
                    raw_output = getattr(event.item, "output", "")
                    formatted = format_tool_output(last_tool_name or "", raw_output)
                    await message.answer(
                        f"📥 <b>Ответ:</b>\n{formatted}",
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                    )

        elapsed = int(time.time() - start_time)
        final_output = result.final_output

        await message.answer(
            f"✅ <b>Готово за {elapsed} сек. Шагов: {step}/{MAX_TURNS}</b>",
            parse_mode="HTML",
        )

        if final_output:
            try:
                await message.answer(
                    truncate(final_output),
                    parse_mode="HTML",
                    disable_web_page_preview=False,
                )
            except Exception as send_error:
                log.warning(f"HTML parse failed, cleaning: {send_error}")
                # Очищаем от сломанных тегов и отправляем как plain text
                clean = clean_broken_html(truncate(final_output))
                await message.answer(
                    clean,
                    disable_web_page_preview=False,
                )
        else:
            log.warning(f"Пустой финальный ответ для пользователя {user_id}")
            await message.answer(
                "⚠️ Финальный ответ пустой. Возможно, модель ушла в цикл "
                "или превысила лимит шагов."
            )

    except MaxTurnsExceeded:
        elapsed = int(time.time() - start_time)
        log.warning(f"Превышен лимит шагов для пользователя {user_id} за {elapsed} сек")
        await message.answer(
            f"⏱ <b>Превышен лимит шагов ({elapsed} сек).</b>\n"
            f"Лимит: {MAX_TURNS}. Модель зациклилась. Попробуйте назвать "
            f"конкретное блюдо или увеличьте MAX_TURNS в .env.",
            parse_mode="HTML",
        )
    except Exception as e:
        elapsed = int(time.time() - start_time)
        log.exception(f"Ошибка при обработке сообщения от {user_id} за {elapsed} сек")
        await message.answer(
            f"❌ <b>Ошибка через {elapsed} сек:</b>\n<code>{type(e).__name__}: {e}</code>",
            parse_mode="HTML",
        )


async def main():
    log.info("🚀 Запуск VkusVill Bot...")

    # Маркер готовности: его проверяет docker healthcheck. Пока файла нет,
    # контейнер считается нездоровым — значит бот реально не начал работу,
    # а не просто "процесс запущен".
    READY_FILE.parent.mkdir(parents=True, exist_ok=True)
    READY_FILE.unlink(missing_ok=True)

    # Падаем сразу при старте, если белый список недоступен на чтение
    validate_allowed_users_file()

    await init_agent()
    log.info("✅ Бот запущен, начинаю поллинг")

    # Сообщаем docker'у, что агент готов и поллинг стартует
    READY_FILE.write_text(str(int(time.time())), encoding="utf-8")

    # Небольшая пауза перед стартом поллинга, чтобы не попасть в flood control при частых рестартах
    await asyncio.sleep(2)
    
    # Polling с обработкой flood control
    while True:
        try:
            await dp.start_polling(bot)
        except Exception as e:
            # Если это flood control - ждём и пробуем снова
            from aiogram.exceptions import TelegramRetryAfter
            if isinstance(e, TelegramRetryAfter):
                retry_after = e.retry_after
                log.warning(f"Flood control: жду {retry_after} секунд перед перезапуском поллинга")
                await asyncio.sleep(retry_after + 1)
                continue
            # Иные ошибки — логируем и перезапускаем через 5 секунд
            log.exception(f"Ошибка поллинга: {e}. Перезапуск через 5 сек...")
            await asyncio.sleep(5)
            continue
        break  # Нормальное завершение (KeyboardInterrupt и т.п.)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("👋 Бот остановлен пользователем")
    except Exception as e:
        log.exception("Критическая ошибка")
        raise