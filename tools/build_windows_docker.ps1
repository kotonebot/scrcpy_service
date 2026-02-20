param(
    [ValidateSet("32", "64", "both")]
    [string]$Target = "64",
    [string]$Image = "scrcpy-windows-local",
    [switch]$RebuildImage
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$DistDir = Join-Path $RepoRoot "dist"

if (-not (Test-Path $DistDir)) {
    New-Item -ItemType Directory -Path $DistDir | Out-Null
}

$needBuild = $RebuildImage
if (-not $needBuild) {
    try {
        & docker image inspect $Image 1> $null 2> $null
        $needBuild = $LASTEXITCODE -ne 0
    } catch {
        $needBuild = $true
    }
}

if ($needBuild) {
    Write-Host "Building Docker image: $Image"
    docker build -t $Image $RepoRoot
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}

Write-Host "Building Windows target: $Target"
docker run --rm -v "${RepoRoot}:/src" -v "${DistDir}:/dist" $Image $Target
exit $LASTEXITCODE
