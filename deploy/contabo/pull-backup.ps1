# Make a fresh backup on the server and copy it to this PC. It contains secrets: keep the folder private.
#   powershell -File deploy\contabo\pull-backup.ps1
# Daily: Task Scheduler -> program "powershell", arguments "-File <repo>\deploy\contabo\pull-backup.ps1"
param(
    [string]$HostIp = $(if ($env:VPS_HOST) { $env:VPS_HOST } else { "169.58.207.186" }),
    [string]$Dest = "$env:USERPROFILE\BilshenzBackups"
)
$ErrorActionPreference = "Stop"
New-Item -ItemType Directory -Force $Dest | Out-Null
ssh "root@$HostIp" "bash /opt/bilshenz/deploy/contabo/backup.sh"
if ($LASTEXITCODE -ne 0) { throw "backup failed on server" }
$name = "bilshenz-state-$(Get-Date -Format yyyyMMdd-HHmmss).tgz"
scp "root@${HostIp}:/var/backups/bilshenz/latest.tgz" "$Dest\$name"
if ($LASTEXITCODE -ne 0) { throw "copy failed" }
Get-ChildItem $Dest -Filter "bilshenz-state-*.tgz" | Sort-Object LastWriteTime -Descending | Select-Object -Skip 30 | Remove-Item
Write-Host "Saved $Dest\$name"
