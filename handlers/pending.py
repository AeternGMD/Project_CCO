import logging
from urllib.parse import urlsplit

from aiogram.types import Message, MessageEntity

from database.models import get_player_by_nick, get_player_by_tg
from services.demonlist_api import DemonlistAPIError, fetch_pending_records
from utils.profile_pages import split_profile_text
from utils.record_links import LinkedText


logger = logging.getLogger(__name__)


def _video_link(value):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    value = value.strip()
    if any(char.isspace() or not char.isprintable() for char in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme in ("https", "http") and parsed.hostname and not parsed.username and not parsed.password:
            return value
    except ValueError:
        pass
    return None


def _pending_text(nickname, records):
    header = f"{nickname} — ожидающие реквесты ({len(records)})\n\n"
    parts = [header]
    offset = len(header.encode("utf-16-le")) // 2
    entities = []

    for index, record in enumerate(records, 1):
        level = record.get("level")
        level = level if isinstance(level, dict) else {}
        position = level.get("placement")
        placement = f"#{position} " if isinstance(position, int) and position > 0 else ""
        name = level.get("name") or "Уровень без названия"
        line = f"{index}. {placement}{name}"
        percent = record.get("percent")
        if percent is not None:
            line += f" · {percent}%"
        offset += len(line.encode("utf-16-le")) // 2
        url = _video_link(record.get("video_url"))
        if url:
            separator = " · "
            label = "Видео"
            entities.append(MessageEntity(
                type="text_link", offset=offset + len(separator), length=len(label), url=url,
            ))
            line += separator + label
            offset += len(separator) + len(label)
        parts.append(line + "\n")
        offset += 1

    return LinkedText("".join(parts), entities)


async def cmd_pending(message: Message):
    parts = (message.text or "").split(maxsplit=1)
    nickname = parts[1].strip() if len(parts) == 2 else ""
    if not nickname or nickname.lower() == "me":
        player = await get_player_by_tg(message.from_user.id) if message.from_user else None
        if not player:
            await message.answer("Telegram ещё не привязан к профилю. Укажите ник, например /pending Mr Spaced.")
            return
    else:
        player = await get_player_by_nick(nickname)
        if not player:
            await message.answer("Игрок не найден. Проверьте ник.")
            return

    demonlist_id = str(player.get("demonlist_id") or "").strip()
    if not demonlist_id.isascii() or not demonlist_id.isdecimal() or not demonlist_id.lstrip("0"):
        await message.answer("У игрока отсутствует действительный ID Demonlist.")
        return

    try:
        records = await fetch_pending_records(demonlist_id)
    except DemonlistAPIError as exc:
        logger.warning("Failed to load pending records for Demonlist player %s: %s", demonlist_id, exc)
        await message.answer("Не удалось загрузить ожидающие реквесты из Demonlist. Попробуйте позже.")
        return

    nickname = player["nickname"]
    if not records:
        await message.answer(f"{nickname} — среди доступных записей ожидающих реквестов нет.", parse_mode=None)
        return

    for page in split_profile_text(_pending_text(nickname, records)):
        await message.answer(page, parse_mode=None, entities=page.entities, disable_web_page_preview=True)
