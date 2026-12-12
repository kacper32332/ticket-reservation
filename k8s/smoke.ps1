<#
Smoke test w klastrze dla bieżącej architektury (monolit albo mikroserwisy) - z katalogu repo:

    .\k8s\smoke.ps1
    .\k8s\smoke.ps1 --requests 2000 --capacity 200 --parallel 100 --stream-tests

Argumenty trafiają bez zmian do scripts/smoke_check.py. Skrypt uruchamia test w podzie, który
ma bazę i kod testów: core-api (mikroserwisy) albo monolith (wtedy oba adresy API = monolith).
#>
$Namespace = "ticketline"
$deployments = (kubectl -n $Namespace get deploy -o jsonpath='{.items[*].metadata.name}') -split ' '
if ($deployments -contains "monolith") {
    Write-Host "Architektura: monolit" -ForegroundColor Yellow
    kubectl -n $Namespace exec deploy/monolith -c monolith -- env CORE_URL=http://monolith:8000 BOOKING_URL=http://monolith:8000 python scripts/smoke_check.py @args
}
else {
    Write-Host "Architektura: mikroserwisy" -ForegroundColor Yellow
    kubectl -n $Namespace exec deploy/core-api -c core-api -- python scripts/smoke_check.py @args
}
exit $LASTEXITCODE
