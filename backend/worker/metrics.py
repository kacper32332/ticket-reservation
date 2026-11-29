"""Metryki Prometheus workera (osobny serwer HTTP na WORKER_METRICS_PORT, domyślnie 9100).

Worker nie ma FastAPI, więc używamy prometheus_client.start_http_server (wątek w tle).
"""

import os

from prometheus_client import Counter, Histogram, start_http_server

METRICS_PORT = int(os.getenv("WORKER_METRICS_PORT", "9100"))

# Kubełki od 1 ms do 2 min: czas end-to-end przy zapchanej kolejce to dziesiątki sekund.
_E2E_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30, 45, 60, 90, 120)
_DB_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5)

BOOKINGS_PROCESSED = Counter(
    "ticket_bookings_processed", "Przetworzone rezerwacje", ["status", "reason"])
BOOKING_DB_SECONDS = Histogram(
    "ticket_booking_db_seconds", "Czas transakcji rezerwacji w PostgreSQL (z czekaniem na blokadę)",
    buckets=_DB_BUCKETS)
BOOKING_TX_SIZE = Histogram(
    "ticket_booking_tx_size", "Liczba rezerwacji w jednej transakcji (1 w trybie single)",
    buckets=(1, 2, 5, 10, 20, 50, 100, 200))
BOOKING_E2E_SECONDS = Histogram(
    "ticket_booking_end_to_end_seconds",
    "Czas od przyjęcia żądania przez Booking API (202) do zapisania wyniku", buckets=_E2E_BUCKETS)
MESSAGES_FAILED = Counter(
    "ticket_messages_failed", "Wiadomości, których przetworzenie się nie udało (wrócą przez XAUTOCLAIM)")
MESSAGES_RECLAIMED = Counter(
    "ticket_messages_reclaimed", "Wiadomości przejęte od martwych konsumentów (XAUTOCLAIM)")
DEAD_LETTERED = Counter(
    "ticket_messages_dead_lettered", "Wiadomości przeniesione do ticket:dead", ["reason"])


def start_metrics_server() -> None:
    start_http_server(METRICS_PORT)
