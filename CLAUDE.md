# CLAUDE.md — Ticketline (praca inżynierska)

> Kontekst projektu dla Claude Code. Język projektu: **polski** (komentarze w kodzie, dokumentacja,
> rozmowa z autorem). Nazwy w kodzie (zmienne, endpointy) po angielsku.

## 1. Temat i cel

**Temat pracy:** „Projekt i implementacja skalowalnego systemu mikroserwisowego do obsługi procesów
o wysokim natężeniu ruchu w środowisku Kubernetes”.

**Cel:** system rezerwacji biletów (analogicznie: zapisy na zajęcia na uczelni), który przetrwa nagły
skok ruchu (**Flash Crowd**, 0 → 2000 użytkowników w kilka sekund) dzięki asynchronicznemu kolejkowaniu
i autoskalowaniu — **bez gubienia żądań i bez overbookingu**.

**Cel badawczy:** studium przypadku w Locust — porównanie czasów odpowiedzi i wydajności systemu
ze statyczną liczbą podów vs z dynamicznym skalowaniem horyzontalnym (HPA/KEDA) pod nagłym skokiem ruchu.

## 2. Stos technologiczny

| Warstwa | Technologia |
| --- | --- |
| Frontend | React 19 + TypeScript, Vite 7 (SPA) |
| Backend | Python 3.12, FastAPI (ASGI, async) — wszystkie serwisy; **Django odrzucone** na rzecz unifikacji |
| ORM / DB | SQLAlchemy 2.0 (async) + asyncpg, PostgreSQL 16 (wzorzec **Shared Database**) |
| Kolejka | Redis 7 |
| Infrastruktura | Docker, docker compose (lokalnie), Kubernetes, Helm |
| Skalowanie | HPA (CPU) dla API, **KEDA** dla workera (decyzja podjęta — wchodzi do pracy) |
| Testy / monitoring | Locust (load testing), Prometheus + Grafana |

## 3. Architektura

```
Przeglądarka :5173 (React)
   ├─ GET oferta, metryki ──► Core API :8001 ──► PostgreSQL :5432
   └─ POST rezerwacja     ──► Booking API :8000 ──► Redis :6379 (kolejka)
                                                        │
                                     Worker ◄───────────┘ ──► PostgreSQL
                                       └─ zapisuje wynik (status) w Redisie
```

Podział wg **charakterystyki obciążenia**:

- **Core API** (`backend/core_api`) — odczyt i zarządzanie: oferta, dodawanie wydarzeń (admin),
  historia rezerwacji, metryki, docelowo logowanie (JWT). Rozmawia z PostgreSQL. Skalowane po CPU (HPA).
- **Booking API** (`backend/booking_api`) — „amortyzator”/producent. Przyjmuje rezerwację, wkłada JSON
  do Redisa i **natychmiast zwraca `202 Accepted`**. **Nigdy nie odpytuje PostgreSQL** (nawet nie sprawdza,
  czy wydarzenie istnieje — robi to worker). Skalowane agresywnie (HPA).
- **Worker** (`backend/worker`) — konsument. Pobiera zadania z Redisa, sprawdza dostępność i zapisuje
  rezerwację w PostgreSQL. Bez FastAPI. Skalowany po długości kolejki (KEDA).

### Kluczowe decyzje (nie zmieniać bez uzgodnienia)

1. **Rezerwacja miejsc = paczkowanie w workerze** (zmienione za zgodą autora 2026-11-29, tryb
   `WORKER_BOOKING_MODE=batch`, domyślny): paczka wiadomości z jednego `XREADGROUP` jest grupowana po
   wydarzeniu; na każde wydarzenie **jedna transakcja**: `SELECT available ... FOR UPDATE` (jedna blokada),
   odczyt istniejących `request_id`, przydział po kolei, jeden `UPDATE` licznika, jeden zbiorczy
   `INSERT ... ON CONFLICT DO NOTHING`, `COMMIT`, potem `XACK` całej paczki (`worker/services.py:
   book_tickets_batch`). `CHECK (available >= 0)` zostaje. Poprzednia decyzja — jeden atomowy
   `UPDATE ... WHERE available >= :q` na rezerwację — zostaje jako tryb `single` (`book_tickets`), do pomiarów
   porównawczych i dla monolitu. Uzasadnienie (pomiar, 1 wydarzenie, pełna kolejka): single 117–146 rez./s
   niezależnie od liczby workerów (blokada wiersza do COMMIT), batch 50: 2400–3000 rez./s.
