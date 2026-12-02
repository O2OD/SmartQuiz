import asyncio
import contextlib
import html
import logging
import random
import time
import uuid
from collections import OrderedDict
from urllib.parse import quote
from aiogram import Router, Bot, types, F
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from sqlalchemy import select
from app.database.engine import async_session_maker
from app.database.models import Quiz, Result, User
from app.services.cleaner import track_msg, clean_chat, delete_ids, remove_reply_kb

play_router = Router()

MAX_MISTAKE_CACHE = 2000

solo_sessions = {}
active_polls = {}
active_runs = {}
last_mistakes: OrderedDict[int, dict] = OrderedDict()

active_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="⏸ Pauza"), KeyboardButton(text="⏹ To'xtatish")],
        [KeyboardButton(text="🔄 Boshidan boshlash")]
    ],
    resize_keyboard=True
)

paused_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="▶️ Davom etish"), KeyboardButton(text="⏹ To'xtatish")],
        [KeyboardButton(text="🔄 Boshidan boshlash")]
    ],
    resize_keyboard=True
)


def format_time(seconds: int) -> str:
    m, s = divmod(max(0, int(seconds)), 60)
    if m == 0:
        return f"{s} soniya"
    if s == 0:
        return f"{m} daqiqa"
    return f"{m} daqiqa {s} soniya"


def _save_mistakes(user_id: int, payload: dict):
    if user_id in last_mistakes:
        last_mistakes.move_to_end(user_id)
    elif len(last_mistakes) >= MAX_MISTAKE_CACHE:
        last_mistakes.popitem(last=False)
    last_mistakes[user_id] = payload


def _clear_active_poll(session: dict | None):
    if session:
        if session.get("active_poll_id"):
            active_polls.pop(session["active_poll_id"], None)
            session["active_poll_id"] = None
        session["active_poll_msg_id"] = None


def cancel_active_quiz(user_id: int) -> bool:
    had_run = active_runs.pop(user_id, None) is not None
    session = solo_sessions.pop(user_id, None)
    if session:
        _clear_active_poll(session)
        return True
    return had_run


def _prepare_questions(raw_questions: list[dict], shuffle_questions: bool) -> list[dict]:
    prepared = []
    if not isinstance(raw_questions, list):
        return prepared

    for item in raw_questions:
        if not isinstance(item, dict):
            continue
        raw_opts = item.get("variantlar", [])
        if not isinstance(raw_opts, list):
            continue

        try:
            togri = int(item.get("togri", 0))
        except (TypeError, ValueError):
            continue

        if not (0 <= togri < len(raw_opts)):
            continue

        cleaned = []
        seen = set()
        has_correct = False

        for idx, raw_opt in enumerate(raw_opts):
            opt_text = str(raw_opt).strip()[:100]
            if not opt_text:
                continue
            is_ok = idx == togri
            key = opt_text.lower()
            if key in seen:
                if is_ok and not has_correct:
                    for c_idx, (existing_text, _) in enumerate(cleaned):
                        if existing_text.lower() == key:
                            cleaned[c_idx] = (existing_text, True)
                            has_correct = True
                            break
                continue
            seen.add(key)
            cleaned.append((opt_text, is_ok))
            if is_ok:
                has_correct = True

        if len(cleaned) < 2 or not has_correct:
            continue

        if len(cleaned) > 10:
            correct_entry = next(entry for entry in cleaned if entry[1])
            others = [entry for entry in cleaned if not entry[1]][:9]
            cleaned = [correct_entry] + others

        random.shuffle(cleaned)
        new_togri = next(i for i, (_, is_ok) in enumerate(cleaned) if is_ok)
        savol_text = str(item.get("savol", "")).strip()[:275]
        if not savol_text:
            continue

        prepared.append({
            "savol": savol_text,
            "variantlar": [text for text, _ in cleaned],
            "togri": new_togri
        })

    if shuffle_questions:
        random.shuffle(prepared)

    return prepared


