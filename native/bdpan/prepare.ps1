param([switch]$Install)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true

if (-not $IsWindows -or [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64') {
    throw '此脚本使用官方 Windows x64 安装器。其他平台请将官方二进制放入 build/bdpan。'
}

$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$outputDir = Join-Path $repoRoot 'build/bdpan'
New-Item -ItemType Directory -Path $outputDir -Force | Out-Null

# Source: baidu-netdisk/bdpan-storage, commit 68cf5c7ba3246036ca350af96d4123de459c22b3.
$installerName = 'bdpan-installer-windows-amd64.exe'
$installer = Join-Path $outputDir $installerName
$source = "https://issuecdn.baidupcs.com/issue/netdisk/ai-bdpan/installer/3.8.4/$installerName"
$sha256 = '194F5174BBB3D9260CC5B7D465C4F98D6B9279E028DB136DC1E57CC3BC1F49A0'

if (-not (Test-Path -LiteralPath $installer -PathType Leaf)) {
    $download = Join-Path $outputDir "$installerName.download"
    Invoke-WebRequest -Uri $source -OutFile $download -TimeoutSec 60
    if ((Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash -ne $sha256) {
        throw '官方 bdpan 安装器 SHA256 校验失败。'
    }
    Move-Item -LiteralPath $download -Destination $installer -Force
}
if ((Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash -ne $sha256) {
    throw '缓存的 bdpan 安装器 SHA256 校验失败。'
}

if (-not $Install) {
    Get-Item -LiteralPath $installer
    return
}

$binary = Join-Path $outputDir 'bdpan.exe'
if (-not (Test-Path -LiteralPath $binary -PathType Leaf)) {
    & $installer -dir $outputDir -keep -yes
}
if (-not (Test-Path -LiteralPath $binary -PathType Leaf)) {
    throw "安装器退出后未在指定位置找到 bdpan.exe：$outputDir"
}
& $binary version --no-check-update
