"""Tworzenie zadań rezerwacji i wysyłanie ich do Redisa.

Booking API nigdy nie odpytuje PostgreSQL: istnienie wydarzenia i dostępność miejsc sprawdza
dopiero Worker. Wyjątek to flaga „wyprzedane” w Redisie, którą worker ustawia po potwierdzeniu
w bazie, że miejsc jest 0 - wtedy zgłoszenie jest odrzucane od razu, bez kolejki.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional
from uuid import uuid4

from prometheus_client import Counter
from redis.asyncio import Redis

from shared.redis_client import STATUS_TTL_SECONDS, STREAM_FIELD, STREAM_KEY, sold_out_key, status_key
from shared.schemas import QueuedBooking, TicketRequest

EARLY_REJECTIONS = Counter(
    "ticket_requests_rejected_early", "Zgłoszenia odrzucone od razu przez flagę „wyprzedane”"
)

# Jeden skrypt = jedno okrążenie do Redisa i atomowość: nie ma okna, w którym flaga pojawia się
# między sprawdzeniem a XADD. KEYS: flaga, status, strumień. ARGV: JSON, TTL statusu, pole.
# Zwraca: >= 0 - dodano do kolejki (wartość = długość strumienia, czyli przybliżona pozycja),
#         -1   - wyprzedane, status zapisany jako rejected/sold_out,
#         -2   - wyprzedane, ale to zgłoszenie ma już wynik (powtórka klienta) - zostawiamy go.
_ENQUEUE_LUA = """
if redis.call('EXISTS', KEYS[1]) == 1 then
    local current = redis.call('HGET', KEYS[2], 'status')
    if current and current ~= 'queued' then
        return -2
    end
    redis.call('HSET', KEYS[2], 'status', 'rejected', 'reason', 'sold_out')
    redis.call('EXPIRE', KEYS[2], ARGV[2])
    return -1
end
redis.call('HSET', KEYS[2], 'status', 'queued')
redis.call('EXPIRE', KEYS[2], ARGV[2])
redis.call('XADD', KEYS[3], '*', ARGV[3], ARGV[1])
return redis.call('XLEN', KEYS[3])
"""


@dataclass
class EnqueueResult:
    request_id: str
    status: str  # "queued" | "confirmed" | "rejected"
    reason: Optional[str] = None
    position: int = 0  # długość strumienia po dodaniu (0, gdy nie trafiło do kolejki)


async def enqueue_booking(redis: Redis, ticket: TicketRequest) -> EnqueueResult:
    """Dodaje żądanie do strumienia albo odrzuca je od razu, gdy wydarzenie jest wyprzedane."""
    request_id = ticket.request_id or f"req-{uuid4().hex}"
    message = QueuedBooking(
        request_id=request_id,
        event_id=ticket.event_id,
        quantity=ticket.quantity,
        email=ticket.email,
        created_at=datetime.now(timezone.utc),
    )
    # Status "queued" i wiadomość pojawiają się atomowo, więc klient nigdy nie zobaczy 404
    # dla żądania, które już jest w kolejce. Celowo BEZ MAXLEN: przycinanie strumienia mogłoby
    # usunąć nieprzetworzone wiadomości. Strumień czyści worker (XACK + XDEL po zapisie do bazy).
    script = redis.register_script(_ENQUEUE_LUA)
    outcome = int(await script(
        keys=[sold_out_key(ticket.event_id), status_key(request_id), STREAM_KEY],
        args=[message.model_dump_json(), STATUS_TTL_SECONDS, STREAM_FIELD],
    ))
    if outcome >= 0:
        return EnqueueResult(request_id, "queued", position=outcome)
    if outcome == -2:
        # Powtórka zgłoszenia, które już ma wynik: zwracamy ten wynik (idempotencja).
        data = await redis.hgetall(status_key(request_id))
        return EnqueueResult(request_id, data.get("status", "rejected"), data.get("reason"))
    EARLY_REJECTIONS.inc()
    return EnqueueResult(request_id, "rejected", "sold_out")