def _build_launch_kb(quiz_id: str, total: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"🔀 Aralash boshlash ({total} ta)", callback_data=f"launch_q:{quiz_id}:shuffle")],
        [InlineKeyboardButton(text=f"📋 Tartib bilan boshlash ({total} ta)", callback_data=f"launch_q:{quiz_id}:ordered")],
        [InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="back_to_hub")]
    ])


async def launch_quiz(
    user_id: int,
    chat_id: int,
    bot: Bot,
    quiz_id: str,
    subject: str,
    time_limit: int,
    raw_questions: list[dict],
    total_quiz_questions: int,
    shuffle_questions: bool = True,
    is_mistake_mode: bool = False,
    extra_delete_ids: list[int] | None = None
):
    cancel_active_quiz(user_id)
    run_id = uuid.uuid4().hex
    active_runs[user_id] = run_id

    try:
        await clean_chat(bot, chat_id, extra_ids=extra_delete_ids)
        if active_runs.get(user_id) != run_id:
            return

        questions = _prepare_questions(raw_questions, shuffle_questions)
        if not questions:
            active_runs.pop(user_id, None)
            await remove_reply_kb(bot, chat_id)
            sent = await bot.send_message(
                chat_id,
                "⚠️ Bu testda yaroqli savollar topilmadi.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="back_to_hub")]
                ])
            )
            track_msg(chat_id, sent.message_id)
            return

        safe_limit = max(5, min(600, int(time_limit or 15)))

        if not is_mistake_mode:
            async with async_session_maker() as db_session:
                db_quiz = await db_session.get(Quiz, quiz_id)
                if db_quiz:
                    db_quiz.play_count = (db_quiz.play_count or 0) + 1
                    await db_session.commit()

        if active_runs.get(user_id) != run_id:
            return

        solo_sessions[user_id] = {
            "run_id": run_id,
            "chat_id": chat_id,
            "quiz_id": quiz_id,
            "subject": subject,
            "time_limit": safe_limit,
            "total_quiz_questions": total_quiz_questions,
            "questions": questions,
            "current_idx": 0,
            "score": 0,
            "misses": 0,
            "total_missed": 0,
            "wrong_questions": [],
            "pause_msgs": [],
            "status": "active",
            "elapsed": 0.0,
            "active_since": None,
            "active_poll_id": None,
            "active_poll_msg_id": None,
            "is_mistake_mode": is_mistake_mode,
            "shuffle_questions": shuffle_questions
        }

        safe_subject = html.escape(subject or "Test")
        prefix = "🔁 <b>Xatolar ustida ishlash</b>" if is_mistake_mode else f"🚀 <b>{safe_subject}</b>"

        msg = await bot.send_message(chat_id, "⏳ Tayyorlaning...")
        track_msg(chat_id, msg.message_id)
        for i in (3, 2, 1):
            await asyncio.sleep(0.8)
            if active_runs.get(user_id) != run_id:
                with contextlib.suppress(Exception):
                    await msg.delete()
                return
            with contextlib.suppress(Exception):
                await msg.edit_text(f"⏳ {i}...")
        with contextlib.suppress(Exception):
            await msg.delete()

        if active_runs.get(user_id) != run_id:
            return

        start_msg = await bot.send_message(
            chat_id,
            f"{prefix} boshlandi! ({len(questions)} ta savol)",
            reply_markup=active_kb,
            parse_mode="HTML"
        )
        track_msg(chat_id, start_msg.message_id)

        session = solo_sessions.get(user_id)
        if not session or session.get("run_id") != run_id:
            return
        session["active_since"] = time.time()
        await ask_solo_question(user_id, bot)
    except TelegramForbiddenError:
        cancel_active_quiz(user_id)
    except Exception:
        logging.exception("launch_quiz error for user=%s quiz=%s", user_id, quiz_id)
        cancel_active_quiz(user_id)
        with contextlib.suppress(Exception):
            await remove_reply_kb(bot, chat_id)
            err_msg = await bot.send_message(
                chat_id,
                "⚠️ Testni boshlashda texnik xatolik yuz berdi. Qaytadan urinib ko'ring.",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="🔄 Qaytadan urinish", callback_data=f"restart_test_{quiz_id}")],
                    [InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="back_to_hub")]
                ])
            )
            track_msg(chat_id, err_msg.message_id)


