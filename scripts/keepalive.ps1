# AgentBrain broker keepalive: start the HTTP service if /healthz probe fails.
# Registered as a scheduled task repeating every 5 minutes.

$ErrorActionPreference = "SilentlyContinue"

function Get-RuntimeRoot() {
    if ($env:AGENTBRAIN_HOME) { return $env:AGENTBRAIN_HOME }
    if ($env:LOCALAPPDATA)    { return (Join-Path $env:LOCALAPPDATA "agentbrain") }
    if ($env:XDG_DATA_HOME)   { return (Join-Path $env:XDG_DATA_HOME "agentbrain") }
    return (Join-Path $HOME ".local/share/agentbrain")
}

function Get-BrokerYamlPath() {
    $cfg = $env:AGENTBRAIN_BROKER_CONFIG
    if ($cfg -and (Test-Path $cfg)) { return $cfg }
    return (Join-Path (Get-RuntimeRoot) "broker.yaml")
}

function Get-BrokerYamlValue([string]$key) {
    $cfg = Get-BrokerYamlPath
    if (-not (Test-Path $cfg)) { return "" }
    foreach ($line in (Get-Content -Path $cfg -Encoding utf8 -ErrorAction SilentlyContinue)) {
        if ($line -match ("^\s*" + [regex]::Escape($key) + ':\s*"?([^"\r\n#]+?)"?\s*(?:#.*)?$')) {
            $val = $matches[1].Trim()
            if ($env:LOCALAPPDATA) { $val = $val -replace '%LOCALAPPDATA%', $env:LOCALAPPDATA }
            if ($val -match '^~') { $val = $val -replace '^~', $HOME }
            return $val
        }
    }
    return ""
}

function Test-BrokerHealthy([int]$targetPort) {
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$targetPort/healthz" -Method Get -TimeoutSec 3 -ErrorAction Stop
        return ($null -ne $resp -and $resp.ok -eq $true)
    } catch {
        return $false
    }
}

$port = 18765
$cfgPort = Get-BrokerYamlValue "port"
if ($cfgPort -match '^\d+$') { $port = [int]$cfgPort }

$logDir = Get-BrokerYamlValue "log_dir"
if ($logDir) {
    $logDir = $logDir -replace '/', '\'
} else {
    $logDir = Join-Path (Get-RuntimeRoot) "logs"
}

$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$exe  = Join-Path $repo ".venv\Scripts\python.exe"
$wd   = $repo
$log  = Join-Path $logDir "keepalive.log"

if (Test-BrokerHealthy $port) { exit 0 }

New-Item -ItemType Directory -Force -Path $logDir | Out-Null

# 日志轮转：超过 1MB 就滚一份
try {
    if ((Get-Item $log -ErrorAction SilentlyContinue).Length -gt 1MB) {
        Move-Item -Force $log "$log.1"
    }
} catch { }

"$(Get-Date -Format s)  healthz failed on port $port, starting broker" | Out-File -FilePath $log -Append -Encoding utf8

Start-Process -FilePath $exe -ArgumentList "-m","agentbrain","serve","--port",$port -WorkingDirectory $wd -WindowStyle Hidden

Start-Sleep -Seconds 5
if (Test-BrokerHealthy $port) {
    "$(Get-Date -Format s)  started ok (healthz=ok)" | Out-File -FilePath $log -Append -Encoding utf8
} else {
    "$(Get-Date -Format s)  FAILED to start (healthz still failing)" | Out-File -FilePath $log -Append -Encoding utf8
}
