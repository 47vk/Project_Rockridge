<#
.SYNOPSIS
  Sends Ridge Finance from this laptop to the server and runs things there.

.DESCRIPTION
  Run from the project folder. It reads the server's address from deploy\settings.conf
  and connects over SSH as root, with the SSH key you gave DigitalOcean.

    .\deploy\push.ps1 setup      set the server up; run again after changing settings.conf
    .\deploy\push.ps1 deploy     send a new version of the app
    .\deploy\push.ps1 devices    send the list of allowed devices (after device-cert.ps1)
    .\deploy\push.ps1 user       create the login; asks for a password
    .\deploy\push.ps1 password   set a new login password and log every device out
    .\deploy\push.ps1 clear-entries   before handover: clear what was entered while testing,
                                 keep the set-up; asks you to type CLEAR
    .\deploy\push.ps1 status     how the server is doing
    .\deploy\push.ps1 ssh        open a terminal on the server

  "setup" and "deploy" run the tests first and stop if any fail. -SkipTests skips that.
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet('setup', 'deploy', 'devices', 'user', 'password', 'clear-entries', 'status', 'ssh', 'help')]
    [string]$Action = 'help',
    [switch]$SkipTests,
    # Only builds the upload and says where it is; nothing is sent. For checking.
    [switch]$PackOnly,
    [string]$SecretsDir = $env:RIDGE_SECRETS_DIR
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Secrets = Join-Path $Root 'secrets'
if ($SecretsDir) { $Secrets = $SecretsDir }
$SettingsFile = Join-Path $PSScriptRoot 'settings.conf'
$RemoteBundle = '/root/ridge-bundle'
$RemoteKey = '/root/ridge-backup-private-key.txt'
$SshOptions = @('-o', 'StrictHostKeyChecking=accept-new', '-o', 'ConnectTimeout=20')

function Say([string]$Message) {
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Stop-With([string]$Message) {
    Write-Host ""
    Write-Host "STOPPED: $Message" -ForegroundColor Red
    exit 1
}

function Read-Settings {
    if (-not (Test-Path $SettingsFile)) {
        Stop-With "deploy\settings.conf does not exist yet. Copy deploy\settings.example.conf to deploy\settings.conf and fill it in."
    }
    $values = @{}
    foreach ($line in [System.IO.File]::ReadAllLines($SettingsFile)) {
        if ($line -match '^\s*(#.*)?$') { continue }
        if ($line -notmatch '^\s*([A-Z][A-Z0-9_]*)\s*=(.*)$') { Stop-With "Cannot read this line of settings.conf: $line" }
        $values[$Matches[1]] = $Matches[2].Trim().Trim('"').Trim("'")
    }
    if (-not $values['SERVER'] -or $values['SERVER'] -eq '203.0.113.10') {
        Stop-With "SERVER in deploy\settings.conf is not set. Put the droplet's IP address there."
    }
    if ($values['SERVER'] -notmatch '^[A-Za-z0-9.:-]+$') { Stop-With "SERVER in deploy\settings.conf should be just an IP address." }
    if (-not $values['DOMAIN'] -or $values['DOMAIN'] -eq 'books.example.ca') {
        Stop-With "DOMAIN in deploy\settings.conf is still the example. Put your own address there."
    }
    return $values
}

function Invoke-Checked([string]$What, [scriptblock]$Command) {
    & $Command
    if ($LASTEXITCODE -ne 0) { Stop-With "$What did not finish (see above)." }
}

function Test-BeforeSending {
    $lock = Join-Path $PSScriptRoot 'server\requirements.lock'
    $wanted = Join-Path $Root 'requirements.txt'
    if (-not (Test-Path $lock)) { Stop-With "deploy\server\requirements.lock is missing. Make it with: python deploy\make-lock.py" }
    # The lock records which requirements.txt it was made from. Contents are compared,
    # not file dates, because git does not keep dates.
    $text = [System.IO.File]::ReadAllText($wanted).Replace("`r`n", "`n")
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $now = -join ($sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($text)) | ForEach-Object { $_.ToString('x2') })
    $sha.Dispose()
    $made = Select-String -Path $lock -Pattern '^# requirements\.txt sha256: ([0-9a-f]{64})\s*$' | Select-Object -First 1
    if (-not $made -or $made.Matches[0].Groups[1].Value -ne $now) {
        Stop-With "requirements.txt has changed since the lock was made. Run the tests, then: python deploy\make-lock.py"
    }
    if ($SkipTests) {
        Write-Host "Tests skipped, as asked." -ForegroundColor Yellow
        return
    }
    Say "Running the tests before anything is sent"
    Push-Location $Root
    try { Invoke-Checked "The tests" { python -m pytest -q tests } }
    finally { Pop-Location }
}

