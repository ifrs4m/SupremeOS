# Run the official Telegram local Bot API server (MTProto path - no Cloudflare).
# Reads DEFAULT_API_ID / DEFAULT_API_HASH from the project's .env.
# Run this BEFORE starting supreme.py when LOCAL_BOTAPI=1.
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$envFile = Join-Path $root ".env"
if (-not (Test-Path $envFile)) { throw ".env not found at $envFile" }
$apiId = ""
$apiHash = ""
foreach ($line in Get-Content $envFile) {
    $t = $line.Trim()
    if ($t -match "^DEFAULT_API_ID\s*=\s*(.+)$") { $apiId = $matches[1].Trim() }
    elseif ($t -match "^DEFAULT_API_HASH\s*=\s*(.+)$") { $apiHash = $matches[1].Trim() }
}
if (-not $apiId -or -not $apiHash) { throw "DEFAULT_API_ID / DEFAULT_API_HASH must be set in .env" }
$port = 8081
$exe = Join-Path $PSScriptRoot "telegram-bot-api.exe"
if (-not (Test-Path $exe)) { throw "telegram-bot-api.exe missing in $PSScriptRoot" }
$dataDir = Join-Path $PSScriptRoot "data"
New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
Write-Host "Starting Bot API server on port $port (MTProto)..."
& $exe --api-id=$apiId --api-hash=$apiHash --local --http-port=$port --dir=$dataDir