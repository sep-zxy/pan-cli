param(
    [ValidateSet('windows', 'linux', 'darwin')][string]$TargetOs,
    [ValidateSet('amd64', 'arm64')][string]$TargetArch
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

function Invoke-ReleaseTool([string]$Tool, [string[]]$Arguments) {
    if (Get-Command -Name rtk -CommandType Application -ErrorAction SilentlyContinue) {
        & rtk proxy $Tool @Arguments
    } else {
        & $Tool @Arguments
    }
}

if (-not $TargetOs) {
    $TargetOs = if ($IsWindows) { 'windows' } elseif ($IsMacOS) { 'darwin' } else { 'linux' }
}
if (-not $TargetArch) {
    $TargetArch = switch ([System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture) {
        'X64' { 'amd64' }
        'Arm64' { 'arm64' }
        default { throw 'Only amd64 and arm64 are supported.' }
    }
}

$pythonVersion = '3.12.16'
$pythonRelease = '20261124'
$targets = @{
    'windows-amd64' = @('x86_64-pc-windows-msvc', 'x86_64-pc-windows-msvc', '96694b50dcfde13d56e40346ddaa552a9cd650290e9b933cecf83c1d82226960')
    'linux-amd64' = @('x86_64-unknown-linux-gnu', 'x86_64-manylinux_2_17', '7e1adaea26c959d13aa1120be1ae62a1ea1bb52adcb382679fffe9217e22adff')
    'linux-arm64' = @('aarch64-unknown-linux-gnu', 'aarch64-manylinux_2_17', '518e24b37e356775d82d5609cd9d48e27e211381a39ae416381ba696bf76c25c')
    'darwin-amd64' = @('x86_64-apple-darwin', 'x86_64-apple-darwin', '6d7ef4efa1adf65f312e6e865040ce03ef8a4bd7e1b45415193295c9ffc0dbdd')
    'darwin-arm64' = @('aarch64-apple-darwin', 'aarch64-apple-darwin', '9d6d9d0d85feda3f9cb4eb3e048f0fed21ed280feda087927eaa4fbc7124826f')
}
$target = "$TargetOs-$TargetArch"
if (-not $targets.ContainsKey($target)) { throw "Unsupported release target: $target" }
$pythonTriple, $wheelPlatform, $pythonHash = $targets[$target]
$asset = "cpython-$pythonVersion+$pythonRelease-$pythonTriple-install_only_stripped.tar.gz"
$pythonAssetUrl = "https://github.com/astral-sh/python-build-standalone/releases/download/$pythonRelease/" + [uri]::EscapeDataString($asset)

$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$build = Join-Path $repo 'build/release'
$cache = Join-Path $repo 'build/release-cache'
$dist = Join-Path $repo 'dist'
New-Item -ItemType Directory -Path $build, $cache, $dist -Force | Out-Null
$work = Join-Path $build "$target-$([guid]::NewGuid().ToString('N'))"
New-Item -ItemType Directory -Path $work | Out-Null
$archive = Join-Path $cache $asset
if (-not (Test-Path -LiteralPath $archive -PathType Leaf)) {
    $incoming = Join-Path $work $asset
    Invoke-WebRequest -Uri $pythonAssetUrl -OutFile $incoming -TimeoutSec 180
    if ((Get-FileHash -LiteralPath $incoming -Algorithm SHA256).Hash -ne $pythonHash) {
        throw 'Downloaded CPython archive did not match its pinned SHA-256.'
    }
    Move-Item -LiteralPath $incoming -Destination $archive -Force
}
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $pythonHash) {
    throw "Cached CPython archive did not match its pinned SHA-256: $archive"
}

$payloadRoot = Join-Path $work 'payload'
$wheelDir = Join-Path $work 'wheel'
New-Item -ItemType Directory -Path $payloadRoot, $wheelDir | Out-Null
$launcher = Join-Path $work 'launcher.go'
$payloadArchive = Join-Path $work 'payload.tar.gz'
$pythonRoot = Join-Path $payloadRoot 'python'
$libraryPath = if ($TargetOs -eq 'windows') { 'Lib/site-packages' } else { 'lib/python3.12/site-packages' }
$sitePackages = Join-Path $pythonRoot $libraryPath
$pansouRelative = if ($TargetOs -eq 'windows') { 'pan-cli-pansou.exe' } else { 'bin/pan-cli-pansou' }
$pansouPath = Join-Path $pythonRoot $pansouRelative
$requirements = Join-Path $work 'requirements.txt'
$assetName = if ($TargetOs -eq 'windows') { "pan-cli-$target.exe" } else { "pan-cli-$target" }
$executable = Join-Path $dist $assetName
$oldGoOs, $oldGoArch, $oldGoAmd64, $oldCgo = $env:GOOS, $env:GOARCH, $env:GOAMD64, $env:CGO_ENABLED

Push-Location -LiteralPath $repo
try {
    Invoke-ReleaseTool tar @('-xf', $archive, '-C', $payloadRoot)
    Invoke-ReleaseTool uv @('export', '--locked', '--no-dev', '--no-emit-project', '--output-file', $requirements, '--quiet')
    Invoke-ReleaseTool uv @('pip', 'install', '--python-version', $pythonVersion, '--python-platform', $wheelPlatform, '--only-binary', ':all:', '--require-hashes', '--link-mode', 'copy', '--target', $sitePackages, '-r', $requirements)
    Invoke-ReleaseTool uv @('build', '--wheel', '--out-dir', $wheelDir)
    $wheel = Get-ChildItem -LiteralPath $wheelDir -Filter 'pan_cli-*.whl' -File
    if (@($wheel).Count -ne 1) { throw 'Expected one pan-cli wheel.' }
    Invoke-ReleaseTool uv @('pip', 'install', '--no-deps', '--python-version', $pythonVersion, '--python-platform', $wheelPlatform, '--link-mode', 'copy', '--target', $sitePackages, $wheel.FullName)
    & (Join-Path $repo 'native/pansou/build.ps1') -TargetOs $TargetOs -TargetArch $TargetArch -OutputPath $pansouPath
    Copy-Item -LiteralPath (Join-Path $repo 'native/pansou/LICENSE') -Destination (Join-Path $payloadRoot 'LICENSE-PanSou.txt')
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'launcher.go') -Destination $launcher
    Invoke-ReleaseTool tar @('-czf', $payloadArchive, '-C', $payloadRoot, 'python', 'LICENSE-PanSou.txt')
    $env:GOOS, $env:GOARCH, $env:GOAMD64, $env:CGO_ENABLED = $TargetOs, $TargetArch, 'v1', '0'
    Invoke-ReleaseTool go @('build', '-trimpath', '-buildvcs=false', '-ldflags', '-s -w', '-o', $executable, $launcher)
    $fileHash = (Get-FileHash -LiteralPath $executable -Algorithm SHA256).Hash.ToLowerInvariant()
    "$fileHash  $assetName" | Set-Content -LiteralPath "$executable.sha256" -Encoding UTF8
    Get-Item -LiteralPath $executable
} finally {
    $env:GOOS, $env:GOARCH, $env:GOAMD64, $env:CGO_ENABLED = $oldGoOs, $oldGoArch, $oldGoAmd64, $oldCgo
    Pop-Location
}
