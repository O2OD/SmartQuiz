import html
import os
import uuid
from io import BytesIO
from urllib.parse import quote
from aiogram import Router, Bot, types, F
from aiogram.filters import CommandStart, Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
from sqlalchemy import select, delete, func
from app.database.engine import async_session_maker
from app.database.models import User, Quiz, Result
from app.handlers.play import cancel_active_quiz
from app.services.cleaner import track_msg, clean_chat, delete_ids, remove_reply_kb
from app.services.docx import async_parse_docx

creator_router = Router()


def not_command(message: types.Message) -> bool:
    return not (message.text and message.text.startswith("/"))


class QuizCreate(StatesGroup):
    waiting_for_file = State()
    waiting_for_title = State()
    time = State()


class QuizEdit(StatesGroup):
    waiting_for_new_title = State()


def get_start_hub_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Yangi test yaratish", callback_data="action_create_test")],
        [InlineKeyboardButton(text="📂 Mening testlarim", callback_data="action_my_tests_0")],
        [InlineKeyboardButton(text="❓ Qo'llanma", callback_data="action_help")]
    ])


def get_time_kb(prefix: str, cancel_cb: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="10 soniya", callback_data=f"{prefix}_10"),
            InlineKeyboardButton(text="15 soniya", callback_data=f"{prefix}_15"),
            InlineKeyboardButton(text="20 soniya", callback_data=f"{prefix}_20")
        ],
        [
            InlineKeyboardButton(text="30 soniya", callback_data=f"{prefix}_30"),
            InlineKeyboardButton(text="45 soniya", callback_data=f"{prefix}_45"),
            InlineKeyboardButton(text="60 soniya", callback_data=f"{prefix}_60")
        ],
        [InlineKeyboardButton(text="⬅️ Bekor qilish", callback_data=cancel_cb)]
    ])


def build_share_data(bot_username: str, quiz_id: str, subject: str, q_count: int, time_limit: int) -> tuple[str, str]:
    link = f"https://t.me/{bot_username}?start=test_{quiz_id}"
    share_text = (
        f"📚 Test: {subject}\n"
        f"📊 Savollar: {q_count} ta\n"
        f"⏱ Vaqt: {time_limit} soniya\n\n"
        "Bilimingizni sinab ko'ring:"
    )
    share_url = f"https://t.me/share/url?url={quote(link, safe='')}&text={quote(share_text, safe='')}"
    return link, share_url


async def send_clean_screen(
    bot: Bot,
    chat_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    extra_delete_ids: list[int] | None = None,
    photo_path: str | None = None
):
    if photo_path and os.path.exists(photo_path):
        sent = await bot.send_photo(
            chat_id=chat_id,
            photo=FSInputFile(photo_path),
            caption=text,
            reply_markup=reply_markup,
            parse_mode="HTML"
        )
    else:
        sent = await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode="HTML"
        )
    await clean_chat(bot, chat_id, extra_ids=extra_delete_ids, keep_id=sent.message_id)
    track_msg(chat_id, sent.message_id)
    return sent


async def render_my_tests(event: types.Message | types.CallbackQuery, bot: Bot, page: int = 0):
    user_id = event.from_user.id
    chat_id = event.chat.id if isinstance(event, types.Message) else event.message.chat.id
    extra = [event.message_id] if isinstance(event, types.Message) else [event.message.message_id]

    async with async_session_maker() as session:
        total_quizzes = await session.scalar(select(func.count(Quiz.id)).where(Quiz.owner_id == user_id)) or 0
        if total_quizzes > 0 and page * 10 >= total_quizzes:
            page = max(0, (total_quizzes - 1) // 10)
        stmt = (
            select(Quiz)
            .where(Quiz.owner_id == user_id)
            .order_by(Quiz.created_at.desc())
            .offset(page * 10)
            .limit(10)
        )
        result = await session.execute(stmt)
        quizzes = result.scalars().all()

    if total_quizzes == 0:
        text = "📭 Siz hali birorta ham test yaratmabsiz."
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Yangi test yaratish", callback_data="action_create_test")],
            [InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="back_to_hub")]
        ])
    else:
        total_pages = (total_quizzes - 1) // 10 + 1
        buttons = [
            [InlineKeyboardButton(text=f"📝 {q.subject}", callback_data=f"view_quiz_{q.id}")]
            for q in quizzes
        ]
        nav_buttons = []
        if page > 0:
            nav_buttons.append(InlineKeyboardButton(text="⬅️ Oldingi", callback_data=f"action_my_tests_{page - 1}"))
        if (page + 1) * 10 < total_quizzes:
            nav_buttons.append(InlineKeyboardButton(text="Keyingi ➡️", callback_data=f"action_my_tests_{page + 1}"))
        if nav_buttons:
            buttons.append(nav_buttons)
        buttons.append([InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="back_to_hub")])
        kb = InlineKeyboardMarkup(inline_keyboard=buttons)
        text = (
            f"📂 <b>Siz yaratgan testlar ({total_quizzes} ta):</b>\n"
            f"<i>Sahifa: {page + 1}/{total_pages}</i>\n\n"
            "Kerakli test ustiga bosing:"
        )

    await send_clean_screen(bot, chat_id, text, reply_markup=kb, extra_delete_ids=extra)


