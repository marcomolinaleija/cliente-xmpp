[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$PackagePath,
    [string]$DistroName = "WhatsAppCAN-Bridge",
    [string]$InstallLocation = (Join-Path $env:LOCALAPPDATA "WhatsAppCAN\WSL"),
    [string]$ConnectionFile = (Join-Path $env:LOCALAPPDATA "WhatsAppCAN\bridge-connection.json"),
    [string]$CaCertificateFile = (Join-Path $env:LOCALAPPDATA "WhatsAppCAN\bridge-ca.crt"),
    [string]$MigrationBackupDirectory = (Join-Path $env:LOCALAPPDATA "WhatsAppCAN\migration-backups"),
    [string]$ExpectedPackageSha256 = "",
    [string]$ExpectedApplianceVersion = "",
    [switch]$Resume,
    [switch]$InstallOrResume,
    [string]$LogPath = "",
    # Only the Windows installer passes this, after the user confirmed it.
    [switch]$RemoveOrphanedDistribution
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$minimumWslVersion = [Version]"2.4.4.0"

# The Windows installer runs this script hidden; a log is the only way to see why it failed.
$script:LogEnabled = $false
if ($LogPath) {
    try {
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $LogPath) | Out-Null
        Start-Transcript -LiteralPath $LogPath -Append -Force | Out-Null
        $script:LogEnabled = $true
        Write-Host "Configuración del puente local de WhatsApp CAN - $(Get-Date -Format o)"
        Write-Host "Windows $([Environment]::OSVersion.Version); PowerShell $($PSVersionTable.PSVersion)"
    }
    catch {
        Write-Warning "No se pudo abrir el registro de instalación: $($_.Exception.Message)"
    }
}

$script:NativeTail = [Collections.Generic.List[string]]::new()

function Get-InstallFailure {
    # Maps a failure to a stable exit code and a hint; the Windows installer shows the
    # same hint for each code. Order matters: the script's own message is the most precise.
    param(
        [string]$Message = "",
        [string[]]$NativeOutput = @()
    )

    $native = ($NativeOutput -join "`n")
    $rules = @(
        @{ Code = 10; Source = $Message; Pattern = 'puerto local \d+'
           Cause = 'Otro programa ya usa un puerto que necesita el puente (5222, 5280, 8080 u 8766).'
           Action = 'Cierra ese programa (otro servidor XMPP, Docker o un servidor web en el puerto 8080) y vuelve a ejecutar el instalador.' },
        @{ Code = 11; Source = $Message; Pattern = 'carpeta (de instalación|temporal de la nueva distribución|de rollback) (no está vacía|ya existe)'
           Cause = 'Quedaron archivos de un intento anterior en la carpeta del puente local.'
           Action = 'Si "wsl -l -v" no muestra WhatsAppCAN-Bridge, cambia el nombre de la carpeta indicada en el registro y vuelve a ejecutar el instalador. No la borres hasta confirmar que no la necesitas.' },
        @{ Code = 15; Source = $Message; Pattern = 'SHA-256|extensión \.wsl|versión del paquete'
           Cause = 'El paquete descargado del puente está incompleto o no es el esperado.'
           Action = 'Vuelve a ejecutar el instalador para descargarlo de nuevo.' },
        @{ Code = 19; Source = $Message; Pattern = 'registrada pero su disco no existe'
           Cause = 'WSL conserva el registro de un puente local anterior cuyo disco ya no existe.'
           Action = 'Vuelve a ejecutar el instalador y acepta quitar ese registro; no contiene datos recuperables.' },
        @{ Code = 16; Source = $Message; Pattern = 'versión anterior|No se pudo leer la versión del appliance instalado|Ya existe una distribución llamada'
           Cause = 'Ya hay un puente local instalado que el instalador no puede reemplazar automáticamente.'
           Action = 'Usa el actualizador del puente local o comparte este registro para revisarlo; no se borró nada.' },
        @{ Code = 17; Source = $Message; Pattern = 'instalación o migración activa|migración pendiente|journal de migración'
           Cause = 'Hay otra instalación o una migración anterior sin terminar.'
           Action = 'Espera a que termine o reinicia Windows y vuelve a ejecutar el instalador; retomará la migración.' },
        @{ Code = 14; Source = "$Message`n$native"; Pattern = '0x80070070|espacio suficiente|not enough space|No space left|ENOSPC'
           Cause = 'No hay espacio suficiente en el disco.'
           Action = 'Libera al menos 4 GB en la unidad de Windows y vuelve a ejecutar el instalador.' },
        @{ Code = 12; Source = "$Message`n$native"; Pattern = '0x80370102|0x8037010[0-9a-f]|0x80370114|HCS_E_HYPERV|virtualiza|Virtual Machine Platform|Plataforma de máquina virtual'
           Cause = 'La virtualización no está disponible para WSL2.'
           Action = 'Activa la virtualización en la BIOS/UEFI y la característica "Plataforma de máquina virtual", ejecuta "wsl --install --no-distribution", reinicia Windows y vuelve a intentarlo.' },
        @{ Code = 13; Source = "$Message`n$native"; Pattern = 'Se requiere WSL|WSL no está instalado|0x8007019e|0x800701bc|wsl --update'
           Cause = 'WSL no está instalado o está desactualizado.'
           Action = 'Ejecuta "wsl --update" (o "wsl --install --no-distribution"), reinicia Windows y vuelve a ejecutar el instalador.' },
        @{ Code = 18; Source = $Message; Pattern = 'no confirmó la versión|configuración local del cliente|CA local'
           Cause = 'El puente se instaló, pero sus servicios no terminaron de configurarse.'
           Action = 'Vuelve a ejecutar el instalador: retoma la configuración sin borrar datos. Si se repite, comparte este registro.' }
    )
    foreach ($rule in $rules) {
        if ($rule.Source -match $rule.Pattern) {
            return [pscustomobject]@{ Code = $rule.Code; Cause = $rule.Cause; Action = $rule.Action }
        }
    }
    return [pscustomobject]@{
        Code = 1
        Cause = 'No se reconoció la causa.'
        Action = 'Comparte este registro para revisarlo; el instalador puede volver a intentarlo sin borrar datos.'
    }
}