async def start_shared_quiz(target, bot: Bot, quiz_id: str):
    user_id = target.from_user.id
    chat_id = target.chat.id if isinstance(target, types.Message) else target.message.chat.id
    extra = [target.message_id] if isinstance(target, types.Message) else [target.message.message_id]

    async with async_session_maker() as session:
        db_quiz = await session.get(Quiz, quiz_id)

    if not db_quiz:
        await remove_reply_kb(bot, chat_id)
        sent = await bot.send_message(chat_id, "⚠️ Test topilmadi yoki o'chirilgan.")
        await clean_chat(bot, chat_id, extra_ids=extra, keep_id=sent.message_id)
        track_msg(chat_id, sent.message_id)
        return

    await launch_quiz(
        user_id=user_id,
        chat_id=chat_id,
        bot=bot,
        quiz_id=db_quiz.id,
        subject=db_quiz.subject,
        time_limit=db_quiz.time_limit,
        raw_questions=db_quiz.questions,
        total_quiz_questions=len(db_quiz.questions),
        shuffle_questions=True,
        is_mistake_mode=False,
        extra_delete_ids=extra
    )


async def ask_solo_question(user_id: int, bot: Bot):
    session = solo_sessions.get(user_id)
    if not session or session.get("status") != "active":
        return

    run_id = session["run_id"]
    chat_id = session["chat_id"]
    questions = session["questions"]
    idx = session["current_idx"]

    while idx < len(questions):
        if active_runs.get(user_id) != run_id:
            return

        q = questions[idx]
        q_header = f"{idx + 1}/{len(questions)}. "
        q_text = q_header + q["savol"][:300 - len(q_header)]
        options = [o[:100] for o in q["variantlar"][:10]]

        try:
            msg = await bot.send_poll(
                chat_id=chat_id,
                question=q_text,
                options=options,
                type="quiz",
                is_anonymous=False,
                correct_option_id=q["togri"],
                open_period=session["time_limit"],
                reply_markup=active_kb
            )
            track_msg(chat_id, msg.message_id)
            if active_runs.get(user_id) != run_id or session.get("status") != "active":
                await delete_ids(bot, chat_id, [msg.message_id])
                return

            poll_id = msg.poll.id
            session["active_poll_id"] = poll_id
            session["active_poll_msg_id"] = msg.message_id
            active_polls[poll_id] = {"user_id": user_id, "correct_id": q["togri"], "run_id": run_id}
            asyncio.create_task(monitor_poll_timeout(user_id, run_id, poll_id, session["time_limit"], bot))
            return
        except TelegramForbiddenError:
            cancel_active_quiz(user_id)
            return
        except TelegramBadRequest as e:
            logging.warning("send_poll skipped q_idx=%s user=%s err=%s", idx, user_id, e)
            session["current_idx"] += 1
            idx = session["current_idx"]
            continue

    await finish_solo_test(user_id, bot, session)


async def monitor_poll_timeout(user_id: int, run_id: str, poll_id: str, timeout: int, bot: Bot):
    await asyncio.sleep(timeout + 1)

    poll_data = active_polls.pop(poll_id, None)
    if not poll_data:
        return

    session = solo_sessions.get(user_id)
    if (
        not session
        or session.get("run_id") != run_id
        or session.get("status") != "active"
        or session.get("active_poll_id") != poll_id
    ):
        return

    idx = session["current_idx"]
    if idx < len(session["questions"]):
        session["wrong_questions"].append(session["questions"][idx])

    session["misses"] += 1
    session["total_missed"] += 1
    session["current_idx"] += 1
    session["active_poll_id"] = None
    session["active_poll_msg_id"] = None

    if session["misses"] >= 2 and session["current_idx"] < len(session["questions"]):
        session["status"] = "paused"
        if session["active_since"] is not None:
            session["elapsed"] += time.time() - session["active_since"]
            session["active_since"] = None
        try:
            p_msg = await bot.send_message(
                chat_id=session["chat_id"],
                text="⏸ <b>Test avtomatik pauza qilindi.</b>\nKetma-ket 2 ta savolga javob bermadingiz.",
                reply_markup=paused_kb,
                parse_mode="HTML"
            )
            track_msg(session["chat_id"], p_msg.message_id)
            session["pause_msgs"].append(p_msg.message_id)
        except TelegramForbiddenError:
            cancel_active_quiz(user_id)
    else:
        await ask_solo_question(user_id, bot)


