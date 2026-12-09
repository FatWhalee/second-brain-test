# End-to-end demo: first sync, rerun (no duplicates), two overlapping runs (one is skipped),
# then an independent duplicate check locally and in Notion. Output goes to demo\demo-run.log (UTF-8).
# Message texts are never printed; the log contains the synced chats' titles, ids and counts only.
#
# Usage (from anywhere, after setup):  powershell -ExecutionPolicy Bypass -File scripts\demo.ps1

$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$tg = Join-Path $root ".venv\Scripts\tgbrain.exe"
New-Item -ItemType Directory -Force demo | Out-Null
$log = Join-Path $root "demo\demo-run.log"

# Python writes UTF-8; make PowerShell read it as UTF-8 too (Windows PowerShell 5.1 defaults differ)
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$utf8 = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($log, "", $utf8)

function Write-Log([string[]]$lines) {
    foreach ($l in $lines) { Write-Host $l; [System.IO.File]::AppendAllText($log, "$l`r`n", $utf8) }
}

function Step($title, $cmdArgs) {
    Write-Log "`r`n===== $title  [$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] ====="
    $out = & cmd /c "`"$tg`" $cmdArgs 2>&1"
    Write-Log $out
}

Step "0. Chats selected for sync" "chats --synced"
Step "1. First sync (fetch, summarize, push to Notion)" "sync"
Step "2. Rerun right away: expect 0 new messages, 0 LLM calls, 0 deliveries" "sync"

Write-Log "`r`n===== 3. Two syncs started at the same moment: expect one 'skipped_locked'  [$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] ====="
$a = Start-Process -FilePath $tg -ArgumentList "sync" -NoNewWindow -PassThru -RedirectStandardOutput demo\p1.out -RedirectStandardError demo\p1.err
$b = Start-Process -FilePath $tg -ArgumentList "sync" -NoNewWindow -PassThru -RedirectStandardOutput demo\p2.out -RedirectStandardError demo\p2.err
$a.WaitForExit(); $b.WaitForExit()
foreach ($p in "p1", "p2") {
    $res = Get-Content "demo\$p.err" -Encoding UTF8 | Where-Object { $_ -match "RESULT" }
    Write-Log "--- process $p ---"
    Write-Log $res
}
Remove-Item demo\p1.out, demo\p1.err, demo\p2.out, demo\p2.err -ErrorAction SilentlyContinue

Step "4. Independent duplicate check (SQLite + every Notion page by Key)" "verify"
Step "5. Status" "status"
Write-Log "`r`nSaved to $log"
