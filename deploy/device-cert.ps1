<#
.SYNOPSIS
  Device certificates for Ridge Finance. Only a device holding one can open the site.

.DESCRIPTION
  Run on the laptop, never on the server.

    .\deploy\device-cert.ps1 new "Office laptop"     make a certificate for a device
    .\deploy\device-cert.ps1 list                    the devices allowed, and when each ends
    .\deploy\device-cert.ps1 revoke "Office laptop"  take a device off the list

  The first "new" also creates the device authority: the key that signs every device
  certificate. It asks for a passphrase to lock that key and asks for it again each
  time a certificate is made.

  After "new" or "revoke", send the list to the server:

    .\deploy\push.ps1 devices

  Everything is kept in the "secrets" folder beside "deploy". That folder never goes to
  the server and is ignored by git. Back it up in your password manager.
#>
param(
    [Parameter(Position = 0)][ValidateSet('new', 'list', 'revoke', 'help')][string]$Action = 'help',
    [Parameter(Position = 1)][string]$Name = '',
    # How long a device certificate lasts.
    [int]$Days = 730,
    # The business uses three devices. A fourth certificate is refused without this.
    [switch]$AllowMore,
    # Where the certificates are kept. Normally the "secrets" folder beside "deploy";
    # set RIDGE_SECRETS_DIR (or pass this) to keep them somewhere else, such as an
    # encrypted drive. push.ps1 reads the same setting.
    [string]$SecretsDir = $env:RIDGE_SECRETS_DIR
)

$ErrorActionPreference = 'Stop'
$MaxDevices = 3
$Root = Split-Path -Parent $PSScriptRoot
$Secrets = Join-Path $Root 'secrets'
if ($SecretsDir) { $Secrets = $SecretsDir }
$CaDir = Join-Path $Secrets 'ca'
$DevicesDir = Join-Path $Secrets 'devices'
$AllowedDir = Join-Path $Secrets 'allowed'
$RevokedDir = Join-Path $Secrets 'revoked'
$CaKey = Join-Path $CaDir 'ca.key'
$CaCert = Join-Path $CaDir 'ca.crt'

function Stop-With([string]$Message) {
    Write-Host ""
    Write-Host "STOPPED: $Message" -ForegroundColor Red
    exit 1
}

function Find-OpenSsl {
    $candidates = @(
        (Join-Path $env:ProgramFiles 'Git\mingw64\bin\openssl.exe'),
        (Join-Path $env:ProgramFiles 'Git\usr\bin\openssl.exe')
    )
    foreach ($path in $candidates) {
        if (Test-Path $path) { return $path }
    }
    $found = Get-Command openssl -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    Stop-With "OpenSSL was not found. It comes with Git for Windows: install that, then run this again."
}

function Invoke-OpenSsl {
    # Runs openssl and stops with its own words if it fails. openssl writes progress to
    # its error stream, which must not be mistaken for a failure.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $text = & $script:OpenSsl @args 2>&1 | ForEach-Object { "$_" }
        $code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previous
    }
    if ($code -ne 0) {
        Stop-With ("openssl " + $args[0] + " failed:`n" + ($text -join "`n"))
    }
    return $text
}

function Write-Ascii([string]$Path, [string]$Text) {
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.ASCIIEncoding))
}

function New-RandomText([int]$Length, [string]$Alphabet) {
    $bytes = New-Object byte[] $Length
    $generator = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $generator.GetBytes($bytes)
    $generator.Dispose()
    $chars = foreach ($b in $bytes) { $Alphabet[$b % $Alphabet.Length] }
    return (-join $chars)
}

function ConvertTo-Plain([System.Security.SecureString]$Secure) {
    $pointer = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($Secure)
    try { return [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer) }
    finally { [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer) }
}

function Get-Slug([string]$Text) {
    return (($Text.Trim().ToLower() -replace '\s+', '-') -replace '[^a-z0-9_-]', '')
}

function Get-CertInfo([string]$Path) {
    $lines = Invoke-OpenSsl x509 -in $Path -noout -subject -enddate -nameopt multiline
    $who = ''
    $ends = $null
    foreach ($line in $lines) {
        if ($line -match '^\s*commonName\s*=\s*(.+)$') { $who = $Matches[1].Trim() }
        if ($line -match '^notAfter=(.+)$') {
            $stamp = ($Matches[1].Trim() -replace '\s+', ' ') -replace ' GMT$', ''
            $ends = [datetime]::ParseExact($stamp, 'MMM d HH:mm:ss yyyy', [System.Globalization.CultureInfo]::InvariantCulture)
        }
    }
    return New-Object psobject -Property @{ Name = $who; Ends = $ends; Path = $Path }
}

