# Install the pinned Windows x64 media runtime from a local ZIP.
[CmdletBinding()]
param(
    [string]$Archive,
    [ValidatePattern('^[0-9a-fA-F]{64}$')][string]$TwoLameSha256
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$scriptDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $Archive) {
    $Archive = Join-Path $scriptDirectory 'windows-runtime-x64.zip'
}

function Invoke-Installer {
    <# Run one vendor installer and report a pending reboot separately. #>
    param([string]$Path, [string[]]$Arguments)

    $process = Start-Process -FilePath $Path -ArgumentList $Arguments -Wait -PassThru
    if ($process.ExitCode -in 1641, 3010) {
        throw "$(Split-Path -Leaf $Path) requires a reboot. Reboot and run this script again."
    }
    if ($process.ExitCode -ne 0) {
        throw "$(Split-Path -Leaf $Path) failed with exit code $($process.ExitCode). See $logRoot."
    }
}

function Expand-RuntimeFiles {
    <# Extract only the named files from an already verified component package. #>
    param([string]$ArchivePath, [string]$EntryPrefix, [string[]]$Names)

    $component = [IO.Compression.ZipFile]::OpenRead($ArchivePath)
    try {
        foreach ($name in $Names) {
            $entry = $component.GetEntry("$EntryPrefix$name")
            if ($null -eq $entry) {
                throw "$(Split-Path -Leaf $ArchivePath) is missing $EntryPrefix$name."
            }
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, (Join-Path $stage.FullName $name))
        }
    } finally {
        $component.Dispose()
    }
}

if ([System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64' -or -not [Environment]::Is64BitProcess) {
    throw 'Use 64-bit PowerShell on Windows x64.'
}
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script in an elevated PowerShell on the Windows test machine.'
}

$pythonInstaller = 'python-3.14.11-amd64.exe'
$gstInstaller = 'gstreamer-1.0-msvc-x86_64-1.28.9.exe'
$nvrtcPackage = 'cuda_nvrtc-windows-x86_64-12.6.20-archive'
$nvrtcArchive = "$nvrtcPackage.zip"
$ndiInstaller = 'ndi-runtime-6.exe'
$redistInstaller = 'vc_redist.x64.exe'
$twolameArchive = 'gst-twolame-1.28.9-win-x64.zip'
$required = [ordered]@{
    $pythonInstaller = '6151191BC5710E215E92EDD214056313415330105E563C8028B78054539DABAE'
    $gstInstaller = 'CE4008705E8C6FE92803535B82FB3D6551E183F438E6EF26682AC4D0ACA61076'
    $nvrtcArchive = '0838C4B8E0A4ED60AF8028B2E57CA18410922DF7550BF8EB175D61E384F165D3'
}
$publishers = [ordered]@{
    $redistInstaller = 'Microsoft Corporation'
    $ndiInstaller = 'NDI|Vizrt|NewTek'
}
$archiveFile = Get-Item -LiteralPath $Archive
$verifyScript = Get-Item -LiteralPath (Join-Path $scriptDirectory 'verify-windows-runtime.py')
$runtimeRoot = Join-Path $env:ProgramFiles 'IP Media Tool\runtime'
$pythonRoot = Join-Path $runtimeRoot 'python-3.14.11'
$gstRoot = Join-Path $runtimeRoot 'gstreamer-1.28.9'
$nvrtcBin = Join-Path $runtimeRoot 'nvrtc-12.6.20\bin'
$twolameRoot = Join-Path $runtimeRoot 'twolame-1.28.9'
$logRoot = Join-Path $env:ProgramData 'IP Media Tool\logs'
New-Item -ItemType Directory -Path $runtimeRoot, $logRoot -Force | Out-Null
$stage = New-Item -ItemType Directory -Path (Join-Path $runtimeRoot ('.staging-' + [guid]::NewGuid().ToString('N')))

