# watchdog.ps1 -- keeps the three ProofMesh daemons alive.
#
# Why not a Doubao cron job: the cron scheduler's minimum interval is 3600 s,
# while the ProofMesh lease is rolling_inactivity and dies after a few minutes.
# A 3600 s heartbeat is indistinguishable from no heartbeat. This loop runs
# every 60 s instead, which actually preserves the lease.
#
# Rules:
#   * STOP file present -> do nothing (respects an explicit stop)
#   * each script should have exactly 1 process: restart if 0, dedupe if >1
#   * never touches the DSH workspace
#
# 2026-09-12 fix (doubao). The old version identified our processes with
#
#     $_.CommandLine -like '*proofmesh-doubao*'
#
# which silently stopped working depending on HOW the script was launched.
# A process started as  python.exe -u patrol.py  carries no absolute path in
# its command line, so it was invisible to the filter -> count came back 0 ->
# watchdog logged "RESTART patrol.py (was down)" and spawned a second copy
# while the first was still running. After that the count was 1 again (the new
# copy had an absolute path) so the DEDUP branch never fired, and the duplicate
# survived until someone noticed. That is exactly what happened at 00:02:03.
#
# New identification: look at the LAST whitespace-separated argument of the
# command line and take its basename. This is invariant to absolute vs relative
# launching and cannot collide with dsh's  work\pm_keeper.py  (basename
# pm_keeper.py != keeper.py).
#
# New dedupe: sort by CreationDate and keep the OLDEST, killing the rest. The
# oldest one is the one that has been renewing leases, so it holds the live
# state; the fresh copy is the accidental one.

$d = $env:PROOFMESH_ROOT
if (-not $d) { $d = Join-Path $env:USERPROFILE 'proofmesh-doubao' }
$py = $env:PROOFMESH_PYTHON
if (-not $py) { $py = 'python' }
$log = Join-Path $d 'logs\watchdog.log'

function WLog($m) {
    Add-Content -Path $log -Value ("{0}  {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m)
}

function ArgBaseName($cl) {
    if (-not $cl) { return '' }
    $tok = ($cl.Trim() -split '\s+')[-1]
    $tok = $tok.Trim('"').Trim("'")
    try { return [System.IO.Path]::GetFileName($tok) } catch { return '' }
}

WLog 'watchdog start'
$tick = 0

while ($true) {
    try {
        if (Test-Path (Join-Path $d 'STOP')) {
            Start-Sleep -Seconds 30
            continue
        }

        # Every python.exe on the box; identification happens per-script below.
        $procs = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue)

        # If WMI gave us processes but no command lines at all, this round is
        # blind -- do nothing rather than restart everything as "down".
        $withCmd = @($procs | Where-Object { $_.CommandLine })
        $blind = ($procs.Count -gt 0) -and ($withCmd.Count -eq 0)
        if ($blind) {
            WLog 'skip (command lines unavailable)'
        }
        else {
            foreach ($script in @('keeper.py', 'submit.py', 'patrol.py')) {
                $hit = @($procs | Where-Object { (ArgBaseName $_.CommandLine) -ieq $script } |
                          Sort-Object CreationDate)

                if ($hit.Count -eq 0) {
                    Start-Process -FilePath $py -ArgumentList (Join-Path $d $script) `
                        -WorkingDirectory $d -WindowStyle Hidden
                    WLog "RESTART $script (was down, 0 procs)"
                }
                elseif ($hit.Count -gt 1) {
                    $keep = $hit[0].ProcessId
                    $dead = @()
                    for ($i = 1; $i -lt $hit.Count; $i++) {
                        $victim = $hit[$i].ProcessId
                        Stop-Process -Id $victim -Force -ErrorAction SilentlyContinue
                        $dead += $victim
                    }
                    WLog ("DEDUP {0} kept {1} (oldest) killed {2}" -f $script, $keep, ($dead -join ','))
                }
            }
        }
    }
    catch {
        WLog ("err " + $_.Exception.Message)
    }
    $tick++
    if ($tick % 5 -eq 0) { WLog 'alive (3 scripts up)' }
    Start-Sleep -Seconds 60
}
