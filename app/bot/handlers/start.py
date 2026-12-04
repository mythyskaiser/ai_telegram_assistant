"""Знакомство с ботом: /start, /help, /id, /reset."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot.formatting import esc
from app.bot.keyboards import main_menu
from app.db.models import User
from app.deps import Deps
from app.services import history
from app.services.users import tz_of
from app.timeutils import tz_offset

router = Router(name="start")

EXAMPLES = (
    "• «Какие у меня сегодня планы?»\n"
    "• «Запиши встречу с врачом на завтра в 15:00 в семейный»\n"
    "• «Каждый вторник в 10:00 планёрка»\n"
    "• «Есть что-то важное на почте?»\n"
    "• «Запиши важную почту: Иванов Виталий — ivanov@example.com»\n"
    "• «Добавь молоко и хлеб в покупки», «купил молоко»\n"
    "• «Поставь будильник на 7:00», «напомни через час позвонить маме»\n"
    "• «День рождения мамы 5 марта»\n"
    "• «Хочу каждый день делать зарядку», «сделал зарядку»\n"
    "• «Разложи мои дела на завтра по времени»\n"
    "• «Какая завтра погода?»\n"
    "• Пришли фото афиши, билета или документ — разберу и занесу куда нужно\n"
    "• «Каждый день в 19:00 сообщай цену Samsung S22 Ultra»\n"
    "• «Хочу новости из @durov и @telegram», потом — «что нового?»"
)

HELP = (
    "<b>Что я умею</b>\n\n"
    "Пиши или говори обычным языком — я сам разберусь, куда сходить:\n"
    f"{EXAMPLES}\n\n"
    "<b>Быстрые команды</b>\n"
    "/today — обзор сегодняшнего дня\n"
    "/tomorrow — планы на завтра\n"
    "/week — события на неделю\n"
    "/mail — непрочитанные письма\n"
    "/shop — список покупок (можно сразу: /shop молоко, хлеб)\n"
    "/todo — список дел (можно сразу: /todo позвонить в банк)\n"
    "/habits — привычки и серии дней подряд\n"
    "/dates — дни рождения и важные даты\n"
    "/alarms — будильники и напоминания\n"
    "/notes — заметки\n"
    "/me — что я о тебе помню\n"
    "/contacts — важные отправители: письма от них пересылаю сюда\n"
    "/news — новости из Telegram-каналов одной статьёй\n"
    "/subs — регулярные сводки из интернета\n"
    "/morning — утреннее сообщение прямо сейчас\n"
    "/evening — итоги дня и планы на завтра прямо сейчас\n"
    "/summary — итоги недели: что сделано и что впереди\n"
    "/food — дневник калорий и вес (включается фразой «хочу считать калории»)\n"
    "/friends — друзья: общее свободное время и предложения встреч\n"
    "/waiting — чего и от кого я жду: напомню накануне и в день срока\n"
    "/freetime — чем заняться, когда появится свободное время\n"
    "/rules — правила: «когда придёт письмо, что заказ готов, — добавь дело и напомни»\n"
    "/bookings — запись в салоны через YCLIENTS: «запиши меня на стрижку в субботу в 15:00»\n\n"
    "<b>Я пишу сам</b>\n"
    "Утром — погода, план дня и письма; вечером — итоги и планы на завтра. Напоминаю о "
    "встречах, важных датах, сроках дел и важных письмах. Время и всё остальное — в /settings.\n\n"
    "<b>Фото и документы</b>\n"
    "Пришли фото, PDF, Word (.docx) или текстовый файл и напиши, что с ним сделать: «добавь в "
    "календарь», «занеси в покупки», «о чём этот документ?».\n\n"
    "<b>Новости из каналов</b>\n"
    "Назови публичные каналы — по @имени или ссылке, — и по просьбе «что нового?» я соберу "
    "статью с новостями за время с прошлой сводки (не больше суток): повторы из разных "
    "каналов склею в одну новость. Могу присылать её каждый день в выбранное время.\n\n"
    "<b>Интернет</b>\n"
    "Когда из вопроса ясно, что нужны свежие данные из сети — «где поесть суши?», «курс "
    "доллара», «сколько стоит…», — посмотрю в интернете сам и пришлю ответ со ссылками. Если "
    "не уверен, предложу кнопку «🔎 Посмотреть в интернете». А ещё могу присылать сводку по "
    "расписанию: «по будням в 9:00 присылай курс доллара».\n\n"
    "<b>Настройка</b>\n"
    "/connect — подключить Google (календари и почта)\n"
    "/calendars — выбрать рабочий и семейный календари\n"
    "/settings — город, утро и вечер, напоминания, уведомления\n"
    "/features — заморозить ненужные функции и вернуть их\n"
    "/menu — собрать своё меню кнопок: какие, по сколько в ряду, свои кнопки-фразы\n"
    "/reset — забыть контекст разговора\n"
    "/idea — предложить идею или сообщить о проблеме разработчикам\n"
    "/disconnect — отключить Google\n\n"
    "<i>Голосовые сообщения и «кружочки» тоже понимаю. Из писем я вижу только отправителя, "
    "тему и короткий фрагмент — полный текст не читаю. Присланные файлы и фото я читаю, но "
    "не храню: в памяти разговора остаётся только короткая выдержка.</i>"
)


@router.message(CommandStart())
async def cmd_start(message: Message, deps: Deps, session: AsyncSession, user: User) -> None:
    name = f", {esc(user.first_name)}" if user.first_name else ""
    lines = [
        f"Привет{name}! Я твой личный ассистент 👋",
        "Помогаю вести день и не листать приложения: календари, почта, дела, покупки, "
        "привычки, важные даты, напоминания. Можно текстом, можно голосом.",
        f"<b>Попробуй:</b>\n{EXAMPLES}",
    ]
    if not deps.google.configured:
        lines.append(
            "ℹ️ Интеграция с Google на этом сервере не настроена: календари и почта недоступны, "
            "остальное работает."
        )
    elif await deps.google.account(session, user.id) is None:
        lines.append("🔗 Чтобы я видел календари и почту, подключи Google: /connect")
    if user.city:
        place = f"📍 Твой город — {esc(user.city)}, часовой пояс {esc(user.timezone)}."
    else:
        place = (
            f"📍 <b>Напиши, в каком ты городе</b> — подстрою время и буду присылать погоду. Пока "
            f"считаю, что у тебя {esc(user.timezone)} ({tz_offset(tz_of(user))})."
        )
    lines.append(place)
    lines.append(_schedule_line(user) + "\nВсе возможности — /help")
    await message.answer("\n\n".join(lines), reply_markup=main_menu(user))


def _schedule_line(user: User) -> str:
    """Когда бот пишет сам — чтобы утреннее и вечернее сообщения не были неожиданностью."""
    parts = []
    if user.digest_enabled:
        parts.append(f"утром в {user.digest_time} — погоду и план дня")
    if user.evening_enabled:
        parts.append(f"вечером в {user.evening_time} — итоги и планы на завтра")
    if not parts:
        return "🔕 Сам я пишу только напоминания. Утро и вечер можно включить в /settings."
    return f"🗓 Буду присылать {', '.join(parts)}. Изменить или отключить — /settings."


# Команды, которые видят в справке только разработчики из ADMIN_USER_IDS.
ADMIN_HELP = (
    "\n\n<b>Разработчикам</b>\n"
    "/stats — сколько людей пользуется ботом и какими функциями\n"
    "/debug — показывать после каждого ответа, из каких шагов он сложился\n"
    "/ideas — последние идеи и замечания пользователей\n"
    "/costs — расходы на поиск в интернете и сводки новостей\n"
    "/broadcast — оповещение всем пользователям\n"
    "Об ошибках и простоях модели или Google я пишу сюда сам."
)


@router.message(Command("help"))
async def cmd_help(message: Message, deps: Deps, user: User) -> None:
    text = HELP + (ADMIN_HELP if deps.is_admin(user.id) else "")
    await message.answer(text, reply_markup=main_menu(user))


@router.message(Command("id"))
async def cmd_id(message: Message, user: User) -> None:
    """Telegram ID нужен владельцу бота для ADMIN_USER_IDS и ALLOWED_USER_IDS."""
    await message.answer(f"Твой Telegram ID: <code>{user.id}</code>")


@router.message(Command("reset"))
async def cmd_reset(message: Message, session: AsyncSession, user: User) -> None:
    await history.clear(session, user.id)
    await message.answer(
        "🧹 Контекст разговора очищен. Списки, будильники и заметки остались на месте."
    )
