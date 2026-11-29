<#
Pomiar przepustowości zapisu w funkcji liczby workerów (wykres „skalowanie workerów”).

    .\k8s\bench.ps1                                # 1, 2, 4, 8 workerów, 1 wydarzenie, 4000 rezerwacji
    .\k8s\bench.ps1 -Workers 1,4 -Events 16        # ruch rozłożony na 16 wydarzeń
    .\k8s\bench.ps1 -Prefill                       # najpierw pełna kolejka, potem N workerów: sam zapis

Na czas pomiaru KEDA jest wstrzymana (adnotacja autoscaling.keda.sh/paused-replicas), więc liczba
workerów jest stała; po pomiarze autoskalowanie wraca. Dla każdego przebiegu: rezerwacje/s
(throughput_check.py), szczytowe CPU Postgresa i najczęstsze oczekiwania w pg_stat_activity.
#>
param(
    [int[]]$Workers = @(1, 2, 4, 8),
    [int]$Events = 1,
    [int]$Requests = 4000,
    [string]$Namespace = "ticketline",
    [switch]$Prefill
)

$ErrorActionPreference = "Stop"
$results = @()

function Set-Workers([int]$Count, [switch]$NoWait) {
    kubectl -n $Namespace annotate scaledobject worker "autoscaling.keda.sh/paused-replicas=$Count" --overwrite | Out-Null
    if ($NoWait) { return }
    for ($i = 0; $i -lt 60; $i++) {
        $ready = [int](kubectl -n $Namespace get deploy worker -o jsonpath='{.status.readyReplicas}')
        $total = [int](kubectl -n $Namespace get deploy worker -o jsonpath='{.status.replicas}')
        if ($ready -eq $Count -and $total -eq $Count) { return }
        Start-Sleep 3
    }
}

try {
    foreach ($w in $Workers) {
        # -Prefill: najpierw 0 workerów (zapełniamy kolejkę), dopiero potem $w - mierzymy samo opróżnianie.
        Set-Workers $(if ($Prefill) { 0 } else { $w })
        Write-Host "==> workery=$w wydarzenia=$Events rezerwacje=$Requests prefill=$Prefill" -ForegroundColor Cyan

        # W tle: CPU Postgresa i stany oczekiwania co 2 s.
        $sampler = Start-Job -ArgumentList $Namespace {
            param($ns)
            for ($i = 0; $i -lt 120; $i++) {
                $cpu = (kubectl -n $ns top pod postgres-0 --no-headers 2>$null) -split '\s+'
                if ($cpu.Count -gt 1) { "CPU " + ($cpu[1] -replace 'm', '') }
                kubectl -n $ns exec postgres-0 -- psql -U tickets -d tickets -tAc "select 'WAIT ' || coalesce(wait_event_type,'CPU') || ':' || coalesce(wait_event,'-') from pg_stat_activity where datname='tickets' and state='active' and pid <> pg_backend_pid()" 2>$null
                Start-Sleep 2
            }
        }
        $checkArgs = @("--events", $Events, "--requests", $Requests) + $(if ($Prefill) { @("--prefill") } else { @() })
        $check = Start-Job -ArgumentList $Namespace, $checkArgs {
            param($ns, $checkArgs)
            [Console]::OutputEncoding = [Text.Encoding]::UTF8  # polskie znaki z kontenera
            kubectl -n $ns exec deploy/core-api -c core-api -- python scripts/throughput_check.py @checkArgs 2>&1
        }
        if ($Prefill) {
            # Czekamy, aż wszystkie żądania będą w kolejce, i dopiero wtedy włączamy workery.
            for ($i = 0; $i -lt 200; $i++) {
                $len = [int](kubectl -n $Namespace exec redis-0 -- redis-cli XLEN ticket:stream)
                if ($len -ge $Requests) { break }
                Start-Sleep 1
            }
            Set-Workers $w -NoWait
        }
        $out = Receive-Job $check -Wait; Remove-Job $check
        Stop-Job $sampler; $samples = Receive-Job $sampler; Remove-Job $sampler

        $out | Select-Object -Last 4 | ForEach-Object { Write-Host $_ }
        # Wzorce bez polskich znaków: wyjście zadania w tle bywa dekodowane w innej stronie kodowej.
        $m = $out | Select-String 'ZAPISU:\s+(\d+)' | Select-Object -First 1
        $rate = if ($m) { $m.Matches[0].Groups[1].Value } else { '?' }
        $ok = [bool]($out | Select-String 'zapisane rezerwacje:\s+\d+ OK')
        $cpuMax = ($samples | Where-Object { $_ -like 'CPU *' } | ForEach-Object { [int]($_ -replace 'CPU ', '') } | Measure-Object -Maximum).Maximum
        $waits = ($samples | Where-Object { $_ -like 'WAIT *' } | ForEach-Object { $_ -replace 'WAIT ', '' } |
            Group-Object | Sort-Object Count -Descending | Select-Object -First 3 | ForEach-Object { "$($_.Name)=$($_.Count)" }) -join ', '
        $results += [pscustomobject]@{
            workery = $w; wydarzenia = $Events; 'rez/s' = $rate; bilans = $(if ($ok) { 'OK' } else { 'BŁĄD' })
            'CPU postgres [m]' = $cpuMax; 'oczekiwania (próbki)' = $waits
        }
    }
}
finally {
    kubectl -n $Namespace annotate scaledobject worker autoscaling.keda.sh/paused-replicas- 2>$null | Out-Null
    Write-Host "KEDA przywrócona." -ForegroundColor DarkGray
}

$results | Format-Table -AutoSize | Out-String -Width 220 | Write-Host
