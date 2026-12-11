<#
    Make, list or revoke a read-only key, so a program on this PC (Claude, through
    tools\mcp\homesh_mcp.py) can read what one ordinary account may read.

      .\tools\reader-key.ps1 -Account <handle>            # make one
      .\tools\reader-key.ps1 -Account <handle> -Name "Claude on the PC"
      .\tools\reader-key.ps1 -List
      .\tools\reader-key.ps1 -Revoke <id>

    The account must be an ordinary one: make it in People and give it only the
    folder to be read. A key is refused for an administrator or the owner, and
    stops working if its account is made one later.

    The new key goes to .local\reader-key, which is not tracked, and is never
    printed: a key on the screen ends up in a scrollback, a screenshot or a
    chat. The MCP server reads it from that file. Making a new key does not
    stop the old one working -- revoke that with -Revoke, using its id from -List.

    Needs the server running; it changes nothing else.
#>
[CmdletBinding(DefaultParameterSetName = 'Create')]
param(
    [Parameter(ParameterSetName = 'Create', Mandatory = $true)]
    [string]$Account,
    [Parameter(ParameterSetName = 'Create')]
    [string]$Name = 'Claude on the PC',
    [Parameter(ParameterSetName = 'List', Mandatory = $true)]
    [switch]$List,
    [Parameter(ParameterSetName = 'Revoke', Mandatory = $true)]
    [string]$Revoke
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

# Compose writes progress to stderr, which PowerShell 5.1 can turn into errors;
# the exit code is what matters.
$ErrorActionPreference = 'Continue'

if ($List) {
    docker compose exec -T api python -m app.apikeys list
    exit $LASTEXITCODE
}

if ($Revoke) {
    docker compose exec -T api python -m app.apikeys revoke $Revoke
    exit $LASTEXITCODE
}

# Only the key arrives on stdout; what a person reads goes to stderr.
$out = @(docker compose exec -T api python -m app.apikeys create --account $Account --name $Name)
$code = $LASTEXITCODE
$key = ($out | Where-Object { $_ -match '^hk_' } | Select-Object -Last 1)
if ($code -ne 0 -or -not $key) {
    Write-Host "No key was made." -ForegroundColor Red
    if ($code -eq 0) { Write-Host "Is the server running? Try .\tools\start-homesh.ps1 -Status" }
    exit 1
}

$local = Join-Path $repo '.local'
if (-not (Test-Path $local)) { New-Item -ItemType Directory -Path $local | Out-Null }
$file = Join-Path $local 'reader-key'
$replacing = Test-Path $file
[System.IO.File]::WriteAllText($file, $key.Trim(), (New-Object System.Text.ASCIIEncoding))

# Readable by this Windows account only. Best effort: the file is already
# outside the repository and the key only reads.
try {
    icacls $file /inheritance:r /grant:r "${env:USERNAME}:(R,W)" | Out-Null
} catch {
    Write-Host "Could not narrow who may read $file; it is still untracked." -ForegroundColor Yellow
}

Write-Host "The key is in .local\reader-key." -ForegroundColor Green
if ($replacing) {
    Write-Host "It replaced the key that was there, which still works until revoked:" -ForegroundColor Yellow
    Write-Host "  .\tools\reader-key.ps1 -List, then -Revoke <id>"
}
Write-Host "Next: claude mcp add homesh -- python tools\mcp\homesh_mcp.py  (see docs\AI.md)"