async def render_single_quiz(
    target: types.Message | types.CallbackQuery,
    bot: Bot,
    quiz_id: str,
    notice: str = ""
):
    chat_id = target.chat.id if isinstance(target, types.Message) else target.message.chat.id
    extra = [target.message_id] if isinstance(target, types.Message) else [target.message.message_id]

    async with async_session_maker() as session:
        db_quiz = await session.get(Quiz, quiz_id)

    if not db_quiz:
        if isinstance(target, types.CallbackQuery):
            await target.answer("Test topilmadi yoki o'chirilgan.", show_alert=True)
            return
        await send_clean_screen(bot, chat_id, "⚠️ Test topilmadi yoki o'chirilgan.", reply_markup=get_start_hub_kb(), extra_delete_ids=extra)
        return

    bot_info = await bot.get_me()
    link, share_url = build_share_data(
        bot_info.username, quiz_id, db_quiz.subject, len(db_quiz.questions), db_quiz.time_limit
    )
    safe_subject = html.escape(db_quiz.subject)
    plays = getattr(db_quiz, "play_count", 0) or 0

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Testni ishlash", callback_data=f"restart_test_{quiz_id}")],
        [InlineKeyboardButton(text="🏆 Reyting", callback_data=f"top_10_{quiz_id}")],
        [
            InlineKeyboardButton(text="✏️ Nomini o'zgartirish", callback_data=f"edit_title_{quiz_id}"),
            InlineKeyboardButton(text="⏱ Vaqtini o'zgartirish", callback_data=f"edit_time_{quiz_id}")
        ],
        [InlineKeyboardButton(text="↗️ Do'stlarga ulashish", url=share_url)],
        [InlineKeyboardButton(text="🗑 Testni o'chirish", callback_data=f"ask_del_quiz_{quiz_id}")],
        [InlineKeyboardButton(text="⬅️ Ortga (Testlar ro'yxati)", callback_data="action_my_tests_0")]
    ])

    prefix = f"{notice}\n\n" if notice else ""
    text = (
        f"{prefix}📝 <b>Test ma'lumotlari:</b>\n\n"
        f"📚 <b>Mavzu:</b> {safe_subject}\n"
        f"📊 <b>Savollar soni:</b> {len(db_quiz.questions)} ta\n"
        f"⏱ <b>Vaqt:</b> {db_quiz.time_limit} soniya\n"
        f"👥 <b>Boshlangan:</b> {plays} marta\n"
        f"🔗 <b>Havola:</b> <code>{link}</code>"
    )

    await send_clean_screen(bot, chat_id, text, reply_markup=kb, extra_delete_ids=extra)


