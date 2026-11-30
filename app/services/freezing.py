"""Заморозка функций: применяет решение человека и говорит, что из этого следует."""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy.ext.asyncio import AsyncSession

from app import features
from app.db.models import User
from app.features import Feature
from app.services import contacts
from app.timeutils import utcnow


@dataclass
class Outcome:
    frozen: list[Feature] = field(default_factory=list)
    unfrozen: list[Feature] = field(default_factory=list)
    # Функции, которые остановились вместе с замороженными: им нужна одна из них.
    stopped: list[Feature] = field(default_factory=list)
    # Функции, которые включили, но они всё ещё стоят, и чего им не хватает.
    waiting: dict[str, list[Feature]] = field(default_factory=dict)
    until: dt.datetime | None = None


async def apply(
    session: AsyncSession,
    user: User,
    *,
    freeze: Sequence[str] = (),
    unfreeze: Sequence[str] = (),
    until: dt.datetime | None = None,
) -> Outcome:
    """Замораживает и размораживает функции. Данные функций при этом не трогаются."""
    now = utcnow()
    was_active = features.active_keys(user, now)
    features.unfreeze(user, unfreeze)
    features.freeze(user, freeze, until)
    active = features.active_keys(user, now)

    outcome = Outcome(until=until)
    outcome.frozen = [features.BY_KEY[k] for k in dict.fromkeys(freeze) if k in features.BY_KEY]
    outcome.unfrozen = [features.BY_KEY[k] for k in dict.fromkeys(unfreeze) if k in features.BY_KEY]
    asked = {f.key for f in outcome.frozen}
    outcome.stopped = [
        f for f in features.FEATURES if f.key in was_active - active and f.key not in asked
    ]
    missing = features.missing_requirements(user, now)
    outcome.waiting = {f.key: missing[f.key] for f in outcome.unfrozen if f.key in missing}

    # Всё, что пришло за время заморозки, считается пропущенным: после включения бот не
    # вываливает разом письма, накопившиеся за это время.
    revived = active - was_active
    if "contacts" in revived:
        for contact in await contacts.list_contacts(session, user.id):
            contact.seen_until = now
    if "mail" in revived:
        user.mail_alert_cursor = now
    await session.flush()
    return outcome
