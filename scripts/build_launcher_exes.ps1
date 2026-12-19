$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Source = Join-Path $PSScriptRoot "launcher_exe\Program.cs"
$BinDir = Join-Path $Root "bin"
$Csc = Join-Path $env:WINDIR "Microsoft.NET\Framework64\v4.0.30319\csc.exe"

if (-not (Test-Path $Csc)) {
    throw "csc.exe not found: $Csc"
}
New-Item -ItemType Directory -Path $BinDir -Force | Out-Null
$TempExe = Join-Path $BinDir "_launcher_wrapper.exe"
& $Csc /nologo /target:exe /platform:x64 /optimize+ /r:System.dll /out:$TempExe $Source
if ($LASTEXITCODE -ne 0) {
    throw "csc failed with exit code $LASTEXITCODE"
}

$Names = @(
    "dafeiyu-all",
    "dafeiyu-ollama",
    "dafeiyu-feiyu",
    "dafeiyu-core",
    "dafeiyu-launcher",
    "dafeiyu-voice",
    "dafeiyu-bot",
    "dafeiyu-qq",
    "dafeiyu-qq-sdk",
    "dafeiyu-pet",
    "dafeiyu-log",
    "dafeiyu-file",
    "dafeiyu-data",
    "dafeiyu-emoji",
    "dafeiyu-status",
    "dafeiyu-logs"
)
foreach ($name in $Names) {
    Copy-Item $TempExe (Join-Path $BinDir ($name + ".exe")) -Force
}
Remove-Item $TempExe -Force
Write-Host ("Built " + $Names.Count + " launcher executables in " + $BinDir)