@creator_router.message(CommandStart())
async def start_cmd(message: types.Message, bot: Bot, command: CommandObject, state: FSMContext):
    await state.clear()
    if cancel_active_quiz(message.from_user.id):
        await remove_reply_kb(bot, message.chat.id)

    async with async_session_maker() as session:
        user = await session.get(User, message.from_user.id)
        if not user:
            session.add(User(
                user_id=message.from_user.id,
                full_name=message.from_user.full_name,
                username=message.from_user.username
            ))
        else:
            user.full_name = message.from_user.full_name
            user.username = message.from_user.username
        await session.commit()

    if command.args and command.args.startswith("test_"):
        quiz_id = command.args.split("test_", 1)[1]
        async with async_session_maker() as session:
            db_quiz = await session.get(Quiz, quiz_id)

        if not db_quiz:
            return await send_clean_screen(
                bot,
                message.chat.id,
                "⚠️ Test topilmadi yoki o'chirilgan.",
                reply_markup=get_start_hub_kb(),
                extra_delete_ids=[message.message_id]
            )

        bot_info = await bot.get_me()
        _, share_url = build_share_data(
            bot_info.username, quiz_id, db_quiz.subject, len(db_quiz.questions), db_quiz.time_limit
        )
        safe_subject = html.escape(db_quiz.subject)

        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 Testni boshlash", callback_data=f"restart_test_{quiz_id}")],
            [InlineKeyboardButton(text="🏆 Reyting", callback_data=f"top_10_{quiz_id}")],
            [InlineKeyboardButton(text="↗️ Do'stlarga ulashish", url=share_url)],
            [InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="back_to_hub")]
        ])

        text = (
            f"📖 <b>Testga taklif qilindingiz!</b>\n\n"
            f"📚 <b>Mavzu:</b> {safe_subject}\n"
            f"📊 <b>Savollar:</b> {len(db_quiz.questions)} ta\n"
            f"⏱ <b>Har bir savolga:</b> {db_quiz.time_limit} soniya\n\n"
            "Tayyor bo'lsangiz, boshlash tugmasini bosing:"
        )
        return await send_clean_screen(
            bot,
            message.chat.id,
            text,
            reply_markup=kb,
            extra_delete_ids=[message.message_id]
        )

    text = (
        "👋 <b>SmartQuiz platformasiga xush kelibsiz!</b>\n\n"
        "Quyidagi bo'limlardan birini tanlang:"
    )
    await send_clean_screen(
        bot,
        message.chat.id,
        text,
        reply_markup=get_start_hub_kb(),
        extra_delete_ids=[message.message_id]
    )


