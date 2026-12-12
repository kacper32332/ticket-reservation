"""Booking API: odchudzony producent. Przyjmuje rezerwację, wkłada ją do Redisa
i natychmiast zwraca 202 Accepted. Skalowane agresywnie (HPA)."""

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from booking_api.producer import enqueue_booking
from shared.observability import instrument
from shared.redis_client import create_redis, status_key
from shared.schemas import TicketRequest, TicketRequestStatus


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.redis = create_redis()
    yield
    await app.state.redis.aclose()


app = FastAPI(title="Ticketline Booking API", version="0.2.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


instrument(app)  # /metrics: RPS i czasy odpowiedzi


@app.get("/health/live")
async def liveness():
    """Liveness: proces odpowiada (bez sprawdzania Redisa - patrz Core API)."""
    return {"status": "alive"}


@app.get("/health")
async def health(request: Request):
    """Readiness: bez Redisa pod nie przyjmie rezerwacji, więc 503 = wyjęcie z Service."""
    try:
        await request.app.state.redis.ping()
        return {"status": "healthy", "redis": "connected"}
    except Exception:
        return JSONResponse(status_code=503, content={"status": "degraded", "redis": "unavailable"})


@app.post("/api/ticket-requests", status_code=202)
async def request_ticket(ticket: TicketRequest, request: Request):
    """202 = przyjęte do kolejki (wynik przez GET .../{request_id}).
    200 = wynik od razu: wydarzenie wyprzedane (flaga w Redisie) albo powtórka zgłoszenia,
    które już ma wynik. 200 zamiast 409, bo to poprawna odpowiedź biznesowa, a nie błąd -
    generator obciążenia i metryki nie liczą jej jako awarii."""
    try:
        result = await enqueue_booking(request.app.state.redis, ticket)
    except Exception as error:
        raise HTTPException(status_code=503, detail="Ticket queue is unavailable") from error
    body = {"request_id": result.request_id, "status": result.status,
            "reason": result.reason, "position": result.position}
    if result.status == "queued":
        return body
    return JSONResponse(status_code=200, content=body)


@app.get("/api/ticket-requests/{request_id}", response_model=TicketRequestStatus)
async def ticket_request_status(request_id: str, request: Request):
    data = await request.app.state.redis.hgetall(status_key(request_id))
    if not data:
        raise HTTPException(status_code=404, detail="Unknown or expired request")
    return TicketRequestStatus(request_id=request_id, status=data["status"], reason=data.get("reason"))
