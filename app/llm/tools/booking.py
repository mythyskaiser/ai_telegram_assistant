"""Инструменты записи в салоны через YCLIENTS: салон, свободное время, запись, перенос, отмена.

Ни один инструмент не создаёт и не меняет запись сам: он готовит действие и показывает
человеку кнопки. Запись в салон касается другого человека — мастера, — поэтому выполняется
только после нажатия.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from pydantic import Field

from app.db.models import Booking, SavedSalon
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import Confirmation, ToolArgs, ToolContext, plain_if
from app.services import actions, booking
from app.services.booking import BookingError
from app.services.lists import matches_title, normalize
from app.timeutils import parse_hhmm, tz_offset
from app.yclients import (
    ANY_MASTER,
    NO_FREE_MASTER,
    Master,
    Salon,
    Service,
    Slot,
    YclientsClient,
    YclientsError,
    city_name,
    mask_phone,
    match_salons,
    parse_link,
    sound_alike,
)

NOT_CONFIGURED = (
    "запись в салоны на этом боте не настроена: владельцу бота нужно указать ключ партнёра YCLIENTS"
)
HOW_TO_FIND = (
    "Попроси ссылку на онлайн-запись этого салона: это кнопка «Записаться» на сайте салона "
    "или в его карточке на картах, адрес вида n12345.yclients.com. Работают только салоны, "
    "которые ведут запись через YCLIENTS."
)
MAX_SHOWN = 12
NEAREST = 4


def _client(ctx: ToolContext) -> YclientsClient:
    if ctx.salons is None or not ctx.salons.configured:
        raise AssistantError(NOT_CONFIGURED)
    return ctx.salons


def _saved_dict(salon: SavedSalon) -> dict[str, Any]:
    data: dict[str, Any] = {"salon_id": salon.company_id, "title": salon.title}
    if salon.address:
        data["address"] = salon.address
    return data


def _salon_dict(salon: Salon) -> dict[str, Any]:
    data: dict[str, Any] = {"salon_id": salon.id, "title": salon.title}
    if salon.place:
        data["address"] = salon.place
    if salon.phone:
        data["phone"] = salon.phone
    return data


def _service_dict(service: Service) -> dict[str, Any]:
    data: dict[str, Any] = {"service_id": service.id, "title": service.title}
    if service.category:
        data["category"] = service.category
    if service.price:
        data["price"] = service.price
    if service.seconds:
        data["length"] = booking.length_text(service.seconds)
    return data


class FindSalonArgs(ToolArgs):
    link: str | None = Field(
        default=None,
        max_length=500,
        description="Ссылка на онлайн-запись салона, как её прислал пользователь: "
        "n12345.yclients.com/company/678/…",
    )
    salon_id: int | None = Field(
        default=None, description="salon_id филиала, который пользователь выбрал из предложенных."
    )
    name: str | None = Field(
        default=None,
        max_length=120,
        description="Название салона, если ссылки нет: как его назвал пользователь, без слов "
        "«салон», «барбершоп» от себя. Ищется среди уже известных, затем в справочнике YCLIENTS.",
    )
    city: str | None = Field(
        default=None,
        max_length=80,
        description="Город салона, только если пользователь его назвал. Иначе поиск идёт в "
        "городе из его настроек.",
    )


async def _search_city(ctx: ToolContext, name: str, city: str | None) -> dict[str, Any]:
    """Ищет салон по названию в справочнике YCLIENTS — в названном городе или в городе человека."""
    client = _client(ctx)
    town = " ".join((city or ctx.user.city or "").split())
    if not town:
        raise AssistantError(
            "неизвестно, в каком городе искать салон: спроси город или ссылку на онлайн-запись"
        )
    city_id = await client.city_id(town)
    if city_id is None:
        raise AssistantError(f"города «{town}» в справочнике YCLIENTS нет. {HOW_TO_FIND}")
    salons = await client.city_salons(city_id)
    if salons is None:
        raise AssistantError(
            f"в городе {town} слишком много салонов, чтобы искать по названию. {HOW_TO_FIND}"
        )
    found = match_salons(salons, name, MAX_SHOWN, town=town)
    if not found:
        similar = sound_alike(salons, name, town=town)
        if similar:
            return {
                "status": "choose",
                "salons": [_salon_dict(salon) for salon in similar],
                "note": "Точного совпадения нет: это салоны с похожим на слух названием. "
                "Спроси, этот ли салон нужен, и после согласия вызови find_salon с его salon_id.",
            }
        raise AssistantError(
            f"в городе {town} не нашлось салона «{name}» среди тех, что ведут запись через "
            f"YCLIENTS. {HOW_TO_FIND}"
        )
    if len(found) > 1:
        return {
            "status": "choose",
            "salons": [_salon_dict(salon) for salon in found],
            "note": "Подходит несколько салонов. Назови их с адресами, спроси, какой нужен, и "
            "вызови find_salon с его salon_id.",
        }
    salon = await client.salon(found[0].id)
    await booking.remember_salon(ctx.session, ctx.user.id, salon)
    return {"status": "found", "salon": _salon_dict(salon)}


@registry.tool(
    "find_salon",
    """Находит салон для записи и запоминает его. По ссылке на онлайн-запись YCLIENTS — любой
    салон. По названию — сначала среди тех, что пользователь уже называл (они есть в разделе
    «Контекст»), затем в справочнике YCLIENTS по городу: так находятся салоны небольших и
    средних городов, в городах-миллионниках нужна ссылка. Без параметров — список известных
    салонов.""",
)
async def find_salon(ctx: ToolContext, args: FindSalonArgs) -> dict[str, Any]:
    if args.salon_id is None and args.link is None:
        saved = await booking.salons(ctx.session, ctx.user.id)
        if args.name:
            found = await booking.find_saved(ctx.session, ctx.user.id, args.name)
            if args.city:
                # Город назван явно: известный салон из другого города не подходит.
                town = city_name(args.city)
                found = [s for s in found if town in city_name(s.address or "")]
            if len(found) == 1:
                return {"status": "found", "salon": _saved_dict(found[0])}
            if found:
                return {"status": "choose", "salons": [_saved_dict(s) for s in found]}
            return await _search_city(ctx, args.name, args.city)
        return {"status": "known", "salons": [_saved_dict(s) for s in saved], "note": HOW_TO_FIND}
    client = _client(ctx)
    company_id = args.salon_id
    if company_id is None:
        ref = parse_link(args.link or "")
        if ref is None:
            raise AssistantError(f"это не ссылка на онлайн-запись YCLIENTS. {HOW_TO_FIND}")
        company_id = ref.company_id
        if company_id is None and ref.form_id is not None:
            company_id, group_id = await client.form(ref.form_id)
            branches = await client.branches(group_id) if group_id else []
            if len(branches) > 1:
                # Ссылка ведёт на сеть салонов: в какой филиал записывать, решает человек.
                return {
                    "status": "choose_branch",
                    "branches": [_salon_dict(branch) for branch in branches[:MAX_SHOWN]],
                    "note": "Это сеть салонов. Спроси, в какой филиал записать, и вызови "
                    "find_salon с его salon_id.",
                }
            if len(branches) == 1:
                company_id = branches[0].id
    if not company_id:
        raise AssistantError(f"по этой ссылке салон не нашёлся. {HOW_TO_FIND}")
    salon = await client.salon(company_id)
    await booking.remember_salon(ctx.session, ctx.user.id, salon)
    return {"status": "found", "salon": _salon_dict(salon)}


class SlotsArgs(ToolArgs):
    salon_id: int = Field(description="salon_id из раздела «Контекст» или из find_salon.")
    service: str | None = Field(
        default=None,
        max_length=100,
        description="Услуга словами пользователя: «стрижка», «маникюр с покрытием».",
    )
    service_id: int | None = Field(
        default=None, description="service_id, если пользователь выбрал услугу из предложенных."
    )
    date: dt.date = Field(description="День, ГГГГ-ММ-ДД.")
    time: str | None = Field(
        default=None,
        pattern=r"^\d{1,2}:\d{2}$",
        description="Желаемое время ЧЧ:ММ по часам салона, если пользователь его назвал.",
    )
    master: str | None = Field(
        default=None,
        max_length=80,
        description="Имя мастера — только если пользователь сам его назвал. Иначе не "
        "указывай: запись будет к любому свободному.",
    )


def _names(title: str) -> set[str]:
    """Название услуги и его части: салоны пишут «Мужская стрижка | Haircut»."""
    parts = [title, *re.split(r"\s*[|/]\s*", title)]
    return {normalize(part) for part in parts if part.strip()}


def _pick_service(services: list[Service], args: SlotsArgs) -> Service | dict[str, Any]:
    """Услуга, о которой говорит человек, либо ответ модели: из чего выбирать."""
    if args.service_id is not None:
        for service in services:
            if service.id == args.service_id:
                return service
        raise AssistantError("услуги с таким service_id в этом салоне нет")
    wanted = normalize(args.service or "")
    if not wanted:
        raise AssistantError("укажи услугу: service или service_id")
    exact = [s for s in services if wanted in _names(s.title)]
    found = exact or [s for s in services if matches_title(wanted, normalize(s.title))]
    if len(found) == 1:
        return found[0]
    if found:
        return {
            "status": "choose_service",
            "services": [_service_dict(s) for s in found[:MAX_SHOWN]],
            "note": "Подходит несколько услуг. Спроси, какую именно, и повтори вызов с service_id.",
        }
    return {
        "status": "service_not_found",
        "services": [_service_dict(s) for s in services[: MAX_SHOWN * 2]],
        "note": "Такой услуги в салоне нет. Назови похожие из списка и спроси, какую выбрать.",
    }


def _pick_master(masters: list[Master], name: str) -> Master | dict[str, Any]:
    wanted = normalize(name)
    found = [m for m in masters if matches_title(wanted, normalize(m.name))]
    if len(found) == 1:
        return found[0]
    shown = [
        {"master_id": m.id, "name": m.name, "specialization": m.specialization}
        for m in (found or masters)[:MAX_SHOWN]
    ]
    note = "Подходит несколько мастеров." if found else "Такого мастера на эту услугу нет."
    return {"status": "choose_master", "masters": shown, "note": f"{note} Спроси, к кому записать."}


def _slot_dict(slot: Slot) -> dict[str, Any]:
    return {"date": slot.start.date().isoformat(), "time": slot.time}


async def _salon_tz(
    ctx: ToolContext, client: YclientsClient, salon_id: int
) -> tuple[str, dt.tzinfo]:
    """Название и часовой пояс салона: из сохранённых, а если его ещё нет — из сервиса."""
    saved = await booking.get_salon(ctx.session, ctx.user.id, salon_id)
    if saved is None:
        salon = await client.salon(salon_id)
        saved = await booking.remember_salon(ctx.session, ctx.user.id, salon)
    return saved.title, Salon(id=salon_id, title=saved.title, timezone=saved.timezone).tz(ctx.tz)


@registry.tool(
    "find_booking_slots",
    """Показывает, когда в салоне можно записаться на услугу: находит услугу по словам
    пользователя и возвращает свободное время в названный день. Если названо время — говорит,
    свободно ли оно, а если занято — предлагает ближайшее. Дата и время — по часам салона.
    Ничего не записывает: запись готовит propose_booking.""",
)
async def find_booking_slots(ctx: ToolContext, args: SlotsArgs) -> dict[str, Any]:
    client = _client(ctx)
    salon_title, tz = await _salon_tz(ctx, client, args.salon_id)
    picked = _pick_service(await client.services(args.salon_id), args)
    if isinstance(picked, dict):
        return picked
    result: dict[str, Any] = {"salon": salon_title, "service": _service_dict(picked)}
    staff_id = ANY_MASTER
    if args.master:
        master = _pick_master(await client.masters(args.salon_id, [picked.id]), args.master)
        if isinstance(master, dict):
            return {**result, **master}
        staff_id = master.id
        result["master"] = {"master_id": master.id, "name": master.name}
    else:
        result["master"] = "любой свободный"
    now = ctx.now.astimezone(tz)
    if args.date < now.date():
        raise AssistantError("этот день уже прошёл")
    slots = [
        slot
        for slot in await client.times(args.salon_id, staff_id, args.date, [picked.id], tz)
        if slot.start > now
    ]
    if not slots:
        days = await client.days(args.salon_id, [picked.id], staff_id, tz)
        later = [day.isoformat() for day in days if day > args.date][:NEAREST]
        result |= {
            "status": "no_time_that_day",
            "next_days_with_time": later,
            "note": "В этот день свободного времени нет. Предложи ближайшие дни.",
        }
        return result
    if args.time is None:
        result |= {"status": "free_times", "times": [slot.time for slot in slots[: MAX_SHOWN * 2]]}
        return result
    wanted = parse_hhmm(args.time)
    for slot in slots:
        if slot.time == wanted.strftime("%H:%M"):
            result |= {
                "status": "free",
                "slot": _slot_dict(slot),
                "note": "Время свободно. Вызови propose_booking — он покажет кнопки.",
            }
            return result
    target = dt.datetime.combine(args.date, wanted, tz)
    nearest = sorted(slots, key=lambda slot: abs((slot.start - target).total_seconds()))[:NEAREST]
    result |= {
        "status": "time_taken",
        "nearest": [slot.time for slot in sorted(nearest, key=lambda slot: slot.start)],
        "note": "Это время занято. Предложи ближайшее свободное и спроси, какое подходит.",
    }
    return result


class ProposeBookingArgs(ToolArgs):
    salon_id: int = Field(description="salon_id салона.")
    service_id: int = Field(description="service_id из find_booking_slots.")
    date: dt.date = Field(description="День записи, ГГГГ-ММ-ДД.")
    time: str = Field(pattern=r"^\d{1,2}:\d{2}$", description="Свободное время ЧЧ:ММ.")
    master_id: int | None = Field(
        default=None,
        description="master_id, если пользователь выбрал мастера. Иначе не указывай — "
        "запись будет к любому свободному.",
    )
    comment: str | None = Field(
        default=None, max_length=300, description="Пожелание салону, если пользователь его назвал."
    )


async def _slot(
    client: YclientsClient, salon_id: int, staff_id: int, day: dt.date, time: str,
    service_ids: list[int], tz: dt.tzinfo, now: dt.datetime,
) -> Slot:  # fmt: skip
    """Свободное время в салоне; если его уже нет — ошибка с ближайшими вариантами."""
    wanted = parse_hhmm(time).strftime("%H:%M")
    slots = [
        slot
        for slot in await client.times(salon_id, staff_id, day, service_ids, tz)
        if slot.start > now
    ]
    for slot in slots:
        if slot.time == wanted:
            return slot
    free = ", ".join(slot.time for slot in slots[:MAX_SHOWN])
    raise AssistantError(
        f"на {wanted} записаться уже нельзя. Свободно в этот день: {free}"
        if free
        else f"на {wanted} записаться уже нельзя, и свободного времени в этот день нет"
    )


@registry.tool(
    "propose_booking",
    """Готовит запись в салон и показывает пользователю кнопки «Записать» и «Не надо». Сама
    запись создаётся только после нажатия. Вызывай сразу, как только известны салон, услуга,
    день и свободное время: имя и телефон бот подставит сам, а если телефона ещё нет —
    покажет кнопку «Поделиться номером». Словами о согласии не переспрашивай.""",
)
async def propose_booking(ctx: ToolContext, args: ProposeBookingArgs) -> dict[str, Any]:
    client = _client(ctx)
    user = ctx.user
    salon = await client.salon(args.salon_id)
    await booking.remember_salon(ctx.session, user.id, salon)
    tz = salon.tz(ctx.tz)
    service = next(
        (s for s in await client.services(args.salon_id) if s.id == args.service_id), None
    )
    if service is None:
        raise AssistantError("услуги с таким service_id в этом салоне нет")
    staff_id, staff_name = ANY_MASTER, ""
    if args.master_id:
        masters = await client.masters(args.salon_id, [service.id])
        master = next((m for m in masters if m.id == args.master_id), None)
        if master is None:
            raise AssistantError("мастера с таким master_id на эту услугу нет")
        staff_id, staff_name = master.id, master.name
    slot = await _slot(
        client, args.salon_id, staff_id, args.date, args.time, [service.id], tz,
        ctx.now.astimezone(tz),
    )  # fmt: skip
    try:
        await client.check(args.salon_id, [service.id], staff_id, slot.raw)
    except YclientsError as exc:
        if staff_id != ANY_MASTER or exc.code != NO_FREE_MASTER:
            raise
        # Салон показывает время «у любого мастера», но записывает только к конкретному:
        # находим того, кто в это время свободен.
        found = await client.free_master(args.salon_id, [service.id], slot, tz)
        if found is None:
            raise
        master, slot = found
        await client.check(args.salon_id, [service.id], master.id, slot.raw)
        staff_id, staff_name = master.id, master.name
    name = booking.client_name(user)
    if not name:
        raise AssistantError(
            "салону нужно имя клиента: спроси, на какое имя записать, и сохрани его через "
            "set_booking_contact"
        )
    email = user.booking_email or ""
    if salon.email_required and not email:
        account = await ctx.google.account(ctx.session, user.id)
        email = account.email if account is not None else ""
        if not email:
            raise AssistantError(
                "этот салон записывает только с адресом почты: спроси его у пользователя и "
                "сохрани через set_booking_contact"
            )
    draft: dict[str, Any] = {
        "company_id": salon.id,
        "salon_title": salon.title,
        "salon_place": salon.place,
        "salon_phone": salon.phone,
        "timezone": salon.timezone,
        "sms": salon.phone_confirmation,
        "service_ids": [service.id],
        "service_title": service.title,
        "price": service.price,
        "seconds": slot.seconds or service.seconds or 3600,
        "staff_id": staff_id,
        "staff_name": staff_name,
        "start": slot.start.isoformat(),
        "raw_time": slot.raw,
        "comment": " ".join((args.comment or "").split()),
        "email": email,
    }
    # Прежние неподтверждённые заготовки этому вопросу только мешают.
    await actions.drop_kind(ctx.session, user.id, booking.DRAFT)
    if not user.phone:
        await actions.create(ctx.session, user.id, booking.DRAFT, draft)
        ctx.contact_request = True
        return {
            "status": "need_phone",
            "prepared": booking.draft_text(draft),
            "note": "Запись подготовлена, но салону нужен телефон клиента. Пользователю "
            "показана кнопка «Поделиться номером»: как только он нажмёт, бот сам покажет кнопки "
            "«Записать» и «Не надо». Не пиши, что он записан. Если он напишет номер текстом — "
            "сохрани через set_booking_contact и вызови propose_booking снова.",
        }
    action = await actions.create(ctx.session, user.id, booking.CONFIRM, draft)
    ctx.confirmations.append(
        Confirmation(
            action_id=action.id,
            text=confirmation_text(draft, name, user.phone, tz_offset(ctx.tz) != tz_offset(tz)),
            yes_label="✅ Записать",
            no_label="Не надо",
        )
    )
    return {
        "status": "awaiting_confirmation",
        "prepared": booking.draft_text(draft),
        "note": "Запись ещё не создана: пользователю показаны кнопки «Записать» и «Не надо». "
        "Не пиши, что он записан."
        + (" После нажатия салон пришлёт ему SMS с кодом." if salon.phone_confirmation else ""),
    }


def confirmation_text(draft: dict[str, Any], name: str, phone: str, other_tz: bool) -> str:
    """Вопрос перед записью: что, куда, когда и что бот передаст салону."""
    given = f"имя «{name}» и телефон {mask_phone(phone)}"
    if draft.get("email"):
        given += f", почту {draft['email']}"
    text = f"Записать? {booking.draft_text(draft)}. Салону передам {given}."
    if other_tz:
        text += " Время — по часам салона."
    if draft.get("sms"):
        text += " Салон пришлёт на этот номер SMS с кодом — его нужно будет написать сюда."
    return text


def _must_allow(salon: Salon, item: Booking, ctx: ToolContext, *, change: bool) -> None:
    """Салон сам решает, можно ли переносить и отменять запись онлайн и до какого срока."""
    allowed = salon.allow_change if change else salon.allow_delete
    delay = salon.change_delay if change else salon.delete_delay
    what = "переносить" if change else "отменять"
    phone = f": {salon.phone}" if salon.phone else ""
    if not allowed:
        raise AssistantError(
            f"этот салон не разрешает {what} запись онлайн — нужно позвонить{phone}"
        )
    left = (item.starts_at - ctx.now.astimezone(dt.UTC)).total_seconds()
    if delay and left < delay:
        raise AssistantError(
            f"этот салон разрешает {what} запись онлайн не позже чем за "
            f"{booking.length_text(delay)} до визита — нужно позвонить{phone}"
        )


class MoveBookingArgs(ToolArgs):
    booking_id: int = Field(description="id записи из раздела «Контекст».")
    date: dt.date = Field(description="Новый день, ГГГГ-ММ-ДД.")
    time: str = Field(pattern=r"^\d{1,2}:\d{2}$", description="Новое время ЧЧ:ММ по часам салона.")


@registry.tool(
    "move_booking",
    """Готовит перенос записи в салон на другое время и показывает кнопки «Перенести» и
    «Оставить»; запись переносится только после нажатия. Если новое время занято, вернёт
    ближайшее свободное.""",
)
async def move_booking(ctx: ToolContext, args: MoveBookingArgs) -> dict[str, Any]:
    client = _client(ctx)
    item = await booking.get_active(ctx.session, ctx.user.id, args.booking_id)
    if item is None:
        raise AssistantError("действующей записи с таким id нет — сверься с разделом «Контекст»")
    salon = await client.salon(item.company_id)
    _must_allow(salon, item, ctx, change=True)
    tz = salon.tz(ctx.tz)
    slot = await _slot(
        client, item.company_id, item.staff_id, args.date, args.time, list(item.service_ids), tz,
        ctx.now.astimezone(tz),
    )  # fmt: skip
    old = item.starts_at.astimezone(tz)
    action = await actions.create(
        ctx.session,
        ctx.user.id,
        booking.MOVE,
        {"booking_id": item.id, "start": slot.start.isoformat(), "raw_time": slot.raw},
    )
    ctx.confirmations.append(
        Confirmation(
            action_id=action.id,
            text=f"Перенести запись «{item.service_title}» в «{item.salon_title}» с "
            f"{booking.when_text(old)} на {booking.when_text(slot.start)}?",
            yes_label="🔁 Перенести",
            no_label="Оставить",
        )
    )
    return {
        "status": "awaiting_confirmation",
        "note": "Запись ещё не перенесена: пользователю показаны кнопки «Перенести» и "
        "«Оставить». Не пиши, что она перенесена.",
    }


class CancelBookingArgs(ToolArgs):
    booking_id: int = Field(description="id записи из раздела «Контекст».")


@registry.tool(
    "cancel_booking",
    """Готовит отмену записи в салон и показывает кнопки «Отменить запись» и «Оставить»;
    запись отменяется только после нажатия.""",
)
async def cancel_booking(ctx: ToolContext, args: CancelBookingArgs) -> dict[str, Any]:
    client = _client(ctx)
    item = await booking.get_active(ctx.session, ctx.user.id, args.booking_id)
    if item is None:
        raise AssistantError("действующей записи с таким id нет — сверься с разделом «Контекст»")
    _must_allow(await client.salon(item.company_id), item, ctx, change=False)
    tz = Salon(id=item.company_id, title=item.salon_title, timezone=item.timezone).tz(ctx.tz)
    action = await actions.create(ctx.session, ctx.user.id, booking.CANCEL, {"booking_id": item.id})
    what = booking.visit_text(
        item.service_title, item.salon_title, "", item.starts_at.astimezone(tz)
    )
    ctx.confirmations.append(
        Confirmation(
            action_id=action.id,
            text=f"Отменить запись? {what}",
            yes_label="✖️ Отменить запись",
            no_label="Оставить",
        )
    )
    return {
        "status": "awaiting_confirmation",
        "note": "Запись ещё не отменена: пользователю показаны кнопки «Отменить запись» и "
        "«Оставить». Не пиши, что она отменена.",
    }


class ContactArgs(ToolArgs):
    name: str | None = Field(
        default=None, max_length=128, description="Имя, на которое записывать, если названо."
    )
    phone: str | None = Field(
        default=None, max_length=32, description="Телефон, если пользователь написал его сам."
    )
    email: str | None = Field(
        default=None, max_length=255, description="Почта, если салон её требует и она названа."
    )


@registry.tool(
    "set_booking_contact",
    """Запоминает данные, которые бот передаёт салону при записи: имя, телефон, почту. Вызывай,
    только когда пользователь сам их написал. Просить телефон словами не нужно: бот
    показывает кнопку «Поделиться номером».""",
    plain=plain_if({"status", "saved"}, status="saved"),
)
async def set_booking_contact(ctx: ToolContext, args: ContactArgs) -> dict[str, Any]:
    if args.name is None and args.phone is None and args.email is None:
        raise AssistantError("укажи, что запомнить: name, phone или email")
    try:
        changed = booking.set_contact(ctx.user, name=args.name, phone=args.phone, email=args.email)
    except BookingError as exc:
        raise AssistantError(str(exc)) from exc
    return {"status": "saved", "saved": changed}