@creator_router.callback_query(F.data.startswith("action_my_tests_"))
@creator_router.message(Command("mytests"))
async def show_my_tests(event: types.Message | types.CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    chat_id = event.chat.id if isinstance(event, types.Message) else event.message.chat.id
    if cancel_active_quiz(event.from_user.id):
        await remove_reply_kb(bot, chat_id)

    page = 0
    if isinstance(event, types.CallbackQuery):
        await event.answer()
        page = int(event.data.split("_")[-1])
    await render_my_tests(event, bot, page=page)


@creator_router.callback_query(F.data == "action_help")
@creator_router.message(Command("help"))
async def help_cmd(event: types.Message | types.CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    chat_id = event.chat.id if isinstance(event, types.Message) else event.message.chat.id
    extra = [event.message_id] if isinstance(event, types.Message) else [event.message.message_id]
    if isinstance(event, types.CallbackQuery):
        await event.answer()
    elif cancel_active_quiz(event.from_user.id):
        await remove_reply_kb(bot, chat_id)

    text = (
        "💡 <b>SmartQuiz qo'llanmasi</b>\n\n"
        "1. Microsoft Word (.docx) dasturida savollarni tayyorlang.\n"
        "2. Har bir savolni '1. ', '2. ' kabi raqam bilan boshlang.\n"
        "3. Variantlarni alohida qatorlarga yozing.\n"
        "4. To'g'ri javob oldiga yulduzcha (<code>*</code>) qo'ying.\n"
        "5. Faylni yuborgach, testga o'zingiz xohlagan nomni bering.\n"
        "6. Har bir savol uchun vaqt me'yorini tanlang.\n\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "👨‍💻 <b>Dasturlash xizmatlari:</b>\n"
        "Agar sizga ham shaxsiy Web-sayt, Telegram bot, SaaS ilova yoki IT loyihalar kerak bo'lsa, kanalimizni kuzatib boring:\n"
        "👉 <b>@tirkashovozod</b>\n"
        "<i>(Kanalga obuna bo'lish ixtiyoriy, botdan doimiy foydalanish bepul!)</i>"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🏠 Asosiy menyu", callback_data="back_to_hub")]
    ])
    await send_clean_screen(
        bot,
        chat_id,
        text,
        reply_markup=kb,
        extra_delete_ids=extra,
        photo_path="namuna.png"
    )


@creator_router.message(Command("clear"))
async def clear_cmd(message: types.Message, bot: Bot, state: FSMContext):
    await state.clear()
    if cancel_active_quiz(message.from_user.id):
        await remove_reply_kb(bot, message.chat.id)
    text = "🧹 <b>Chat tozalandi!</b>\n\nQuyidagi bo'limlardan birini tanlang:"
    await send_clean_screen(
        bot,
        message.chat.id,
        text,
        reply_markup=get_start_hub_kb(),
        extra_delete_ids=[message.message_id]
    )


@creator_router.callback_query(F.data == "back_to_hub")
async def back_to_hub_callback(call: types.CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    await call.answer()
    if cancel_active_quiz(call.from_user.id):
        await remove_reply_kb(bot, call.message.chat.id)
    text = "👋 <b>SmartQuiz asosiy menyusi:</b>\n\nQuyidagi bo'limlardan birini tanlang:"
    await send_clean_screen(
        bot,
        call.message.chat.id,
        text,
        reply_markup=get_start_hub_kb(),
        extra_delete_ids=[call.message.message_id]
    )


@creator_router.callback_query(F.data == "action_create_test")
async def ask_for_docx_file(call: types.CallbackQuery, bot: Bot, state: FSMContext):
    await state.set_state(QuizCreate.waiting_for_file)
    await call.answer()
    text = (
        "📄 Yangi test tuzish uchun savollar yozilgan <b>.docx</b> faylingizni yuboring.\n\n"
        "<b>Format talabi:</b>\n"
        "1. Savol raqam bilan boshlanishi kerak (masalan: <code>1. Savol?</code>)\n"
        "2. To'g'ri javob oldiga yulduzcha (<code>*</code>) qo'yiladi.\n"
        "3. Fayl yuklangach, testga o'zingiz nom berasiz (masalan: <i>Ona tili (1-50)</i>)."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Bekor qilish", callback_data="back_to_hub")]
    ])
    await send_clean_screen(
        bot,
        call.message.chat.id,
        text,
        reply_markup=kb,
        extra_delete_ids=[call.message.message_id],
        photo_path="namuna.png"
    )


@creator_router.message(QuizCreate.waiting_for_file, F.document)
async def handle_doc(message: types.Message, bot: Bot, state: FSMContext):
    cancel_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Bekor qilish", callback_data="back_to_hub")]
    ])
    file_name = (message.document.file_name or "").lower()
    if not file_name.endswith(".docx"):
        return await send_clean_screen(
            bot,
            message.chat.id,
            "⚠️ Faqat <b>.docx</b> formatidagi fayl qabul qilinadi. Qaytadan yuboring:",
            reply_markup=cancel_kb,
            extra_delete_ids=[message.message_id]
        )

    if message.document.file_size and message.document.file_size > 2 * 1024 * 1024:
        return await send_clean_screen(
            bot,
            message.chat.id,
            "⚠️ <b>Xatolik!</b> Fayl hajmi 2 MB dan oshmasligi kerak. Kichikroq fayl yuboring:",
            reply_markup=cancel_kb,
            extra_delete_ids=[message.message_id]
        )

    try:
        file = await bot.get_file(message.document.file_id)
        buf = BytesIO()
        await bot.download_file(file.file_path, destination=buf)
        questions, report = await async_parse_docx(buf.getvalue())
    except Exception:
        return await send_clean_screen(
            bot,
            message.chat.id,
            "❌ <b>Faylni ochib bo'lmadi!</b>\nFayl buzilgan yoki haqiqiy .docx formatida emas.",
            reply_markup=cancel_kb,
            extra_delete_ids=[message.message_id]
        )

    if not questions:
        notes = []
        if report["skipped_no_answer"]:
            notes.append(f"• {report['skipped_no_answer']} ta savolda to'g'ri javob oldiga <code>*</code> qo'yilmagan.")
        if report["skipped_few_options"]:
            notes.append(f"• {report['skipped_few_options']} ta savolda variantlar 2 tadan kam.")
        extra = "\n".join(notes) if notes else "Word avtomatik raqamlashidan foydalanmang va to'g'ri javob oldiga <code>*</code> qo'ying."
        return await send_clean_screen(
            bot,
            message.chat.id,
            f"❌ <b>Fayldan yaroqli savol topilmadi!</b>\n\n{extra}",
            reply_markup=cancel_kb,
            extra_delete_ids=[message.message_id]
        )

    if len(questions) > 100:
        return await send_clean_screen(
            bot,
            message.chat.id,
            f"⚠️ <b>Cheklov:</b> Bitta testda maksimal 100 ta savol bo'lishi mumkin.\n"
            f"Sizning faylingizda {len(questions)} ta savol topildi.",
            reply_markup=cancel_kb,
            extra_delete_ids=[message.message_id]
        )

    await state.update_data(q=questions)
    await state.set_state(QuizCreate.waiting_for_title)

    warnings = []
    if report["skipped_no_answer"]:
        warnings.append(f"⚠️ {report['skipped_no_answer']} ta savol tashlab ketildi (<code>*</code> belgisi yo'q).")
    if report["skipped_few_options"]:
        warnings.append(f"⚠️ {report['skipped_few_options']} ta savol tashlab ketildi (variantlar 2 tadan kam).")
    if report.get("multi_answer_fixed"):
        warnings.append(f"⚠️ {report['multi_answer_fixed']} ta savolda bir nechta <code>*</code> topildi — birinchisi to'g'ri javob olindi.")
    if report["trimmed"]:
        warnings.append(f"✂️ {report['trimmed']} ta uzun matn Telegram limitiga moslab qisqartirildi.")

    warn_block = ("\n" + "\n".join(warnings) + "\n") if warnings else ""
    text = (
        f"✅ <b>{len(questions)} ta savol muvaffaqiyatli o'qildi!</b>{warn_block}\n"
        "✍️ Endi ushbu test uchun <b>nom/mavzu</b> yuboring:\n"
        "<i>(Namuna: Fizika (1-50) yoki Tarix 1-blok)</i>"
    )
    await send_clean_screen(
        bot,
        message.chat.id,
        text,
        reply_markup=cancel_kb,
        extra_delete_ids=[message.message_id]
    )