function Get-Allowed {
    if (-not (Test-Path $AllowedDir)) { return @() }
    return @(Get-ChildItem -Path $AllowedDir -Filter '*.pem' | Sort-Object Name | ForEach-Object { Get-CertInfo $_.FullName })
}

function Use-CaPassphrase([bool]$Creating) {
    # RIDGE_CA_PASS may already be set, so the script can be run unattended.
    if ($env:RIDGE_CA_PASS) { return $false }
    if ($Creating) {
        Write-Host "Choose a passphrase for the device authority (at least 10 characters)."
        Write-Host "You need it every time you make a certificate. Keep it in your password manager."
        $first = ConvertTo-Plain (Read-Host -AsSecureString "Passphrase")
        if ($first.Length -lt 10) { Stop-With "Use at least 10 characters." }
        $again = ConvertTo-Plain (Read-Host -AsSecureString "Again")
        if ($first -cne $again) { Stop-With "The two passphrases do not match." }
        $env:RIDGE_CA_PASS = $first
    }
    else {
        $env:RIDGE_CA_PASS = ConvertTo-Plain (Read-Host -AsSecureString "Passphrase of the device authority")
    }
    return $true
}

$CertTemplate = @'
[req]
distinguished_name = dn
prompt = no
utf8 = yes
string_mask = utf8only

[dn]
O = Ridge devices
CN = __NAME__

[v3_ca]
basicConstraints = critical, CA:TRUE, pathlen:0
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash

[v3_client]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = clientAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
'@