@play_router.poll_answer()
async def handle_poll_answer(pa: types.PollAnswer, bot: Bot):
    poll_data = active_polls.pop(pa.poll_id, None)
    if not poll_data:
        return

    user_id = poll_data["user_id"]
    session = solo_sessions.get(user_id)
    if (
        not session
        or session.get("run_id") != poll_data.get("run_id")
        or session.get("active_poll_id") != pa.poll_id
    ):
        return

    is_correct = bool(pa.option_ids) and pa.option_ids[0] == poll_data["correct_id"]
    idx = session["current_idx"]

    if is_correct:
        session["score"] += 1
    elif idx < len(session["questions"]):
        session["wrong_questions"].append(session["questions"][idx])

    session["misses"] = 0
    session["current_idx"] += 1
    session["active_poll_id"] = None
    session["active_poll_msg_id"] = None

    if session.get("status") == "active":
        await ask_solo_question(user_id, bot)


@play_router.message(F.text == "⏸ Pauza")
async def manual_pause(message: types.Message, bot: Bot):
    user_id = message.from_user.id
    session = solo_sessions.get(user_id)
    if session and session.get("status") == "active":
        session["status"] = "paused"
        if session["active_since"] is not None:
            session["elapsed"] += time.time() - session["active_since"]
            session["active_since"] = None

        poll_msg_id = session.get("active_poll_msg_id")
        _clear_active_poll(session)
        if poll_msg_id:
            await delete_ids(bot, message.chat.id, [poll_msg_id])

        track_msg(message.chat.id, message.message_id)
        session["pause_msgs"].append(message.message_id)
        p_msg = await message.answer(
            "⏸ <b>Test pauza qilindi.</b>\nDavom etish uchun tugmani bosing.",
            reply_markup=paused_kb,
            parse_mode="HTML"
        )
        track_msg(message.chat.id, p_msg.message_id)
        session["pause_msgs"].append(p_msg.message_id)
    else:
        await remove_reply_kb(bot, message.chat.id)
        await delete_ids(bot, message.chat.id, [message.message_id])


@play_router.message(F.text == "▶️ Davom etish")
async def resume_solo_test(message: types.Message, bot: Bot):
    user_id = message.from_user.id
    session = solo_sessions.get(user_id)
    if session and session.get("status") == "paused":
        to_clean = session["pause_msgs"] + [message.message_id]
        session["pause_msgs"] = []
        await delete_ids(bot, message.chat.id, to_clean)
        session["status"] = "active"
        session["misses"] = 0
        session["active_since"] = time.time()
        await ask_solo_question(user_id, bot)
    else:
        await remove_reply_kb(bot, message.chat.id)
        await delete_ids(bot, message.chat.id, [message.message_id])