@creator_router.message(QuizCreate.waiting_for_file, not_command)
async def handle_non_doc(message: types.Message, bot: Bot):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Bekor qilish", callback_data="back_to_hub")]
    ])
    await send_clean_screen(
        bot,
        message.chat.id,
        "📄 Iltimos, savollar yozilgan <b>.docx</b> fayl yuboring yoki bekor qiling.",
        reply_markup=kb,
        extra_delete_ids=[message.message_id]
    )


@creator_router.message(QuizCreate.waiting_for_title, F.text, not_command)
async def handle_test_title(message: types.Message, bot: Bot, state: FSMContext):
    title = message.text.strip()
    if not title or len(title) > 100:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Bekor qilish", callback_data="back_to_hub")]
        ])
        return await send_clean_screen(
            bot,
            message.chat.id,
            "⚠️ Test nomi 1 dan 100 belgigacha bo'lishi kerak. Qaytadan kiriting:",
            reply_markup=kb,
            extra_delete_ids=[message.message_id]
        )

    await state.update_data(sub=title)
    await state.set_state(QuizCreate.time)

    await send_clean_screen(
        bot,
        message.chat.id,
        f"📝 <b>Test nomi:</b> {html.escape(title)}\n\n⏱ Har bir savol uchun vaqtni tanlang:",
        reply_markup=get_time_kb("time", "back_to_hub"),
        extra_delete_ids=[message.message_id]
    )


@creator_router.message(QuizCreate.waiting_for_title, not_command)
async def handle_non_text_title(message: types.Message, bot: Bot):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Bekor qilish", callback_data="back_to_hub")]
    ])
    await send_clean_screen(
        bot,
        message.chat.id,
        "✍️ Iltimos, test nomini matn ko'rinishida yuboring:",
        reply_markup=kb,
        extra_delete_ids=[message.message_id]
    )