function New-Authority([string]$Work) {
    Write-Host ""
    Write-Host "No device authority yet: creating it." -ForegroundColor Yellow
    New-Item -ItemType Directory -Force -Path $CaDir | Out-Null
    $config = Join-Path $Work 'ca.cnf'
    Write-Ascii $config ($CertTemplate -replace '__NAME__', 'Ridge device authority')
    Invoke-OpenSsl req -x509 -newkey rsa:4096 -sha256 -days 3650 -config $config -extensions v3_ca `
        -keyout $CaKey -passout env:RIDGE_CA_PASS -out $CaCert | Out-Null
    Write-Host "Device authority created, good for 10 years: $CaCert"
}

function New-Device {
    if ($Name -notmatch '^[A-Za-z0-9][A-Za-z0-9 _-]{1,38}[A-Za-z0-9]$') {
        Stop-With 'Give the device a plain name of 3 to 40 letters, digits and spaces, for example: new "Office laptop"'
    }
    $slug = Get-Slug $Name
    $allowed = @(Get-Allowed)
    if (Test-Path (Join-Path $AllowedDir "$slug.pem")) {
        Stop-With "There is already a certificate for '$Name'. To replace it: revoke `"$Name`", then new `"$Name`"."
    }
    if ($allowed.Count -ge $MaxDevices -and -not $AllowMore) {
        $names = ($allowed | ForEach-Object { $_.Name }) -join ', '
        Stop-With "$MaxDevices devices are already allowed ($names). Revoke one first, or add -AllowMore to go past $MaxDevices."
    }

    foreach ($dir in @($Secrets, $DevicesDir, $AllowedDir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
    $work = Join-Path ([System.IO.Path]::GetTempPath()) ("ridge-cert-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $work | Out-Null
    $creating = -not (Test-Path $CaKey)
    $asked = Use-CaPassphrase $creating
    try {
        if ($creating) { New-Authority $work }

        $config = Join-Path $work 'device.cnf'
        $key = Join-Path $work 'device.key'
        $request = Join-Path $work 'device.csr'
        $cert = Join-Path $work 'device.crt'
        $bundle = Join-Path $DevicesDir "$slug.p12"
        Write-Ascii $config ($CertTemplate -replace '__NAME__', $Name)

        Invoke-OpenSsl req -new -newkey rsa:2048 -noenc -config $config -keyout $key -out $request | Out-Null
        $serial = '0x' + (New-RandomText 1 '1234567') + (New-RandomText 31 '0123456789abcdef')
        Invoke-OpenSsl x509 -req -in $request -CA $CaCert -CAkey $CaKey -passin env:RIDGE_CA_PASS `
            -set_serial $serial -days $Days -sha256 -extfile $config -extensions v3_client -out $cert | Out-Null
        Invoke-OpenSsl verify -CAfile $CaCert $cert | Out-Null

        # The file a device imports: its certificate and private key, locked with a
        # one-time password. The older 3DES locking is used on purpose: iPhones, Android
        # and older Windows all open it, which is not true of the newest default.
        $env:RIDGE_P12_PASS = New-RandomText 12 'abcdefghjkmnpqrstuvwxyz23456789'
        Invoke-OpenSsl pkcs12 -export -inkey $key -in $cert -name "Ridge - $Name" -passout env:RIDGE_P12_PASS `
            -certpbe PBE-SHA1-3DES -keypbe PBE-SHA1-3DES -macalg sha1 -out $bundle | Out-Null
        Write-Ascii (Join-Path $DevicesDir "$slug.import-password.txt") ($env:RIDGE_P12_PASS + "`r`n")
        Copy-Item $cert (Join-Path $AllowedDir "$slug.pem")
        $info = Get-CertInfo $cert

        Write-Host ""
        Write-Host "Certificate made for: $Name" -ForegroundColor Green
        Write-Host "  File to install on the device : $bundle"
        Write-Host "  One-time import password      : $($env:RIDGE_P12_PASS)"
        Write-Host "  Good until                    : $($info.Ends.ToString('MMMM d, yyyy'))"
        Write-Host ""
        Write-Host "Next:"
        Write-Host "  1. Get that file onto the device and install it (DEPLOY.md, 'Installing a certificate on a device')."
        Write-Host "  2. Send the list of allowed devices to the server:   .\deploy\push.ps1 devices"
        Write-Host "  3. Once the device opens the site, delete the .p12 file and its password file."
    }
    finally {
        Remove-Item -Recurse -Force $work -ErrorAction SilentlyContinue
        Remove-Item Env:\RIDGE_P12_PASS -ErrorAction SilentlyContinue
        if ($asked) { Remove-Item Env:\RIDGE_CA_PASS -ErrorAction SilentlyContinue }
    }
}

function Show-List {
    $allowed = @(Get-Allowed)
    if ($allowed.Count -eq 0) {
        Write-Host 'No devices yet. Make the first with:  .\deploy\device-cert.ps1 new "Office laptop"'
        return
    }
    Write-Host ""
    Write-Host ("{0,-30} {1,-20} {2}" -f 'Device', 'Certificate ends', '')
    foreach ($device in $allowed) {
        $left = [int]($device.Ends - (Get-Date).ToUniversalTime()).TotalDays
        $flag = ''
        if ($left -lt 0) { $flag = 'ENDED: no longer works' }
        elseif ($left -lt 60) { $flag = "ends in $left days: make a new one" }
        Write-Host ("{0,-30} {1,-20} {2}" -f $device.Name, $device.Ends.ToString('MMM d, yyyy'), $flag)
    }
    Write-Host ""
    Write-Host "$($allowed.Count) of $MaxDevices devices. The server uses this list after:  .\deploy\push.ps1 devices"
}

function Remove-Device {
    if (-not $Name) { Stop-With 'Say which device: revoke "Office laptop"' }
    $slug = Get-Slug $Name
    $path = Join-Path $AllowedDir "$slug.pem"
    if (-not (Test-Path $path)) { Stop-With "There is no allowed device called '$Name'. See: .\deploy\device-cert.ps1 list" }
    New-Item -ItemType Directory -Force -Path $RevokedDir | Out-Null
    Move-Item $path (Join-Path $RevokedDir ("$slug-" + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.pem'))
    Remove-Item (Join-Path $DevicesDir "$slug.p12") -ErrorAction SilentlyContinue
    Remove-Item (Join-Path $DevicesDir "$slug.import-password.txt") -ErrorAction SilentlyContinue
    Write-Host "'$Name' is off the list." -ForegroundColor Yellow
    Write-Host "It can still connect until the server has the new list. Send it now:  .\deploy\push.ps1 devices"
}

if ($Action -eq 'help') {
    Get-Help $PSCommandPath
    exit 0
}
$script:OpenSsl = Find-OpenSsl
switch ($Action) {
    'new' { New-Device }
    'list' { Show-List }
    'revoke' { Remove-Device }
}
