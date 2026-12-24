# Build the pinned TwoLAME plugin on the Windows CI runner.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$OutputDirectory,
    [switch]$PrepareSdk
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Invoke-Native {
    <# Fail the build if a command returns a nonzero exit status. #>
    param([string]$Program, [string[]]$Arguments)

    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program failed with exit code $LASTEXITCODE" }
}

function Get-VerifiedSource {
    <# Download one pinned input with a bounded wait and reject a different digest. #>
    param([string]$Url, [string]$Path, [string]$Sha256)

    Write-Host "Downloading $(Split-Path -Leaf $Path)..."
    Invoke-Native 'curl.exe' @('--fail', '--location', '--silent', '--show-error',
        '--connect-timeout', '30', '--max-time', '300', '--retry', '2', '--retry-max-time', '360',
        '--output', $Path, $Url)
    if ((Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash -ne $Sha256) {
        throw "SHA-256 mismatch for $Url"
    }
}

$root = Join-Path $env:RUNNER_TEMP 'windows-twolame-build'
$sdk = Join-Path $root 'gst-sdk'
$build = Join-Path $root 'build'
$source = Join-Path $PSScriptRoot '..\..\packaging\gstreamer\windows-twolame'
New-Item -ItemType Directory -Path $root, $OutputDirectory -Force | Out-Null

if ($PrepareSdk) {
    $installer = Join-Path $root 'gstreamer-1.0-msvc-x86_64-1.28.9.exe'
    Get-VerifiedSource 'https://gstreamer.freedesktop.org/data/pkg/windows/1.28.9/msvc/gstreamer-1.0-msvc-x86_64-1.28.9.exe' $installer 'CE4008705E8C6FE92803535B82FB3D6551E183F438E6EF26682AC4D0ACA61076'
    Write-Host 'Installing the GStreamer MSVC SDK and development headers...'
    $setup = Start-Process -FilePath $installer -Wait -PassThru -ArgumentList @(
        '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/NOICONS', '/TYPE=devel',
        '/portable=1', "/DIR=`"$sdk`"", "/LOG=`"$root\gstreamer-sdk-install.log`""
    )
    if ($setup.ExitCode -ne 0) { throw "GStreamer SDK installer failed with exit code $($setup.ExitCode)" }
    return
}

$twoSource = Join-Path $root 'twolame-0.4.0.tar.gz'
Get-VerifiedSource 'https://github.com/njh/twolame/releases/download/0.4.0/twolame-0.4.0.tar.gz' $twoSource 'CC35424F6019A88C6F52570B63E1BAF50F62963A3EAC52A03A800BB070D7C87D'
Invoke-Native 'tar.exe' @('-xf', $twoSource, '-C', $root)
$twoRoot = Join-Path $root 'twolame-0.4.0'

# These are the only inputs used from gst-plugins-good at the 1.28.9 tag.
$goodRoot = Join-Path $root 'gst-plugins-good-1.28.9'
$goodUrl = 'https://raw.githubusercontent.com/GStreamer/gstreamer/3ced45da096032bdac8e0922faa492a079c3180e/subprojects/gst-plugins-good'
$goodFiles = [ordered]@{
    'ext/twolame/gsttwolamemp2enc.c' = '1AC0F004DEA4D24B4CEB27A011474118DC0CDFC0408AB6E9C96A703AE268F446'
    'ext/twolame/gsttwolamemp2enc.h' = 'C4BEE3A4C0ACF3C5435AAEE26B16C60BD127A7AF4C79881E4510325AD873A94B'
    'COPYING' = '6095E9FFA777DD22839F7801AA845B31C9ED07F3D6BF8A26DC5D2DEC8CCC0EF3'
}
New-Item -ItemType Directory -Path (Join-Path $goodRoot 'ext\twolame') -Force | Out-Null
foreach ($name in $goodFiles.Keys) {
    Get-VerifiedSource "$goodUrl/$name" (Join-Path $goodRoot $name) $goodFiles[$name]
}

Write-Host 'Building TwoLAME and gsttwolame with MSVC...'
Invoke-Native 'cmake' @(
    '-S', $source, '-B', $build, '-G', 'Visual Studio 17 2022', '-A', 'x64',
    "-DTWOLAME_ROOT=$twoRoot", "-DGST_GOOD_ROOT=$goodRoot", "-DGST_SDK_ROOT=$sdk"
)
Invoke-Native 'cmake' @('--build', $build, '--config', 'Release', '--parallel')

$release = Join-Path $build 'Release'
$plugin = Join-Path $release 'gsttwolame.dll'
$gstBin = Join-Path $sdk 'bin'
$env:Path = "$release;$gstBin;$env:Path"
$env:GST_PLUGIN_PATH_1_0 = $release
$env:GST_PLUGIN_SYSTEM_PATH_1_0 = Join-Path $sdk 'lib\gstreamer-1.0'
$env:GST_REGISTRY = Join-Path $root 'registry.bin'
Write-Host 'Checking the plugin and the MP2 frame header...'
Invoke-Native (Join-Path $gstBin 'gst-inspect-1.0.exe') @($plugin)

$mp2Name = 'dual-mono.mp2'
$mp2 = Join-Path $root $mp2Name
# Pass only the filename to the GStreamer parser, which interprets backslashes.
$encode = Start-Process -FilePath (Join-Path $gstBin 'gst-launch-1.0.exe') -ArgumentList @(
    'audiotestsrc', 'wave=silence', 'num-buffers=8', 'samplesperbuffer=1152',
    '!', 'audio/x-raw,format=F32LE,layout=interleaved,rate=48000,channels=2',
    '!', 'twolamemp2enc', 'mode=dual', 'bitrate=192', '!', 'filesink', "location=$mp2Name"
) -WorkingDirectory $root -NoNewWindow -Wait -PassThru
if ($encode.ExitCode -ne 0) { throw "Dual Mono encoding failed with exit code $($encode.ExitCode)" }
if (-not (Test-Path -LiteralPath $mp2 -PathType Leaf)) {
    throw "The Dual Mono pipeline exited successfully but did not write $mp2."
}
$frame = [IO.File]::ReadAllBytes($mp2)
if ($frame.Length -lt 4 -or $frame[0] -ne 0xff -or ($frame[1] -band 0xfe) -ne 0xfc -or
    ($frame[3] -band 0xc0) -ne 0x80) {
    throw 'The encoded MP2 frame did not declare MPEG-1 Layer II Dual Channel.'
}

$package = Join-Path $root 'package'
New-Item -ItemType Directory -Path $package -Force | Out-Null
Copy-Item -LiteralPath $plugin, (Join-Path $release 'twolame.dll') -Destination $package
Copy-Item -LiteralPath (Join-Path $twoRoot 'COPYING') -Destination (Join-Path $package 'COPYING-TwoLAME')
Copy-Item -LiteralPath (Join-Path $goodRoot 'COPYING') -Destination (Join-Path $package 'COPYING-GStreamer')
$zipName = 'gst-twolame-1.28.9-win-x64.zip'
$zip = Join-Path $OutputDirectory $zipName
Compress-Archive -Path (Join-Path $package '*') -DestinationPath $zip
$hash = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash
Set-Content -LiteralPath "$zip.sha256" -Value $hash -Encoding ascii
Write-Host "SHA-256 $zipName $hash"