@creator_router.callback_query(QuizCreate.time, F.data.startswith("time_"))
async def set_time(call: types.CallbackQuery, state: FSMContext, bot: Bot):
    limit = int(call.data.split("_")[1])
    data = await state.get_data()
    if "q" not in data or "sub" not in data:
        await state.clear()
        return await call.answer("Sessiya eskirgan, qaytadan boshlang.", show_alert=True)

    quiz_id = uuid.uuid4().hex[:8]

    async with async_session_maker() as session:
        session.add(Quiz(
            id=quiz_id,
            owner_id=call.from_user.id,
            subject=data["sub"],
            time_limit=limit,
            questions=data["q"]
        ))
        await session.commit()

    await state.clear()
    await call.answer("Test saqlandi!")

    bot_info = await bot.get_me()
    link, share_url = build_share_data(bot_info.username, quiz_id, data["sub"], len(data["q"]), limit)
    safe_subject = html.escape(data["sub"])

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Testni boshlash", callback_data=f"restart_test_{quiz_id}")],
        [InlineKeyboardButton(text="🏆 Reyting", callback_data=f"top_10_{quiz_id}")],
        [InlineKeyboardButton(text="↗️ Ulashish", url=share_url)],
        [InlineKeyboardButton(text="📂 Mening testlarim", callback_data="action_my_tests_0")]
    ])

    text = (
        f"🎉 <b>Test muvaffaqiyatli saqlandi!</b>\n\n"
        f"📚 <b>Mavzu:</b> {safe_subject}\n"
        f"📊 <b>Savollar:</b> {len(data['q'])} ta\n"
        f"⏱ <b>Vaqt:</b> {limit} soniya\n"
        f"🔗 <b>Havola:</b> <code>{link}</code>"
    )
    await send_clean_screen(
        bot,
        call.message.chat.id,
        text,
        reply_markup=kb,
        extra_delete_ids=[call.message.message_id]
    )


@creator_router.callback_query(F.data.startswith("view_quiz_"))
async def view_single_quiz(call: types.CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    await call.answer()
    quiz_id = call.data.split("view_quiz_", 1)[1]
    await render_single_quiz(call, bot, quiz_id)


@creator_router.callback_query(F.data.startswith("edit_title_"))
async def ask_edit_title(call: types.CallbackQuery, bot: Bot, state: FSMContext):
    quiz_id = call.data.split("edit_title_", 1)[1]
    async with async_session_maker() as session:
        db_quiz = await session.get(Quiz, quiz_id)

    if not db_quiz:
        return await call.answer("Test topilmadi.", show_alert=True)
    if db_quiz.owner_id != call.from_user.id:
        return await call.answer("Bu testni tahrirlashga ruxsatingiz yo'q!", show_alert=True)

    await state.set_state(QuizEdit.waiting_for_new_title)
    await state.update_data(edit_quiz_id=quiz_id)
    await call.answer()

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Bekor qilish", callback_data=f"view_quiz_{quiz_id}")]
    ])
    text = f"✏️ <b>Joriy nom:</b> {html.escape(db_quiz.subject)}\n\nYangi test nomini yuboring:"
    await send_clean_screen(
        bot,
        call.message.chat.id,
        text,
        reply_markup=kb,
        extra_delete_ids=[call.message.message_id]
    )


@creator_router.message(QuizEdit.waiting_for_new_title, F.text, not_command)
async def save_edited_title(message: types.Message, state: FSMContext, bot: Bot):
    new_title = message.text.strip()
    data = await state.get_data()
    quiz_id = data.get("edit_quiz_id")

    if not new_title or len(new_title) > 100:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Bekor qilish", callback_data=f"view_quiz_{quiz_id}")]
        ])
        return await send_clean_screen(
            bot,
            message.chat.id,
            "⚠️ Test nomi 1 dan 100 belgigacha bo'lishi kerak. Qaytadan kiriting:",
            reply_markup=kb,
            extra_delete_ids=[message.message_id]
        )

    await state.clear()

    async with async_session_maker() as session:
        db_quiz = await session.get(Quiz, quiz_id)
        if not db_quiz or db_quiz.owner_id != message.from_user.id:
            return await send_clean_screen(
                bot,
                message.chat.id,
                "⚠️ Test topilmadi yoki ruxsat yo'q.",
                reply_markup=get_start_hub_kb(),
                extra_delete_ids=[message.message_id]
            )
        db_quiz.subject = new_title
        await session.commit()

    await render_single_quiz(message, bot, quiz_id, notice="✅ Test nomi muvaffaqiyatli yangilandi!")


@creator_router.message(QuizEdit.waiting_for_new_title, not_command)
async def handle_non_text_edit_title(message: types.Message, bot: Bot, state: FSMContext):
    data = await state.get_data()
    quiz_id = data.get("edit_quiz_id", "")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ Bekor qilish", callback_data=f"view_quiz_{quiz_id}")]
    ])
    await send_clean_screen(
        bot,
        message.chat.id,
        "✍️ Iltimos, yangi nomni matn ko'rinishida yuboring:",
        reply_markup=kb,
        extra_delete_ids=[message.message_id]
    )


