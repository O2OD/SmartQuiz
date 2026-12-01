import contextlib
from collections import OrderedDict
from aiogram import Bot
from aiogram.types import ReplyKeyboardRemove

MAX_TRACKED_CHATS = 5000
MAX_MSGS_PER_CHAT = 200

chat_messages: OrderedDict[int, list[int]] = OrderedDict()


def track_msg(chat_id: int, message_id: int):
    if chat_id in chat_messages:
        chat_messages.move_to_end(chat_id)
        bucket = chat_messages[chat_id]
    else:
        if len(chat_messages) >= MAX_TRACKED_CHATS:
            chat_messages.popitem(last=False)
        bucket = []
        chat_messages[chat_id] = bucket

    if message_id not in bucket:
        bucket.append(message_id)
        if len(bucket) > MAX_MSGS_PER_CHAT:
            del bucket[:-MAX_MSGS_PER_CHAT]


async def delete_ids(bot: Bot, chat_id: int, msg_ids: list[int]):
    unique_ids = list(dict.fromkeys(mid for mid in msg_ids if mid))
    if not unique_ids:
        return

    for i in range(0, len(unique_ids), 100):
        chunk = unique_ids[i:i + 100]
        try:
            await bot.delete_messages(chat_id=chat_id, message_ids=chunk)
        except Exception:
            for mid in chunk:
                with contextlib.suppress(Exception):
                    await bot.delete_message(chat_id=chat_id, message_id=mid)


async def clean_chat(
    bot: Bot,
    chat_id: int,
    extra_ids: list[int] | None = None,
    keep_id: int | None = None
):
    tracked = chat_messages.pop(chat_id, [])
    to_delete = list(dict.fromkeys(tracked + (extra_ids or [])))
    if keep_id is not None:
        to_delete = [mid for mid in to_delete if mid != keep_id]
    await delete_ids(bot, chat_id, to_delete)


async def remove_reply_kb(bot: Bot, chat_id: int):
    with contextlib.suppress(Exception):
        temp = await bot.send_message(chat_id, "⏳", reply_markup=ReplyKeyboardRemove())
        await bot.delete_message(chat_id=chat_id, message_id=temp.message_id)