@play_router.message(F.text == "⏹ To'xtatish")
async def manual_stop(message: types.Message, bot: Bot, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    session = solo_sessions.get(user_id)
    if not session:
        await remove_reply_kb(bot, message.chat.id)
        await delete_ids(bot, message.chat.id, [message.message_id])
        return

    track_msg(message.chat.id, message.message_id)
    _clear_active_poll(session)
    await finish_solo_test(user_id, bot, session, force_stop=True)


@play_router.message(F.text == "🔄 Boshidan boshlash")
async def manual_restart_msg(message: types.Message, bot: Bot, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    session = solo_sessions.get(user_id)
    if not session:
        await remove_reply_kb(bot, message.chat.id)
        await delete_ids(bot, message.chat.id, [message.message_id])
        return

    quiz_id = session["quiz_id"]
    is_mistake_mode = session["is_mistake_mode"]
    shuffle_questions = session["shuffle_questions"]

    if is_mistake_mode:
        await launch_quiz(
            user_id=user_id,
            chat_id=message.chat.id,
            bot=bot,
            quiz_id=quiz_id,
            subject=session["subject"],
            time_limit=session["time_limit"],
            raw_questions=session["questions"],
            total_quiz_questions=session["total_quiz_questions"],
            shuffle_questions=True,
            is_mistake_mode=True,
            extra_delete_ids=[message.message_id]
        )
        return

    async with async_session_maker() as db_session:
        db_quiz = await db_session.get(Quiz, quiz_id)

    if not db_quiz:
        cancel_active_quiz(user_id)
        await remove_reply_kb(bot, message.chat.id)
        sent = await bot.send_message(
            message.chat.id,
            "⚠️ Test topilmadi yoki o'chirilgan.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="back_to_hub")]
            ])
        )
        await clean_chat(bot, message.chat.id, extra_ids=[message.message_id], keep_id=sent.message_id)
        track_msg(message.chat.id, sent.message_id)
        return

    await launch_quiz(
        user_id=user_id,
        chat_id=message.chat.id,
        bot=bot,
        quiz_id=db_quiz.id,
        subject=db_quiz.subject,
        time_limit=db_quiz.time_limit,
        raw_questions=db_quiz.questions,
        total_quiz_questions=len(db_quiz.questions),
        shuffle_questions=shuffle_questions,
        is_mistake_mode=False,
        extra_delete_ids=[message.message_id]
    )


@play_router.callback_query(F.data.startswith("restart_test_"))
async def open_quiz_settings(call: types.CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    quiz_id = call.data.split("restart_test_", 1)[1]
    async with async_session_maker() as session:
        db_quiz = await session.get(Quiz, quiz_id)

    if not db_quiz:
        return await call.answer("Test topilmadi yoki o'chirilgan.", show_alert=True)

    await call.answer()
    total = len(db_quiz.questions)
    safe_subject = html.escape(db_quiz.subject)

    sent = await bot.send_message(
        call.message.chat.id,
        f"⚙️ <b>{safe_subject}</b>\n"
        f"📊 Jami savollar: <b>{total} ta</b> | ⏱ Vaqt: <b>{db_quiz.time_limit}s</b>\n\n"
        "Testni qaysi tartibda boshlaymiz?",
        reply_markup=_build_launch_kb(quiz_id, total),
        parse_mode="HTML"
    )
    await clean_chat(bot, call.message.chat.id, extra_ids=[call.message.message_id], keep_id=sent.message_id)
    track_msg(call.message.chat.id, sent.message_id)


@play_router.callback_query(F.data.startswith("launch_q:"))
async def launch_quiz_callback(call: types.CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    parts = call.data.split(":")
    if len(parts) == 3:
        _, quiz_id, mode = parts
    elif len(parts) == 4:
        _, quiz_id, _, mode = parts
    else:
        return await call.answer("Noto'g'ri buyruq.", show_alert=True)

    shuffle_questions = mode == "shuffle"

    async with async_session_maker() as session:
        db_quiz = await session.get(Quiz, quiz_id)

    if not db_quiz:
        return await call.answer("Test topilmadi yoki o'chirilgan.", show_alert=True)

    await call.answer()
    await launch_quiz(
        user_id=call.from_user.id,
        chat_id=call.message.chat.id,
        bot=bot,
        quiz_id=db_quiz.id,
        subject=db_quiz.subject,
        time_limit=db_quiz.time_limit,
        raw_questions=db_quiz.questions,
        total_quiz_questions=len(db_quiz.questions),
        shuffle_questions=shuffle_questions,
        is_mistake_mode=False,
        extra_delete_ids=[call.message.message_id]
    )


@play_router.callback_query(F.data == "retry_mistakes")
async def retry_mistakes_callback(call: types.CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    data = last_mistakes.get(call.from_user.id)
    if not data or not data.get("questions"):
        return await call.answer("Qayta ishlash uchun xato savollar topilmadi.", show_alert=True)

    await call.answer()
    await launch_quiz(
        user_id=call.from_user.id,
        chat_id=call.message.chat.id,
        bot=bot,
        quiz_id=data["quiz_id"],
        subject=data["subject"],
        time_limit=data["time_limit"],
        raw_questions=data["questions"],
        total_quiz_questions=data["total_quiz_questions"],
        shuffle_questions=True,
        is_mistake_mode=True,
        extra_delete_ids=[call.message.message_id]
    )


@play_router.callback_query(F.data == "show_mistakes")
async def show_mistakes_callback(call: types.CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    data = last_mistakes.get(call.from_user.id)
    if not data or not data.get("questions"):
        return await call.answer("Xato qilingan savollar topilmadi.", show_alert=True)

    await call.answer()
    chat_id = call.message.chat.id
    await clean_chat(bot, chat_id, extra_ids=[call.message.message_id])

    header = f"🔍 <b>Xato va o'tkazib yuborilgan savollar ({len(data['questions'])} ta):</b>\n━━━━━━━━━━━━━━━━━━\n"
    chunk = header

    for idx, q in enumerate(data["questions"], 1):
        safe_q = html.escape(q["savol"])
        safe_ans = html.escape(q["variantlar"][q["togri"]])
        entry = f"<b>{idx}.</b> {safe_q}\n✅ <i>{safe_ans}</i>\n\n"
        if len(chunk) + len(entry) > 3900:
            sent = await bot.send_message(chat_id, chunk, parse_mode="HTML")
            track_msg(chat_id, sent.message_id)
            chunk = ""
        chunk += entry

    if chunk.strip():
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"🔁 Xatolarni qayta ishlash ({len(data['questions'])})", callback_data="retry_mistakes")],
            [InlineKeyboardButton(text="🔄 Qayta topshirish", callback_data=f"restart_test_{data['quiz_id']}")],
            [InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="back_to_hub")]
        ])
        sent = await bot.send_message(chat_id, chunk, reply_markup=kb, parse_mode="HTML")
        track_msg(chat_id, sent.message_id)


