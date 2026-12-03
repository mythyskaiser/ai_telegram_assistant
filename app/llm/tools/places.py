"""Поиск мест и организаций в 2ГИС: кафе, аптеки, мастерские — рядом или в городе."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.dgis import DgisClient, DgisError, Place
from app.errors import AssistantError
from app.llm.tools.base import registry
from app.llm.tools.registry import ToolArgs, ToolContext, plain_if
from app.services import actions, places
from app.services.places import PlacesError

NOT_CONFIGURED = "поиск мест на этом боте не настроен"
WEB_FALLBACK = "Справочник 2ГИС сейчас не помог: поищи в интернете — search_web с тем же вопросом"
CARD_NOTE = (
    "Список мест с рейтингом, адресами и кнопками «На карте» и «Открыть в 2ГИС» бот пришлёт "
    "отдельным сообщением. Не перечисляй места в ответе: скажи одну короткую фразу. Телефоны и "
    "сайты — в карточке 2ГИС по кнопке; сам их не называй."
)


def _client(ctx: ToolContext) -> DgisClient:
    if ctx.places is None or not ctx.places.configured:
        raise AssistantError(NOT_CONFIGURED)
    return ctx.places


def place_to_dict(number: int, place: Place) -> dict[str, Any]:
    data: dict[str, Any] = {"n": number, "name": place.name}
    if place.rating:
        data["rating"] = place.rating
        data["reviews"] = place.reviews
    if place.address:
        data["address"] = place.address
    if place.distance is not None:
        data["distance_m"] = place.distance
    if place.hours:
        data["hours"] = place.hours
    return data


class FindPlacesArgs(ToolArgs):
    query: str = Field(
        min_length=2,
        max_length=places.MAX_QUERY,
        description="Что искать — словами пользователя, коротко, как в строке поиска на "
        "карте: «суши», «круглосуточная аптека», «шиномонтаж», «стоматология на Ленина», "
        "название организации. Без слов «рядом» и «найди». Не добавляй уточнений, которых он "
        "не называл, даже если знаешь о нём что-то подходящее: узкий запрос справочник может "
        "не найти.",
    )
    where: Literal["nearby", "city"] = Field(
        default="city",
        description="Где искать — выбери всегда. nearby — если в вопросе есть «рядом», "
        "«поблизости», «недалеко», «около меня», «ближайший», «тут»: поиск вокруг самого "
        "пользователя, геопозицию бот попросит кнопкой. city — во всём его городе.",
    )
    city: str | None = Field(
        default=None,
        max_length=80,
        description="Название города, если пользователь спросил про другой город: «кафе в "
        "Казани» — «Казань». Иначе не указывай.",
    )
    sort: Literal["relevance", "rating", "distance"] | None = Field(
        default=None,
        description="rating — «лучшие», «с высоким рейтингом»; distance — «ближайшие». Не "
        "сказано — не указывай.",
    )
    open_now: bool | None = Field(
        default=None, description="true — только открытые сейчас: «открыто сейчас», «работает»."
    )

    @classmethod
    def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Для модели where — обязательный выбор: с необязательным полем она пропускала
        слово «поблизости» и искала по всему городу.

        Проверка аргументов по-прежнему допускает его отсутствие: тогда поиск идёт по городу.
        """
        schema = super().model_json_schema(*args, **kwargs)
        schema["properties"]["where"].pop("default", None)
        schema["required"] = [*schema.get("required", []), "where"]
        return schema


@registry.tool(
    "find_places",
    """Ищет места и организации в справочнике 2ГИС: кафе, магазины, аптеки, салоны, мастерские,
    банкоматы, любые организации по названию или роду занятий — с рейтингом, адресом и часами
    работы. Вызывай на «где поесть суши?», «аптека рядом», «найди шиномонтаж», «лучшие кофейни»,
    «что есть поблизости?». Для цен, новостей и всего, что не место на карте, — search_web.""",
    plain=plain_if({"status", "where", "places", "note"}, status="found"),
)
async def find_places(ctx: ToolContext, args: FindPlacesArgs) -> dict[str, Any]:
    client = _client(ctx)
    user = ctx.user
    request = {"query": args.query, "sort": args.sort, "open_now": bool(args.open_now)}
    nearby = args.where == "nearby" and not args.city
    if args.city:
        town = await ctx.weather.find_place(args.city)
        if town is None:
            raise AssistantError(f"не знаю города «{args.city}» — уточни название")
        center, label = (town.latitude, town.longitude), town.name
    elif nearby:
        location = places.fresh_location(user)
        if location is None:
            # Геопозиции нет или она устарела: запоминаем вопрос и просим её кнопкой.
            await actions.drop_kind(ctx.session, user.id, places.DRAFT)
            await actions.create(ctx.session, user.id, places.DRAFT, request)
            ctx.location_request = True
            return {
                "status": "need_location",
                "note": "Чтобы искать рядом, нужна геопозиция. Пользователю показана кнопка "
                "«Отправить геопозицию»: как только он нажмёт, бот сам пришлёт найденное. "
                "Скажи об этом одной фразой и ничего не выдумывай.",
            }
        center, label = location, "рядом с тобой"
    elif user.latitude is not None and user.longitude is not None:
        center, label = (user.latitude, user.longitude), user.city or "твой город"
    else:
        raise AssistantError(
            "город пользователя не задан: спроси, в каком городе искать, или вызови find_places "
            "с where=nearby — бот попросит геопозицию"
        )
    try:
        search = await places.find(
            client,
            ctx.session,
            user,
            center=center,
            label=label,
            nearby=nearby,
            now=ctx.now,
            daily_limit=ctx.limits.places_daily_limit,
            **request,
        )
    except PlacesError as exc:
        raise AssistantError(str(exc)) from exc
    except DgisError as exc:
        # Справочник недоступен (например, кончился срок ключа): вопрос не должен остаться
        # без ответа — у модели есть обычный поиск в интернете.
        raise AssistantError(f"{exc}. {WEB_FALLBACK}") from exc
    found = places.places_of(search)
    if not found:
        return {
            "status": "nothing_found",
            "where": label,
            "note": "В 2ГИС по этому запросу ничего нет. Предложи изменить запрос или "
            "посмотреть в интернете.",
        }
    ctx.place_cards.append(search.id)
    return {
        "status": "found",
        "where": label,
        "places": [place_to_dict(n, place) for n, place in enumerate(found, 1)],
        "note": CARD_NOTE,
    }
