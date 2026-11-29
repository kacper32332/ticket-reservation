"""Pomiar przepustowości workerów: czy ograniczeniem jest „gorący wiersz” w tabeli events?

Hipoteza: każda rezerwacja blokuje wiersz swojego wydarzenia aż do COMMIT, więc rezerwacje na JEDNO
wydarzenie wykonują się po kolei, niezależnie od liczby workerów. Jeśli to prawda, rozłożenie tego
samego ruchu na K wydarzeń powinno dać ~K razy większą przepustowość.

Uruchomienie (K8s, jedna linia):
    kubectl -n ticketline exec deploy/core-api -- python scripts/throughput_check.py --events 1
    kubectl -n ticketline exec deploy/core-api -- python scripts/throughput_check.py --events 4
Docker compose:
    docker compose exec core-api python scripts/throughput_check.py --events 4

Pojemność każdego wydarzenia = liczba żądań, więc wszystkie rezerwacje są potwierdzane (mierzymy
ścieżkę z zapisem, a nie szybkie „wyprzedane”). Tylko biblioteka standardowa.
"""

import argparse
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from smoke_check import ADMIN_EMAIL, ADMIN_PASSWORD, BOOKING, CORE, call, login


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--events", type=int, default=1, help="na ile wydarzeń rozłożyć ruch")
    p.add_argument("--requests", type=int, default=4000)
    p.add_argument("--parallel", type=int, default=100)
    p.add_argument("--timeout", type=int, default=300, help="maks. czas czekania na opróżnienie kolejki [s]")
    a = p.parse_args()
    run = uuid4().hex[:6]

    status, token = login(ADMIN_EMAIL, ADMIN_PASSWORD)
    if status != 200:
        raise SystemExit(f"Logowanie admina nie powiodło się ({status})")
    _, metrics = call("GET", f"{CORE}/api/metrics")
    if metrics.get("queue_depth"):
        raise SystemExit(f"Kolejka nie jest pusta (queue_depth={metrics['queue_depth']}) - poczekaj i powtórz.")

    event_ids = [f"tp-{run}-{i}" for i in range(a.events)]
    for event_id in event_ids:
        status, _ = call("POST", f"{CORE}/api/events", {
            "id": event_id, "name": f"Throughput {run}", "venue": "Aula", "city": "Kraków",
            "starts_at": "2027-01-01T10:00:00Z", "capacity": a.requests, "price": 0}, token=token)
        if status != 201:
            raise SystemExit(f"Nie udało się utworzyć {event_id} ({status})")

    def book(i):
        body = {"event_id": event_ids[i % a.events], "quantity": 1,
                "email": f"tp{i}@test.pl", "request_id": f"tp-{run}-{i}"}
        return call("POST", f"{BOOKING}/api/ticket-requests", body)[0]

    print(f"== {a.requests} rezerwacji na {a.events} wydarzeń(-nie), {a.parallel} równolegle")
    start = time.time()
    with ThreadPoolExecutor(a.parallel) as pool:
        statuses = list(pool.map(book, range(a.requests)))
    sent = time.time()
    accepted = statuses.count(202)

    # Kolejka pusta = wszystkie wiadomości zapisane w bazie i potwierdzone (XACK + XDEL).
    peak = 0
    while time.time() - start < a.timeout:
        depth = call("GET", f"{CORE}/api/metrics")[1].get("queue_depth", -1)
        peak = max(peak, depth)
        if depth == 0:
            break
        time.sleep(0.25)
    drained = time.time()

    sold = sum(call("GET", f"{CORE}/api/events/{e}")[1]["sold"] for e in event_ids)
    total = drained - start
    print(f"   przyjęte (202):        {accepted}/{a.requests} w {sent - start:.1f} s "
          f"({accepted / (sent - start):.0f}/s)")
    print(f"   kolejka opróżniona po: {total:.1f} s (szczyt kolejki: {peak})")
    print(f"   zapisane rezerwacje:   {sold} {'OK' if sold == accepted else 'BŁĄD - brakuje!'}")
    print(f"   PRZEPUSTOWOŚĆ ZAPISU:  {sold / total:.0f} rezerwacji/s")


if __name__ == "__main__":
    main()
