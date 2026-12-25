# Install the Windows x64 runtime from a local ZIP and the application from GitHub.
[CmdletBinding()]
param(
    [string]$Archive,
    [ValidatePattern('\Awindows-v[0-9]+\.[0-9]+\.[0-9]+(?:[.-][A-Za-z0-9]+)*\z')]
    [string]$WindowsReleaseTag,
    [switch]$RuntimeOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$scriptDirectory = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $Archive) {
    $Archive = Join-Path $scriptDirectory 'windows-runtime-x64.zip'
}
if ($RuntimeOnly -and $WindowsReleaseTag) {
    throw 'Choose either -RuntimeOnly or -WindowsReleaseTag.'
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
    param([string]$ArchivePath, [string]$EntryPrefix, [string]$Destination, [string[]]$Names)

    New-Item -ItemType Directory -Path $Destination -Force | Out-Null
    $component = [IO.Compression.ZipFile]::OpenRead($ArchivePath)
    try {
        foreach ($name in $Names) {
            $entry = $component.GetEntry("$EntryPrefix$name")
            if ($null -eq $entry) {
                throw "$(Split-Path -Leaf $ArchivePath) is missing $EntryPrefix$name."
            }
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, (Join-Path $Destination $name))
        }
    } finally {
        $component.Dispose()
    }
}

function Get-WindowsRelease {
    <# Resolve a published Windows application release and its verified MSI metadata. #>
    param([string]$Repository, [string]$Tag, [string]$AssetName)

    $baseUrl = "https://api.github.com/repos/$Repository/releases"
    $headers = @{
        Accept = 'application/vnd.github+json'
        'X-GitHub-Api-Version' = '2022-11-28'
    }
    if ($Tag) {
        $release = Invoke-RestMethod -Uri "$baseUrl/tags/$Tag" -Headers $headers -TimeoutSec 30
    } else {
        $windowsReleases = for ($page = 1; ; $page++) {
            $batch = Invoke-RestMethod -Uri "${baseUrl}?per_page=100&page=$page" -Headers $headers -TimeoutSec 30
            foreach ($item in $batch) {
                if (-not $item.draft -and $item.published_at -and
                    $item.tag_name -cmatch '\Awindows-v[0-9]+\.[0-9]+\.[0-9]+(?:[.-][A-Za-z0-9]+)*\z') {
                    $item
                }
            }
            if ($null -eq $batch -or @($batch).Count -lt 100) { break }
        }
        $release = $windowsReleases | Sort-Object published_at -Descending | Select-Object -First 1
    }
    if ($null -eq $release -or $release.draft -or -not $release.published_at) {
        throw "No published Windows application release found in $Repository. Publish windows-vX.Y.Z with $AssetName, or use -RuntimeOnly."
    }
    $assets = @($release.assets | Where-Object { $_.name -ceq $AssetName -and $_.state -eq 'uploaded' })
    if ($assets.Count -ne 1) {
        throw "Windows release $($release.tag_name) must contain one uploaded $AssetName."
    }
    $asset = $assets[0]
    $digest = [regex]::Match([string]$asset.digest, '\Asha256:([a-fA-F0-9]{64})\z')
    if (-not $digest.Success -or $asset.size -le 0) {
        throw "GitHub did not provide a valid SHA-256 digest and size for $AssetName."
    }
    [pscustomobject]@{
        Tag = $release.tag_name
        Sha256 = $digest.Groups[1].Value
        Size = $asset.size
    }
}

function Install-WindowsApplication {
    <# Download and verify the Windows MSI, then let Windows Installer install it. #>
    param([string]$Tag, [string]$DownloadDirectory, [string]$PythonExe, [string]$GstRoot)

    $repository = 'alexbootch/IP_Media_tool'
    $assetName = 'ip-media-tool-windows-x64.msi'
    $release = Get-WindowsRelease $repository $Tag $assetName
    $package = Join-Path $DownloadDirectory $assetName
    $log = Join-Path $logRoot 'windows-application-install.log'
    Write-Host "Downloading IP Media Tool for Windows ($($release.Tag))..."
    $downloadUrl = "https://github.com/$repository/releases/download/$($release.Tag)/$assetName"
    Invoke-WebRequest -Uri $downloadUrl -UseBasicParsing -OutFile $package -TimeoutSec 600
    if ((Get-Item -LiteralPath $package).Length -ne $release.Size -or
        (Get-FileHash -LiteralPath $package -Algorithm SHA256).Hash -ne $release.Sha256) {
        throw "Downloaded $assetName does not match the size and SHA-256 reported by GitHub."
    }
    Write-Host "Installing IP Media Tool for Windows ($($release.Tag)). Log: $log"
    Invoke-Installer (Join-Path $env:SystemRoot 'System32\msiexec.exe') @(
        '/i', "`"$package`"", '/qn', '/norestart', '/L*v', "`"$log`"",
        "IPMEDIATOOL_PYTHON=`"$PythonExe`"", "IPMEDIATOOL_GSTREAMER=`"$GstRoot`""
    )
    Write-Host "IP Media Tool for Windows installed ($($release.Tag))."
}

