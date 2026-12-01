param([Parameter(Mandatory)][string]$Binary)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

$binaryPath = (Resolve-Path -LiteralPath $Binary).Path
$tempRoot = (Resolve-Path -LiteralPath ([IO.Path]::GetTempPath())).Path
$work = Join-Path $tempRoot "pan-cli-烟测 $([guid]::NewGuid().ToString('N'))"
$envNames = @(
    'HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'XDG_CONFIG_HOME', 'XDG_DATA_HOME',
    'PAN_CLI_CACHE_DIR', 'PAN_CLI_CONFIG', 'PAN_CLI_PANSOU_BINARY', 'QUARK_COOKIE',
    'PANSOU_API_KEY', 'BDPAN_CONFIG_PATH', 'BDPAN_CONFIG_DIR', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY'
)
$previous = @{}
foreach ($name in $envNames) {
    $previous[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
    [Environment]::SetEnvironmentVariable($name, $null, 'Process')
}
New-Item -Path $work -ItemType Directory | Out-Null

try {
    $env:HOME = $work
    $env:USERPROFILE = $work
    $env:APPDATA = Join-Path $work 'appdata'
    $env:LOCALAPPDATA = Join-Path $work 'localappdata'
    $env:XDG_CONFIG_HOME = Join-Path $work 'xdg-config'
    $env:XDG_DATA_HOME = Join-Path $work 'xdg-data'
    $env:PAN_CLI_CACHE_DIR = Join-Path $work 'cache'
    $env:BDPAN_CONFIG_PATH = Join-Path $work 'bdpan.json'
    $configRoot = Join-Path $(if ($IsWindows) { $env:APPDATA } else { $env:XDG_CONFIG_HOME }) 'pan-cli'
    $caller = Join-Path $work 'cwd'
    New-Item -Path $configRoot, $caller -ItemType Directory -Force | Out-Null
    @'
pansou:
  base_url: ''
slots:
  sidhub: {enabled: false}
  wpzyz: {enabled: false}
  cinemafan: {enabled: false}
  pansou_fallback: {enabled: false}
'@ | Set-Content -LiteralPath (Join-Path $configRoot 'config.yaml') -Encoding UTF8
    'not: [valid' | Set-Content -LiteralPath (Join-Path $caller 'config.yaml') -Encoding UTF8
    $movedBinary = Join-Path $work $(if ($IsWindows) { 'pan-cli.exe' } else { 'pan-cli' })
    Copy-Item -LiteralPath $binaryPath -Destination $movedBinary
    if (-not $IsWindows) { chmod +x $movedBinary }

    Push-Location -LiteralPath $caller
    try {
        $version = & $movedBinary --version
        if ($version -notmatch '^pan-cli \d+\.\d+\.\d+') { throw "Unexpected --version output: $version" }
        $doctor = & $movedBinary doctor --json | ConvertFrom-Json
        if (-not $doctor.ok -or $doctor.command -ne 'doctor' -or -not $doctor.data.pansou.ok) {
            throw "Bundled PanSou health check failed: $($doctor | ConvertTo-Json -Depth 6 -Compress)"
        }
        if ($doctor.data.drives.quark.ok -or $doctor.data.drives.quark.detail -notmatch 'QUARK_COOKIE') {
            throw 'The isolated smoke environment unexpectedly found a Quark credential.'
        }
        if ($doctor.data.drives.baidu.ok -or $doctor.data.drives.baidu.detail -notmatch '未登录|过期') {
            throw "Official bdpan auth check failed: $($doctor.data.drives.baidu.detail)"
        }
        $bdpan = @(Get-ChildItem -LiteralPath (Join-Path $env:PAN_CLI_CACHE_DIR 'bdpan') -Recurse -File |
            Where-Object { $_.Name -in @('bdpan', 'bdpan.exe') })
        if ($bdpan.Count -ne 1) { throw 'Expected a single verified bdpan in the isolated cache.' }
        $bdpanTime = $bdpan[0].LastWriteTimeUtc
        $env:HTTPS_PROXY = 'http://127.0.0.1:1'
        $env:ALL_PROXY = $env:HTTPS_PROXY
        $env:NO_PROXY = ''
        $cachedDoctor = & $movedBinary doctor --json | ConvertFrom-Json
        if (-not $cachedDoctor.ok -or -not $cachedDoctor.data.pansou.ok -or
            $cachedDoctor.data.drives.baidu.detail -ne $doctor.data.drives.baidu.detail -or
            (Get-Item -LiteralPath $bdpan[0].FullName).LastWriteTimeUtc -ne $bdpanTime) {
            throw 'Cached PanSou or bdpan failed without download access.'
        }
        $sources = & $movedBinary sources list --json | ConvertFrom-Json
        if (-not $sources.ok -or @($sources.data.enabled_primary_plugins).Count -lt 3) {
            throw "Bundled sources registry check failed: $($sources | ConvertTo-Json -Depth 6 -Compress)"
        }
        Write-Output "Single-file smoke passed ($version)."
    } finally {
        Pop-Location
    }
} finally {
    foreach ($name in $envNames) {
        [Environment]::SetEnvironmentVariable($name, $previous[$name], 'Process')
    }
    $resolvedWork = (Resolve-Path -LiteralPath $work).Path
    if ([IO.Path]::GetDirectoryName($resolvedWork) -eq $tempRoot -and
        [IO.Path]::GetFileName($resolvedWork).StartsWith('pan-cli-烟测 ')) {
        Remove-Item -LiteralPath $resolvedWork -Recurse -Force
    }
}