2. **Idempotencja:** `bookings.request_id` jest `UNIQUE` (klucz idempotencji, generowany przez klienta
   lub przez Booking API). Worker robi `INSERT ... ON CONFLICT DO NOTHING`; przy duplikacie transakcja jest
   wycofywana (razem ze zmniejszeniem licznika) i zwracany jest wynik z pierwszego przetworzenia.
   Docelowo: dostarczanie *at-least-once* + idempotentny konsument = „nic nie zgubione, nic nie zdublowane”.
3. **Kolejka = Redis Streams z consumer group** (zrobione): strumień `ticket:stream`, grupa
   `booking-workers` (tworzona od id `0`), Booking API: `XADD` (bez `MAXLEN`). Worker: `XREADGROUP`,
   po COMMIT `XACK` + `XDEL` (więc `XLEN` = czekające + w trakcie), co 10 s `XAUTOCLAIM` wiadomości
   bezczynnych > 30 s, po > 5 próbach albo przy złym formacie → strumień `ticket:dead`
   (status `rejected`/`processing_failed`). Nazwa konsumenta = hostname (nazwa poda). SIGTERM: dokończenie
   paczki + `XGROUP DELCONSUMER`, jeśli PEL pusty. Parametry: `WORKER_BATCH_SIZE`, `WORKER_CLAIM_IDLE_MS`,
   `WORKER_CLAIM_INTERVAL`, `WORKER_MAX_DELIVERIES`. Skalowanie: **KEDA scaler `redis-streams`
   w trybie `streamLength` (XLEN), bez `consumerGroup`** — zmierzone 2026-11-29: `lagCount` nie działa,
   bo XDEL w dowolnej kolejności zostawia „dziury” i Redis zwraca `lag = nil` (KEDA czyta 0, skalowała
   tylko do 2 podów); samo podanie `consumerGroup` przełącza scaler w `pendingEntriesCount` (domyślnie 5).
   **Arq odrzucony** — sorted set, którego KEDA nie widzi.
4. **Status rezerwacji w Redisie:** hash `booking:{request_id}` (`status`, opcjonalnie `reason`, TTL 1 h).
   Klient odpytuje `GET /api/ticket-requests/{id}` w Booking API (czyta tylko Redisa).
   **Flaga „wyprzedane”** (2026-12-01): worker po COMMIT, gdy baza potwierdzi `available = 0`, ustawia
   `event:{id}:sold_out` (TTL 10 min, w tym samym pipeline co statusy). Booking API sprawdza flagę i robi
   `XADD` w jednym skrypcie Lua (`booking_api/producer.py`, atomowo, jedno okrążenie) — przy fladze
   zwraca od razu **200** `rejected`/`sold_out` (zapisuje też status), bez kolejki; powtórka zgłoszenia,
   które ma już wynik, dostaje ten wynik (idempotencja). Baza zostaje ostatecznym arbitrem — flaga tylko
   skraca drogę zgłoszeniom bez szans. Core API kasuje flagę przy tworzeniu wydarzenia. Metryka
   `ticket_requests_rejected_early_total`. Booking API nadal nie łączy się z PostgreSQL.
5. **Schemat bazy: źródłem prawdy jest `db/init.sql`.** Modele SQLAlchemy w `shared/models.py` tylko go
   mapują — **nie używamy `create_all`**. Zmiana schematu = zmiana `init.sql` + modelu + `docker compose down -v`.
6. **Monorepo z `backend/shared/`:** wszystkie serwisy importują `shared.*`; każdy serwis ma własny
   `Dockerfile` budowany z kontekstem `backend/`. Serwisy uruchamiane z `backend/` jako katalogu roboczego
   (`uvicorn core_api.main:app`, `python -m worker.main`).