if ([System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64' -or -not [Environment]::Is64BitProcess) {
    throw 'Use 64-bit PowerShell on Windows x64.'
}
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script in an elevated PowerShell on the Windows test machine.'
}

$pythonVersion = '3.13.17'
$pythonInstaller = "python-$pythonVersion-amd64.exe"
$gstVersion = '1.28.10'
$gstInstaller = "gstreamer-1.0-msvc-x86_64-$gstVersion.exe"
$gstPythonWheel = "gstreamer_python-$gstVersion-cp313-cp313-win_amd64.whl"
$nvrtcPackage = 'cuda_nvrtc-windows-x86_64-12.6.20-archive'
$nvrtcArchive = "$nvrtcPackage.zip"
$ndiInstaller = 'NDI 6 Runtime.exe'
$redistInstaller = 'VC_redist.x64.exe'
$twolameArchive = "gst-twolame-$gstVersion-win-x64.zip"
$required = [ordered]@{
    $pythonInstaller = '5DA012101BA2E17113A9A1CD901E9CE1441086F2B7ECB5DE06EC94163899A190'
    $gstInstaller = '7C43AD886D746267F818E84AEADDAFCA1F7D41099A35EF0762B7BEF181D3DF11'
    $gstPythonWheel = '0BB7DF0E4C8ACC109ABBB3A8BA239AF0B142812FF123D7148BBB6043E2E9A80F'
    $nvrtcArchive = '0838C4B8E0A4ED60AF8028B2E57CA18410922DF7550BF8EB175D61E384F165D3'
    $twolameArchive = '28A500832F3D94D293F923B1C9784DCA26A6469DB6348F37CCF74AE8F67D2220'
}
$publishers = [ordered]@{
    $redistInstaller = 'Microsoft Corporation'
    $ndiInstaller = 'NDI|Vizrt|NewTek'
}
$archiveFile = Get-Item -LiteralPath $Archive
$verifyScript = Get-Item -LiteralPath (Join-Path $scriptDirectory 'verify-windows-runtime.py')
$tlsScript = Get-Item -LiteralPath (Join-Path $scriptDirectory 'ensure-windows-tls.ps1')
$runtimeRoot = Join-Path $env:ProgramFiles 'IP Media Tool\runtime'
$pythonRoot = Join-Path $runtimeRoot "python-$pythonVersion"
$installedGstRoot = Join-Path $runtimeRoot "windows-$gstVersion"
$logRoot = Join-Path $env:ProgramData 'IP Media Tool\logs'
New-Item -ItemType Directory -Path $runtimeRoot, $logRoot -Force | Out-Null
$stage = New-Item -ItemType Directory -Path (Join-Path $runtimeRoot ('.staging-' + [guid]::NewGuid().ToString('N')))