@play_router.callback_query(F.data.startswith("top_10_"))
async def show_top_10(call: types.CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    quiz_id = call.data.split("top_10_", 1)[1]

    async with async_session_maker() as session:
        db_quiz = await session.get(Quiz, quiz_id)
        if not db_quiz:
            return await call.answer("Test topilmadi.", show_alert=True)

        stmt = (
            select(User.user_id, User.full_name, Result.score, Result.total, Result.time_spent)
            .join(User, Result.user_id == User.user_id)
            .where(Result.quiz_id == quiz_id)
            .order_by(Result.score.desc(), Result.time_spent.asc())
        )
        res = await session.execute(stmt)
        all_attempts = res.all()

    top_users = []
    seen_users = set()

    for uid, name, score, total, time_spent in all_attempts:
        if uid not in seen_users:
            top_users.append((name, score, total, time_spent))
            seen_users.add(uid)
        if len(top_users) == 10:
            break

    if not top_users:
        return await call.answer("Bazada hali hech kim bu testni ishlagani yo'q.", show_alert=True)

    await call.answer()
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    text = f"🏆 <b>{html.escape(db_quiz.subject)} — TOP 10 Reyting</b>\n━━━━━━━━━━━━━━━━━━\n"
    for idx, (name, score, total, time_spent) in enumerate(top_users, 1):
        display_name = html.escape((name or "Foydalanuvchi")[:20])
        place = medals.get(idx, f"<b>{idx}.</b>")
        text += f"{place} {display_name} — <b>{score}/{total}</b> ({format_time(time_spent)})\n"

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Testni boshlash", callback_data=f"restart_test_{quiz_id}")],
        [InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="back_to_hub")]
    ])
    sent = await bot.send_message(call.message.chat.id, text, reply_markup=kb, parse_mode="HTML")
    await clean_chat(bot, call.message.chat.id, extra_ids=[call.message.message_id], keep_id=sent.message_id)
    track_msg(call.message.chat.id, sent.message_id)


