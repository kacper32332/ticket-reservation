"""Zadania wykonywane przez workera."""

import logging
from collections import Counter
from datetime import datetime, timezone

from redis.asyncio import Redis

from shared.redis_client import SOLD_OUT_TTL_SECONDS, STATUS_TTL_SECONDS, sold_out_key, status_key
from shared.schemas import QueuedBooking
from worker.metrics import BOOKING_DB_SECONDS, BOOKING_E2E_SECONDS, BOOKING_TX_SIZE, BOOKINGS_PROCESSED
from worker.services import BookingResult, book_tickets, book_tickets_batch

log = logging.getLogger("worker")


async def save_status(redis: Redis, request_id: str, result: BookingResult,
                      event_id: str | None = None) -> None:
    await save_statuses(redis, [(request_id, result)], event_id)


async def save_statuses(redis: Redis, results: list[tuple[str, BookingResult]],
                        event_id: str | None = None) -> None:
    """Statusy wielu żądań w jednym okrążeniu do Redisa.

    Jeśli baza potwierdziła 0 wolnych miejsc, w tym samym pipeline ustawiamy flagę „wyprzedane”
    (po COMMIT, więc flaga nigdy nie wyprzedza bazy). Od tej chwili Booking API odrzuca kolejne
    zgłoszenia na to wydarzenie od razu, bez kolejki.
    """
    async with redis.pipeline(transaction=True) as pipe:  # HSET + EXPIRE razem (bez kluczy bez TTL)
        for request_id, result in results:
            mapping = {"status": result.status}
            if result.reason:
                mapping["reason"] = result.reason
            pipe.hset(status_key(request_id), mapping=mapping)
            pipe.expire(status_key(request_id), STATUS_TTL_SECONDS)
        if event_id and any(result.available == 0 for _, result in results):
            pipe.set(sold_out_key(event_id), "1", ex=SOLD_OUT_TTL_SECONDS)
        await pipe.execute()


def _record(messages: list[QueuedBooking], results: list[BookingResult]) -> None:
    now = datetime.now(timezone.utc)
    for message, result in zip(messages, results):
        BOOKINGS_PROCESSED.labels(result.status, result.reason or "").inc()
        # created_at nadaje Booking API przy XADD, więc to czas 202 -> wynik widoczny dla klienta.
        BOOKING_E2E_SECONDS.observe((now - message.created_at).total_seconds())


async def process_booking(redis: Redis, message: QueuedBooking) -> BookingResult:
    """Tryb single: zapis jednej rezerwacji w PostgreSQL + status w Redisie.

    Wyjątek (np. baza niedostępna) propaguje się do pętli workera - wiadomość
    NIE zostaje potwierdzona (XACK) i wróci do przetworzenia przez XAUTOCLAIM.
    Ponowne przetworzenie jest bezpieczne dzięki idempotencji po request_id.
    """
    with BOOKING_DB_SECONDS.time():
        result = await book_tickets(message)
    BOOKING_TX_SIZE.observe(1)
    await save_status(redis, message.request_id, result, message.event_id)
    _record([message], [result])
    log.info("%s %s event=%s qty=%s %s", message.request_id, result.status,
             message.event_id, message.quantity, result.reason or "")
    return result


async def process_event_batch(redis: Redis, event_id: str, messages: list[QueuedBooking]) -> None:
    """Tryb batch: paczka rezerwacji jednego wydarzenia = jedna transakcja + jeden pipeline statusów.

    Wyjątek = żadna wiadomość z paczki nie jest potwierdzona; całość wróci przez XAUTOCLAIM
    (ROLLBACK cofnął też zmniejszenie licznika, więc powtórka jest bezpieczna).
    """
    with BOOKING_DB_SECONDS.time():
        results = await book_tickets_batch(event_id, messages)
    BOOKING_TX_SIZE.observe(len(messages))
    await save_statuses(redis, [(m.request_id, r) for m, r in zip(messages, results)], event_id)
    _record(messages, results)
    summary = Counter(f"{r.status}/{r.reason}" if r.reason else r.status for r in results)
    log.info("batch event=%s size=%d %s", event_id, len(messages), dict(summary))