function New-Bundle([string[]]$Parts) {
    # Parts: 'app', 'settings', 'devices'. The server scripts always go.
    $staging = Join-Path ([System.IO.Path]::GetTempPath()) ("ridge-bundle-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $staging | Out-Null
    Copy-Item -Recurse (Join-Path $PSScriptRoot 'server') (Join-Path $staging 'server')

    if ($Parts -contains 'app') {
        Copy-Item -Recurse (Join-Path $Root 'app') (Join-Path $staging 'app')
        Get-ChildItem -Path (Join-Path $staging 'app') -Recurse -Directory -Filter '__pycache__' |
            Remove-Item -Recurse -Force
    }
    if ($Parts -contains 'settings') {
        Copy-Item $SettingsFile (Join-Path $staging 'settings.conf')
    }
    if ($Parts -contains 'devices') {
        $authority = Join-Path $Secrets 'ca\ca.crt'
        $allowed = @(Get-ChildItem -Path (Join-Path $Secrets 'allowed') -Filter '*.pem' -ErrorAction SilentlyContinue)
        if (-not (Test-Path $authority) -or $allowed.Count -eq 0) {
            Stop-With 'No device certificates yet. Make the first with:  .\deploy\device-cert.ps1 new "Office laptop"'
        }
        New-Item -ItemType Directory -Path (Join-Path $staging 'devices\allowed') -Force | Out-Null
        Copy-Item $authority (Join-Path $staging 'devices\ca.crt')
        $allowed | Copy-Item -Destination (Join-Path $staging 'devices\allowed')
        Write-Host ("Devices in this upload: " + (($allowed | ForEach-Object { $_.BaseName }) -join ', '))
    }

    # Windows' own tar: the one that comes with Git reads "V:" as the name of another computer.
    $tar = Join-Path $env:SystemRoot 'System32\tar.exe'
    if (-not (Test-Path $tar)) { Stop-With "tar.exe was not found in Windows\System32. It is part of Windows 10 and 11." }
    $bundle = "$staging.tgz"
    Invoke-Checked "Packing the upload" { & $tar -czf $bundle -C $staging . }
    Remove-Item -Recurse -Force $staging
    return $bundle
}

function Send-AndRun([string]$Bundle, [string]$Script, [string]$Server) {
    $target = "root@$Server"
    Say "Uploading to $Server"
    Invoke-Checked "The upload" { & scp @SshOptions $Bundle "${target}:$RemoteBundle.tgz" }
    Remove-Item $Bundle -Force

    # Unpack, make sure no file kept Windows line endings, run, and leave nothing behind:
    # the upload can hold settings.conf, which has the backup bucket's key in it.
    $remote = @(
        "rm -rf $RemoteBundle && mkdir -p $RemoteBundle",
        "tar -xzf $RemoteBundle.tgz -C $RemoteBundle && rm -f $RemoteBundle.tgz",
        "find $RemoteBundle/server -type f -exec sed -i 's/\r`$//' {} +",
        "if [ -f $RemoteBundle/settings.conf ]; then sed -i 's/\r`$//' $RemoteBundle/settings.conf; fi",
        "bash $RemoteBundle/server/$Script; result=`$?",
        "rm -rf $RemoteBundle",
        "exit `$result"
    ) -join '; '
    & ssh @SshOptions $target $remote
    if ($LASTEXITCODE -ne 0) { Stop-With "The server reported a problem (see above). Nothing further was done." }
}

function Get-BackupKey([string]$Server) {
    # A first setup with backups makes a key pair on the server. The private half is
    # brought here and removed from the server, so the server cannot read its own backups.
    $target = "root@$Server"
    & ssh @SshOptions $target "test -s $RemoteKey"
    if ($LASTEXITCODE -ne 0) { return }
    Say "Collecting the new backup key"
    New-Item -ItemType Directory -Force -Path $Secrets | Out-Null
    $local = Join-Path $Secrets 'backup-private-key.txt'
    if (Test-Path $local) {
        $local = Join-Path $Secrets ("backup-private-key-" + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.txt')
    }
    Invoke-Checked "Copying the backup key" { & scp @SshOptions "${target}:$RemoteKey" $local }
    if (-not (Select-String -Path $local -Pattern 'AGE-SECRET-KEY-' -Quiet)) {
        Stop-With "The file that arrived is not a backup key. It was left on the server at $RemoteKey."
    }
    Invoke-Checked "Removing the key from the server" { & ssh @SshOptions $target "shred -u $RemoteKey" }
    Write-Host "The backup key is now ONLY here: $local" -ForegroundColor Yellow
    Write-Host "Copy it into your password manager today. Without it the nightly backups cannot be opened."
}

if ($Action -eq 'help') {
    Get-Help $PSCommandPath
    exit 0
}

foreach ($tool in @('ssh', 'scp')) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        Stop-With "$tool was not found. Turn on 'OpenSSH Client' in Windows Settings > System > Optional features."
    }
}

if ($PackOnly) {
    $parts = switch ($Action) {
        'setup' { @('app', 'settings', 'devices') }
        'deploy' { @('app') }
        'devices' { @('devices') }
        default { Stop-With "-PackOnly goes with setup, deploy or devices." }
    }
    if ($parts -contains 'settings' -and -not (Test-Path $SettingsFile)) { $parts = @($parts | Where-Object { $_ -ne 'settings' }) }
    $made = New-Bundle $parts
    Write-Host "Packed, not sent: $made"
    exit 0
}

$settings = Read-Settings
$server = $settings['SERVER']

switch ($Action) {
    'setup' {
        Test-BeforeSending
        Say "Packing the app, the settings and the list of allowed devices"
        $bundle = New-Bundle @('app', 'settings', 'devices')
        Send-AndRun $bundle 'setup.sh' $server
        Get-BackupKey $server
        Say "Setup finished: https://$($settings['DOMAIN'])"
    }
    'deploy' {
        Test-BeforeSending
        Say "Packing the app"
        $bundle = New-Bundle @('app')
        Send-AndRun $bundle 'release.sh' $server
        Say "The new version is live: https://$($settings['DOMAIN'])"
    }
    'devices' {
        Say "Packing the list of allowed devices"
        $bundle = New-Bundle @('devices')
        Send-AndRun $bundle 'devices.sh' $server
    }
    'user' { & ssh @SshOptions -t "root@$server" 'ridge init-user' }
    'password' { & ssh @SshOptions -t "root@$server" 'ridge set-password' }
    'clear-entries' { & ssh @SshOptions -t "root@$server" 'ridge clear-entries' }
    'status' { & ssh @SshOptions "root@$server" 'ridge status' }
    'ssh' { & ssh @SshOptions "root@$server" }
}