try {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead($archiveFile.FullName)
    $installers = @{}
    try {
        if ($TwoLameSha256) {
            $required[$twolameArchive] = $TwoLameSha256
        } elseif ($zip.Entries | Where-Object FullName -eq $twolameArchive) {
            throw 'Pass -TwoLameSha256 from the trusted Windows build artifact when including the TwoLAME ZIP.'
        }
        foreach ($name in (@($required.Keys) + @($publishers.Keys))) {
            $entries = @($zip.Entries | Where-Object {
                $_.FullName -eq $name -or ($name -eq $ndiInstaller -and $_.FullName -eq 'NDI 6 Runtime.exe')
            })
            if ($entries.Count -eq 0 -and $name -eq $ndiInstaller) {
                continue
            }
            if ($entries.Count -ne 1) {
                throw "The ZIP must contain exactly one $name at its root."
            }
            $path = Join-Path $stage.FullName $name
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entries[0], $path)
            if ($required.Contains($name)) {
                if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $required[$name]) {
                    throw "SHA-256 mismatch for $name. Use the pinned official installer."
                }
            } else {
                $signature = Get-AuthenticodeSignature -LiteralPath $path
                if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch $publishers[$name]) {
                    throw "Invalid or unexpected publisher signature for $name."
                }
                if ($name -eq $ndiInstaller -and (Get-Item -LiteralPath $path).VersionInfo.ProductName -match '\bSDK\b') {
                    throw 'Use the NDI Runtime 6 redistributable. Do not rename the NDI SDK installer.'
                }
            }
            $installers[$name] = $path
        }
    } finally {
        $zip.Dispose()
    }

    $nvrtcFiles = @('nvrtc64_120_0.dll', 'nvrtc-builtins64_126.dll')
    Expand-RuntimeFiles $installers[$nvrtcArchive] "$nvrtcPackage/bin/" $nvrtcFiles
    $runtimeFiles = [ordered]@{}
    foreach ($name in $nvrtcFiles) { $runtimeFiles[$name] = $nvrtcBin }
    if ($installers.ContainsKey($twolameArchive)) {
        $twolameFiles = @('twolame.dll', 'gsttwolame.dll', 'COPYING-TwoLAME', 'COPYING-GStreamer')
        Expand-RuntimeFiles $installers[$twolameArchive] '' $twolameFiles
        $runtimeFiles['twolame.dll'] = Join-Path $twolameRoot 'bin'
        $runtimeFiles['gsttwolame.dll'] = Join-Path $twolameRoot 'plugins'
        $runtimeFiles['COPYING-TwoLAME'] = $twolameRoot
        $runtimeFiles['COPYING-GStreamer'] = $twolameRoot
    }

    $redistInfo = (Get-Item -LiteralPath $installers[$redistInstaller]).VersionInfo
    $redistVersion = [version]::new($redistInfo.FileMajorPart, $redistInfo.FileMinorPart,
        $redistInfo.FileBuildPart, $redistInfo.FilePrivatePart)
    if ($redistVersion.Major -ne 14) {
        throw 'Use the Microsoft Visual C++ v14 Redistributable for x64.'
    }
    $installedVersion = [version]'0.0'
    $runtimeKey = 'HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64'
    $versionValue = Get-ItemPropertyValue -LiteralPath $runtimeKey -Name Version -ErrorAction SilentlyContinue
    if ([version]::TryParse(([string]$versionValue).TrimStart([char[]]'vV'), [ref]$installedVersion) -and
        $installedVersion -ge $redistVersion) {
        Write-Host "Microsoft Visual C++ x64 runtime already installed ($installedVersion)."
    } else {
        Write-Host "Installing Microsoft Visual C++ x64 runtime $redistVersion..."
        Invoke-Installer $installers[$redistInstaller] @(
            '/install', '/quiet', '/norestart', '/log', "`"$logRoot\vc-redist-install.log`""
        )
    }
    $pythonExe = Join-Path $pythonRoot 'python.exe'
    if (-not (Test-Path -LiteralPath $pythonExe -PathType Leaf)) {
        Write-Host 'Installing Python 3.14.11 x64...'
        Invoke-Installer $installers[$pythonInstaller] @(
            '/quiet', '/norestart', 'InstallAllUsers=1', "TargetDir=`"$pythonRoot`"",
            'Include_launcher=0', 'Include_test=0', 'AssociateFiles=0',
            'PrependPath=0', 'AppendPath=0', 'Shortcuts=0', '/log', "`"$logRoot\python-install.log`""
        )
    }
    $gstMarker = Join-Path $gstRoot '.installer-1.28.9'
    if (-not (Test-Path -LiteralPath $gstMarker -PathType Leaf) -or
        -not (Test-Path -LiteralPath (Join-Path $gstRoot 'bin\gst-inspect-1.0.exe') -PathType Leaf)) {
        Write-Host 'Installing private GStreamer 1.28.9 MSVC x64...'
        Invoke-Installer $installers[$gstInstaller] @(
            '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/NOICONS', '/TYPE=runtime',
            '/portable=1', "/DIR=`"$gstRoot`"", "/LOG=`"$logRoot\gstreamer-install.log`""
        )
        New-Item -ItemType File -Path $gstMarker -Force | Out-Null
    }
    foreach ($directory in ($runtimeFiles.Values | Select-Object -Unique)) {
        New-Item -ItemType Directory -Path $directory -Force | Out-Null
    }
    foreach ($name in $runtimeFiles.Keys) {
        $source = Join-Path $stage.FullName $name
        $destination = Join-Path $runtimeFiles[$name] $name
        if (-not (Test-Path -LiteralPath $destination -PathType Leaf) -or
            (Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash -ne
            (Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash) {
            Copy-Item -LiteralPath $source -Destination $destination -Force
        }
    }
    Write-Host "NVIDIA NVRTC 12.6.20 available at $nvrtcBin"
    if ($installers.ContainsKey($ndiInstaller)) {
        $ndiDirectory = [Environment]::GetEnvironmentVariable('NDI_RUNTIME_DIR_V6', 'Machine')
        if (-not $ndiDirectory -or -not (Test-Path -LiteralPath (Join-Path $ndiDirectory 'Processing.NDI.Lib.x64.dll') -PathType Leaf)) {
            Write-Host 'Opening the NDI Runtime 6 installer...'
            Invoke-Installer $installers[$ndiInstaller] @('/NORESTART')
        }
    }

    Write-Host 'Checking Python GI and GStreamer factories...'
    $stdout = Join-Path $logRoot 'runtime-verification.stdout.log'
    $stderr = Join-Path $logRoot 'runtime-verification.stderr.log'
    $registry = Join-Path $stage.FullName 'gst-registry.bin'
    $verifier = Start-Process -FilePath $pythonExe -ArgumentList @(
        '-I', '-B', '-u', "`"$($verifyScript.FullName)`"", "`"$gstRoot`"", "`"$registry`""
    ) -RedirectStandardOutput $stdout -RedirectStandardError $stderr -NoNewWindow -Wait -PassThru
    Get-Content -LiteralPath $stdout
    Get-Content -LiteralPath $stderr
    if ($verifier.ExitCode -ne 0) {
        throw "Windows runtime verification failed with exit code $($verifier.ExitCode). Verification logs: $stdout and $stderr"
    }
    Write-Host "Windows base runtime verified. Install logs: $logRoot"
} finally {
    $target = Get-Item -LiteralPath $stage.FullName
    if ($target.Parent.FullName -eq [IO.Path]::GetFullPath($runtimeRoot) -and
        $target.Name -match '^\.staging-[0-9a-f]{32}$' -and
        -not ($target.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Remove-Item -LiteralPath $target.FullName -Recurse -Force
    }
}
