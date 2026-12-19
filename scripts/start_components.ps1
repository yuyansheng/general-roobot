param(
    [Parameter(Position = 0)]
    [string]$Component = "all"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$RunDir = Join-Path $Root "runtime_data\run"
$Python = Join-Path $Root ".venv\Scripts\python.exe"
$LogStoreDir = Join-Path $Root "runtime_data\log_store\logs"
$NapCatDir = Join-Path $Root "runtime_data\third_party\napcat"
$NapCatBat = Join-Path $NapCatDir "launcher-win10.bat"
$QqConfig = Join-Path $Root "config\qq_sdk.yaml"

New-Item -ItemType Directory -Path $RunDir -Force | Out-Null

function Test-Port([int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $async = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
        if (-not $async.AsyncWaitHandle.WaitOne(300)) {
            return $false
        }
        $client.EndConnect($async)
        return $true
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Test-PythonModule([string]$Module) {
    try {
        $processes = Get-CimInstance Win32_Process -ErrorAction Stop |
        Where-Object { $_.Name -eq "python.exe" -or $_.Name -eq "pythonw.exe" }
    } catch {
        $processes = $null
    }
    if ($null -eq $processes) {
        return $false
    }
    return [bool]($processes | Where-Object { $_.CommandLine -like "*$Module*" } | Select-Object -First 1)
}

function Start-Logged([string]$FilePath, [string[]]$Arguments, [string]$LogPath, [string]$WorkDir = $Root) {
    $quoted = ($Arguments | ForEach-Object { '"' + ($_ -replace '"', '\"') + '"' }) -join " "
    $line = '"' + $FilePath + '" ' + $quoted + ' >> "' + $LogPath + '" 2>&1'
    Start-Process -FilePath $env:ComSpec -ArgumentList "/d", "/c", $line -WorkingDirectory $WorkDir -WindowStyle Hidden | Out-Null
    Write-Host ("Started. Log: " + $LogPath)
}

function Start-Ollama {
    if (Test-Port 11434) {
        Write-Host "Ollama already running (11434)."
        return
    }
    $command = Get-Command ollama -ErrorAction SilentlyContinue
    if ($null -eq $command) {
        Write-Host "ERROR: ollama command not found in PATH."
        return
    }
    Start-Logged $command.Source @("serve") (Join-Path $RunDir "ollama-manual.log")
}

function Start-Feiyu {
    if (Test-Port 9880) {
        Write-Host "Feiyu voice already running (9880)."
        return
    }
    $drive = $Root.Substring(0, 1).ToLower()
    $wslRoot = "/mnt/$drive/" + $Root.Substring(3).Replace("\", "/")
    $server = "$wslRoot/runtime_data/third_party/astrbot_plugin_feiyu_voice/server"
    $bash = "cd $server && exec /root/.local/share/feiyu-voice/service-venv/bin/python -m feiyu_voice_service --config configs/voice_service.json"
    Start-Logged "wsl.exe" @("-d", "Ubuntu-22.04", "--", "bash", "-lc", $bash) (Join-Path $RunDir "feiyu-voice-service.log")
}

function Start-Core {
    if (Test-Port 18790) {
        Write-Host "Hub already running (18790); core skipped."
        return
    }
    if (-not (Test-Path $Python)) {
        Write-Host "ERROR: Python venv not found: $Python"
        return
    }
    Start-Logged $Python @("-m", "scripts.launcher", "--only", "local_models", "hub") (Join-Path $RunDir "launcher-core.log")
}

function Start-Launcher {
    if (Test-Port 18790) {
        Write-Host "Hub already running (18790); full launcher skipped."
        return
    }
    if (-not (Test-Path $Python)) {
        Write-Host "ERROR: Python venv not found: $Python"
        return
    }
    Start-Logged $Python @("-m", "scripts.launcher") (Join-Path $RunDir "launcher-manual.log")
}

function Start-Worker([string]$Id, [string]$Module) {
    if (Test-PythonModule $Module) {
        Write-Host ("Worker already running: " + $Id)
        return
    }
    if (-not (Test-Port 18790)) {
        Write-Host ("WARNING: hub is not running; start core first (start-core.cmd). Starting " + $Id + " anyway.")
    }
    if (-not (Test-Path $Python)) {
        Write-Host "ERROR: Python venv not found: $Python"
        return
    }
    Start-Logged $Python @("-m", $Module, "--log-level", "INFO") (Join-Path $RunDir ("launcher-" + $Id + ".log"))
}

function Start-Qq {
    $existing = Get-Process -Name "NapCatWinBootMain", "QQ" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $existing) {
        Write-Host "QQ/NapCat already running."
        return
    }
    if (-not (Test-Path $NapCatBat)) {
        Write-Host "ERROR: NapCat launcher not found: $NapCatBat"
        return
    }
    $account = ""
    if (Test-Path $QqConfig) {
        $match = Select-String -Path $QqConfig -Pattern '^\s*"(\d+)"\s*:' | Select-Object -First 1
        if ($null -ne $match) {
            $account = $match.Matches[0].Groups[1].Value
        }
    }
    if (-not $account) {
        Write-Host "ERROR: QQ account not found in config/qq_sdk.yaml."
        return
    }
    if (-not (Test-Port 18790)) {
        Write-Host "WARNING: hub is not running; start core/launcher before QQ login."
    }
    Start-Process -FilePath $NapCatBat -ArgumentList "-q", $account -WorkingDirectory $NapCatDir | Out-Null
    Write-Host ("Started QQ/NapCat for account " + $account + ". NapCat logs: " + (Join-Path $NapCatDir "logs"))
}

function Show-Status {
    $ports = [ordered]@{
        "Ollama            11434" = 11434
        "Hub               18790" = 18790
        "local_models      18791" = 18791
        "OneBot reverse WS 18792" = 18792
        "desktop-pet proxy 18795" = 18795
        "dsh-pet           3080"  = 3080
        "Feiyu voice       9880"  = 9880
    }
    Write-Host ""
    Write-Host "=== Runtime status ==="
    foreach ($name in $ports.Keys) {
        $state = "DOWN"
        if (Test-Port $ports[$name]) { $state = "UP" }
        Write-Host ("{0} {1}" -f $name, $state)
    }
    Write-Host ""
    Write-Host "=== Log locations ==="
    Write-Host ("Launcher:        {0}" -f (Join-Path $RunDir "launcher-manual.log"))
    Write-Host ("Launcher errors: {0}" -f (Join-Path $RunDir "launcher-manual.err.log"))
    Write-Host ("Ollama:          {0}" -f (Join-Path $RunDir "ollama-manual.log"))
    Write-Host ("Feiyu voice:     {0}" -f (Join-Path $RunDir "feiyu-voice-service.log"))
    Write-Host ("Module logs:     {0}" -f $RunDir)
    Write-Host ("Log store:       {0}" -f $LogStoreDir)
    Write-Host ("NapCat:          {0}" -f (Join-Path $NapCatDir "logs"))
    Write-Host ("Desktop pet:     {0}" -f (Join-Path $Root "runtime_data\desktop_pet\dsh_pet_child.log"))
}

function Show-Logs {
    Show-Status
    if (Test-Path $RunDir) { Start-Process explorer.exe $RunDir | Out-Null }
    if (Test-Path $LogStoreDir) { Start-Process explorer.exe $LogStoreDir | Out-Null }
    if (Test-Path (Join-Path $NapCatDir "logs")) { Start-Process explorer.exe (Join-Path $NapCatDir "logs") | Out-Null }
}

switch ($Component.ToLower()) {
    "all" {
        Start-Ollama
        Start-Feiyu
        Start-Launcher
        Start-Qq
        Start-Sleep -Seconds 3
        Show-Status
    }
    "ollama" { Start-Ollama }
    "feiyu" { Start-Feiyu }
    "core" { Start-Core }
    "launcher" { Start-Launcher }
    "qq" { Start-Qq }
    "bot" { Start-Worker "bot" "modules.bot_core.main" }
    "pet" { Start-Worker "desktop_pet" "modules.desktop_pet.pet_module" }
    "voice" { Start-Worker "voice" "modules.voice_store.main" }
    "log" { Start-Worker "log" "modules.log_store.main" }
    "file" { Start-Worker "file" "modules.file_store.main" }
    "data" { Start-Worker "data" "modules.data_store.main" }
    "emoji" { Start-Worker "emoji" "modules.emoji_store.main" }
    "qq_sdk" { Start-Worker "qq_sdk" "modules.qq_sdk.main" }
    "status" { Show-Status }
    "logs" { Show-Logs }
    default {
        Write-Host ("Unknown component: " + $Component)
        Write-Host "Use: all, ollama, feiyu, core, launcher, qq, bot, pet, voice, log, file, data, emoji, qq_sdk, status, logs"
        exit 1
    }
}
