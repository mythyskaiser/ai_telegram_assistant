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

# Примеры просьб для приветствия и справки. Строки про места, запись в салоны, интернет и
# новости показываются, только если это настроено на боте: предлагать то, что не сработает,
# незачем.
_DAILY = (
    "• «Какие у меня сегодня планы?»",
    "• «Запиши встречу с врачом на завтра в 15:00 в семейный»",
    "• «Каждый вторник в 10:00 планёрка»",
    "• «Есть что-то важное на почте?»",
    "• «Запиши важную почту: Иванов Виталий — ivanov@example.com»",
    "• «Добавь молоко и хлеб в покупки», «купил молоко»",
    "• «Поставь будильник на 7:00», «напомни через час позвонить маме»",
    "• «День рождения мамы 5 марта»",
    "• «Хочу каждый день делать зарядку», «сделал зарядку»",
    "• «Разложи мои дела на завтра по времени»",
    "• «Какая завтра погода?»",
    "• Пришли фото афиши, билета или документ — разберу и занесу куда нужно",
)
_PLACES = "• «Найди кофейню рядом», «где поесть суши?» — места из 2ГИС с рейтингом и часами работы"
_BOOKING = (
    "• «Запиши меня на стрижку в барбершоп … в субботу в 15:00» — найду салон и запишу через "
    "YCLIENTS"
)
_MORE = (
    "• «Жду от Пети отчёт до пятницы» — напомню накануне и в день срока",
    "• «Когда придёт письмо, что заказ готов, — напомни забрать»",
    "• «Когда будет свободное время — посмотреть „Дюну“», потом — «у меня свободный час»",
    "• «Хочу считать калории» — и присылай фото еды",
)
_FRIENDS = "• «Хочу добавить друга» — найду время, когда вы оба свободны"
_WEB = (
    "• «Какой курс доллара?» — посмотрю в интернете",
    "• «Каждый день в 19:00 сообщай цену Samsung S22 Ultra»",
)
_NEWS = "• «Хочу новости из @durov и @telegram», потом — «что нового?»"


def examples(deps: Deps) -> str:
    """Что можно попросить у этого бота: только то, что на нём настроено."""
    lines = list(_DAILY)
    if deps.places is not None and deps.places.configured:
        lines.append(_PLACES)
    if deps.salons is not None and deps.salons.configured:
        lines.append(_BOOKING)
    lines += _MORE
    if deps.google.configured:
        lines.append(_FRIENDS)
    if deps.web is not None:
        lines += _WEB
    if deps.channels is not None:
        lines.append(_NEWS)
    return "\n".join(lines)


_SELF = (
    "<b>Я пишу сам</b>\n"
    "Утром — погода, план дня и письма; вечером — итоги и планы на завтра. Напоминаю о "
    "встречах, важных датах, сроках дел и важных письмах. Время и всё остальное — в /settings."
)
_FILES = (
    "<b>Фото и документы</b>\n"
    "Пришли фото, PDF, Word (.docx) или текстовый файл и напиши, что с ним сделать: «добавь в "
    "календарь», «занеси в покупки», «о чём этот документ?»."
)
_PLACES_HELP = (
    "<b>Места рядом</b>\n"
    "«Найди аптеку рядом», «где поесть суши?», «лучшие кофейни в Сочи» — пришлю до пяти мест "
    "из 2ГИС: рейтинг и число отзывов, адрес, расстояние, открыто ли сейчас. Под списком — "
    "кнопки: точка на карте прямо в чате и карточка в 2ГИС с телефоном и сайтом. Для «рядом» "
    "попрошу геопозицию."
)
_BOOKING_HELP = (
    "<b>Запись в салоны</b>\n"
    "«Запиши меня на стрижку в барбершоп … в субботу в 15:00» — найду салон в YCLIENTS по "
    "названию (в больших городах нужна ссылка на онлайн-запись), подберу услугу и свободное "
    "время и запишу после кнопки «Записать». Телефон спрошу один раз. Перенести и отменить "
    "запись можно так же — словами. Мои записи — /bookings."
)
_NEWS_HELP = (
    "<b>Новости из каналов</b>\n"
    "Назови публичные каналы — по @имени или ссылке, — и по просьбе «что нового?» я соберу "
    "статью с новостями за время с прошлой сводки (не больше суток): повторы из разных "
    "каналов склею в одну новость. Могу присылать её каждый день в выбранное время."
)
_WEB_HELP = (
    "<b>Интернет</b>\n"
    "Когда из вопроса ясно, что нужны свежие данные из сети — «курс доллара», «сколько "
    "стоит…», «что идёт в кино», — посмотрю в интернете сам и пришлю ответ со ссылками. Если "
    "не уверен, предложу кнопку «🔎 Посмотреть в интернете». А ещё могу присылать сводку по "
    "расписанию: «по будням в 9:00 присылай курс доллара»."
)


def help_intro(deps: Deps) -> str:
    """Первая часть справки: примеры просьб и то, что стоит объяснить словами."""
    parts = [
        "<b>Что я умею</b>\n\n"
        "Пиши или говори обычным языком — я сам разберусь, куда сходить:\n" + examples(deps),
        _SELF,
        _FILES,
    ]
    if deps.places is not None and deps.places.configured:
        parts.append(_PLACES_HELP)
    if deps.salons is not None and deps.salons.configured:
        parts.append(_BOOKING_HELP)
    if deps.channels is not None:
        parts.append(_NEWS_HELP)
    if deps.web is not None:
        parts.append(_WEB_HELP)
    return "\n\n".join(parts)


# Вторая часть справки: команды. Вместе с первой она не помещается в одно сообщение Telegram.
HELP_COMMANDS = (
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
    "/bookings — мои записи в салоны: перенести или отменить\n\n"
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
        f"<b>Попробуй:</b>\n{examples(deps)}",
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
    # Справка идёт двумя сообщениями: что умею и список команд. Меню кнопок — под вторым.
    await message.answer(help_intro(deps))
    commands = HELP_COMMANDS + (ADMIN_HELP if deps.is_admin(user.id) else "")
    await message.answer(commands, reply_markup=main_menu(user))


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