trap {
    $failure = Get-InstallFailure -Message $_.Exception.Message -NativeOutput @($script:NativeTail)
    if ($script:LogEnabled) {
        Write-Host "ERROR: $($_.Exception.Message)"
        Write-Host $_.ScriptStackTrace
        Write-Host "POSIBLE CAUSA ($($failure.Code)): $($failure.Cause)"
        Write-Host "QUÉ HACER: $($failure.Action)"
        try { Stop-Transcript | Out-Null } catch { }
    }
    else {
        Write-Warning "$($failure.Cause) $($failure.Action)"
    }
    [Console]::Error.WriteLine($_.Exception.Message)
    exit $failure.Code
}

function Write-NativeLine {
    param($Line)

    $text = if ($Line -is [Management.Automation.ErrorRecord]) { $Line.Exception.Message } else { [string]$Line }
    $text = ($text -replace "`0", "").TrimEnd()
    if (-not $text) {
        return
    }
    # Native output goes to the log; never let a credential reach it.
    if ($text -match '(?i)password|contraseña|secret|BEGIN [A-Z ]*PRIVATE KEY') {
        $text = "[línea omitida del registro: puede contener credenciales]"
    }
    if (Test-Path variable:script:NativeTail) {
        $script:NativeTail.Add($text)
        if ($script:NativeTail.Count -gt 60) { $script:NativeTail.RemoveAt(0) }
    }
    Write-Host $text
}

function Invoke-Native {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$Arguments
    )

    # Route output through the host so the transcript records it. Windows PowerShell
    # turns redirected stderr into errors, which must not abort under "Stop".
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $FilePath @Arguments 2>&1 | ForEach-Object { Write-NativeLine $_ }
        $exitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousPreference
    }
    if ($exitCode -ne 0) {
        throw "El comando '$FilePath $($Arguments -join ' ')' terminó con código $exitCode."
    }
}

function Get-WslVersion {
    $text = ((& wsl.exe --version | Out-String) -replace "`0", "")
    if ($LASTEXITCODE -ne 0 -or $text -notmatch '(\d+\.\d+\.\d+\.\d+)') {
        throw "WSL no está instalado o no expone una versión compatible."
    }
    return [Version]$Matches[1]
}

function Find-OrphanedDistributionDisk {
    # A registration is orphaned when WSL still lists it but its virtual disk is gone:
    # it cannot start and holds no recoverable data. Returns the missing disk path or "".
    param(
        [Parameter(Mandatory = $true)][string]$Distribution,
        [object[]]$Registrations = @()
    )

    foreach ($entry in $Registrations) {
        if ([string]$entry.DistributionName -ne $Distribution) {
            continue
        }
        $basePath = ([string]$entry.BasePath) -replace '^\\\\\?\\', ''
        if (-not $basePath) {
            return ""
        }
        $diskName = if ($entry.PSObject.Properties['VhdFileName'] -and $entry.VhdFileName) { [string]$entry.VhdFileName } else { "ext4.vhdx" }
        $disk = Join-Path $basePath $diskName
        if (Test-Path -LiteralPath $disk -PathType Leaf) {
            return ""
        }
        return $disk
    }
    return ""
}

function Get-WslRegistrations {
    $root = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss"
    if (-not (Test-Path -LiteralPath $root)) {
        return @()
    }
    return @(Get-ChildItem -LiteralPath $root | ForEach-Object {
        Get-ItemProperty -LiteralPath $_.PSPath
    })
}

