# restart_v3.ps1 - clean restart of the XiaoAiPetControl v3 stack.
# Kills every process under build\XiaoAiPetControl\runtime, then brings up
# HA -> voice_bridge -> tray in order, waiting for each port before continuing.
# All paths are absolute so this can run unattended from any working directory.
$ErrorActionPreference = 'SilentlyContinue'

$root    = 'D:\xiaomi\xiaomi-voice-pet-control\build\XiaoAiPetControl'
$runtime = Join-Path $root 'runtime'
$app     = Join-Path $root 'app'
$cfg     = Join-Path $root 'config\homeassistant'
$py      = Join-Path $runtime 'python.exe'
$pyw     = Join-Path $runtime 'pythonw.exe'
$bridge  = Join-Path $app 'voice_bridge.py'
$tray    = Join-Path $app 'tray.pyw'
$vbs     = Join-Path $root 'start_client.vbs'
$logFile = Join-Path $app 'restart.log'

function Log($m) {
    $line = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $m
    Write-Output $line
    try { Add-Content -Path $logFile -Value $line -Encoding UTF8 } catch { }
}

Log '=== restart begin ==='

# 1. Kill all processes belonging to this runtime (tray / bridge / HA / leftovers).
$procs = Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -like '*XiaoAiPetControl*runtime*' }
Log ('killing processes: ' + @($procs).Count)
foreach ($p in $procs) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 4

# 2. Home Assistant first (slowest to boot).
Start-Process -FilePath $py -ArgumentList @('-m', 'homeassistant', '--config', $cfg, '--ignore-os-check') -WorkingDirectory $cfg -WindowStyle Hidden
Log 'HA launched, waiting for 8123'
for ($i = 0; $i -lt 90; $i++) {
    Start-Sleep -Seconds 1
    if (Get-NetTCPConnection -LocalPort 8123 -State Listen -ErrorAction SilentlyContinue) {
        Log ("HA port up after ${i}s")
        break
    }
}

# 3. voice_bridge (panel + polling + HA watchdog).
Start-Process -FilePath $pyw -ArgumentList @($bridge, '--run') -WorkingDirectory $app -WindowStyle Hidden
Log 'bridge launched, waiting for 8124'
for ($i = 0; $i -lt 40; $i++) {
    Start-Sleep -Seconds 1
    if (Get-NetTCPConnection -LocalPort 8124 -State Listen -ErrorAction SilentlyContinue) {
        Log ("bridge port up after ${i}s")
        break
    }
}

# 4. Tray shell (idempotent: skips bridge if already alive, keeps autostart + watchdog).
if (Test-Path $vbs) {
    Start-Process -FilePath 'wscript.exe' -ArgumentList ('"' + $vbs + '"') -WindowStyle Hidden
    Log 'tray launched'
}

Start-Sleep -Seconds 6

# 5. Report final status.
try {
    $s = Invoke-RestMethod -Uri 'http://127.0.0.1:8124/api/status' -TimeoutSec 8
    Log ('STATUS logged_in=' + $s.logged_in + ' auth_failed=' + $s.auth_failed + ' ha_alive=' + $s.ha_alive + ' commands=' + $s.commands)
} catch {
    Log ('STATUS read failed: ' + $_.Exception.Message)
}
$left = Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -like '*XiaoAiPetControl*runtime*' }
Log ('process count after restart: ' + @($left).Count)
Log '=== restart done ==='
