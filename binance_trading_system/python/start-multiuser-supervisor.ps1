# Local loopback supervisor for MULTIUSER_ENABLED desk-api.
# Does not start SCANNER_EXEC. Workers bind 127.0.0.1 only.
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here

if (Test-Path ".venv\Scripts\Activate.ps1") {
  & .\.venv\Scripts\Activate.ps1
}

if (-not $env:MULTIUSER_DATA_DIR) {
  $env:MULTIUSER_DATA_DIR = Join-Path $here "var\multiuser"
}
if (-not $env:SUPERVISOR_HOST) { $env:SUPERVISOR_HOST = "127.0.0.1" }
if (-not $env:SUPERVISOR_PORT) { $env:SUPERVISOR_PORT = "8770" }
$env:SCANNER_EXEC = "0"

Write-Host "Multi-user supervisor on http://$($env:SUPERVISOR_HOST):$($env:SUPERVISOR_PORT)"
Write-Host "data=$($env:MULTIUSER_DATA_DIR)  SCANNER_EXEC=0"
python multiuser_api.py