function Get-WslDistributionNames {
    $names = & wsl.exe --list --quiet
    if ($LASTEXITCODE -ne 0) {
        throw "No se pudo consultar la lista de distribuciones WSL."
    }
    return @($names | ForEach-Object { ($_ -replace "`0", "").Trim() } | Where-Object { $_ })
}

function Test-LocalTcpPort {
    param([Parameter(Mandatory = $true)][int]$Port)

    $client = [Net.Sockets.TcpClient]::new()
    try {
        $connection = $client.ConnectAsync("127.0.0.1", $Port)
        if (-not $connection.Wait(500)) {
            return $false
        }
        return $client.Connected
    }
    catch {
        return $false
    }
    finally {
        $client.Dispose()
    }
}

function Protect-LocalFile {
    param([Parameter(Mandatory = $true)][string]$Path)

    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    Invoke-Native icacls.exe @($Path, "/inheritance:r", "/grant:r", "${identity}:(F)")
}

function Write-ProtectedChecksum {
    param([Parameter(Mandatory = $true)][string]$Path)

    $hash = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
    $checksumPath = "$Path.sha256"
    [IO.File]::WriteAllText(
        $checksumPath,
        "$hash  $([IO.Path]::GetFileName($Path))`n",
        [Text.UTF8Encoding]::new($false)
    )
    Protect-LocalFile -Path $Path
    Protect-LocalFile -Path $checksumPath
}

function Assert-BackupIntegrity {
    param([Parameter(Mandatory = $true)][string]$Path)

    $checksumPath = "$Path.sha256"
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf) -or
        -not (Test-Path -LiteralPath $checksumPath -PathType Leaf)) {
        throw "El respaldo de migración está incompleto: $Path"
    }
    $expected = ((Get-Content -LiteralPath $checksumPath -Raw).Trim() -split '\s+')[0].ToLowerInvariant()
    $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($expected -notmatch '^[0-9a-f]{64}$' -or $actual -ne $expected) {
        throw "El respaldo de migración no coincide con su SHA-256: $Path"
    }
}

function Convert-ToWslPath {
    param(
        [Parameter(Mandatory = $true)][string]$Distribution,
        [Parameter(Mandatory = $true)][string]$WindowsPath
    )

    $null = $Distribution
    $fullPath = [IO.Path]::GetFullPath($WindowsPath)
    if ($fullPath -notmatch '^([A-Za-z]):\\(.*)$') {
        throw "La ruta de respaldo debe estar en una unidad local de Windows."
    }
    $drive = $Matches[1].ToLowerInvariant()
    $relative = $Matches[2] -replace '\\', '/'
    return "/mnt/$drive/$relative"
}

function Test-ModernAppliance {
    param([Parameter(Mandatory = $true)][string]$Distribution)

    & wsl.exe -d $Distribution -u root -- test -x /usr/local/libexec/whatsapp-can-bridge-image
    if ($LASTEXITCODE -ne 0) {
        return $false
    }
    & wsl.exe -d $Distribution -u root -- grep -Fq 'http_file_share' /opt/whatsapp-can-bridge/templates/prosody.cfg.lua.in
    return $LASTEXITCODE -eq 0
}

function Convert-ApplianceVersion {
    param([Parameter(Mandatory = $true)][string]$Value)
    if ($Value -notmatch '^\d+\.\d+\.\d+(-dev)?$') {
        throw "La versión del appliance no es válida: $Value"
    }
    return [Version]($Value -replace '-dev$', '')
}

function Enter-ApplianceMigrationLock {
    param([Parameter(Mandatory = $true)][string]$Distribution)
    $mutex = [Threading.Mutex]::new($false, "Local\WhatsAppCAN-Appliance-$($Distribution.ToLowerInvariant())")
    try {
        $owned = $false
        try { $owned = $mutex.WaitOne(0) }
        catch [Threading.AbandonedMutexException] { $owned = $true }
        if (-not $owned) { throw 'Ya hay una instalación o migración activa para esta distribución.' }
        return $mutex
    }
    catch { $mutex.Dispose(); throw }
}

function Get-InstalledApplianceVersion {
    param([Parameter(Mandatory = $true)][string]$Distribution)
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $lines = @(& wsl.exe -d $Distribution -u root -- cat /opt/whatsapp-can-bridge/version.json 2>&1)
        $exitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousPreference
    }
    $json = (@($lines | Where-Object { $_ -isnot [Management.Automation.ErrorRecord] }) | Out-String).Trim()
    if ($exitCode -ne 0 -or -not $json) {
        # WSL explains why it could not start the distribution; keep that in the log.
        foreach ($line in $lines) { Write-NativeLine $line }
        throw "No se pudo leer la versión del appliance instalado; no se reemplazará."
    }
    return Convert-ApplianceVersion -Value ([string]($json | ConvertFrom-Json).appliance_version)
}

