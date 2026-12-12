# Kubernetes — Ticketline

| Plik | Co |
| --- | --- |
| `k3d-cluster.yaml` | lokalny klaster k3d `ticketline` (1 server + 2 agenty, Ingress na `localhost:8080`) |
| `deploy.ps1` | budowa obrazów → `k3d image import` → `helm upgrade --install` → rollout; `-Scenario A/A+/B/C` |
| `smoke.ps1` | smoke test w klastrze dla bieżącej architektury (monolit albo mikroserwisy) |
| `bench.ps1` | seria pomiarów przepustowości zapisu (tylko mikroserwisy) |
| `ticketline/` | Helm chart: PostgreSQL, Redis, Core API, Booking API, worker, monolit, Ingress, monitoring |
| `ticketline/values.yaml` | wartości domyślne (development): mikroserwisy z HPA i KEDA |
| `scenarios/*.yaml` | scenariusze badania A, A+, B, C z równym budżetem (`scenarios/_budzet.md`) |

## Szybki start

Wszystkie polecenia uruchamiasz z katalogu głównego repo.

```powershell
k3d cluster create --config k8s/k3d-cluster.yaml
```

```powershell
.\k8s\deploy.ps1
```

```powershell
.\k8s\smoke.ps1 --requests 200 --capacity 20 --parallel 50
```

API przez Ingress: http://localhost:8080/api/events (rezerwacje: `/api/ticket-requests`).

Inne warianty:

```powershell
.\k8s\deploy.ps1 -SkipBuild
```

## Scenariusze badania (A, A+, B, C)

| Scenariusz | Architektura | Skalowanie | Pody aplikacji |
| --- | --- | --- | --- |
| A | monolit, zapis synchroniczny | stała liczba | monolith 8 |
| A+ | monolit, zapis synchroniczny | HPA | monolith 3–8 |
| B | mikroserwisy, kolejka + paczkowanie | stała liczba | core 2 + booking 4 + worker 2 |
| C | mikroserwisy, kolejka + paczkowanie | HPA + KEDA | core 1–2 + booking 1–4 + worker 1–2 |

Każdy pod ma limit 0,5 CPU, więc maksymalny budżet to zawsze 4 rdzenie (szczegóły w `scenarios/_budzet.md`).
Monolit ma **te same ścieżki API**, tylko `POST /api/ticket-requests` od razu zwraca wynik (200).
Dzięki temu ten sam skrypt testowy i ten sam dashboard działają w każdym scenariuszu.

```powershell
.\k8s\deploy.ps1 -Scenario A
```

```powershell
.\k8s\smoke.ps1 --requests 2000 --capacity 200 --parallel 100
```

Przełączenie monolit ↔ mikroserwisy usuwa Deploymenty drugiej architektury, a baza zostaje. **Przed
pomiarem poczekaj, aż liczba podów się ustabilizuje.** Tuż po wdrożeniu A+ HPA zmniejsza liczbę replik
z 8 do 3, a żądania trafiające w wyłączane pody kończą się błędem. Dodatkowe nadpisania, np. wariant C
bez paczkowania:

```powershell
.\k8s\deploy.ps1 -Scenario C -Set worker.bookingMode=single
```

```powershell
helm uninstall ticketline -n ticketline
```

`helm uninstall` nie usuwa wolumenów (PVC) bazy i Redisa. Pełny reset bazy (init.sql wykona się ponownie):

```powershell
kubectl delete namespace ticketline
```

## KEDA (autoskalowanie workera)

ScaledObject renderuje się tylko wtedy, gdy w klastrze są CRD KEDA. Bez KEDA worker ma stałą liczbę
replik (`worker.replicas`). Instalacja KEDA (jednorazowo):

```powershell
helm repo add kedacore https://kedacore.github.io/charts
```

```powershell
helm install keda kedacore/keda --namespace keda --create-namespace
```

Po instalacji ponownie uruchom `.\k8s\deploy.ps1 -SkipBuild`. Podgląd skalowania:

```powershell
kubectl -n ticketline get scaledobject,hpa
```

Test skalowania (6000 rezerwacji, 3000 miejsc). Obserwuj pody w k9s albo przez `kubectl get pods -w`:

```powershell
kubectl -n ticketline exec deploy/core-api -- python scripts/smoke_check.py --requests 6000 --capacity 3000 --parallel 100
```

## Pomiar przepustowości zapisu

```powershell
.\k8s\bench.ps1 -Prefill -Requests 12000
```

Skrypt najpierw zatrzymuje workery i zapełnia kolejkę, potem uruchamia 1, 2, 4 i 8 workerów i mierzy
samo opróżnianie, czyli zapis do bazy, bez wpływu tempa generatora i startu podów. Zbiera też szczytowe
CPU Postgresa i oczekiwania w `pg_stat_activity`. KEDA jest wstrzymana na czas pomiaru i wraca na końcu.

Porównanie trybów zapisu (`worker.bookingMode`):

```powershell
helm upgrade ticketline k8s/ticketline -n ticketline --reuse-values --set worker.bookingMode=single --set worker.batchSize=10
```

## Monitoring (Prometheus + Grafana)

Instalacja kube-prometheus-stack (jednorazowo, odchudzona konfiguracja w `monitoring-values.yaml`):

```powershell
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
```

```powershell
helm upgrade --install monitoring prometheus-community/kube-prometheus-stack -n monitoring --create-namespace -f k8s/monitoring-values.yaml --wait
```

