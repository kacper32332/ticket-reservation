"""Metryki Prometheus wspólne dla API (FastAPI): middleware ASGI + endpoint /metrics.

Własny middleware zamiast prometheus-fastapi-instrumentator: wersja 7.1 ustala etykietę handler,
przechodząc po app.routes i czytając route.path, a w FastAPI 0.163 routery z include_router są
obiektami bez atrybutu path - każde żądanie do Core API kończyło się błędem 500. Tutaj bierzemy
trasę, którą FastAPI faktycznie dopasował (scope["route"]), więc nie zależymy od wnętrza routera.

Nazwy metryk jak w instrumentatorze (http_requests_total, http_request_duration_seconds), żeby
zapytania i dashboard były standardowe.
"""

import time

from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Gęste kubełki w milisekundach: Booking API odpowiada w pojedynczych ms, domyślne kubełki
# (0,1 / 0,5 / 1 s) nie pozwoliłyby policzyć sensownego p95.
LATENCY_BUCKETS = (
    0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1.0, 2.5, 5.0, 10.0,
)
# Endpointy techniczne pomijamy: probe'y i scrapowanie nie powinny zaburzać wykresów RPS.
EXCLUDED_PREFIXES = ("/metrics", "/health")

REQUESTS = Counter("http_requests", "Żądania HTTP", ["handler", "method", "status"])
LATENCY = Histogram("http_request_duration_seconds", "Czas obsługi żądania HTTP",
                    ["handler", "method"], buckets=LATENCY_BUCKETS)


class MetricsMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(EXCLUDED_PREFIXES):
            await self.app(scope, receive, send)
            return

        status_code = 500  # wyjątek przed wysłaniem odpowiedzi = błąd serwera

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]
            await send(message)

        start = time.perf_counter()
        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            # Router uzupełnia ten sam słownik scope, więc po obsłudze jest tu dopasowana trasa
            # z szablonem ścieżki (np. /api/ticket-requests/{request_id}) - stała liczba serii.
            route = scope.get("route")
            handler = getattr(route, "path", None) or "unmatched"
            method = scope["method"]
            LATENCY.labels(handler, method).observe(time.perf_counter() - start)
            REQUESTS.labels(handler, method, f"{status_code // 100}xx").inc()


def instrument(app: FastAPI) -> None:
    """Dodaje middleware z metrykami i endpoint GET /metrics (format tekstowy Prometheusa)."""
    app.add_middleware(MetricsMiddleware)

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