function Get-PackageApplianceVersion {
    param([Parameter(Mandatory = $true)][string]$Path)
    # Inspect the package itself, not the version of the installer checkout.
    $json = (& tar.exe -xOf $Path --include 'opt/whatsapp-can-bridge/version.json' --include './opt/whatsapp-can-bridge/version.json' | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $json) {
        throw "No se pudo comprobar la versión del paquete WSL."
    }
    return Convert-ApplianceVersion -Value ([string]($json | ConvertFrom-Json).appliance_version)
}

function Test-TargetAppliance {
    param(
        [Parameter(Mandatory = $true)][string]$Distribution,
        [Parameter(Mandatory = $true)][Version]$TargetVersion
    )
    if ((Get-InstalledApplianceVersion -Distribution $Distribution) -ne $TargetVersion) { return $false }
    if ($TargetVersion -lt [Version]'1.1.0') {
        & wsl.exe -d $Distribution -u root -- test -x /usr/local/sbin/whatsapp-can-bridge
        return $LASTEXITCODE -eq 0
    }
    if (-not (Test-ModernAppliance -Distribution $Distribution)) { return $false }
    if ($TargetVersion -ge [Version]'1.2.0') {
        & wsl.exe -d $Distribution -u root -- test -x /usr/local/libexec/whatsapp-can-bridge-voice
        if ($LASTEXITCODE -ne 0) { return $false }
        & wsl.exe -d $Distribution -u root -- /usr/local/libexec/whatsapp-can-bridge-voice required
        return $LASTEXITCODE -eq 0
    }
    return $true
}

function Write-MigrationJournal {
    param(
        [Parameter(Mandatory = $true)][string]$JournalPath,
        [Parameter(Mandatory = $true)][System.Collections.IDictionary]$Journal
    )

    $temporary = "$JournalPath.tmp"
    [IO.File]::WriteAllText(
        $temporary,
        (($Journal | ConvertTo-Json -Compress) + "`n"),
        [Text.UTF8Encoding]::new($false)
    )
    Move-Item -LiteralPath $temporary -Destination $JournalPath -Force
    Protect-LocalFile -Path $JournalPath
}

function Restore-LegacyBackup {
    param(
        [Parameter(Mandatory = $true)][string]$Distribution,
        [Parameter(Mandatory = $true)][string]$BackupPath,
        [Parameter(Mandatory = $true)][string]$RestoreLocation
    )

    Assert-BackupIntegrity -Path $BackupPath
    if (Test-Path -LiteralPath $RestoreLocation) {
        if (@(Get-ChildItem -LiteralPath $RestoreLocation -Force).Count -gt 0) {
            throw "La carpeta de rollback no está vacía: $RestoreLocation"
        }
    }
    $known = Get-WslDistributionNames
    if ($known -contains $Distribution) {
        # A candidate may already have received messages. Keep its whole current
        # state before replacing it; never discard it on an automatic rollback.
        $failedBackup = Join-Path (Split-Path -Parent $BackupPath) ("candidate-$([Guid]::NewGuid().ToString('N').Substring(0,12)).tar.gz")
        & wsl.exe -d $Distribution -u root -- /usr/local/sbin/whatsapp-can-bridge stop | Out-Null
        Invoke-Native wsl.exe @('--terminate', $Distribution)
        Invoke-Native wsl.exe @('--export', $Distribution, $failedBackup, '--format', 'tar.gz')
        Write-ProtectedChecksum -Path $failedBackup
        Assert-BackupIntegrity -Path $failedBackup
        Write-Warning "Estado de la candidata conservado antes del rollback: $failedBackup"
        Invoke-Native wsl.exe @("--unregister", $Distribution)
    }
    if (Test-Path -LiteralPath $RestoreLocation) {
        $items = @(Get-ChildItem -LiteralPath $RestoreLocation -Force)
        if ($items.Count -gt 0) {
            throw "La carpeta de rollback no está vacía: $RestoreLocation"
        }
    }
    else {
        New-Item -ItemType Directory -Path $RestoreLocation -Force | Out-Null
    }
    Invoke-Native wsl.exe @("--import", $Distribution, $RestoreLocation, $BackupPath, "--version", "2")
    Invoke-Native wsl.exe @(
        "-d", $Distribution, "-u", "root", "--",
        "/usr/local/sbin/whatsapp-can-bridge", "start"
    )
}