7. **Limit połączeń do Postgresa:** pula konfigurowalna (`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, domyślnie 5+5),
   bo liczba podów × pula łatwo przekracza `max_connections`. Przy skalowaniu: ograniczyć `maxReplicas`
   albo dodać PgBouncer.

## 4. Struktura repo

```
fastapi/                          # C:\Users\Kacper\Desktop\fastapi (Windows)
├── CLAUDE.md
├── plan.md                       # docelowa struktura monorepo
├── docs/plan-pracy.md            # spis treści pracy dyplomowej + teza + uwagi do sprawozdania z pracowni
├── docker-compose.yml            # postgres, redis, core-api, booking-api, worker, frontend
├── .dockerignore                 # ważne: wyklucza node_modules z Windowsa z kontekstu frontendu
├── Dockerfile.frontend           # node:25-alpine, vite dev server
├── db/init.sql                   # schemat + dane startowe (3 wydarzenia)
├── k8s/                          # k3d-cluster.yaml, deploy.ps1, smoke.ps1, bench.ps1, README.md,
│                                 # ticketline/ (Helm chart), scenarios/ (A, A+, B, C + budżet)
├── frontend/                     # React + Vite; MASTER.md (system wizualny), src/{lib,pages,components,styles}
└── backend/
    ├── requirements.txt          # wspólne: fastapi[standard], redis[hiredis], sqlalchemy[asyncio], asyncpg
    ├── .dockerignore
    ├── shared/                   # database.py, models.py, schemas.py, redis_client.py, security.py (JWT, Argon2)
    ├── core_api/                 # Dockerfile, main.py, dependencies.py (JWT), routers/{auth,events,users}.py
    ├── booking_api/              # Dockerfile, main.py, producer.py
    ├── worker/                   # Dockerfile, main.py (pętla), tasks.py, services.py (logika DB)
    ├── monolith/                 # Dockerfile, main.py — monolit do scenariuszy A/A+ (te same ścieżki API)
    └── scripts/smoke_check.py    # test end-to-end (tylko stdlib)
```

### Baza danych (`db/init.sql`)

- `users` (id, email UNIQUE, password_hash, is_admin, created_at)
- `events` (id VARCHAR np. `evt-001`, name, venue, city, starts_at TIMESTAMPTZ, capacity, **available**,
  price NUMERIC, accent, created_at) — `CHECK (available >= 0 AND available <= capacity)`
- `bookings` (id, **request_id UNIQUE**, event_id FK, user_id FK nullable, email, quantity 1–8,
  status `confirmed`|`rejected`, created_at)

Wszystkie kolumny dat to `TIMESTAMPTZ` (`Base.type_annotation_map` w `shared/database.py`).

## 5. Endpointy

Swagger: http://localhost:8001/docs (Core), http://localhost:8000/docs (Booking).

| Serwis | Endpoint | Opis |
| --- | --- | --- |
| Core :8001 | `GET /health` | połączenie z bazą |
| | `GET /api/events`, `GET /api/events/{id}` | oferta (pola zgodne z frontendem: `date`, `status`, `sold`, ...) |
| | `POST /api/events` | dodanie wydarzenia — **wymaga JWT admina** (401 / 403) |
| | `POST /api/auth/register` | body JSON `email`, `password` (min. 8) → 201, 409 przy duplikacie |
| | `POST /api/auth/login` | OAuth2 form-data `username` (= e-mail), `password` → `access_token` (HS256, 60 min) |
| | `GET /api/auth/me` | dane zalogowanego użytkownika |
| | `GET /api/users/me/bookings` | historia rezerwacji zalogowanego (po e-mailu konta) |
| | `GET /api/users/bookings?email=` | **deprecated**, bez logowania — do usunięcia po zmianie frontendu |
| | `GET /api/metrics` | `queue_depth`, `events_processed`, `tickets_sold`, `capacity` |
| Booking :8000 | `GET /health` | połączenie z Redisem |
| | `POST /api/ticket-requests` | body: `event_id`, `quantity` (1–8), `email`, opcjonalnie `request_id` → 202 `queued` + `position` (długość kolejki); **200** z wynikiem od razu, gdy wydarzenie wyprzedane (flaga) albo zgłoszenie ma już wynik |
| | `GET /api/ticket-requests/{request_id}` | `queued` / `confirmed` / `rejected` + `reason` (`sold_out`, `event_not_found`, `duplicate`) |

## 6. Uruchamianie i testowanie

```
docker compose up --build
docker compose exec core-api python scripts/smoke_check.py
docker compose exec core-api python scripts/smoke_check.py --requests 200 --capacity 20 --parallel 50
docker compose up -d --scale worker=3
docker compose logs -f worker
docker compose exec postgres psql -U tickets -d tickets -c "select status, count(*) from bookings group by status"
docker compose down -v            # reset bazy (init.sql wykonuje się tylko na pustym wolumenie)
```

- `smoke_check.py`: health → oferta → rejestracja/logowanie/uprawnienia (401/403) → nowe wydarzenie
  (admin) → pojedyncza rezerwacja + duplikat + `me/bookings` → N równoległych rezerwacji (brak overbookingu,
  nic nie zgubione, strumień pusty). `--stream-tests` (~40 s): dead letter + osierocona wiadomość
  odzyskana przez `XAUTOCLAIM`. Każde uruchomienie tworzy nowe wydarzenie. Ostatni wynik (compose,
  2026-12-01): **28/28 OK** (200 żądań, 20 miejsc, 3 workery, `--stream-tests`); krok 6b sprawdza flagę
  „wyprzedane” (200 od razu, nic w kolejce, powtórka potwierdzonego zgłoszenia zachowuje wynik).
  W tym przebiegu 176 z 200 zgłoszeń odrzucone od razu, do kolejki trafiły 24.
- Auth (dev): `JWT_SECRET`, `ADMIN_EMAIL`, `ADMIN_PASSWORD` w `docker-compose.yml`; konto admina tworzy
  Core API przy starcie (`ensure_admin_account`, `ON CONFLICT DO NOTHING`). Hasła: Argon2id (`pwdlib`).
- **Lokalny Kubernetes (k3d 5.9, k3s v1.35):** klaster `ticketline` = 1 server + 2 agenty, kontekst
  kubectl `k3d-ticketline`, API na `127.0.0.1:6550`, Ingress (Traefik) na `http://localhost:8080`.
  metrics-server wbudowany w k3s (HPA działa bez instalacji). Polecenia (każde w jednej linii):
  `k3d cluster create --config k8s/k3d-cluster.yaml`, `k3d cluster stop ticketline`,
  `k3d cluster start ticketline`, `k3d cluster delete ticketline`, `kubectl get nodes`, `kubectl top nodes`.
  Obrazy do klastra: `docker compose build`, potem `k3d image import <obraz> -c ticketline`
  (bez lokalnego registry — na Windowsie `*.localhost` nie zawsze się rozwiązuje).
  **Pułapka:** Docker Desktop na WSL 2.2 ma cgroup v1, a kubelet 1.35 domyślnie na nim nie startuje
  (agenty wiszą na „failed to get CA certs”) — config ma `--kubelet-arg=fail-cgroupv1=false`.
  Docker Desktop ma ~8 GB RAM: przy pracy z klastrem zatrzymać compose (`docker compose stop`).
  Helm 4.1 zainstalowany. **Wdrożenie:** `.\k8s\deploy.ps1` (build → `k3d image import` → helm →
  rollout restart; `-SkipBuild`, `-Scenario A|A+|B|C`, `-Set k=v`), namespace `ticketline`. Smoke test
  w klastrze: `kubectl -n ticketline exec deploy/core-api -- python scripts/smoke_check.py` (obraz Core API
  zawiera `scripts/`; Service'y na porcie 8000, więc domyślne adresy działają). Ostatni wynik: 28/28 OK
  (2026-12-01, 2000 żądań / 200 miejsc, `--stream-tests`). **KEDA 2.21.1** zainstalowana w namespace `keda` (`k8s/README.md`).
  **Grafana:** `kubectl -n monitoring port-forward svc/monitoring-grafana 3000:80` → http://localhost:3000
  (`admin`/`admin`, dashboard „Ticketline — flash crowd”).
  Pomiar przepustowości zapisu: `kubectl -n ticketline exec deploy/core-api -- python scripts/throughput_check.py --events 4`;
  seria dla 1/2/4/8 workerów: `.\k8s\bench.ps1 -Prefill` (wstrzymuje i przywraca KEDA; `-Requests`, `-Events`).
  Smoke w klastrze: 25/25 OK z `--stream-tests` (doszły: 5 × ten sam `request_id` naraz = 1 rezerwacja,
  3 × 2 bilety przy 5 miejscach = 2 potwierdzone + 1 odrzucona).
  Health: `/health` = readiness (503 bez bazy/Redisa), `/health/live` = liveness (nie sprawdza zależności).
- Hot reload: backend przez bind mount `./backend:/app` + `--reload`; frontend przez bind mount
  + `VITE_USE_POLLING=true` (Docker na Windowsie nie przekazuje zdarzeń plików).
- Frontend woła Core API (`VITE_CORE_URL`, domyślnie `http://localhost:8001`) i Booking API
  (`VITE_BOOKING_URL`, domyślnie `http://localhost:8000`) — `frontend/src/lib/api.ts`; CORS w obu API
  zezwala na `http://localhost:5173`.

## 7. Stan prac i aktywne cele

**Zrobione:** struktura monorepo wg `plan.md`, PostgreSQL + schemat, `shared/`, Core API (oferta, metryki,
historia), Booking API (producent + status), worker z atomowym UPDATE i idempotencją, docker compose
z frontendem, skrypt testowy.

**Zasada priorytetów (ustalone 2026-11-11):** temat waży najmocniej „skalowalny” i „w środowisku
Kubernetes”, więc **najpierw K8s, monitoring i pomiary**, a frontend jest zamrożony w stanie „działa
i dobrze wygląda na zrzutach” i wraca dopiero po pomiarach. Nie dodajemy rzeczy, które nie wzmacniają tezy
(Istio, Kafka, kolejne serwisy, osobny serwis auth, Redis Cluster) — w pracy tylko akapit uzasadnienia.

**Zrobione:**
- [x] Worker na Redis Streams + consumer group (`XADD` / `XREADGROUP` / `XACK`+`XDEL` / `XAUTOCLAIM`,
      dead letter, graceful shutdown).
- [x] Logowanie / JWT (`core_api/routers/auth.py`, `core_api/dependencies.py`, `shared/security.py`)
      + `POST /api/events` tylko dla admina. Otwarte (niski priorytet): Booking API nie wiąże rezerwacji
      z kontem (`bookings.user_id` puste) — można weryfikować JWT w Booking API bez bazy.

**Do zrobienia (w kolejności):**
1. [x] **Kubernetes + Helm** — klaster k3d, chart `k8s/ticketline`, `deploy.ps1`, KEDA, readiness 503.
       Pierwszy test skalowania (6000 żądań, 2026-11-29): worker 1→2→4→8→10 podów (pierwsza reakcja ~19 s,
       potem +100% co 15 s), ale **tempo opróżniania kolejki stałe ~75–80/s niezależnie od liczby podów**
       — przyczyna zdiagnozowana w punkcie 6. Plan pierwotny: Chart: postgres,
       redis, core-api i booking-api (Deployment + HPA po CPU), worker (KEDA `ScaledObject`, scaler
       `redis-streams`, `lagCount`), Ingress. Obowiązkowo: `resources.requests/limits`, readiness/liveness
       probe'y, metrics-server, `terminationGracePeriodSeconds` workera ≥ 30 s, sekrety (`JWT_SECRET`,
       hasła) w `Secret`. `maxReplicas × (DB_POOL_SIZE + DB_MAX_OVERFLOW)` < `max_connections`.
2. [x] **Prometheus + Grafana** (2026-11-29): kube-prometheus-stack w namespace `monitoring`
       (`k8s/monitoring-values.yaml`, scrape co 5 s), `ServiceMonitor`/`PodMonitor` + dashboard
       „Ticketline — flash crowd” w charcie (`templates/monitoring.yaml`, `dashboards/ticketline.json`).
       Metryki: własny middleware w `shared/observability.py` (instrumentator 7.1 psuł Core API na
       FastAPI 0.163), stan kolejki `core_api/queue_metrics.py`, worker `worker/metrics.py` (port 9100,
       m.in. czas end-to-end 202 → wynik). Lista metryk: `k8s/README.md`. Pierwszy pomiar (6000 rez.):
       booking 548 RPS, p95 POST 171 ms, 0 × 5xx, XLEN do 4853, 89 rez./s, e2e p95 88 s, worker 1→10,
       Postgres 1,0 CPU (limit). Brak: metryki samego Postgresa (postgres_exporter — opcjonalnie).
3. [x] **Wariant monolitu i scenariusze A/A+/B/C** (2026-12-12). `backend/monolith/` (main.py, Dockerfile):
       routery Core API + **te same ścieżki** `POST/GET /api/ticket-requests`, tylko POST zapisuje
       synchronicznie przez `worker.services.book_tickets()` (tryb single) i od razu zwraca **200** z wynikiem;
       GET czyta status z bazy; bez Redisa (flaga „wyprzedane” pomijana, `app.state.redis = None`); te same
       metryki co mikroserwisy. Chart: `architecture: microservices|monolith` (`templates/monolith.yaml`,
       pozostałe komponenty i Redis tylko w mikroserwisach; Ingress kieruje całe `/api` do monolitu).
       Scenariusze: `k8s/scenarios/{a,a-plus,b,c}.yaml` + `_budzet.md` (równy budżet, sekcja 8).
       Wdrożenie: `.\k8s\deploy.ps1 -Scenario A|A+|B|C` (+ `-Set klucz=wartość`), smoke dla bieżącej
       architektury: `.\k8s\smoke.ps1` (wykrywa monolit po `/health`). Compose: `docker compose --profile
       monolith up -d monolith` (port 8002). Dashboard: zapytania po ścieżkach API, nie po nazwie serwisu.
       Wyniki smoke (2000 rez. / 200 miejsc): A 25/25, A+ 25/25, B 28/28, C 28/28 (B i C z `--stream-tests`).
       Uwaga: A+ tuż po wdrożeniu dał 24/25 (2 odpowiedzi bez 200 przy wyłączaniu podów przez HPA 8 → 3;
       nic nie zginęło) — **przed pomiarem czekać na ustabilizowanie liczby podów**.
       `k8s/bench.ps1` działa tylko dla mikroserwisów (KEDA, Redis).
4. [ ] **Locust:** `LoadTestShape` dla skoku 0 → 2000 (poziomy 100/500/1000/2000), `FastHttpUser`,
       tryb rozproszony, mieszany ruch (~80% przegląda ofertę, ~20% rezerwuje + polling statusu).
       Generator poza klastrem. Scenariusze z sekcji 8.
5. [ ] **Testy odporności w K8s:** `kubectl delete pod` (worker, booking-api) w trakcie skoku ruchu,
       bilans `202 = confirmed + rejected`, brak overbookingu.
6. [x] **Wąskie gardło „gorący wiersz”** — diagnoza zrobiona 2026-11-29 (`scripts/throughput_check.py
       --events K`, 4000 rezerwacji, wszystkie potwierdzane, KEDA wstrzymana adnotacją
       `autoscaling.keda.sh/paused-replicas`). Wyniki (k3d, laptop):
       | Postgres CPU | workery | wydarzenia | rez./s | oczekiwania w `pg_stat_activity` |
       | 1 rdzeń | 1 | 1 | 105 | Lock:transactionid 32 |
       | 1 rdzeń | 1 | 4 | 116 | mało blokad |
       | 1 rdzeń | 4 | 1 | 84 | Lock:transactionid 367, LWLock:LockManager 39 |
       | 1 rdzeń | 4 | 4 / 16 | 86 / 87 | Lock + CPU; **Postgres = 1000 m (limit)** |
       | 4 rdzenie | 4 | 1 | 150 | Postgres ~1,7 rdzenia |
       | 4 rdzenie | 4 | 16 | 308 | Postgres ~1,7 rdzenia |
       Wnioski: (1) przy limicie 1 CPU **pierwszym sufitem jest CPU Postgresa**; walka o blokady dodatkowo
       je zjada (4 workery na 1 wydarzeniu wolniej niż 1 worker); (2) po zdjęciu limitu CPU **gorący wiersz
       jest potwierdzony**: ten sam ruch na 16 wydarzeniach = 2× więcej przy tym samym CPU; (3) do wyjaśnienia
       (Prometheus): wysoki koszt CPU na rezerwację (~6–11 ms) i kolejny sufit (~300/s, prawdopodobnie
       4 workery × paczka 10). Postgres ma teraz limit **2 CPU** (`values.yaml`).
       **Paczkowanie zrobione (2026-11-29)** — pomiar `.\k8s\bench.ps1 -Prefill` (najpierw 0 workerów
       i pełna kolejka, potem N workerów; mierzone samo opróżnianie), 1 wydarzenie, Postgres 2 CPU:
       | tryb | paczka | rez. | 1 worker | 2 | 4 | 8 | CPU Postgresa |
       | single | 10 | 4000 | 117 | 146 | 137 | 121 | 1,1–1,7 rdzenia, Lock:transactionid do 296 |
       | batch | 10 | 12000 | 831 | 1274 | 1325 | 1107 | ≤ 0,3 rdzenia |
       | batch | 50 | 12000 | 2395 | 3017 | 2779 | 2716 | ≤ 0,2 rdzenia |
       Wnioski: ~20× więcej przy tym samym sprzęcie; koszt CPU na rezerwację spadł wielokrotnie (walka
       o blokady zjadała CPU); przy 1 wydarzeniu dokładanie workerów nadal nie skaluje (jeden wiersz =
       transakcje po kolei), ale sufit jest teraz ponad tempem generatora (~430/s z jednego poda) —
       w normalnym teście kolejka prawie nie rośnie. **Do przemyślenia:** KEDA (`targetStreamLength: 50`)
       nadal dokłada do 10 podów, choć 1 worker opróżnia ~2,4 tys./s — próg skalowania do ustalenia
       przy pomiarach. **Zrobione: flaga „wyprzedane”** (decyzja nr 4). Nie zrobione: licznik miejsc
       w Redisie (Lua `DECRBY`) — wymaga synchronizacji z bazą, zostaje jako kierunek rozwoju.
       Frontend: kwit pokazuje wynik od razu przy 200 i przybliżoną liczbę zgłoszeń przed klientem.
       Wdrożone na k3d 2026-12-01: smoke w klastrze **28/28 OK** (2000 żądań / 200 miejsc /
       `--stream-tests`): **1789 z 2000 odrzuconych od razu**, do kolejki 211, kolejka pusta po 6,7 s.
       Dashboard: panel „Zgłoszenia: do kolejki i odrzucone od razu” + pozycja w „Bilansie”.
       **Porównanie trybów pod tym samym obciążeniem (k3d, 2026-12-02, 6000 rez. / 6000 miejsc,
       `--parallel 200`, wysyłka ~15 s, KEDA + HPA włączone)** — do zrzutów z Grafany:
       | tryb | maks. XLEN | worker (pody) | booking (pody) | przetworzone/s (maks.) | e2e p95 | CPU Postgresa | 5xx | kolejka pusta po |
       | batch (22:52) | 15 | 1 (KEDA nie musiała skalować) | 2 → 5 | 392 | 0,05 s | 0,13 rdzenia | 0 | 27 s |
       | single (22:56) | 4133 | 1 → 2 → 4 → 8 → 10 (pierwsza reakcja ~17 s) | 1 → 8 | 111 | 43 s | 1,4 rdzenia | 0 | 60 s |
       Wniosek do pracy: autoskalowanie działa (single), ale lepiej usunąć wąskie gardło (batch) — wtedy
       kolejka nie rośnie i dokładanie workerów nie jest potrzebne; skalują się tylko API (HPA po CPU).
7. [ ] **Osobni użytkownicy bazy dla serwisów** (granty w `init.sql`): worker pisze do `bookings`
       i zmienia `events.available`, Core API czyta oraz zarządza `events` i `users`. Odpowiedź na zarzut
       „rozproszonego monolitu” przy wzorcu Shared Database.
8. [ ] **Pomiary końcowe** — najlepiej na kilkuwęzłowym klastrze w chmurze (kredyty studenckie:
       Azure for Students / GKE trial); jeśli zostaje laptop, opisać to jako ograniczenie.
9. [ ] (opcjonalnie) PgBouncer.
10. [ ] **Frontend (zamrożony, po pomiarach)** — redesign genjutsu, ciemny motyw „spokojna kasa”.
       **Źródło prawdy wizualnej: `frontend/MASTER.md`** (tokeny w `src/styles/tokens.css`).
       Zrobione i sprawdzone w przeglądarce: adresy API z `VITE_CORE_URL`/`VITE_BOOKING_URL`
       (`src/lib/api.ts`), router na History API, JWT (`src/lib/auth.tsx`), Oferta `/`, Wydarzenie
       `/wydarzenie/:id` z kwitem i pollingiem statusu (backoff 0,4→3 s), Logowanie `/logowanie`,
       Moje bilety `/moje-bilety`. **Zostało:** Dodaj wydarzenie `/admin`, Od kulis `/od-kulis`
       (jak to działa) i `/od-kulis/kolejka` (kolejka na żywo; potrzebny endpoint Core API tylko do odczytu
       z Redisa: XLEN, workery, PEL — może dzielić kod z metrykami z punktu 2), audyt genjutsu (faza 5).
       Stare `GET /api/users/bookings?email=` można usunąć (frontend już go nie używa).

## 8. Metodologia badania (ustalenia)

„Monolit vs mikroserwisy” to trzy zmienne naraz (topologia wdrożenia, model przetwarzania,
sposób skalowania), a monolit też da się skalować horyzontalnie — bez tego porównanie byłoby „chochołem”.
Stąd **cztery scenariusze**:

| Scenariusz | Architektura | Zapis rezerwacji | Skalowanie |
| --- | --- | --- | --- |
| A | monolit | synchroniczny (single) | stała liczba replik: monolith 8 |
| A+ | monolit | synchroniczny (single) | HPA (CPU 60%): monolith 3–8 |
| B | mikroserwisy | kolejka (Redis Streams) + paczkowanie | stała: core 2 + booking 4 + worker 2 |
| C | mikroserwisy | kolejka (Redis Streams) + paczkowanie | HPA (CPU 60%) + KEDA: core 1–2, booking 1–4, worker 1–2 |

**Budżet (ustalony 2026-12-12, `k8s/scenarios/_budzet.md`):** każdy pod aplikacji ma requests 250m /
limits 500m CPU, maks. 8 podów = **4 rdzenie warstwy aplikacji** w każdym scenariuszu; A+ i C mają to samo
min (3) i maks. (8). Postgres (2 CPU) wspólny; Redis tylko w mikroserwisach (koszt tej architektury).
KEDA w C: `targetStreamLength: 500` (po paczkowaniu 50 było za nisko) — do potwierdzenia pomiarem.
Monolit nie paczkuje (każde żądanie HTTP = osobna transakcja; paczkowanie wymaga kolejki) — wpływ samego
paczkowania oddziela wariant C z `-Set worker.bookingMode=single`.

Porównania: A → A+ = zysk z samego autoskalowania; **A+ → C = zysk z kolejki i niezależnego skalowania
(główny wynik)**; B → C = zysk z autoskalowania w mikroserwisach. Opcjonalnie „monolit + kolejka”
(oddziela zysk z kolejki od zysku z podziału). Monolit = punkt 3 z sekcji 7.

**Zasady uczciwego porównania:** ten sam budżet zasobów (np. łącznie 4 vCPU, to samo
`maxReplicas × requests`), ta sama baza i dane startowe, ten sam kształt obciążenia, generator poza
klastrem, rozgrzewka, reset bazy między przebiegami, 3–5 powtórzeń (mediana + rozrzut).

**Kluczowe eksperymenty:**
- **Izolacja obciążenia** (mieszany ruch ~80% oferta / ~20% rezerwacje): p95 `GET /api/events`
  osobno — w monolicie rezerwacje spowalniają przeglądanie, w mikroserwisach Core API powinno zostać płaskie.
- **Punkt przecięcia:** p95 i odsetek błędów w funkcji liczby użytkowników (100/500/1000/2000) —
  przy małym ruchu monolit równy albo lepszy, powyżej progu wygrywa kolejka + skalowanie.
- **Efektywność skalowania:** sekundy CPU (albo pod-minuty) na 1000 potwierdzonych rezerwacji.
- **Wypłaszczenie przez gorący wiersz** i zysk z paczkowania w workerze (sekcja 7, punkt 6).
- **Parametry autoskalowania** (koszt vs czas reakcji): `minReplicas`, `behavior.scaleUp` w HPA,
  `pollingInterval` w KEDA, skalowanie po CPU vs po długości kolejki.

**Mierzyć:** p50/p95/p99 osobno dla przeglądania, przyjęcia rezerwacji i statusu; odsetek błędów
i timeoutów, RPS, głębokość kolejki w czasie, czas opróżnienia kolejki, liczba podów i CPU w czasie,
czas powrotu do normy, czas end-to-end (202 → potwierdzenie; tu monolit wygra przy małym ruchu — opisać),
bilans końcowy `liczba 202 + liczba 200 = confirmed + rejected` (200 = odrzucone od razu przez flagę
„wyprzedane”), brak overbookingu. Osobno raportować odsetek odrzuconych od razu.

**Część jakościowa (dyskusja):** tabela „co zyskujemy / co płacimy” — więcej komponentów, trudniejsze
debugowanie przez kolejkę, spójność ostateczna (czekanie na status) vs niezależne skalowanie i wdrażanie,
izolacja awarii. Uzasadnić Redis Streams zamiast Kafki/RabbitMQ oraz pojedyncze instancje Postgresa
i Redisa (ograniczenie + ścieżka: PgBouncer, repliki do odczytu).

**Uwaga:** HPA reaguje wolniej niż skok ruchu (metryki co ~15 s + start poda + opóźnienie CPU) —
pierwsze sekundy przyjmuje kolejka. To wynik do opisania, nie błąd.

## 9. Wytyczne dla Claude

- **Odpowiadaj po polsku.** Komentarze w kodzie po polsku, identyfikatory po angielsku.
- Środowisko autora: **Windows + Docker Desktop + PowerShell**. Polecenia podawaj jako **pojedyncze linie**
  (wklejanie wieloliniowych komend do PowerShella sprawia problemy) albo jako skrypt w repo uruchamiany
  jedną komendą (najlepiej `docker compose exec ...`, bez zależności od Pythona na hoście).
- Zachowuj zasady architektury z sekcji 3 — w szczególności: Booking API bez dostępu do PostgreSQL,
  idempotencja po `request_id`, atomowy UPDATE, `init.sql` jako źródło schematu.
- Kod async (FastAPI, SQLAlchemy async, `redis.asyncio`), typowanie, Pydantic v2, SQLAlchemy 2.0 (`Mapped[...]`).
- Nowe zależności dodawaj do `backend/requirements.txt` (wspólny dla wszystkich serwisów).
- Po zmianach backendu uruchom `scripts/smoke_check.py` i rozszerzaj go o nowe przypadki.
- **Nie commituj ani nie pushuj bez prośby.** Nie usuwaj plików autora bez pytania.
- `.gitignore` zawiera wzorce typu `*test`, `*tests`, `*testing` — folder `tests/` byłby ignorowany przez git;
  przy dodawaniu testów sprawdź `git check-ignore` lub dostosuj `.gitignore`.
- Każda decyzja projektowa jest też materiałem do pracy dyplomowej — przy istotnych wyborach krótko
  uzasadnij je (alternatywy, kompromisy), żeby dało się to przenieść do tekstu pracy.
