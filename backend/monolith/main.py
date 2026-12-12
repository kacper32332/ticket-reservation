"""Monolit do porównań (scenariusze A i A+ z sekcji 8 CLAUDE.md).

Jeden proces = cała aplikacja: routery Core API (oferta, logowanie, historia) + rezerwacja
zapisywana SYNCHRONICZNIE w trakcie żądania HTTP. Bez Redisa, bez kolejki, bez workera.

Żeby porównanie mierzyło architekturę, a nie różnice w kodzie:
- te same ścieżki API co mikroserwisy (POST/GET /api/ticket-requests), więc ten sam skrypt
  obciążeniowy i ten sam dashboard działają w każdym scenariuszu; różni się tylko to, że
  POST od razu zwraca wynik (200 + confirmed/rejected) zamiast 202 + odpytywania o status;
- ta sama logika rezerwacji: worker.services.book_tickets() (atomowy UPDATE z warunkiem,
  idempotencja po request_id) - tryb "single" workera;
- te same metryki (http_requests_total, ticket_bookings_processed_total, ...).

Monolit nie paczkuje rezerwacji: każde żądanie HTTP to osobna transakcja, bo w modelu
synchronicznym klient czeka na swój wynik. Paczkowanie wymaga kolejki - to część różnicy
między architekturami (do opisania w pracy).
"""

import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from core_api.routers import auth, events, users
from shared.database import engine, get_session
from shared.models import Booking, Event
from shared.observability import instrument
from shared.schemas import Metrics, QueuedBooking, TicketRequest, TicketRequestStatus
from worker.metrics import BOOKING_DB_SECONDS, BOOKING_E2E_SECONDS, BOOKING_TX_SIZE, BOOKINGS_PROCESSED
from worker.services import book_tickets


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.redis = None  # routery Core API sprawdzają to przed użyciem flagi „wyprzedane”
    await auth.ensure_admin_account()
    yield
    await engine.dispose()


app = FastAPI(title="Ticketline Monolith", version="0.2.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

instrument(app)  # /metrics: te same metryki HTTP co w mikroserwisach

app.include_router(auth.router)
app.include_router(events.router)
app.include_router(users.router)


@app.get("/health/live")
async def liveness():
    return {"status": "alive", "architecture": "monolith"}


@app.get("/health")
async def health(session: AsyncSession = Depends(get_session)):
    try:
        await session.execute(text("SELECT 1"))
        return {"status": "healthy", "database": "connected", "architecture": "monolith"}
    except Exception:
        return JSONResponse(status_code=503, content={"status": "degraded", "database": "unavailable",
                                                      "architecture": "monolith"})


@app.post("/api/ticket-requests")
async def request_ticket(ticket: TicketRequest):
    """Rezerwacja synchroniczna: transakcja w bazie w trakcie żądania, wynik od razu (200).

    Ten sam kształt odpowiedzi co Booking API (request_id, status, reason, position), żeby
    klienci i skrypty obsługiwały oba warianty: status inny niż "queued" = wynik końcowy.
    """
    request_id = ticket.request_id or f"req-{uuid4().hex}"
    message = QueuedBooking(request_id=request_id, event_id=ticket.event_id, quantity=ticket.quantity,
                            email=ticket.email, created_at=datetime.now(timezone.utc))
    start = time.perf_counter()
    with BOOKING_DB_SECONDS.time():
        result = await book_tickets(message)
    BOOKING_TX_SIZE.observe(1)
    BOOKINGS_PROCESSED.labels(result.status, result.reason or "").inc()
    # W monolicie „czas od przyjęcia do wyniku” = czas obsługi żądania (nie ma kolejki).
    BOOKING_E2E_SECONDS.observe(time.perf_counter() - start)
    return {"request_id": request_id, "status": result.status, "reason": result.reason, "position": 0}


@app.get("/api/ticket-requests/{request_id}", response_model=TicketRequestStatus)
async def ticket_request_status(request_id: str, session: AsyncSession = Depends(get_session)):
    """Status z bazy (monolit nie ma Redisa). Odrzucone wiersze w bookings to zawsze brak miejsc."""
    status = await session.scalar(select(Booking.status).where(Booking.request_id == request_id))
    if status is None:
        raise HTTPException(status_code=404, detail="Unknown request")
    return TicketRequestStatus(request_id=request_id, status=status,
                               reason="sold_out" if status == "rejected" else None)


@app.get("/api/metrics", response_model=Metrics)
async def metrics(session: AsyncSession = Depends(get_session)):
    capacity, available = (
        await session.execute(
            select(func.coalesce(func.sum(Event.capacity), 0), func.coalesce(func.sum(Event.available), 0))
        )
    ).one()
    processed = await session.scalar(select(func.count()).select_from(Booking))
    return Metrics(queue_depth=0, events_processed=processed or 0,
                   tickets_sold=capacity - available, capacity=capacity)
