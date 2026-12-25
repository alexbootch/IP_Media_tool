# Provision the current Windows account's self-signed LAN certificate.
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

function Assert-LocalDirectory {
    <# Reject reparse points before using a TLS storage directory. #>
    param([string]$Path)

    $item = Get-Item -LiteralPath $Path -Force
    if (-not $item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Invalid IP Media Tool TLS directory: $Path"
    }
}

function New-PrivateDirectory {
    <# Create an inheritable ACL for this account, SYSTEM and local administrators. #>
    param([string]$Path)

    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true, $false)
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $system = [Security.Principal.SecurityIdentifier]::new('S-1-5-18')
    $administrators = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
    foreach ($identity in @($user, $system, $administrators)) {
        $rule = [Security.AccessControl.FileSystemAccessRule]::new(
            $identity, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow'
        )
        $acl.AddAccessRule($rule)
    }
    [IO.Directory]::CreateDirectory($Path, $acl) | Out-Null
}

function Assert-PrivateDirectory {
    <# Refuse to write private keys in a directory shared with other Windows accounts. #>
    param([string]$Path)

    Assert-LocalDirectory $Path
    $allowed = @([Security.Principal.WindowsIdentity]::GetCurrent().User.Value, 'S-1-5-18', 'S-1-5-32-544')
    $rules = (Get-Acl -LiteralPath $Path).GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])
    foreach ($rule in $rules) {
        if ($rule.AccessControlType -eq 'Allow' -and $rule.IdentityReference.Value -notin $allowed) {
            throw "IP Media Tool TLS directory is accessible to another account: $Path"
        }
    }
}

function Get-UsableIPv4 {
    <# Read addresses from Windows interfaces without using DNS. #>
    $addresses = Get-NetIPAddress |
        Where-Object { $_.AddressFamily -eq 'IPv4' -and $_.AddressState -eq 'Preferred' -and
            $_.IPAddress -notmatch '^(0\.|127\.|169\.254\.)' } |
        Select-Object -ExpandProperty IPAddress
    $addresses | Sort-Object -Unique
}

function Write-AtomicFile {
    <# Replace a file using a temporary file within the same protected directory. #>
    param([string]$Path, [string]$Content)

    $temporary = Join-Path $directory ([guid]::NewGuid().ToString('N') + '.tmp')
    try {
        [IO.File]::WriteAllText($temporary, $Content, [Text.Encoding]::ASCII)
        if ([IO.File]::Exists($Path)) {
            [IO.File]::Replace($temporary, $Path, [NullString]::Value)
        } else {
            [IO.File]::Move($temporary, $Path)
        }
    } finally {
        [IO.File]::Delete($temporary)
    }
}

function Get-CurrentCertificate {
    <# Reuse the certificate if its SANs cover all currently usable addresses. #>
    param([string[]]$Addresses)

    if (-not ((Test-Path -LiteralPath $bundle -PathType Leaf) -and (Test-Path -LiteralPath $manifest -PathType Leaf))) {
        return
    }
    try {
        $state = Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json
        if ($state.version -ne 1 -or [DateTimeOffset]::Parse($state.expires) -le [DateTimeOffset]::UtcNow.AddDays(30) -or
            @($Addresses | Where-Object { $_ -notin $state.addresses }).Count -gt 0 -or
            $state.bundle_hash -ne (Get-FileHash -LiteralPath $bundle -Algorithm SHA256).Hash) {
            return
        }
        $state
    } catch {
        Write-Verbose 'The TLS certificate cache needs to be recreated.'
    }
}

function New-LanCertificate {
    <# Issue an RSA server certificate with IPv4 SANs through the Windows certificate provider. #>
    param([string[]]$Addresses)

    $san = 'DNS=localhost&' + (($Addresses | ForEach-Object { "IPAddress=$_" }) -join '&')
    $parameters = @{
        Type = 'SSLServerAuthentication'
        Subject = 'CN=IP Media Tool'
        TextExtension = @("2.5.29.17={text}$san")
        CertStoreLocation = 'Cert:\CurrentUser\My'
        Provider = 'Microsoft Software Key Storage Provider'
        KeyAlgorithm = 'RSA'
        KeyLength = 2048
        HashAlgorithm = 'SHA256'
        KeyExportPolicy = 'Exportable'
        NotAfter = (Get-Date).AddYears(1)
    }
    $certificate = New-SelfSignedCertificate @parameters
    try {
        $rsa = [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey($certificate)
        try {
            $bytes = $rsa.Key.Export([Security.Cryptography.CngKeyBlobFormat]::Pkcs8PrivateBlob)
            $key = [Convert]::ToBase64String($bytes, 'InsertLineBreaks')
        } finally {
            $rsa.Dispose()
        }
        $public = [Convert]::ToBase64String($certificate.RawData, 'InsertLineBreaks')
        $sha = [Security.Cryptography.SHA256]::Create()
        try {
            $fingerprint = [BitConverter]::ToString($sha.ComputeHash($certificate.RawData)).Replace('-', '')
        } finally {
            $sha.Dispose()
        }
        $pem = @('-----BEGIN PRIVATE KEY-----', $key, '-----END PRIVATE KEY-----',
                 '-----BEGIN CERTIFICATE-----', $public, '-----END CERTIFICATE-----', '') -join [Environment]::NewLine
        Write-AtomicFile $bundle $pem
        $state = [pscustomobject]@{
            version = 1
            addresses = $Addresses
            expires = $certificate.NotAfter.ToUniversalTime().ToString('o')
            fingerprint = $fingerprint
            bundle_hash = (Get-FileHash -LiteralPath $bundle -Algorithm SHA256).Hash
        }
        Write-AtomicFile $manifest ($state | ConvertTo-Json -Compress)
        $state
    } finally {
        Remove-Item -LiteralPath ("Cert:\CurrentUser\My\" + $certificate.Thumbprint) -DeleteKey -Force
        $certificate.Dispose()
    }
}

$root = Join-Path $env:LOCALAPPDATA 'IP Media Tool Runtime'
if (-not (Test-Path -LiteralPath $root)) { New-PrivateDirectory $root }
Assert-LocalDirectory $root
$directory = Join-Path $root 'https'
if (-not (Test-Path -LiteralPath $directory)) { New-PrivateDirectory $directory }
Assert-PrivateDirectory $directory
$bundle = Join-Path $directory 'server.pem'
$manifest = Join-Path $directory 'server.json'
$lockPath = Join-Path $directory '.tls.lock'
foreach ($path in @($bundle, $manifest, $lockPath)) {
    $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
    if ($null -ne $item -and ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint))) {
        throw "Invalid IP Media Tool TLS file: $path"
    }
}

$lock = [IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None')
try {
    $current = @(Get-UsableIPv4)
    $addresses = @('127.0.0.1') + $current
    $state = Get-CurrentCertificate $addresses
    if ($null -eq $state) { $state = New-LanCertificate $addresses }
    [pscustomobject]@{
        certificate = $bundle
        addresses = $current
        fingerprint = $state.fingerprint
    } | ConvertTo-Json -Compress
} finally {
    $lock.Dispose()
}
