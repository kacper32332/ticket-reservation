"""Przeglądanie oferty i dodawanie wydarzeń."""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core_api.dependencies import AdminUser
from shared.database import get_session
from shared.models import Event
from shared.redis_client import sold_out_key
from shared.schemas import EventCreate, EventOut

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/events", tags=["events"])

LOW_STOCK_RATIO = 0.15


def to_out(event: Event) -> EventOut:
    if event.available == 0:
        label = "Sold out"
    elif event.available / event.capacity < LOW_STOCK_RATIO:
        label = "Low stock"
    else:
        label = "On sale"
    return EventOut(
        id=event.id,
        name=event.name,
        venue=event.venue,
        city=event.city,
        date=event.starts_at.strftime("%d %b %Y"),
        starts_at=event.starts_at,
        status=label,
        sold=event.capacity - event.available,
        capacity=event.capacity,
        available=event.available,
        price=float(event.price),
        accent=event.accent,
    )


@router.get("", response_model=list[EventOut])
async def list_events(session: AsyncSession = Depends(get_session)):
    result = await session.scalars(select(Event).order_by(Event.starts_at))
    return [to_out(event) for event in result]


@router.get("/{event_id}", response_model=EventOut)
async def get_event(event_id: str, session: AsyncSession = Depends(get_session)):
    event = await session.get(Event, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found")
    return to_out(event)


@router.post("", response_model=EventOut, status_code=status.HTTP_201_CREATED)
async def create_event(
    payload: EventCreate,
    request: Request,
    _admin: AdminUser,  # 401 bez tokenu, 403 dla zwykłego użytkownika
    session: AsyncSession = Depends(get_session),
):
    if await session.get(Event, payload.id) is not None:
        raise HTTPException(status_code=409, detail="Event already exists")
    event = Event(**payload.model_dump(), available=payload.capacity)
    session.add(event)
    await session.commit()
    await session.refresh(event)
    # Nowe wydarzenie ma wolne miejsca: kasujemy ewentualną flagę „wyprzedane” po wydarzeniu
    # o tym samym id (np. po resecie bazy przy zachowanym Redisie). Błąd Redisa nie blokuje
    # dodania wydarzenia - flaga i tak ma TTL.
    # Monolit (scenariusze A/A+) nie ma Redisa ani flagi - app.state.redis jest wtedy None.
    redis = getattr(request.app.state, "redis", None)
    if redis is not None:
        try:
            await redis.delete(sold_out_key(event.id))
        except Exception:
            log.warning("could not clear sold-out flag for %s", event.id)
    return to_out(event)
