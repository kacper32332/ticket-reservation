"""Logika biznesowa rezerwacji: dostępność miejsc i zapis do PostgreSQL.

Dwa tryby (WORKER_BOOKING_MODE), żeby oba dało się zmierzyć tym samym kodem:
- "single": book_tickets() - jedna transakcja na rezerwację, atomowy UPDATE z warunkiem.
  Blokada wiersza wydarzenia jest krótka, ale jest jej tyle, ile rezerwacji, i każda trwa
  aż do COMMIT (fsync). Przy jednym wydarzeniu rezerwacje wykonują się więc po kolei:
  zmierzone 109-125 rez./s niezależnie od liczby workerów (1-8), z rosnącym czekaniem na blokadę.
- "batch" (domyślny): book_tickets_batch() - jedna transakcja na paczkę rezerwacji TEGO SAMEGO
  wydarzenia: jedna blokada i jeden COMMIT na N rezerwacji. Blokada trwa dłużej, ale jest ich N razy
  mniej. Przydział miejsc nadal robi baza (blokada wiersza + CHECK available >= 0).
"""

from dataclasses import dataclass
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from shared.database import SessionLocal
from shared.models import Booking, Event
from shared.schemas import QueuedBooking


class _Duplicate(Exception):
    """To żądanie zostało już przetworzone."""


@dataclass
class BookingResult:
    status: str  # "confirmed" | "rejected"
    reason: Optional[str] = None
    # Wolne miejsca po transakcji (None = nieznane). 0 => worker ustawia flagę „wyprzedane”.
    available: Optional[int] = None


async def book_tickets(message: QueuedBooking) -> BookingResult:
    """Rezerwuje miejsca w jednej transakcji.

    Zamiast SELECT ... FOR UPDATE używamy jednego atomowego UPDATE z warunkiem
    available >= quantity: blokada wiersza wydarzenia trwa tylko na czas tego
    zapytania, a overbooking jest niemożliwy.

    Idempotencja: bookings.request_id jest UNIQUE. Jeśli to samo żądanie trafi
    do workera drugi raz, INSERT nic nie wstawi, transakcja zostanie wycofana
    (razem ze zmniejszeniem licznika) i zwrócimy wynik zapisany za pierwszym razem.
    """
    try:
        async with SessionLocal() as session, session.begin():
            remaining = await session.scalar(
                update(Event)
                .where(Event.id == message.event_id, Event.available >= message.quantity)
                .values(available=Event.available - message.quantity)
                .returning(Event.available)
            )

            if remaining is None:
                event = await session.get(Event, message.event_id)
                if event is None:
                    # Nie ma czego zapisać w bookings (klucz obcy) - tylko status w Redisie.
                    return BookingResult("rejected", "event_not_found")
                status, reason, left = "rejected", "sold_out", event.available
            else:
                status, reason, left = "confirmed", None, remaining

            inserted_id = await session.scalar(
                insert(Booking)
                .values(
                    request_id=message.request_id,
                    event_id=message.event_id,
                    email=message.email,
                    quantity=message.quantity,
                    status=status,
                )
                .on_conflict_do_nothing(index_elements=[Booking.request_id])
                .returning(Booking.id)
            )
            if inserted_id is not None:
                return BookingResult(status, reason, left)  # wyjście z bloku = COMMIT
            raise _Duplicate  # wyjście wyjątkiem = ROLLBACK
    except _Duplicate:
        pass

    # Duplikat: zwróć wynik pierwszego przetworzenia.
    async with SessionLocal() as session:
        previous = await session.scalar(
            select(Booking.status).where(Booking.request_id == message.request_id)
        )
        return BookingResult(previous or "rejected", "duplicate")


class _RequestIdConflict(Exception):
    """INSERT nie wstawił wszystkich wierszy: ten sam request_id zapisała równolegle inna transakcja."""


_CONFLICT_RETRIES = 3


async def book_tickets_batch(event_id: str, messages: list[QueuedBooking]) -> list[BookingResult]:
    """Rezerwuje paczkę żądań jednego wydarzenia w jednej transakcji. Wyniki w kolejności wejścia.

    1. SELECT ... FOR UPDATE na wierszu wydarzenia - jedna blokada na całą paczkę. Inne transakcje
       tego wydarzenia czekają, więc odczyt duplikatów i przydział poniżej są spójne.
    2. Duplikaty: request_id już zapisane w bazie (ponowne dostarczenie z kolejki, retry klienta)
       oraz powtórzone w samej paczce dostają wynik pierwszego przetworzenia z reason="duplicate"
       i NIE zużywają miejsc (idempotencja, decyzja nr 2).
    3. Przydział po kolei (kolejność ze strumienia = kolejność przyjęcia), aż skończą się miejsca.
    4. Jeden UPDATE licznika i jeden zbiorczy INSERT, potem COMMIT.

    Zderzenie request_id z inną transakcją (możliwe tylko, gdy klient użyje tego samego request_id
    dla RÓŻNYCH wydarzeń - wtedy blokady się nie wykluczają) kończy się ROLLBACK i powtórką;
    po powtórce odczyt z punktu 2 już widzi zapisany wiersz.
    """
    for _ in range(_CONFLICT_RETRIES):
        try:
            return await _book_batch_once(event_id, messages)
        except _RequestIdConflict:
            continue
    raise RuntimeError(f"request_id conflict persisted for event {event_id}")


async def _book_batch_once(event_id: str, messages: list[QueuedBooking]) -> list[BookingResult]:
    async with SessionLocal() as session, session.begin():
        available = await session.scalar(
            select(Event.available).where(Event.id == event_id).with_for_update()
        )
        if available is None:
            # Nie ma czego zapisać w bookings (klucz obcy) - tylko status w Redisie.
            return [BookingResult("rejected", "event_not_found") for _ in messages]

        existing: dict[str, str] = dict(
            (await session.execute(
                select(Booking.request_id, Booking.status)
                .where(Booking.request_id.in_({m.request_id for m in messages}))
            )).tuples().all()
        )

        results: list[BookingResult] = []
        rows: list[dict] = []
        remaining = available
        for message in messages:
            if message.request_id in existing:
                results.append(BookingResult(existing[message.request_id], "duplicate"))
                continue
            if message.quantity <= remaining:
                remaining -= message.quantity
                status, reason = "confirmed", None
            else:
                status, reason = "rejected", "sold_out"
            existing[message.request_id] = status  # kolejne wystąpienie w tej paczce = duplikat
            rows.append({
                "request_id": message.request_id, "event_id": event_id,
                "email": message.email, "quantity": message.quantity, "status": status,
            })
            results.append(BookingResult(status, reason))

        if remaining != available:
            # Wiersz jest zablokowany od punktu 1, więc odejmowanie jest dokładne;
            # CHECK (available >= 0) w bazie zostaje ostatnią linią obrony.
            await session.execute(
                update(Event).where(Event.id == event_id)
                .values(available=Event.available - (available - remaining))
            )
        if rows:
            inserted = (await session.scalars(
                insert(Booking).values(rows)
                .on_conflict_do_nothing(index_elements=[Booking.request_id])
                .returning(Booking.request_id)
            )).all()
            if len(inserted) != len(rows):
                raise _RequestIdConflict  # wyjście wyjątkiem = ROLLBACK całej paczki
        for result in results:
            result.available = remaining
        return results  # wyjście z bloku = COMMIT
