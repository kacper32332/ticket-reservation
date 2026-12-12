<#
Wdrożenie Ticketline na lokalny klaster k3d - jedna komenda z katalogu głównego repo:

    .\k8s\deploy.ps1                          # budowa obrazów + import do k3d + helm upgrade --install
    .\k8s\deploy.ps1 -SkipBuild               # tylko helm (np. po zmianie values)
    .\k8s\deploy.ps1 -Scenario C              # scenariusz badania: A, A+, B albo C (k8s/scenarios/*.yaml)
    .\k8s\deploy.ps1 -Scenario C -Set worker.bookingMode=single   # dodatkowe nadpisania wartości

Przełączenie między monolitem (A, A+) a mikroserwisami (B, C) usuwa Deploymenty drugiej architektury;
baza (PVC Postgresa) zostaje. Obrazy mają stały tag :dev, więc po przebudowie skrypt restartuje
Deploymenty (rollout restart), żeby pody wzięły nową wersję obrazu.
#>
param(
    [switch]$SkipBuild,
    [ValidateSet("", "A", "A+", "B", "C")]
    [string]$Scenario = "",
    [string]$Values = "",          # dodatkowy plik values (ścieżka względem katalogu repo)
    [string[]]$Set = @(),          # dodatkowe --set klucz=wartość
    [string]$Cluster = "ticketline",
    [string]$Release = "ticketline",
    [string]$Namespace = "ticketline"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Invoke-Step([string]$Name, [scriptblock]$Command) {
    Write-Host "==> $Name" -ForegroundColor Cyan
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "Krok nie powiódł się: $Name (kod $LASTEXITCODE)" }
}

$context = kubectl config current-context
if ($context -ne "k3d-$Cluster") {
    throw "Aktywny kontekst kubectl to '$context', oczekiwano 'k3d-$Cluster'. Użyj: kubectl config use-context k3d-$Cluster"
}

$images = @("core-api", "booking-api", "worker", "monolith")

if (-not $SkipBuild) {
    foreach ($svc in $images) {
        $dir = $svc -replace "-", "_"
        Invoke-Step "docker build ticketline/${svc}:dev" {
            docker build -q -t "ticketline/${svc}:dev" -f "backend/$dir/Dockerfile" backend
        }
    }
    $tags = $images | ForEach-Object { "ticketline/${_}:dev" }
    Invoke-Step "k3d image import" { k3d image import @tags -c $Cluster }
}

$helmArgs = @(
    "upgrade", "--install", $Release, "k8s/ticketline",
    "--namespace", $Namespace, "--create-namespace",
    "--set-file", "postgres.initSql=db/init.sql",
    "--wait", "--timeout", "5m"
)
if ($Scenario) {
    $file = "k8s/scenarios/" + ($Scenario.ToLower() -replace '\+', '-plus') + ".yaml"
    $helmArgs += @("-f", $file)
    Write-Host "Scenariusz $Scenario ($file)" -ForegroundColor Yellow
}
if ($Values) { $helmArgs += @("-f", $Values) }
foreach ($s in $Set) { $helmArgs += @("--set", $s) }
Invoke-Step "helm upgrade --install" { helm @helmArgs }

# Restartujemy tylko Deploymenty aplikacji, które istnieją w tej architekturze.
$deployments = kubectl -n $Namespace get deploy -o jsonpath='{.items[*].metadata.name}'
$present = $images | Where-Object { ($deployments -split ' ') -contains $_ }
if (-not $SkipBuild -and $present) {
    Invoke-Step "rollout restart" {
        kubectl -n $Namespace rollout restart @($present | ForEach-Object { "deployment/$_" })
    }
}
foreach ($svc in $present) {
    Invoke-Step "rollout status $svc" { kubectl -n $Namespace rollout status "deployment/$svc" --timeout=300s }
}

kubectl -n $Namespace get pods,hpa
Write-Host "`nGotowe. API przez Ingress: http://localhost:8080/api/events  |  smoke test: .\k8s\smoke.ps1" -ForegroundColor Green
