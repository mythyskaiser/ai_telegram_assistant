"""Проверка связи с настоящим YCLIENTS: ключ партнёра, салон, услуги, свободное время.

Ничего не записывает: скрипт только читает данные салона и просит сервис проверить, можно ли
записаться на ближайшее свободное время (сама запись при этом не создаётся).

Запуск:
    python -m scripts.check_yclients https://n12345.yclients.com/company/678/
    python -m scripts.check_yclients 678 стрижка

Ключ берётся из YCLIENTS_PARTNER_TOKEN в .env или из переменных окружения.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import sys

import httpx
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.services.lists import matches_title, normalize
from app.yclients import (
    ANY_MASTER,
    API_URL,
    NO_FREE_MASTER,
    YclientsClient,
    YclientsError,
    parse_link,
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    yclients_partner_token: SecretStr = SecretStr("")
    yclients_api_url: str = API_URL


async def run(target: str, wanted: str) -> int:
    settings = Settings()
    token = settings.yclients_partner_token.get_secret_value()
    if not token:
        print("✗ Не задан YCLIENTS_PARTNER_TOKEN: добавь ключ партнёра в .env.")
        return 1
    async with httpx.AsyncClient() as http:
        client = YclientsClient(http, token, settings.yclients_api_url)
        try:
            company_id = int(target) if target.isdigit() else None
            if company_id is None:
                ref = parse_link(target)
                if ref is None:
                    print("✗ Это не ссылка на онлайн-запись YCLIENTS и не номер филиала.")
                    return 1
                company_id = ref.company_id
                if company_id is None and ref.form_id is not None:
                    company_id, group_id = await client.form(ref.form_id)
                    print(f"✓ Форма записи {ref.form_id}: филиал {company_id}, сеть {group_id}")
            assert company_id is not None
            salon = await client.salon(company_id)
            print(f"✓ Салон: {salon.title} — {salon.place or 'адрес не указан'}")
            print(
                f"  подтверждение телефона по SMS: {'да' if salon.phone_confirmation else 'нет'}, "
                f"почта обязательна: {'да' if salon.email_required else 'нет'}, перенос онлайн: "
                f"{'да' if salon.allow_change else 'нет'}, отмена онлайн: "
                f"{'да' if salon.allow_delete else 'нет'}"
            )
            services = await client.services(company_id)
            print(f"✓ Услуг для онлайн-записи: {len(services)}")
            for service in services[:8]:
                print(f"  • {service.title} {service.price}".rstrip())
            if not services:
                print("✗ У салона нет услуг, открытых для онлайн-записи.")
                return 1
            query = normalize(wanted)
            found = [s for s in services if query and matches_title(query, normalize(s.title))]
            service = (found or services)[0]
            masters = await client.masters(company_id, [service.id])
            print(f"✓ Мастеров на «{service.title}»: {len(masters)}")
            tz = salon.tz(dt.UTC)
            days = await client.days(company_id, [service.id], ANY_MASTER, tz)
            today = dt.datetime.now(tz).date()
            ahead = [day for day in days if day >= today][:1]
            if not ahead:
                print("• Свободных дней на эту услугу сейчас нет — проверка записи пропущена.")
                return 0
            slots = await client.times(company_id, ANY_MASTER, ahead[0], [service.id], tz)
            print(f"✓ Свободно {ahead[0]:%d.%m}: {', '.join(s.time for s in slots[:10]) or 'нет'}")
            if slots:
                slot = slots[-1]
                try:
                    await client.check(company_id, [service.id], ANY_MASTER, slot.raw)
                    whom = "к любому свободному мастеру"
                except YclientsError as exc:
                    if exc.code != NO_FREE_MASTER:
                        raise
                    # Салон не записывает «к любому»: бот сам находит свободного мастера.
                    found = await client.free_master(company_id, [service.id], slot, tz)
                    if found is None:
                        raise
                    master, slot = found
                    await client.check(company_id, [service.id], master.id, slot.raw)
                    whom = f"к мастеру {master.name} (к «любому» этот салон не записывает)"
                print(
                    f"✓ Сервис подтверждает: на {slot.time} можно записаться {whom}. Запись не "
                    "создавалась."
                )
        except YclientsError as exc:
            print(f"✗ YCLIENTS ответил отказом (код ответа {exc.status}): {exc}")
            return 1
    print("\nВсё в порядке: бот сможет записывать в этот салон.")
    return 0


def main() -> None:
    if len(sys.argv) < 2:
        print(__doc__)
        raise SystemExit(1)
    raise SystemExit(asyncio.run(run(sys.argv[1], " ".join(sys.argv[2:]) or "стрижка")))


if __name__ == "__main__":
    main()
