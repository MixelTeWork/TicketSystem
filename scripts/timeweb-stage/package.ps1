# Build a stage bundle from committed sources. Run on Windows with Git and Node.js.
[CmdletBinding()]
param(
    [string]$Shop,
    [string]$OutputDirectory,
    [string]$AdminBuild,
    [string]$BafserWheel
)

$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 can bind parameter defaults before setting PSScriptRoot.
if (-not $Shop) { $Shop = Join-Path $PSScriptRoot '..\..\..\indiecon' }
if (-not $OutputDirectory) { $OutputDirectory = Join-Path $PSScriptRoot '..\..\..\_tmp\timeweb-stage' }
$repository = (Resolve-Path -LiteralPath "$PSScriptRoot\..\..").Path
$Shop = (Resolve-Path -LiteralPath $Shop).Path
$target = [IO.Directory]::CreateDirectory($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)).FullName
$output = Join-Path $target 'ticketsystem-timeweb-stage.zip'

function Get-StageRevision([string]$Source) {
    $revision = git -C $Source rev-parse --verify HEAD
    if ($LASTEXITCODE -ne 0) { throw "Cannot read HEAD in $Source" }
    return $revision
}

function Export-StageSources([string]$Source, [string]$Tree, [string]$Destination, [string[]]$Paths) {
    $archive = Join-Path $work 'source.tar'
    & git -c core.autocrlf=false -C $Source archive --format=tar --output=$archive $Tree -- $Paths
    if ($LASTEXITCODE -ne 0) { throw "Cannot export $Tree" }
    [void][IO.Directory]::CreateDirectory($Destination)
    & tar.exe -xf $archive -C $Destination
    if ($LASTEXITCODE -ne 0) { throw "Cannot extract $Tree" }
}

$revision = Get-StageRevision $repository
$shopRevision = Get-StageRevision $Shop
$work = Join-Path $target ("stage-" + [guid]::NewGuid().ToString('N'))
$bundle = Join-Path $work 'package'
$release = Join-Path $bundle 'release'
[void](New-Item -ItemType Directory -Path $work)
try {
    Export-StageSources $repository "${revision}:scripts/timeweb-stage" $bundle @(
        'README.md', 'stage.env.example', 'stage.py', 'stage.sh', 'stage.wsgi.in', 'build-checkout.ps1'
    )
    Export-StageSources $repository "${revision}:scripts" $bundle @('timeweb-admin.htaccess')
    Export-StageSources $repository "${revision}:backend" $release @(
        'alembic', 'alembic.ini', 'application.py', 'bafser_config.py', 'blueprints', 'data', 'help',
        'integrations', 'main.py', 'requirements.txt', 'resources', 'scripts', 'services', 'utils'
    )
    Export-StageSources $Shop $shopRevision "$bundle\shop-src" @(
        'package.json', 'package-lock.json', 'src', 'static', 'svelte.config.js', 'tsconfig.json', 'vite.config.ts'
    )
    if (-not $AdminBuild) {
        $frontend = Join-Path $work 'frontend'
        Export-StageSources $repository "${revision}:frontend" $frontend @(
            'index.html', 'package.json', 'package-lock.json', 'public', 'src', 'tsconfig.json', 'vite.config.ts'
        )
        # The editor and the renderer share the same fallback font.
        [void](New-Item -ItemType Directory -Path "$work\backend")
        Copy-Item -LiteralPath "$release\resources" -Destination "$work\backend\resources" -Recurse
        $previous = $env:BUILD_COMMIT
        Push-Location -LiteralPath $frontend
        try {
            $env:BUILD_COMMIT = $revision
            & npm.cmd ci --no-audit --no-fund
            if ($LASTEXITCODE -ne 0) { throw 'npm ci failed' }
            & npm.cmd run build
            if ($LASTEXITCODE -ne 0) { throw 'Admin build failed' }
        }
        finally {
            $env:BUILD_COMMIT = $previous
            Pop-Location
        }
        $AdminBuild = Join-Path $frontend 'build'
    }
    if (-not (Test-Path -LiteralPath "$AdminBuild\index.html" -PathType Leaf)) { throw 'Missing admin index.html' }
    Copy-Item -LiteralPath $AdminBuild -Destination "$release\build" -Recurse
    if ($BafserWheel) {
        $pin = Select-String -LiteralPath "$release\requirements.txt" -Pattern '^bafser==([0-9.]+)$'
        if (-not $pin -or (Split-Path -Leaf $BafserWheel) -ne "bafser-$($pin.Matches[0].Groups[1].Value)-py3-none-any.whl") {
            throw 'The bafser wheel must match requirements.txt'
        }
        [void](New-Item -ItemType Directory -Path "$bundle\wheels")
        Copy-Item -LiteralPath $BafserWheel -Destination "$bundle\wheels"
    }
    @("TicketSystem $revision", "indiecon $shopRevision") | Set-Content -Encoding ascii -LiteralPath "$bundle\REVISIONS.txt"
    $files = Get-ChildItem -LiteralPath $bundle -Force -Recurse
    if ($files | Where-Object { $_.Name -match '^(\.env($|\.)|\.timeweb-stage\.env|stage\.env$|node_modules$|\.git$)|\.(pem|key|log)$' -or $_.LinkType }) {
        throw 'Unexpected private file or link in the bundle'
    }
    $zip = Join-Path $work 'stage.zip'
    $entries = (Get-ChildItem -LiteralPath $bundle).Name
    & tar.exe -a -cf $zip -C $bundle $entries
    if ($LASTEXITCODE -ne 0) { throw 'Cannot create stage ZIP' }
    Copy-Item -LiteralPath $zip -Destination $output
    Write-Output $output
}
finally {
    if ((Resolve-Path -LiteralPath $work).Path -eq $work -and (Split-Path -Parent $work) -eq $target) {
        Remove-Item -LiteralPath $work -Recurse -Force
    }
}
