param(
    [Parameter(Mandatory)][string]$StageHost,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{32}$')][string]$SaleKey,
    [Parameter(Mandatory)][ValidateRange(1, 2147483647)][int]$EventId
)

$ErrorActionPreference = 'Stop'
if ($StageHost -cnotmatch '^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}$') {
    throw 'StageHost must be the test DNS name, without https:// or a path.'
}

$source = Join-Path $PSScriptRoot 'shop-src'
$zip = Join-Path $PSScriptRoot 'checkout.zip'
$variables = @{
    BASE_PATH = ''
    PUBLIC_BASE_URL = "https://$StageHost"
    PUBLIC_SALES_KEY = $SaleKey
    PUBLIC_SALES_EVENT_ID = "$EventId"
}
$previous = @{}
Push-Location -LiteralPath $source
try {
    foreach ($key in $variables.Keys) {
        $previous[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
        [Environment]::SetEnvironmentVariable($key, $variables[$key], 'Process')
    }

    & npm.cmd ci --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) { throw 'npm ci failed.' }
    & npm.cmd run build -- --mode stage
    if ($LASTEXITCODE -ne 0) { throw 'Checkout build failed.' }
    & tar.exe -a -cf $zip -C build .
    if ($LASTEXITCODE -ne 0) { throw 'Unable to create checkout.zip.' }
    Write-Output $zip
}
finally {
    foreach ($key in $previous.Keys) {
        [Environment]::SetEnvironmentVariable($key, $previous[$key], 'Process')
    }
    Pop-Location
}
