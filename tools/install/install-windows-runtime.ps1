# Install the Windows x64 runtime and prepare the profile for Setup.exe.
[CmdletBinding()]
param([string]$Archive)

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

function Test-RuntimePython {
    <# Check a trusted machine-wide CPython installation against the GI wheel ABI. #>
    param([string]$Path, [string]$ExpectedVersion)

    if (-not $Path -or -not [IO.Path]::IsPathRooted($Path)) { return $false }
    try { $fullPath = [IO.Path]::GetFullPath($Path) } catch { return $false }
    $programFiles = [Environment]::GetFolderPath('ProgramFiles').TrimEnd('\') + '\'
    if (-not $fullPath.StartsWith($programFiles, [StringComparison]::OrdinalIgnoreCase) -or
        [IO.Path]::GetFileName($fullPath) -ne 'python.exe' -or
        -not (Test-Path -LiteralPath $fullPath -PathType Leaf)) {
        return $false
    }
    $entry = Get-Item -LiteralPath $fullPath
    while ($entry) {
        if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) { return $false }
        $parent = Split-Path -Parent $entry.FullName
        if ($parent -eq $programFiles.TrimEnd('\')) { break }
        $entry = Get-Item -LiteralPath $parent
    }
    try {
        & $fullPath -I -B -S -c "import sys, sysconfig; sys.exit(not (sys.implementation.name == 'cpython' and sys.version.split()[0] == sys.argv[1] and sysconfig.get_platform() == 'win-amd64' and not sysconfig.get_config_var('Py_GIL_DISABLED')))" $ExpectedVersion 2>$null
        return $LASTEXITCODE -eq 0
    } catch {
        return $false
    }
}

function Find-RuntimePython {
    <# Prefer the private Python and reuse the same version from HKLM if it is already installed. #>
    param([string]$PrivateExecutable, [string]$ExpectedVersion)

    if (Test-RuntimePython $PrivateExecutable $ExpectedVersion) { return $PrivateExecutable }
    $tag = ([version]$ExpectedVersion).ToString(2)
    $key = Get-Item -LiteralPath "HKLM:\SOFTWARE\Python\PythonCore\$tag\InstallPath" -ErrorAction SilentlyContinue
    if ($null -eq $key) { return }
    $registered = $key.GetValue('ExecutablePath')
    $registeredRoot = $key.GetValue('')
    if (-not $registered -and $registeredRoot) {
        $registered = [IO.Path]::Combine($registeredRoot, 'python.exe')
    }
    if (Test-RuntimePython $registered $ExpectedVersion) { return [IO.Path]::GetFullPath($registered) }
}

if ([System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture -ne 'X64' -or -not [Environment]::Is64BitProcess) {
    throw 'Use 64-bit PowerShell on Windows x64.'
}
$principal = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Open Setup.exe and confirm the Windows elevation prompt.'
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
$verifyScript = Get-Item -LiteralPath (Join-Path $scriptDirectory 'verify-windows-runtime.py')
$tlsScript = Get-Item -LiteralPath (Join-Path $scriptDirectory 'ensure-windows-tls.ps1')
$runtimeRoot = Join-Path ([Environment]::GetFolderPath('ProgramFiles')) 'IP Media Tool\runtime'
$pythonRoot = Join-Path $runtimeRoot "python-$pythonVersion"
$privatePythonExe = Join-Path $pythonRoot 'python.exe'
$pythonExe = Find-RuntimePython $privatePythonExe $pythonVersion
$installedGstRoot = Join-Path $runtimeRoot "windows-$gstVersion"
$logRoot = Join-Path $env:ProgramData 'IP Media Tool\logs'
$installPython = -not $pythonExe
$installGst = -not (Test-Path -LiteralPath $installedGstRoot -PathType Container)
$ndiDirectory = [Environment]::GetEnvironmentVariable('NDI_RUNTIME_DIR_V6', 'Machine')
$installNdi = -not $ndiDirectory -or -not (Test-Path -LiteralPath (
    Join-Path ([Environment]::ExpandEnvironmentVariables($ndiDirectory)) 'Processing.NDI.Lib.x64.dll'
) -PathType Leaf)
$installedRedistVersion = [version]'0.0'
$minimumRedistVersion = [version]'14.52.37025.0'
$runtimeKey = 'HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64'
$versionValue = Get-ItemPropertyValue -LiteralPath $runtimeKey -Name Version -ErrorAction SilentlyContinue
$installRedist = -not ([version]::TryParse(
    ([string]$versionValue).TrimStart([char[]]'vV'), [ref]$installedRedistVersion
) -and $installedRedistVersion -ge $minimumRedistVersion)
$missingComponents = @(
    if ($installPython) { $pythonInstaller }
    if ($installGst) { $gstInstaller; $gstPythonWheel; $nvrtcArchive; $twolameArchive }
    if ($installNdi) { $ndiInstaller }
    if ($installRedist) { $redistInstaller }
)
if ($missingComponents.Count -gt 0 -and -not (Test-Path -LiteralPath $Archive -PathType Leaf)) {
    Write-Host "Missing Windows runtime components: $($missingComponents -join ', ')"
    exit 20
}
New-Item -ItemType Directory -Path $runtimeRoot, $logRoot -Force | Out-Null
$stage = New-Item -ItemType Directory -Path (Join-Path $runtimeRoot ('.staging-' + [guid]::NewGuid().ToString('N')))

try {
    $installers = @{}
    if ($missingComponents.Count -eq 0) {
        Write-Host 'Using the installed Windows runtime. No runtime archive is required.'
    } else {
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $archiveFile = Get-Item -LiteralPath $Archive
        $zip = [IO.Compression.ZipFile]::OpenRead($archiveFile.FullName)
        try {
            foreach ($name in $missingComponents) {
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
    }

    if ($installRedist) {
        $redistInfo = (Get-Item -LiteralPath $installers[$redistInstaller]).VersionInfo
        $redistVersion = [version]::new($redistInfo.FileMajorPart, $redistInfo.FileMinorPart,
            $redistInfo.FileBuildPart, $redistInfo.FilePrivatePart)
        if ($redistVersion.Major -ne 14 -or $redistVersion -lt $minimumRedistVersion) {
            throw "Use Microsoft Visual C++ v14 Redistributable for x64 ($minimumRedistVersion or newer)."
        }
        Write-Host "Installing Microsoft Visual C++ x64 runtime $redistVersion..."
        Invoke-Installer $installers[$redistInstaller] @(
            '/install', '/quiet', '/norestart', '/log', "`"$logRoot\vc-redist-install.log`""
        )
    }
    if ($installPython) {
        # CPython converts repair to install when its bundle is absent. An installed
        # bundle needs repair to restore missing files even when MSI reports Present.
        Write-Host "Installing or repairing Python $pythonVersion x64..."
        Invoke-Installer $installers[$pythonInstaller] @(
            '/repair', '/quiet', '/norestart', 'InstallAllUsers=1', "TargetDir=`"$pythonRoot`"",
            'Include_exe=1', 'Include_lib=1', 'Include_launcher=0', 'Include_test=0', 'AssociateFiles=0',
            'PrependPath=0', 'AppendPath=0', 'Shortcuts=0', 'CompileAll=0', '/log', "`"$logRoot\python-install.log`""
        )
        $pythonExe = Find-RuntimePython $privatePythonExe $pythonVersion
        if (-not $pythonExe) {
            throw "Python installation or repair completed, but CPython $pythonVersion x64 is unavailable. Expected $privatePythonExe or a matching machine-wide installation in Program Files. Python installer log: $logRoot\python-install.log"
        }
    }
    Write-Host "Using CPython $pythonVersion x64: $pythonExe"
    $gstRoot = $installedGstRoot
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

    if ($installNdi) {
        Write-Host 'Opening the NDI Runtime 6 installer...'
        Invoke-Installer $installers[$ndiInstaller] @('/NORESTART')
    }

    Write-Host 'Checking Python GI and GStreamer factories...'
    $stdout = Join-Path $logRoot 'runtime-verification.stdout.log'
    $stderr = Join-Path $logRoot 'runtime-verification.stderr.log'
    $registry = Join-Path $stage.FullName 'gst-registry.bin'
    $verifier = Start-Process -FilePath $pythonExe -ArgumentList @(
        '-I', '-B', '-u', "`"$($verifyScript.FullName)`"", "`"$gstRoot`"", "`"$registry`""
    ) -WorkingDirectory (Split-Path -Parent $pythonExe) -RedirectStandardOutput $stdout -RedirectStandardError $stderr -NoNewWindow -Wait -PassThru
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
    $pythonPathFile = Join-Path $runtimeRoot 'python-path.txt'
    $pythonPathStage = Join-Path $stage.FullName 'python-path.txt'
    [IO.File]::WriteAllText($pythonPathStage, $pythonExe)
    if ([IO.File]::Exists($pythonPathFile)) {
        [IO.File]::Replace($pythonPathStage, $pythonPathFile, (Join-Path $stage.FullName 'python-path.previous.txt'))
    } else {
        [IO.File]::Move($pythonPathStage, $pythonPathFile)
    }
    Write-Host "IP Media Tool HTTPS certificate SHA-256: $($tls.fingerprint)"
    foreach ($address in $tls.addresses) {
        Write-Host "LAN web address: https://$($address):8080"
    }
} finally {
    $target = Get-Item -LiteralPath $stage.FullName
    if ($target.Parent.FullName -eq [IO.Path]::GetFullPath($runtimeRoot) -and
        $target.Name -match '^\.staging-[0-9a-f]{32}$' -and
        -not ($target.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        Remove-Item -LiteralPath $target.FullName -Recurse -Force
    }
}