try {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead($archiveFile.FullName)
    $installers = @{}
    try {
        foreach ($name in (@($required.Keys) + @($publishers.Keys))) {
            $entries = @($zip.Entries | Where-Object FullName -eq $name)
            if ($entries.Count -ne 1) {
                throw "The ZIP must contain exactly one $name at its root."
            }
            $path = Join-Path $stage.FullName $name
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entries[0], $path)
            if ($required.Contains($name)) {
                if ((Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $required[$name]) {
                    throw "SHA-256 mismatch for $name. Use the verified component package."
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
        Write-Host "Installing Python $pythonVersion x64..."
        Invoke-Installer $installers[$pythonInstaller] @(
            '/quiet', '/norestart', 'InstallAllUsers=1', "TargetDir=`"$pythonRoot`"",
            'Include_launcher=0', 'Include_test=0', 'AssociateFiles=0',
            'PrependPath=0', 'AppendPath=0', 'Shortcuts=0', '/log', "`"$logRoot\python-install.log`""
        )
    }
    $gstRoot = $installedGstRoot
    $installGst = -not (Test-Path -LiteralPath $installedGstRoot -PathType Container)
    if ($installGst) {
        $gstRoot = Join-Path $stage.FullName 'gstreamer'
        Write-Host "Installing private GStreamer $gstVersion MSVC x64..."
        Invoke-Installer $installers[$gstInstaller] @(
            '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/NOICONS', '/TYPE=runtime',
            '/portable=1', "/DIR=`"$gstRoot`"", "/LOG=`"$logRoot\gstreamer-install.log`""
        )
        $wheelStage = Join-Path $stage.FullName 'gstreamer-python'
        [IO.Compression.ZipFile]::ExtractToDirectory($installers[$gstPythonWheel], $wheelStage)
        $wheelSitePackages = Join-Path $wheelStage 'gstreamer_python\Lib\site-packages'
        [IO.Directory]::Move($wheelSitePackages, (Join-Path $gstRoot 'python-gi'))

        Expand-RuntimeFiles $installers[$nvrtcArchive] "$nvrtcPackage/bin/" (Join-Path $gstRoot 'nvrtc\bin') @(
            'nvrtc64_120_0.dll', 'nvrtc-builtins64_126.dll'
        )
        Expand-RuntimeFiles $installers[$twolameArchive] '' (Join-Path $gstRoot 'twolame\bin') @('twolame.dll')
        Expand-RuntimeFiles $installers[$twolameArchive] '' (Join-Path $gstRoot 'twolame\plugins') @('gsttwolame.dll')
        Expand-RuntimeFiles $installers[$twolameArchive] '' (Join-Path $gstRoot 'twolame') @('COPYING-TwoLAME', 'COPYING-GStreamer')
    }

    $ndiDirectory = [Environment]::GetEnvironmentVariable('NDI_RUNTIME_DIR_V6', 'Machine')
    if (-not $ndiDirectory -or -not (Test-Path -LiteralPath (Join-Path $ndiDirectory 'Processing.NDI.Lib.x64.dll') -PathType Leaf)) {
        Write-Host 'Opening the NDI Runtime 6 installer...'
        Invoke-Installer $installers[$ndiInstaller] @('/NORESTART')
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
    if ($installGst) {
        [IO.Directory]::Move($gstRoot, $installedGstRoot)
    }
    Write-Host "Windows base runtime verified at $installedGstRoot. Install logs: $logRoot"
    $tlsHelper = Join-Path $runtimeRoot 'ensure-windows-tls.ps1'
    Copy-Item -LiteralPath $tlsScript.FullName -Destination $tlsHelper -Force
    $windowsPowerShell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $tlsOutput = & $windowsPowerShell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $tlsHelper -PrepareInstalledProfile
    if ($LASTEXITCODE -ne 0) {
        throw "Windows profile preparation or TLS certificate provisioning failed with exit code $LASTEXITCODE."
    }
    $tls = ($tlsOutput -join [Environment]::NewLine) | ConvertFrom-Json
    $tlsBundle = Join-Path $env:LOCALAPPDATA 'IP Media Tool Runtime\https\server.pem'
    & $pythonExe -I -B -c 'import ssl,sys; ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(sys.argv[1])' $tlsBundle
    if ($LASTEXITCODE -ne 0) {
        throw 'Windows Python could not load the provisioned TLS certificate and key.'
    }
    Write-Host "IP Media Tool HTTPS certificate SHA-256: $($tls.fingerprint)"
    foreach ($address in $tls.addresses) {
        Write-Host "LAN web address: https://$($address):8080"
    }
    if (-not $RuntimeOnly) {
        Install-WindowsApplication $WindowsReleaseTag $stage.FullName $pythonExe $installedGstRoot
    }
} finally {
    $target = Get-Item -LiteralPath $stage.FullName
    if ($target.Parent.FullName -eq [IO.Path]::GetFullPath($runtimeRoot) -and
        $target.Name -match '^\.staging-[0-9a-f]{32}$' -and
        -not ($target.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Remove-Item -LiteralPath $target.FullName -Recurse -Force
    }
}
