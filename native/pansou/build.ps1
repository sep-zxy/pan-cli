param(
    [ValidateSet('windows', 'linux', 'darwin')][string]$TargetOs,
    [ValidateSet('amd64', 'arm64')][string]$TargetArch,
    [string]$OutputPath
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
if (-not $TargetOs) {
    $TargetOs = if ($IsWindows) { 'windows' } elseif ($IsMacOS) { 'darwin' } else { 'linux' }
}
if (-not $TargetArch) {
    $TargetArch = switch ([System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture) {
        'X64' { 'amd64' }
        'Arm64' { 'arm64' }
        default { throw 'PanSou supports amd64 and arm64 targets.' }
    }
}

$revision = '221665fb2c9279f22af4684ea2d8c0c331eac1cc'
$sha256 = '5A4B96414A592105F3E9358279E4B87837853781409ED386BD4998D7F768D1AE'
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$outputDir = Join-Path $repoRoot 'build/pansou'
$staging = Join-Path $outputDir $revision
New-Item -ItemType Directory -Path $staging -Force | Out-Null
$archive = Join-Path $staging 'upstream.zip'
if (-not (Test-Path -LiteralPath $archive)) {
    $download = "$archive.download"
    Invoke-WebRequest -Uri "https://codeload.github.com/fish2018/pansou/zip/$revision" `
        -OutFile $download -TimeoutSec 120
    if ((Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash -ne $sha256) {
        throw 'PanSou upstream archive checksum mismatch.'
    }
    Move-Item -LiteralPath $download -Destination $archive -Force
}
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $sha256) {
    throw 'Cached PanSou archive checksum mismatch.'
}

Expand-Archive -LiteralPath $archive -DestinationPath $staging -Force
$source = Join-Path $staging "pansou-$revision"
$upstreamMain = Join-Path $source 'main.go'
$imports = (Select-String -LiteralPath $upstreamMain -Encoding UTF8 -Pattern '^\s*_ "pansou/plugin/[^"\s]+"\s*$').Line
if (-not $imports) { throw 'No plugin imports found in PanSou upstream.' }
$compose = Join-Path $source 'docker-compose.yml'
$channelEntry = Select-String -LiteralPath $compose -Encoding UTF8 -Pattern '^\s*- CHANNELS=([a-zA-Z0-9_,]+)\s*$'
if (-not $channelEntry) { throw 'No default Telegram channels found in PanSou upstream.' }
$channels = $channelEntry.Matches[0].Groups[1].Value
$registry = Join-Path $source 'pan_cli_plugins.go'
$registryLines = @('package main', '', 'import (') + $imports + @(')', '', "const defaultChannels = `"$channels`"")
$registryLines | Set-Content -LiteralPath $registry -Encoding UTF8
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'main.go') -Destination (Join-Path $source 'pan_cli_main.go')

$binaryName = if ($TargetOs -eq 'windows') { 'pan-cli-pansou.exe' } else { 'pan-cli-pansou' }
$candidate = Join-Path $staging "$TargetOs-$TargetArch-$binaryName"
$destination = if ($OutputPath) { [IO.Path]::GetFullPath($OutputPath) } else { Join-Path $outputDir $binaryName }
$oldCgo = $env:CGO_ENABLED
$oldToolchain = $env:GOTOOLCHAIN
$oldOs = $env:GOOS
$oldArch = $env:GOARCH
$oldAmd64 = $env:GOAMD64
Push-Location -LiteralPath $source
try {
    $env:CGO_ENABLED = '0'
    $env:GOTOOLCHAIN = 'local'
    $env:GOOS = $TargetOs
    $env:GOARCH = $TargetArch
    $env:GOAMD64 = 'v1'
    $go = Get-Command -Name go -CommandType Application | Select-Object -First 1
    # PanSou pins Sonic 1.14, which cannot compile with Go 1.26.
    & $go.Source get 'github.com/bytedance/sonic@v1.15.5'
    & $go.Source build -trimpath -buildvcs=false -ldflags '-s -w' -o $candidate 'pan_cli_main.go' 'pan_cli_plugins.go'
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'LICENSE') -Destination $outputDir
    Move-Item -LiteralPath $candidate -Destination $destination -Force
    Get-Item -LiteralPath $destination
} finally {
    $env:CGO_ENABLED = $oldCgo
    $env:GOTOOLCHAIN = $oldToolchain
    $env:GOOS = $oldOs
    $env:GOARCH = $oldArch
    $env:GOAMD64 = $oldAmd64
    Pop-Location
}