function Recover-InterruptedMigration {
    param(
        [Parameter(Mandatory = $true)][string]$JournalPath,
        [Parameter(Mandatory = $true)][string]$Distribution,
        [Parameter(Mandatory = $true)][string]$FallbackInstallLocation
    )

    if (-not (Test-Path -LiteralPath $JournalPath -PathType Leaf)) {
        return
    }
    $journal = Get-Content -LiteralPath $JournalPath -Raw | ConvertFrom-Json
    if ($journal.schema_version -ne 1 -or
        [string]$journal.phase -notin @('backup_ready', 'replacing', 'restoring_state', 'validating')) {
        throw 'El journal de migración no tiene un esquema o fase compatibles.'
    }
    if ([string]$journal.distro_name -cne $Distribution) {
        throw "Existe una migración pendiente para otra distribución: $($journal.distro_name)"
    }
    if ([string]$journal.phase -eq "backup_ready" -and
        (Get-WslDistributionNames) -contains $Distribution) {
        Invoke-Native wsl.exe @(
            "-d", $Distribution, "-u", "root", "--",
            "/usr/local/sbin/whatsapp-can-bridge", "start"
        )
        Remove-Item -LiteralPath $JournalPath -Force
        return
    }

    $backupPath = [IO.Path]::GetFullPath([string]$journal.full_backup)
    $backupRoot = [IO.Path]::GetFullPath($MigrationBackupDirectory).TrimEnd('\') + '\'
    if (-not $backupPath.StartsWith($backupRoot, [StringComparison]::OrdinalIgnoreCase)) {
        throw "El journal de migración apunta fuera de la carpeta de respaldos."
    }
    $restoreLocation = "$([IO.Path]::GetFullPath($FallbackInstallLocation))-rollback-$([DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss'))"
    $restoreParameters = @{
        Distribution = $Distribution
        BackupPath = $backupPath
        RestoreLocation = $restoreLocation
    }
    Restore-LegacyBackup @restoreParameters
    Remove-Item -LiteralPath $JournalPath -Force
    Write-Host "Se restauró automáticamente la distribución anterior tras una migración interrumpida."
}

function Invoke-LegacyMigration {
    param(
        [Parameter(Mandatory = $true)][string]$Distribution,
        [Parameter(Mandatory = $true)][string]$NewPackage,
        [Parameter(Mandatory = $true)][string]$BaseInstallLocation,
        [Parameter(Mandatory = $true)][string]$BackupDirectory,
        [Parameter(Mandatory = $true)][string]$JournalPath,
        [Parameter(Mandatory = $true)][Version]$TargetVersion
    )

    $stamp = [DateTime]::UtcNow.ToString("yyyyMMdd-HHmmss") + '-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
    $backupBase = Join-Path $BackupDirectory "$Distribution-before-$TargetVersion-$stamp"
    $stateBackup = "$backupBase-state.tar.gz"
    $fullBackup = "$backupBase-full.tar.gz"
    $imageBackup = "$backupBase-image.oci"
    $savedImage = $null
    $migrationImageTag = "localhost/whatsapp-can-migration:$([Guid]::NewGuid().ToString('N'))"
    $targetInstallLocation = "$([IO.Path]::GetFullPath($BaseInstallLocation))-upgrade-$stamp"
    $oldWasUnregistered = $false
    $journal = [ordered]@{
        schema_version = 1
        distro_name = $Distribution
        phase = "creating_backups"
        full_backup = $fullBackup
        state_backup = $stateBackup
        target_location = $targetInstallLocation
        created_at = [DateTime]::UtcNow.ToString("o")
    }

    New-Item -ItemType Directory -Path $BackupDirectory -Force | Out-Null
    Write-Host "Se actualizará la distribución a $TargetVersion conservando la sesión y respaldando la imagen activa."
    try {
        Invoke-Native wsl.exe @(
            "-d", $Distribution, "-u", "root", "--",
            "/usr/local/sbin/whatsapp-can-bridge", "stop"
        )
        & wsl.exe -d $Distribution -u root -- test -f /etc/whatsapp-can-bridge/bridge-image.json
        if ($LASTEXITCODE -notin @(0, 1)) { throw 'No se pudo consultar la configuración de imagen activa.' }
        if ($LASTEXITCODE -eq 0) {
            $imageJson = (& wsl.exe -d $Distribution -u root -- cat /etc/whatsapp-can-bridge/bridge-image.json | Out-String).Trim()
            if ($LASTEXITCODE -ne 0) { throw "No se pudo leer la imagen activa." }
            $savedImage = $imageJson | ConvertFrom-Json
            if ($savedImage.schema_version -ne 1 -or
                [string]$savedImage.image -notmatch '^ghcr\.io/(can-apps|marcomolinaleija)/cliente-xmpp-bridge:v[1-9][0-9]*$' -or
                [string]$savedImage.digest -notmatch '^sha256:[0-9a-f]{64}$' -or
                [string]$savedImage.image_id -notmatch '^sha256:[0-9a-f]{64}$') {
                throw "La identidad de imagen activa no es válida; se conserva la distribución anterior."
            }
            $imageWslPath = Convert-ToWslPath -Distribution $Distribution -WindowsPath $imageBackup
            Invoke-Native wsl.exe @('-d', $Distribution, '-u', 'root', '--', 'podman', 'tag', [string]$savedImage.image_id, $migrationImageTag)
            Invoke-Native wsl.exe @('-d', $Distribution, '-u', 'root', '--', 'podman', 'save', '--format', 'oci-archive', '-o', $imageWslPath, $migrationImageTag)
            Write-ProtectedChecksum -Path $imageBackup
            Assert-BackupIntegrity -Path $imageBackup
        }
        $stateWslPath = Convert-ToWslPath -Distribution $Distribution -WindowsPath $stateBackup
        Invoke-Native wsl.exe @(
            "-d", $Distribution, "-u", "root", "--", "tar",
            "--numeric-owner", "--exclude=var/lib/prosody/prosody.sock",
            "-C", "/", "-czf", $stateWslPath,
            "etc/whatsapp-can-bridge",
            "var/lib/whatsapp-can-bridge/slidge",
            "var/lib/whatsapp-can-bridge/attachments",
            "var/lib/prosody"
        )
        Write-ProtectedChecksum -Path $stateBackup
        Invoke-Native wsl.exe @("--terminate", $Distribution)
        Invoke-Native wsl.exe @("--export", $Distribution, $fullBackup, "--format", "tar.gz")
        Write-ProtectedChecksum -Path $fullBackup
        Assert-BackupIntegrity -Path $stateBackup
        Assert-BackupIntegrity -Path $fullBackup

        $journal["phase"] = "backup_ready"
        Write-MigrationJournal -JournalPath $JournalPath -Journal $journal
        foreach ($requiredPort in 5222, 5280, 8080) {
            if (Test-LocalTcpPort -Port $requiredPort) {
                throw "El puerto local $requiredPort sigue ocupado después de detener el puente anterior."
            }
        }

        $journal["phase"] = "replacing"
        Write-MigrationJournal -JournalPath $JournalPath -Journal $journal
        Invoke-Native wsl.exe @("--unregister", $Distribution)
        $oldWasUnregistered = $true
        if (Test-Path -LiteralPath $targetInstallLocation) {
            throw "La carpeta temporal de la nueva distribución ya existe: $targetInstallLocation"
        }
        New-Item -ItemType Directory -Path $targetInstallLocation -Force | Out-Null
        Invoke-Native wsl.exe @(
            "--install", "--from-file", $NewPackage, "--name", $Distribution,
            "--location", $targetInstallLocation, "--no-launch"
        )
        $journal["phase"] = "restoring_state"
        Write-MigrationJournal -JournalPath $JournalPath -Journal $journal

        & wsl.exe -d $Distribution -u root -- systemctl stop whatsapp-can-slidge.service nginx.service prosody.service | Out-Null
        $stateWslPath = Convert-ToWslPath -Distribution $Distribution -WindowsPath $stateBackup
        Invoke-Native wsl.exe @(
            "-d", $Distribution, "-u", "root", "--", "tar",
            "--numeric-owner", "-C", "/", "-xzf", $stateWslPath
        )
        if ($null -ne $savedImage) {
            Assert-BackupIntegrity -Path $imageBackup
            $imageWslPath = Convert-ToWslPath -Distribution $Distribution -WindowsPath $imageBackup
            Invoke-Native wsl.exe @('-d', $Distribution, '-u', 'root', '--', 'podman', 'load', '-i', $imageWslPath)
            # OCI import can normalize the local ID; preserve tag/digest and bind the loaded ID.
            Invoke-Native wsl.exe @('-d', $Distribution, '-u', 'root', '--',
                '/usr/local/libexec/whatsapp-can-bridge-image', 'adopt-imported', $migrationImageTag)
        }
        if ($TargetVersion -ge [Version]'1.2.0') {
            # A newer bundled engine is part of the full-appliance upgrade;
            # retain equal/newer user images and keep the old image as rollback.
            Invoke-Native wsl.exe @('-d', $Distribution, '-u', 'root', '--',
                '/usr/local/libexec/whatsapp-can-bridge-image', 'prefer-bundled')
        }
        $journal["phase"] = "validating"
        Write-MigrationJournal -JournalPath $JournalPath -Journal $journal
        Invoke-Native wsl.exe @(
            "-d", $Distribution, "-u", "root", "--",
            "/usr/local/sbin/whatsapp-can-bridge", "configure"
        )
        if (-not (Test-TargetAppliance -Distribution $Distribution -TargetVersion $TargetVersion)) {
            throw "La distribución migrada no coincide con la versión o capacidades esperadas."
        }
        Invoke-Native wsl.exe @(
            "-d", $Distribution, "-u", "root", "--",
            "/usr/local/sbin/whatsapp-can-bridge", "smoke"
        )
        Remove-Item -LiteralPath $JournalPath -Force
        Write-Host "Migración a $TargetVersion completada; sesión y datos conservados, imagen anterior respaldada."
        Write-Host "Respaldo completo conservado en: $fullBackup"
    }
    catch {
        $migrationError = $_
        if (-not $oldWasUnregistered) {
            try {
                Invoke-Native wsl.exe @(
                    "-d", $Distribution, "-u", "root", "--",
                    "/usr/local/sbin/whatsapp-can-bridge", "start"
                )
            }
            catch {
                Write-Warning "No se pudo reiniciar la distribución anterior después del fallo previo al reemplazo."
            }
        }
        else {
            try {
                $rollbackLocation = "$([IO.Path]::GetFullPath($BaseInstallLocation))-rollback-$stamp"
                $rollbackParameters = @{
                    Distribution = $Distribution
                    BackupPath = $fullBackup
                    RestoreLocation = $rollbackLocation
                }
                Restore-LegacyBackup @rollbackParameters
                Remove-Item -LiteralPath $JournalPath -Force -ErrorAction SilentlyContinue
                Write-Warning "La migración falló y se restauró automáticamente la distribución anterior."
            }
            catch {
                Write-Warning "El rollback automático no terminó. El respaldo recuperable está en: $fullBackup"
            }
        }
        throw $migrationError
    }
}

$resolvedPackage = (Resolve-Path -LiteralPath $PackagePath).Path
if ([IO.Path]::GetExtension($resolvedPackage) -ne ".wsl") {
    throw "El paquete debe tener extensión .wsl."
}

$wslVersion = Get-WslVersion
if ($wslVersion -lt $minimumWslVersion) {
    throw "Se requiere WSL $minimumWslVersion o posterior; está instalada la versión $wslVersion."
}
if ($DistroName -notmatch '^[A-Za-z0-9._-]{1,64}$') {
    throw "El nombre de la distribución contiene caracteres no permitidos."
}
$applianceMigrationLock = Enter-ApplianceMigrationLock -Distribution $DistroName
try {
$resolvedMigrationBackupDirectory = [IO.Path]::GetFullPath($MigrationBackupDirectory)
New-Item -ItemType Directory -Path $resolvedMigrationBackupDirectory -Force | Out-Null
$migrationJournal = Join-Path $resolvedMigrationBackupDirectory "legacy-upgrade-journal.json"
$recoveryParameters = @{
    JournalPath = $migrationJournal
    Distribution = $DistroName
    FallbackInstallLocation = $InstallLocation
}
Recover-InterruptedMigration @recoveryParameters

$distroExists = (Get-WslDistributionNames) -contains $DistroName
if ($distroExists) {
    $orphanedDisk = Find-OrphanedDistributionDisk -Distribution $DistroName -Registrations (Get-WslRegistrations)
    if ($orphanedDisk) {
        if (-not $RemoveOrphanedDistribution) {
            throw "La distribución $DistroName está registrada pero su disco no existe: $orphanedDisk"
        }
        # Checked again here, not trusted from the first run: the disk is still missing.
        Write-Host "Quitando el registro de $DistroName, cuyo disco no existe ($orphanedDisk), con la confirmación del usuario..."
        Invoke-Native wsl.exe @("--unregister", $DistroName)
        $distroExists = (Get-WslDistributionNames) -contains $DistroName
        if ($distroExists) {
            throw "No se pudo quitar el registro de $DistroName."
        }
        Write-Host "Registro quitado; se continúa con una instalación nueva."
    }
}
if ($distroExists -and -not $Resume -and -not $InstallOrResume) {
    throw "Ya existe una distribución llamada $DistroName. Usa -Resume sólo para completar esa instalación."
}

$checksumPath = "$resolvedPackage.sha256"
$expectedHash = $ExpectedPackageSha256.Trim().ToLowerInvariant()
if ($expectedHash -and $expectedHash -notmatch '^[0-9a-f]{64}$') {
    throw "El SHA-256 esperado del paquete no tiene un formato válido."
}
if (-not $expectedHash -and (Test-Path -LiteralPath $checksumPath -PathType Leaf)) {
    $expectedHash = ((Get-Content -LiteralPath $checksumPath -Raw).Trim() -split '\s+')[0].ToLowerInvariant()
}
if ($expectedHash) {
    $actualHash = (Get-FileHash -LiteralPath $resolvedPackage -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualHash -ne $expectedHash) {
        throw "El paquete .wsl no coincide con el SHA-256 esperado."
    }
}

$targetVersion = Get-PackageApplianceVersion -Path $resolvedPackage
if ($ExpectedApplianceVersion -and
    $targetVersion -ne (Convert-ApplianceVersion -Value $ExpectedApplianceVersion)) {
    throw 'La versión del paquete no coincide con la entrega solicitada.'
}
$requiresMigration = $false
if ($distroExists) {
    $installedVersion = Get-InstalledApplianceVersion -Distribution $DistroName
    if ($installedVersion -gt $targetVersion) {
        throw "Se rechazó reemplazar el appliance $installedVersion por una versión anterior ($targetVersion)."
    }
    $requiresMigration = $installedVersion -lt $targetVersion -or
        -not (Test-TargetAppliance -Distribution $DistroName -TargetVersion $targetVersion)
}
if ($requiresMigration) {
    if (-not $expectedHash) {
        throw 'Una migración requiere el SHA-256 aprobado del paquete WSL.'
    }
    if (-not $InstallOrResume) {
        throw "La distribución instalada necesita migrarse; vuelve a ejecutar con -InstallOrResume."
    }
    $migrationParameters = @{
        Distribution = $DistroName
        NewPackage = $resolvedPackage
        BaseInstallLocation = $InstallLocation
        BackupDirectory = $resolvedMigrationBackupDirectory
        JournalPath = $migrationJournal
        TargetVersion = $targetVersion
    }
    Invoke-LegacyMigration @migrationParameters
    $distroExists = $true
}

if (-not $distroExists) {
    foreach ($requiredPort in 5222, 5280, 8080, 8766) {
        if (Test-LocalTcpPort -Port $requiredPort) {
            throw "El puerto local $requiredPort ya está en uso. Detén la otra instancia o servicio antes de instalar el puente."
        }
    }

    $resolvedInstallParent = [IO.Path]::GetFullPath((Split-Path -Parent $InstallLocation))
    New-Item -ItemType Directory -Force -Path $resolvedInstallParent | Out-Null
    if (Test-Path -LiteralPath $InstallLocation) {
        $existingItems = @(Get-ChildItem -LiteralPath $InstallLocation -Force)
        if ($existingItems.Count -gt 0) {
            throw "La carpeta de instalación no está vacía: $InstallLocation"
        }
    }
    else {
        New-Item -ItemType Directory -Path $InstallLocation | Out-Null
    }

    Write-Host "Instalando la distribución $DistroName..."
    Invoke-Native wsl.exe @("--install", "--from-file", $resolvedPackage, "--name", $DistroName, "--location", $InstallLocation, "--no-launch")
}
else {
    Write-Host "Reanudando la configuración de $DistroName sin reemplazar sus datos..."
}

try {
    Write-Host "Generando credenciales locales e iniciando servicios..."
    Invoke-Native wsl.exe @("-d", $DistroName, "-u", "root", "--", "/usr/local/sbin/whatsapp-can-bridge", "configure")
    if (-not (Test-TargetAppliance -Distribution $DistroName -TargetVersion $targetVersion)) {
        throw 'La instalación no confirmó la versión y las capacidades requeridas, incluida voz.'
    }

    $connectionJson = (& wsl.exe -d $DistroName -u root -- /usr/local/sbin/whatsapp-can-bridge connection --show-password | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $connectionJson) {
        throw "No se pudo obtener la configuración local del cliente."
    }
    try {
        $connection = $connectionJson | ConvertFrom-Json
    }
    catch {
        # The text holds the local password; keep it out of the error and the log.
        throw "La configuración local del cliente no tiene un formato válido."
    }
    $caCertificate = (& wsl.exe -d $DistroName -u root -- /usr/local/sbin/whatsapp-can-bridge ca-certificate | Out-String).Trim()
    if ($LASTEXITCODE -ne 0 -or $caCertificate -notmatch 'BEGIN CERTIFICATE') {
        throw "No se pudo exportar la CA local del appliance."
    }

    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $caDirectory = Split-Path -Parent $CaCertificateFile
    New-Item -ItemType Directory -Force -Path $caDirectory | Out-Null
    if (Test-Path -LiteralPath $CaCertificateFile) {
        Invoke-Native icacls.exe @($CaCertificateFile, "/grant:r", "${identity}:(F)")
    }
    [IO.File]::WriteAllText($CaCertificateFile, "$caCertificate`n", [Text.UTF8Encoding]::new($false))
    $connection | Add-Member -NotePropertyName ca_file -NotePropertyValue ([IO.Path]::GetFullPath($CaCertificateFile)) -Force
    $connectionJson = $connection | ConvertTo-Json -Compress

    $connectionDirectory = Split-Path -Parent $ConnectionFile
    New-Item -ItemType Directory -Force -Path $connectionDirectory | Out-Null
    [IO.File]::WriteAllText($ConnectionFile, "$connectionJson`n", [Text.UTF8Encoding]::new($false))

    Invoke-Native icacls.exe @($ConnectionFile, "/inheritance:r", "/grant:r", "${identity}:(F)")
    Invoke-Native icacls.exe @($CaCertificateFile, "/inheritance:r", "/grant:r", "${identity}:(R)")

    Write-Host "Instalación completada."
    Write-Host "Credenciales locales protegidas en: $ConnectionFile"
    Write-Host "CA local fijada en: $CaCertificateFile"
    Invoke-Native wsl.exe @("-d", $DistroName, "-u", "root", "--", "/usr/local/sbin/whatsapp-can-bridge", "status")
}
catch {
    Write-Warning "La distribución quedó instalada para diagnóstico; no se eliminó porque puede contener información útil."
    throw
}
}
finally {
    $applianceMigrationLock.ReleaseMutex()
    $applianceMigrationLock.Dispose()
}
if ($script:LogEnabled) {
    Stop-Transcript | Out-Null
}
