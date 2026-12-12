# Budżet zasobów scenariuszy

Każdy scenariusz ma **ten sam maksymalny budżet warstwy aplikacji: 8 podów × 0,5 CPU = 4 rdzenie**
(ten sam limit na pod: requests 250m / limits 500m CPU). Postgres (2 CPU) jest wspólny dla wszystkich;
Redis (0,5 CPU) istnieje tylko w mikroserwisach, bo jest częścią tej architektury.

| Scenariusz | Architektura | Zapis | Skalowanie | Pody aplikacji (min–max) |
| --- | --- | --- | --- | --- |
| A | monolit | synchroniczny (single) | stała liczba | monolith 8 |
| A+ | monolit | synchroniczny (single) | HPA (CPU 60%) | monolith 3–8 |
| B | mikroserwisy | kolejka + paczkowanie | stała liczba | core 2 + booking 4 + worker 2 = 8 |
| C | mikroserwisy | kolejka + paczkowanie | HPA (CPU 60%) + KEDA | core 1–2 + booking 1–4 + worker 1–2 = 3–8 |

A+ i C mają to samo minimum (3 pody) i maksimum (8 podów), więc różni je tylko architektura.
Wariant do oddzielenia wpływu paczkowania: C z `-Set worker.bookingMode=single`.