@creator_router.callback_query(F.data.startswith("edit_time_"))
async def ask_edit_time(call: types.CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    quiz_id = call.data.split("edit_time_", 1)[1]
    async with async_session_maker() as session:
        db_quiz = await session.get(Quiz, quiz_id)

    if not db_quiz:
        return await call.answer("Test topilmadi.", show_alert=True)
    if db_quiz.owner_id != call.from_user.id:
        return await call.answer("Bu testni tahrirlashga ruxsatingiz yo'q!", show_alert=True)

    await call.answer()
    text = (
        f"⏱ <b>{html.escape(db_quiz.subject)}</b>\n"
        f"Joriy vaqt: <b>{db_quiz.time_limit} soniya</b>\n\n"
        "Yangi vaqtni tanlang:"
    )
    await send_clean_screen(
        bot,
        call.message.chat.id,
        text,
        reply_markup=get_time_kb(f"set_etime_{quiz_id}", f"view_quiz_{quiz_id}"),
        extra_delete_ids=[call.message.message_id]
    )


@creator_router.callback_query(F.data.startswith("set_etime_"))
async def save_edited_time(call: types.CallbackQuery, bot: Bot):
    parts = call.data.split("_")
    quiz_id = parts[2]
    new_limit = int(parts[3])

    async with async_session_maker() as session:
        db_quiz = await session.get(Quiz, quiz_id)
        if not db_quiz:
            return await call.answer("Test topilmadi.", show_alert=True)
        if db_quiz.owner_id != call.from_user.id:
            return await call.answer("Bu testni tahrirlashga ruxsatingiz yo'q!", show_alert=True)
        db_quiz.time_limit = new_limit
        await session.commit()

    await call.answer(f"✅ Vaqt {new_limit} soniyaga o'zgartirildi!")
    await render_single_quiz(call, bot, quiz_id)


@creator_router.callback_query(F.data.startswith("ask_del_quiz_"))
async def ask_delete_quiz(call: types.CallbackQuery, bot: Bot, state: FSMContext):
    await state.clear()
    quiz_id = call.data.split("ask_del_quiz_", 1)[1]
    async with async_session_maker() as session:
        db_quiz = await session.get(Quiz, quiz_id)

    if not db_quiz:
        return await call.answer("Test topilmadi.", show_alert=True)
    if db_quiz.owner_id != call.from_user.id:
        return await call.answer("Bu testni o'chirishga ruxsatingiz yo'q!", show_alert=True)

    await call.answer()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Ha, o'chirish", callback_data=f"confirm_del_quiz_{quiz_id}"),
            InlineKeyboardButton(text="❌ Yo'q", callback_data=f"view_quiz_{quiz_id}")
        ]
    ])
    text = f"⚠️ <b>{html.escape(db_quiz.subject)}</b> testini va uning barcha natijalarini o'chirishni tasdiqlaysizmi?"
    await send_clean_screen(
        bot,
        call.message.chat.id,
        text,
        reply_markup=kb,
        extra_delete_ids=[call.message.message_id]
    )


@creator_router.callback_query(F.data.startswith("confirm_del_quiz_"))
async def confirm_delete_quiz(call: types.CallbackQuery, bot: Bot):
    quiz_id = call.data.split("confirm_del_quiz_", 1)[1]
    user_id = call.from_user.id

    async with async_session_maker() as session:
        db_quiz = await session.get(Quiz, quiz_id)
        if not db_quiz:
            return await call.answer("Test topilmadi.", show_alert=True)
        if db_quiz.owner_id != user_id:
            return await call.answer("Bu testni o'chirishga ruxsatingiz yo'q!", show_alert=True)

        await session.execute(delete(Result).where(Result.quiz_id == quiz_id))
        await session.delete(db_quiz)
        await session.commit()

    await call.answer("✅ Test bazadan butunlay o'chirildi!", show_alert=True)
    await render_my_tests(call, bot, page=0)


@creator_router.message()
async def unknown_message_handler(message: types.Message, bot: Bot, state: FSMContext):
    current_state = await state.get_state()
    if current_state is None:
        await delete_ids(bot, message.chat.id, [message.message_id])