# End-to-end demo: first sync, rerun (no duplicates), two overlapping runs (one is skipped),
# then an independent duplicate check locally and in Notion. Output goes to demo\demo-run.log.
# Message texts are never printed; the log contains chat titles, ids and counts only.
#
# Usage (from the repo root, after setup):  powershell -ExecutionPolicy Bypass -File scripts\demo.ps1

$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$tg = Join-Path $root ".venv\Scripts\tgbrain.exe"
New-Item -ItemType Directory -Force demo | Out-Null
$log = Join-Path $root "demo\demo-run.log"
"" | Out-File $log -Encoding utf8

function Step($title, $cmd) {
    $line = "`n===== $title  [$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] ====="
    $line | Tee-Object -FilePath $log -Append
    cmd /c "`"$tg`" $cmd 2>&1" | Tee-Object -FilePath $log -Append
}

Step "0. Chats selected for sync" "chats"
Step "1. First sync (fetch, summarize, push to Notion)" "sync"
Step "2. Rerun right away: expect 0 new messages, 0 LLM calls, 0 deliveries" "sync"

"`n===== 3. Two syncs started at the same moment: expect one 'skipped_locked' =====" | Tee-Object -FilePath $log -Append
$a = Start-Process -FilePath $tg -ArgumentList "sync" -NoNewWindow -PassThru -RedirectStandardOutput demo\p1.out -RedirectStandardError demo\p1.err
$b = Start-Process -FilePath $tg -ArgumentList "sync" -NoNewWindow -PassThru -RedirectStandardOutput demo\p2.out -RedirectStandardError demo\p2.err
$a.WaitForExit(); $b.WaitForExit()
foreach ($p in "p1", "p2") {
    "--- process $p ---" | Tee-Object -FilePath $log -Append
    Get-Content "demo\$p.err" | Select-String "RESULT" | ForEach-Object { $_.Line } | Tee-Object -FilePath $log -Append
}
Remove-Item demo\p1.out, demo\p1.err, demo\p2.out, demo\p2.err -ErrorAction SilentlyContinue

Step "4. Independent duplicate check (SQLite + every Notion page by Key)" "verify"
Step "5. Status" "status"
"`nSaved to $log" | Tee-Object -FilePath $log -Append