async def finish_solo_test(user_id: int, bot: Bot, session: dict, force_stop: bool = False):
    _clear_active_poll(session)
    chat_id = session["chat_id"]

    elapsed = session.get("elapsed", 0.0)
    if session.get("active_since") is not None:
        elapsed += time.time() - session["active_since"]
    raw_time = max(1, round(elapsed))

    total_q = len(session["questions"])
    correct = session["score"]
    missed = session["total_missed"]
    seen_q = min(session["current_idx"], total_q) if force_stop else total_q
    wrong = max(0, seen_q - correct - missed)
    percent = round((correct / seen_q) * 100, 1) if seen_q > 0 else 0

    quiz_id = session["quiz_id"]
    subject = session["subject"]
    time_limit = session["time_limit"]
    total_quiz_questions = session["total_quiz_questions"]
    is_mistake_mode = session["is_mistake_mode"]
    wrong_questions = session["wrong_questions"]
    run_id = session.get("run_id")

    if not is_mistake_mode and seen_q > 0:
        async with async_session_maker() as db_session:
            db_session.add(Result(
                user_id=user_id,
                quiz_id=quiz_id,
                score=correct,
                total=seen_q,
                time_spent=raw_time
            ))
            await db_session.commit()

    if wrong_questions:
        _save_mistakes(user_id, {
            "quiz_id": quiz_id,
            "subject": subject,
            "time_limit": time_limit,
            "total_quiz_questions": total_quiz_questions,
            "questions": wrong_questions
        })
    else:
        last_mistakes.pop(user_id, None)

    if active_runs.get(user_id) == run_id:
        active_runs.pop(user_id, None)
    solo_sessions.pop(user_id, None)

    bot_info = await bot.get_me()
    link = f"https://t.me/{bot_info.username}?start=test_{quiz_id}"
    share_text = (
        f"📚 Test: {subject}\n"
        f"📊 Savollar soni: {total_quiz_questions} ta\n"
        f"⏱ Vaqt: {time_limit} soniya\n\n"
        "Bilimingizni sinab ko'ring:"
    )
    share_url = f"https://t.me/share/url?url={quote(link, safe='')}&text={quote(share_text, safe='')}"

    kb_rows = []
    if wrong_questions:
        kb_rows.append([InlineKeyboardButton(text=f"🔁 Xatolarni qayta ishlash ({len(wrong_questions)})", callback_data="retry_mistakes")])
        kb_rows.append([InlineKeyboardButton(text=f"🔍 Xatolarni ko'rish ({len(wrong_questions)})", callback_data="show_mistakes")])

    kb_rows.append([InlineKeyboardButton(text="🔄 Qayta topshirish", callback_data=f"restart_test_{quiz_id}")])
    kb_rows.append([
        InlineKeyboardButton(text="🏆 Reyting", callback_data=f"top_10_{quiz_id}"),
        InlineKeyboardButton(text="↗️ Ulashish", url=share_url)
    ])
    kb_rows.append([InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="back_to_hub")])

    if is_mistake_mode:
        title = "🛑 Mashq to'xtatildi!" if force_stop else "🏁 Xatolar ustida ishlash yakunlandi!"
    else:
        title = "🛑 Test to'xtatildi!" if force_stop else "🏁 Test yakunlandi!"

    footer = "Mashq natijasi reytingga yozilmaydi." if is_mistake_mode else "Natijangiz saqlandi! Quyidagi amallardan birini tanlang:"

    text = (
        f"<b>{title}</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📝 <b>Mavzu:</b> {html.escape(subject)}\n"
        f"📊 <b>Jami savollar:</b> {seen_q} ta\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"✅ <b>To'g'ri:</b> {correct} ta ({percent}%)\n"
        f"❌ <b>Xato:</b> {wrong} ta\n"
        f"⏳ <b>Tashlab ketilgan:</b> {missed} ta\n"
        f"⏱ <b>Sarflangan vaqt:</b> {format_time(raw_time)}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"{footer}"
    )

    try:
        await remove_reply_kb(bot, chat_id)
        res_msg = await bot.send_message(
            chat_id,
            text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
            parse_mode="HTML"
        )
        await clean_chat(bot, chat_id, keep_id=res_msg.message_id)
        track_msg(chat_id, res_msg.message_id)
    except TelegramForbiddenError:
        pass