Potem `.\k8s\deploy.ps1 -SkipBuild`. Chart wykryje CRD i doda `ServiceMonitor` (oba API), `PodMonitor`
(worker) oraz ConfigMap z dashboardem.

Grafana (login `admin` / `admin`, dashboard **Ticketline — flash crowd**). Komenda zajmuje terminal:

```powershell
kubectl -n monitoring port-forward svc/monitoring-grafana 3000:80
```

Na prezentację: tryb kiosk (bez menu Grafany) i powiększenie przeglądarki `Ctrl +` do 125–150%.
Dashboard ma 2 panele w rzędzie, więc przy powiększeniu nadal się mieści:
http://localhost:3000/d/ticketline?orgId=1&kiosk&from=now-15m&to=now
(`Esc` wychodzi z trybu kiosk; na jasnym projektorze można dopisać `&theme=light`).

Otwórz http://localhost:3000. Po `k3d cluster start` Grafana potrzebuje kilku minut na start. Jeśli port-forward
zgłasza „connection refused”, sprawdź `kubectl -n monitoring get pods` i poczekaj na `3/3`. Liveness
w `monitoring-values.yaml` jest celowo cierpliwy, bo domyślny z charta powodował pętlę restartów.
Prometheus jest pod `svc/monitoring-kube-prometheus-prometheus 9090:9090`.

| Metryka | Źródło | Opis |
| --- | --- | --- |
| `http_requests_total{handler,method,status}` | oba API (`shared/observability.py`) | RPS; `status` grupowany (`2xx`, `5xx`) |
| `http_request_duration_seconds` | oba API | histogram, kubełki od 1 ms |
| `ticket_queue_length` / `_pending` / `_consumers`, `ticket_dead_letters` | Core API (`core_api/queue_metrics.py`) | stan Redis Streams odczytywany przy scrapowaniu (w zapytaniach `max()`) |
| `ticket_bookings_processed_total{status,reason}` | worker (`worker/metrics.py`, port 9100) | przepustowość i bilans |
| `ticket_booking_end_to_end_seconds` | worker | **czas od 202 do wyniku** (od `created_at` nadanego przez Booking API) |
| `ticket_booking_db_seconds` | worker | transakcja w bazie razem z czekaniem na blokadę |
| `ticket_messages_failed/reclaimed/dead_lettered_total` | worker | odporność (XAUTOCLAIM, dead letter) |
| `kube_deployment_status_replicas_available`, `kube_horizontalpodautoscaler_status_desired_replicas` | kube-state-metrics | liczba podów i decyzje HPA/KEDA |
| `container_cpu_usage_seconds_total` | cAdvisor (kubelet) | CPU kontenerów |

## Decyzje w charcie (materiał do pracy)

- **Walidacja budżetu połączeń** (`templates/validate.yaml`): `helm install` przerywa wdrożenie, jeśli
  `(maxReplicas core + worker) × (pula + overflow) + 10 > max_connections`. Booking API się nie liczy,
  bo nie łączy się z bazą.
- **`db/init.sql` jako jedyne źródło schematu:** przekazywany przez `--set-file`, nie kopiowany do charta.
- **Redis z AOF na PVC:** restart poda Redisa nie gubi kolejki (`appendfsync everysec`, czyli
  do utraty co najwyżej ~1 s danych).
- **Booking API bez zmiennych bazy:** zasada architektury egzekwowana w manifeście.
- **HPA Booking API:** `scaleUp` bez okna stabilizacji (+100% co 15 s), `scaleDown` po 120 s.
- **KEDA:** scaler `redis-streams` w trybie `streamLength` (XLEN, cel 50 na pod), **bez `consumerGroup`**.
  Dwie pułapki, obie zmierzone:
  - `lagCount` zawodzi, bo XDEL w dowolnej kolejności zostawia w strumieniu „dziury”, Redis zwraca
    `lag = nil`, a KEDA czyta to jako 0;
  - podanie `consumerGroup` przełącza scaler w `pendingEntriesCount` (domyślnie 5).

  Adres Redisa musi być pełną nazwą DNS (`redis.<namespace>.svc.cluster.local`), bo zapytania wysyła
  operator KEDA z namespace `keda`. Przy `minReplicaCount ≥ 1` tempo skalowania wyznacza HPA tworzony
  przez KEDA (`advanced.horizontalPodAutoscalerConfig.behavior`), a nie `pollingInterval`.
- **Probe'y:** readiness `/health` (503 bez zależności, czyli pod wyjęty z Service), liveness
  `/health/live` (bez sprawdzania bazy, żeby awaria Postgresa nie restartowała podów w pętli).
- **Worker:** `terminationGracePeriodSeconds: 30` na dokończenie paczki po SIGTERM, bez probe'ów HTTP.
- **`initContainer wait-for-postgres`** w Core API i workerze, żeby uniknąć restartów przy pierwszym starcie.
- **Monitoring:** `scrapeInterval: 5s` (skok ruchu trwa sekundy, domyślne 30 s zgubiłoby jego kształt);
  bez Alertmanagera, reguł i node-exportera (oszczędność RAM-u na laptopie). Własny middleware metryk
  zamiast `prometheus-fastapi-instrumentator` (wersja 7.1 powodowała błąd 500 w każdym żądaniu Core API
  z FastAPI 0.163: `'_IncludedRouter' object has no attribute 'path'`).
- **Usługi na porcie 8000:** `smoke_check.py` działa w klastrze bez zmian adresów.
